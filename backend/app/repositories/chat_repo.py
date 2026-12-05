from __future__ import annotations

import uuid
from collections import namedtuple
from datetime import datetime, timezone

from sqlalchemy import select, func, and_, bindparam, case, exists, or_, text, tuple_, update, DateTime
from sqlalchemy.dialects.postgresql import UUID as pg_uuid, insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.delivery import notify_message
from app.core.exceptions import ConflictError
from app.models import Match, Message, MessageDelivery, MessageRead, User
from app.models.chat import (
    DELIVERY_CANCELLED,
    DELIVERY_DELIVERED,
    DELIVERY_PENDING,
    DELIVERY_READ,
    KIND_TEXT,
)

# What the pair list answers with per conversation: the newest body, its time, and how many of the
# partner's lines the reader has not receipted. A row of the narrow `chat_summaries` read.
PairLine = namedtuple("PairLine", "body created_at unread")

# A line of the chat page with the two things about it that do not live in the `messages` row:
# whether anybody other than its author has read it, and where its delivery to *this* reader
# stands. A row of the `list_messages` read.
HistoryLine = namedtuple("HistoryLine", "message is_read delivery_status")


# The three words a line can have for the person who wrote it. They are claims about a different
# reader each: «sent» is the pair's server holding the row, «delivered» is the recipient's device
# holding it, «read» is that person opening it. Queued rows speak the first two as their own words.
STATUS_SENT = "sent"
STATUS_DELIVERED = "delivered"
STATUS_READ = "read"


def status_of(msg, is_read: bool, delivery_status: str | None) -> str:
    """Where one line stands, from the facts stored about it rather than from guesswork.

    The two leading words are about the partner's device, the last about the partner themself:
    «sent» is this server holding the row, «delivered» is that device acknowledging it, «read» is
    the person opening it (a history page, or a read mark — both write a receipt). Reading is asked
    first: it is the stronger fact, and once written it cannot be walked back by a later ack from
    another of the partner's devices.

    The ack may reach a line that the reader has already opened, so the delivered word is read from
    both stores: the queue row when the viewer is the recipient, and the message's own stamp when
    the viewer is its author (the viewer's queue row belongs to the other side and is not theirs to
    see). A line is never «delivered» before it exists in PostgreSQL, and never «read» without a
    receipt.
    """
    if delivery_status == DELIVERY_READ or is_read:
        return STATUS_READ
    if delivery_status == DELIVERY_DELIVERED or msg.delivered_at is not None:
        return STATUS_DELIVERED
    return STATUS_SENT


def _is_read_flag():
    """The correlated EXISTS behind ``is_read``, shared by every read that carries the flag.

    Correlated on ``Message``, so a statement may take it as one of its own columns: the question is
    asked inside the read that already picks the page, not as a second trip per line.
    """
    return exists(
        select(MessageRead.id)
        .where(
            MessageRead.message_id == Message.id,
            MessageRead.reader_id != Message.sender_id,
        )
        .correlate(Message)
    ).label("is_read")


class ChatRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_match(self, match_id: uuid.UUID) -> Match | None:
        return await self.session.get(Match, match_id)

    async def match_still_present(self, match_id: uuid.UUID) -> bool:
        """Ask the database, not the identity map, whether the match row is still there.

        ``get_match`` goes through ``session.get``, which hands back an object this session
        already loaded without re-querying — correct in a normal request, but after a block
        on another connection has committed its DELETE the cached ``Match`` is a row that no
        longer exists. Reading the id column asks the current snapshot instead, which is what
        a post-lock re-check needs to see the dissolve.
        """
        stmt = select(Match.id).where(Match.id == match_id)
        return (await self.session.execute(stmt)).first() is not None

    async def is_member(self, match_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        match = await self.get_match(match_id)
        return bool(match and (match.user_a_id == user_id or match.user_b_id == user_id))

    async def add_message(
        self,
        match_id: uuid.UUID,
        sender_id: uuid.UUID,
        body: str,
        client_msg_id: str | None = None,
    ) -> tuple[Message, bool]:
        """Store a message and report whether this call is the one that stored it.

        With a `client_msg_id` the write is idempotent: the same id from the same sender
        in the same match names one row, and a retry gets that row back instead of a
        second copy. `ON CONFLICT DO NOTHING` waits for the row it collides with to
        resolve, so the follow-up read sees it even when two attempts arrived together.

        A retry with different words under the same name is refused with a conflict, not answered
        with the old row: reusing the key for new text is not a retry, and telling the sender their
        second sentence is stored would be a lie about what the peer will read (stage 133).
        """
        if client_msg_id is not None:
            msg = (
                await self.session.execute(
                    pg_insert(Message)
                    .values(
                        match_id=match_id,
                        sender_id=sender_id,
                        body=body,
                        client_msg_id=client_msg_id,
                    )
                    .on_conflict_do_nothing(
                        index_elements=["match_id", "sender_id", "client_msg_id"],
                        index_where=text("client_msg_id IS NOT NULL"),
                    )
                    .returning(Message)
                )
            ).scalar_one_or_none()
            if msg is not None:
                self._note_read_by_sender(msg.id, sender_id)
                await self.session.flush()
                await self._record_delivery(msg)
                await self.session.flush()
                return msg, True

            stored = await self.find_by_client_id(match_id, sender_id, client_msg_id)
            if stored is not None:
                if stored.body != body:
                    raise ConflictError(
                        "A different message already used this client_msg_id."
                    )
                await self._count_retry(stored.id)
                await self.session.refresh(stored)
                return stored, False
            # Only a row that collided and then went away again (rolled back, deleted
            # between the two statements) reaches here. The key is free again, so the
            # plain write below is the honest answer rather than a refusal.

        msg = Message(
            match_id=match_id, sender_id=sender_id, body=body, client_msg_id=client_msg_id
        )
        self.session.add(msg)
        await self.session.flush()
        self._note_read_by_sender(msg.id, sender_id)
        await self._record_delivery(msg)
        await self.session.flush()
        return msg, True

    async def _record_delivery(self, msg: Message) -> None:
        """Put the line's way home in the same transaction that puts the line here.

        The row names the other half of the pair and starts `pending`: stored is not delivered.
        The NOTIFY is written in this transaction too, so PostgreSQL releases it only if this
        transaction commits. A process already holding the recipient's socket reads the row at
        once; every other process, and the recipient's own next read, finds it because it is a
        row in the database. The signal shortens the wait; it is never the record itself.
        """
        match = await self.session.get(Match, msg.match_id)
        if match is None:
            return
        recipient_id = match.other_user(msg.sender_id)
        # Both people are held at KEY SHARE, in id order, before the write that references them: the
        # same lock its foreign keys would take, taken here in a fixed order rather than in whichever
        # order the two checks happen to run. It is the weakest of the row locks, and this statement
        # waits for nobody who holds only that one.
        await self.session.execute(
            text(
                "SELECT id FROM users WHERE id = ANY(CAST(:ids AS uuid[]))"
                " ORDER BY id FOR KEY SHARE"
            ),
            {"ids": sorted((match.user_a_id, match.user_b_id))},
        )
        await self.session.execute(
            pg_insert(MessageDelivery)
            .values(
                message_id=msg.id,
                match_id=msg.match_id,
                recipient_id=recipient_id,
                status=DELIVERY_PENDING,
            )
            .on_conflict_do_nothing(constraint="uq_message_delivery_message")
        )
        await notify_message(self.session, match_id=msg.match_id, message_id=msg.id)

    async def _count_retry(self, message_id: uuid.UUID) -> None:
        """Count one client retry under an existing name, on the queue row that names the line."""
        await self.session.execute(
            update(MessageDelivery)
            .where(MessageDelivery.message_id == message_id)
            .values(retry_count=MessageDelivery.retry_count + 1)
        )

    def _note_read_by_sender(self, message_id: uuid.UUID, sender_id: uuid.UUID) -> None:
        """A sender has read their own message; without this row the unread count counts them."""
        self.session.add(
            MessageRead(
                message_id=message_id, reader_id=sender_id, read_at=datetime.now(timezone.utc)
            )
        )

    async def add_plan_event(
        self,
        match_id: uuid.UUID,
        actor_id: uuid.UUID,
        *,
        kind: str,
        activity_id: int,
        when: datetime | None,
        body: str,
        plan_id: uuid.UUID,
    ) -> Message:
        """Write what the pair's plan did, as itself rather than as a sentence somebody typed.

        There is no second copy of this row to collide with: the caller writes it only when the
        plan's state actually changed, so a replayed tap that changed nothing writes nothing, and
        the dedup key that protects a person's send from a lost response is not needed here — the
        idempotency of a journal line is the state diff that produced it.

        The caller holds the pair lock and commits in its own transaction, which is what makes the
        plan and its record one fact: an hour that did not land cannot leave an event behind, and
        an event that landed cannot describe an hour the database does not hold.

        `plan_id` is the arrangement the line is about, and it is what lets a card in the chat open
        the plan it records. A line written by a door that has no plan row yet — the hour of a pair
        whose plan this build has not materialised — still reads correctly on its own, so the field
        is optional rather than a refusal.
        """
        msg = Message(
            match_id=match_id,
            sender_id=actor_id,
            body=body,
            kind=kind,
            plan_activity_id=activity_id,
            plan_when=when,
            plan_id=plan_id,
        )
        self.session.add(msg)
        await self.session.flush()
        self._note_read_by_sender(msg.id, actor_id)
        await self._record_delivery(msg)
        await self.session.flush()
        return msg

    async def recall(
        self, match_id: uuid.UUID, sender_id: uuid.UUID, message_id: uuid.UUID
    ) -> bool:
        """End one person's own typed line and say whether this tap is the one that ended it.

        The condition is the whole authorisation: the row has to be this sender's, sit in this
        match, be something a person typed rather than a page of the pair's plan, and still be
        standing. A tap that finds no such row answers exactly as an absent line does, and the
        caller turns both into the 404 the chat routes already give for a match that is not yours.

        The words go with the line. `is_deleted` already hides the row from every read the product
        has, so a body left behind is a sentence nobody will ever be shown and only a leak could show
        it — the account-deletion path erases the same way, for the same reason. The dedup key goes
        too, because `find_by_client_id` does not filter deleted rows: a key left on a recalled line
        would hand a later retry the dead row back as if it were an answer.

        The line never arrives, so its queue row must not keep waiting for an ack that cannot come:
        it is cancelled in the same statement's transaction. It is not deleted — the row records
        a send whose words the sender took back.
        """
        stmt = (
            update(Message)
            .where(
                Message.id == message_id,
                Message.match_id == match_id,
                Message.sender_id == sender_id,
                Message.kind == KIND_TEXT,
                Message.is_deleted.is_(False),
            )
            .values(is_deleted=True, body="", client_msg_id=None)
            .returning(Message.id)
        )
        recalled = (await self.session.execute(stmt)).scalar_one_or_none()
        if recalled is None:
            return False
        await self.session.execute(
            update(MessageDelivery)
            .where(MessageDelivery.message_id == recalled)
            .values(status=DELIVERY_CANCELLED)
        )
        return True

    async def latest_plan_events(self, match_id: uuid.UUID) -> dict[int, uuid.UUID]:
        """The newest journal line of every idea this pair arranged, by activity.

        This answers «does this line still stand?» for the page that carries it, and it cannot be
        answered from the page alone: a plan is voided after it is agreed, so an older page shows
        the agreement while the cancellation sits on a newer one, and a card that called the
        agreement current would print a promise the pair no longer holds. The read is over the
        pair's events only — a handful of rows, however long the conversation — and the caller
        makes it just for the pages that hold a plan line.
        """
        stmt = (
            select(Message.plan_activity_id, Message.id)
            .where(
                Message.match_id == match_id,
                Message.kind != KIND_TEXT,
                Message.plan_activity_id.is_not(None),
                Message.is_deleted.is_(False),
            )
            .distinct(Message.plan_activity_id)
            .order_by(Message.plan_activity_id, Message.created_at.desc(), Message.id.desc())
        )
        return {row.plan_activity_id: row.id for row in (await self.session.execute(stmt)).all()}

    async def find_by_client_id(
        self, match_id: uuid.UUID, sender_id: uuid.UUID, client_msg_id: str
    ) -> Message | None:
        stmt = select(Message).where(
            Message.match_id == match_id,
            Message.sender_id == sender_id,
            Message.client_msg_id == client_msg_id,
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def list_messages(
        self,
        match_id: uuid.UUID,
        *,
        reader_id: uuid.UUID,
        limit: int = 50,
        before_id: uuid.UUID | None,
    ) -> list[HistoryLine]:
        """One page of the conversation, each line carrying its own receipt flag and its delivery
        word for *this* reader.

        `is_read` answers «has anyone but the author seen this line». The delivery word is a LEFT join
        on the queue row addressed to the reader, so a reader's own line and every line written before
        the queue existed still appear; they simply have no word, and the sender reads them as `sent`.

        The base does not work less: the two old plans sum to 1.22 ms, the new one to 1.19 ms — what
        goes away is the conversation and the objects.
        """
        stmt = (
            select(Message, _is_read_flag(), MessageDelivery.status)
            .outerjoin(
                MessageDelivery,
                and_(
                    MessageDelivery.message_id == Message.id,
                    MessageDelivery.recipient_id == reader_id,
                ),
            )
            .where(Message.match_id == match_id, Message.is_deleted.is_(False))
        )
        if before_id is not None:
            anchor = await self.session.get(Message, before_id)
            if anchor is not None:  # the page ranks by (created_at, id), so the cut ranks by both
                stmt = stmt.where(tuple_(Message.created_at, Message.id) < (anchor.created_at, anchor.id))
        stmt = stmt.order_by(Message.created_at.desc(), Message.id.desc()).limit(limit)
        rows = list((await self.session.execute(stmt)).all())
        rows.reverse()  # return ascending order
        return [
            HistoryLine(message=message, is_read=bool(flag), delivery_status=delivery)
            for message, flag, delivery in rows
        ]

    async def messages_since(
        self, match_id: uuid.UUID, after_seq: int, reader_id: uuid.UUID, *, limit: int = 100
    ) -> list[HistoryLine]:
        """The lines a reconnect missed, oldest first, cut by the conversation's own position.

        ``seq > after_seq`` has no gap for one pair. Every write into a pair takes the pair's advisory
        lock (``lock_pair``) and releases it only by COMMIT, and the identity is fetched inside the
        write, so for one conversation a higher ``seq`` is visible only after every lower one has
        committed. The lock is per pair: a second conversation never waits for the first.

        ``after_seq`` is the client's last seen position. A line that comes twice (a socket frame and
        this page) repeats the same id and seq, which is what the client deduplicates on.
        """
        stmt = (
            select(Message, _is_read_flag(), MessageDelivery.status)
            .outerjoin(
                MessageDelivery,
                and_(
                    MessageDelivery.message_id == Message.id,
                    MessageDelivery.recipient_id == reader_id,
                ),
            )
            .where(
                Message.match_id == match_id,
                Message.is_deleted.is_(False),
                Message.seq > after_seq,
            )
            .order_by(Message.seq.asc())
            .limit(limit)
        )
        rows = (await self.session.execute(stmt)).all()
        return [
            HistoryLine(message=message, is_read=bool(flag), delivery_status=delivery)
            for message, flag, delivery in rows
        ]

    async def message_for_frame(self, message_id: uuid.UUID) -> Message | None:
        """One stored line as a queue row names it, or None once it has been recalled.

        The worker is told a message id and owes the recipient a frame; this read is the message.
        It answers the row rather than a DTO because the sender has not opened this conversation and
        the frame's `is_read`/`status` are about the sender, not about the recipient's view.
        """
        return (
            await self.session.execute(
                select(Message).where(
                    Message.id == message_id,
                    Message.is_deleted.is_(False),
                )
            )
        ).scalar_one_or_none()

    async def delivery_status_of(
        self, message_id: uuid.UUID, recipient_id: uuid.UUID
    ) -> str | None:
        """The queue word for one line and one reader, or None when there is no such row."""
        return (
            await self.session.execute(
                select(MessageDelivery.status).where(
                    MessageDelivery.message_id == message_id,
                    MessageDelivery.recipient_id == recipient_id,
                )
            )
        ).scalar_one_or_none()

    async def mark_delivered(
        self, match_id: uuid.UUID, recipient_id: uuid.UUID, message_ids: list[uuid.UUID]
    ) -> list[tuple[uuid.UUID, datetime]]:
        """Record that the recipient's device holds these lines; answer the ids it moved.

        The WHERE clauses are the authorisation that remains after the service checked membership: the
        line sits in this match, the acknowledger did not write it, it still stands. A client that names
        its own line, a partner's line from another conversation, or a recalled line gets nothing and no
        error telling it which of those it guessed. The answer is ids, never bodies.

        An ack is delivery, not reading: the device says it holds the line, and whether a person has
        looked at it is a different word the reading door writes (``mark_read``). The two leads of the
        sender's status move here — ``sent`` becomes ``delivered`` — while the unread counter stays
        exactly where it was, because it is computed from receipts and this statement writes none.

        A repeated ack moves no row and answers an empty list, which is why the caller broadcasts
        exactly the ids it was handed.
        """
        if not message_ids:
            return []
        delivered_at = datetime.now(timezone.utc)
        changed = (
            await self.session.execute(
                update(Message)
                .where(
                    Message.match_id == match_id,
                    Message.id.in_(message_ids),
                    Message.sender_id != recipient_id,
                    Message.is_deleted.is_(False),
                    Message.delivered_at.is_(None),
                )
                .values(delivered_at=delivered_at)
                .returning(Message.id, Message.created_at)
            )
        ).all()
        if not changed:
            return []
        await self.session.execute(
            update(MessageDelivery)
            .where(
                MessageDelivery.message_id.in_([row.id for row in changed]),
                MessageDelivery.recipient_id == recipient_id,
                MessageDelivery.status == DELIVERY_PENDING,
            )
            .values(status=DELIVERY_DELIVERED, delivered_at=delivered_at)
        )
        return [(row.id, row.created_at) for row in changed]

    async def mark_read(
        self, match_id: uuid.UUID, reader_id: uuid.UUID, *, up_to_seq: int | None = None
    ) -> list[uuid.UUID]:
        """Mark every message of the match the reader did not send as read. Returns the ids written.

        ``up_to_seq`` bounds the receipt to the window the reader actually opened, so a paged
        history cannot mark a line newer than the page as read. Reading is also the strongest form
        of receiving: the lines this call receipts are delivered as of the same moment, and their
        queue rows are closed as `read`. The acknowledgement already closed the pair's rows, so a
        receipt whose line had none moves nothing and is answered once.

        The already-read test stays in SQL, so two devices (or the REST call and the socket) marking
        the same message at once insert one receipt, and RETURNING counts only what this call wrote.
        """
        pending = (
            select(
                func.gen_random_uuid(),
                Message.id,
                bindparam("receipt_reader", reader_id, type_=pg_uuid(as_uuid=True)),
                bindparam(
                    "receipt_at", datetime.now(timezone.utc), type_=DateTime(timezone=True)
                ),
            ).where(
                Message.match_id == match_id,
                Message.sender_id != reader_id,
                ~exists()
                .where(MessageRead.message_id == Message.id, MessageRead.reader_id == reader_id)
                .correlate(Message),
            )
        )
        if up_to_seq is not None:
            pending = pending.where(Message.seq <= up_to_seq)
        inserted = (
            await self.session.execute(
                pg_insert(MessageRead)
                .from_select(["id", "message_id", "reader_id", "read_at"], pending)
                .on_conflict_do_nothing(constraint="uq_message_read")
                .returning(MessageRead.message_id)
            )
        ).scalars().all()
        if inserted:
            # The page is the receipt, and reading is the strongest form of holding: a `pending`
            # queue row is closed by this statement, and a row the recipient's device already
            # acknowledged as `delivered` keeps the instant it acknowledged at. The CASE decides
            # from the stored `delivered_at`, never from the word being written with it.
            now = datetime.now(timezone.utc)
            await self.session.execute(
                update(Message)
                .where(Message.id.in_(inserted), Message.delivered_at.is_(None))
                .values(delivered_at=now)
            )
            await self.session.execute(
                update(MessageDelivery)
                .where(
                    MessageDelivery.message_id.in_(inserted),
                    MessageDelivery.status.in_((DELIVERY_PENDING, DELIVERY_DELIVERED)),
                )
                .values(
                    status=DELIVERY_READ,
                    read_at=now,
                    # The held instant is the only one that changes WHO wrote `delivered_at`, so the
                    # CASE decides from `delivered_at` and not from `status`: on an UPDATE, a reading of
                    # `status` after `values()` has written it would see the new value and lose the
                    # instant the recipient's device acknowledged.
                    delivered_at=case(
                        (
                            MessageDelivery.delivered_at.is_(None),
                            now,
                        ),
                        else_=MessageDelivery.delivered_at,
                    ),
                )
            )
        return list(inserted)

    async def chat_summaries(
        self, match_ids: list[uuid.UUID], reader_id: uuid.UUID
    ) -> dict[uuid.UUID, PairLine]:
        """The newest line and the unread counter of every pair, in one pass over ``messages``.

        Two statements used to walk the same rows of the same table for the same list of match ids:
        ``DISTINCT ON`` picked the newest message of each pair, a second ``count(…) GROUP BY``
        counted the waiting ones. A window aggregate over the pair's partition puts that counter on
        the row ``DISTINCT ON`` keeps, so one read carries both columns of the card.

        The projection stops there. A ``Message`` entity carries eight columns of the row while this
        read answers with three — the pair, the line, its time — and the card asks for no author, no
        client id, no deletion flag and no updated stamp of the newest message (stage 49,
        `docs/SCALE_PLAN.md`).

        The receipt is joined on the reader, so a row written by the partner — and every sent
        message carries its author's own receipt — leaves this counter alone. The join cannot fan a
        message into two rows: ``uq_message_read`` allows one receipt per (message, reader).

        A pair without messages simply does not appear, which is what the caller expects: no line,
        zero waiting.
        """
        if not match_ids:
            return {}
        waiting = and_(Message.sender_id != reader_id, MessageRead.id.is_(None))
        stmt = (
            select(
                Message.match_id,
                Message.body,
                Message.created_at,
                func.count()
                .filter(waiting)
                .over(partition_by=Message.match_id)
                .label("unread"),
            )
            .outerjoin(
                MessageRead,
                and_(
                    MessageRead.message_id == Message.id,
                    MessageRead.reader_id == reader_id,
                ),
            )
            .where(Message.match_id.in_(match_ids), Message.is_deleted.is_(False))
            .distinct(Message.match_id)
            .order_by(Message.match_id, Message.created_at.desc(), Message.id.desc())
        )
        rows = (await self.session.execute(stmt)).all()
        return {row.match_id: PairLine(row.body, row.created_at, int(row.unread)) for row in rows}

    async def pending_deliveries(
        self,
        *,
        match_id: uuid.UUID | None,
        recipient_id: uuid.UUID | None,
        limit: int = 20,
        after_seq: int | None = None,
        skip_notified: datetime | None = None,
    ) -> list[MessageDelivery]:
        """The queue rows somebody is still owed, oldest first, for a device or for the worker.

        One caller is a device that has just said «welcome back» and names its match and its own
        reader; the other is the outbox worker on its sweep, which names neither and gets what any
        socket in this process could take. `after_seq` lets the returning device ask only for what it
        missed, so a phone away for one line is not handed the conversation's whole unanswered past.
        `notified_at` is deliberately not a filter: a frame written to a socket that then died is still a
        line nobody acknowledged, and the ack — not the write — is what closes a row.
        """
        stmt = (
            select(MessageDelivery)
            .join(Message, Message.id == MessageDelivery.message_id)
            .where(MessageDelivery.status == DELIVERY_PENDING, Message.is_deleted.is_(False))
            .order_by(Message.seq.asc())
            .limit(limit)
        )
        if match_id is not None:
            stmt = stmt.where(MessageDelivery.match_id == match_id)
        if recipient_id is not None:
            stmt = stmt.where(MessageDelivery.recipient_id == recipient_id)
        if after_seq is not None:
            stmt = stmt.where(Message.seq > after_seq)
        if skip_notified is not None:
            stmt = stmt.where(
                or_(
                    MessageDelivery.notified_at.is_(None),
                    MessageDelivery.notified_at <= skip_notified,
                )
            )
        return list((await self.session.execute(stmt)).scalars().all())

    async def record_replays(self, message_ids: list[uuid.UUID]) -> None:
        """Count the lines a reconnect handed back, without naming who reconnected."""
        if not message_ids:
            return
        await self.session.execute(
            update(MessageDelivery)
            .where(MessageDelivery.message_id.in_(message_ids))
            .values(replay_count=MessageDelivery.replay_count + 1)
        )

    async def max_seq(self, match_id: uuid.UUID) -> int:
        """The conversation's own high-water mark, or zero when nobody has spoken here."""
        value = (
            await self.session.execute(
                select(func.coalesce(func.max(Message.seq), 0)).where(Message.match_id == match_id)
            )
        ).scalar_one()
        return int(value)

    async def delivery_metrics(self) -> dict:
        """Aggregates for ``/health/delivery``: counts and ages, never a person or a body."""
        row = (
            await self.session.execute(
                select(
                    func.count()
                    .filter(MessageDelivery.status == DELIVERY_PENDING)
                    .label("pending"),
                    func.count()
                    .filter(MessageDelivery.status == DELIVERY_DELIVERED)
                    .label("delivered"),
                    func.count()
                    .filter(MessageDelivery.status == DELIVERY_READ)
                    .label("read"),
                    func.count()
                    .filter(MessageDelivery.status == DELIVERY_CANCELLED)
                    .label("cancelled"),
                    func.count().filter(MessageDelivery.attempts > 1).label("retried"),
                    func.coalesce(func.sum(MessageDelivery.retry_count), 0).label("reused_ids"),
                    func.coalesce(func.sum(MessageDelivery.replay_count), 0).label("replays"),
                    func.min(func.extract("epoch", func.now() - MessageDelivery.created_at))
                    .filter(MessageDelivery.status == DELIVERY_PENDING)
                    .label("oldest_pending_seconds"),
                    # Counters about the paths, never about people: how many syncs handed a line
                    # back that a socket had already carried.
                    func.coalesce(func.sum(MessageDelivery.replay_count), 0).label("replays"),
                    func.count().filter(MessageDelivery.replay_count > 0).label("replayed_rows"),
                ).select_from(MessageDelivery)
            )
        ).one()
        return {
            "pending": int(row.pending),
            "delivered": int(row.delivered),
            "read": int(row.read),
            "cancelled": int(row.cancelled),
            "retried": int(row.retried),
            "reused_client_ids": int(row.reused_ids),
            "replay_deliveries": int(row.replays),
            "oldest_pending_seconds": (
                None
                if row.oldest_pending_seconds is None
                else round(float(row.oldest_pending_seconds), 1)
            ),
            "replays": int(row.replays),
            "replayed_rows": int(row.replayed_rows),
        }
