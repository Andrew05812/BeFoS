from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.tracker import Event, tracker
from app.core import metrics
from app.core.exceptions import NotFoundError, ValidationError
from app.models.chat import KIND_TEXT
from app.repositories.activity_repo import ActivityRepository
from app.repositories.chat_repo import ChatRepository, status_of
from app.repositories.social_repo import SocialRepository


def message_frame(dto: dict) -> dict:
    """The frame a chat line travels in, so every door that writes one opens it the same way.

    Three routes put a line in front of a pair — a REST send, a socket send and an accepted hour —
    and a client that has to read three spellings of the same event reads one of them wrong. The
    instants go out as text here because the frame crosses a wire, while the DTO keeps them objects
    for the schema that validates the REST body.
    """
    plan = dto["plan"]
    return {
        "type": "message",
        "id": dto["id"],
        "client_msg_id": dto["client_msg_id"],
        "match_id": dto["match_id"],
        "sender_id": dto["sender_id"],
        "body": dto["body"],
        "created_at": dto["created_at"].isoformat(),
        "seq": dto["seq"],
        "status": dto["status"],
        "delivered_at": None if dto["delivered_at"] is None else dto["delivered_at"].isoformat(),
        "is_read": dto["is_read"],
        "kind": dto["kind"],
        "plan": (
            None
            if plan is None
            else {**plan, "when": None if plan["when"] is None else plan["when"].isoformat()}
        ),
    }


def message_dto(
    msg,
    viewer_id: uuid.UUID,
    *,
    is_read: bool,
    delivery_status: str | None = None,
    activity=None,
    is_latest: bool = False,
) -> dict:
    """One chat line as the API answers it, for whoever has the row and the viewer.

    The hour that arranges a plan holds a `Message` it just wrote and needs the same shape the
    conversation read returns, so the shape lives beside the reader rather than inside it.
    """
    return {
        "id": str(msg.id),
        "match_id": str(msg.match_id),
        "sender_id": str(msg.sender_id),
        "body": msg.body,
        "created_at": msg.created_at,
        "seq": msg.seq,
        "delivered_at": msg.delivered_at if msg.sender_id == viewer_id else None,
        "status": status_of(msg, is_read, delivery_status) if msg.sender_id == viewer_id else None,
        "is_read": is_read,
        "is_own": msg.sender_id == viewer_id,
        "client_msg_id": msg.client_msg_id,
        "kind": msg.kind,
        # The plan is the card a client draws; `body` is the sentence the line was born with.
        # They are both sent because they answer differently: the fields say what the plan is
        # now — the title comes from the catalogue, so a rename shows — while the body says
        # what was decided at the moment it was decided, which is all an old build can read.
        "plan": (
            None
            if msg.kind == KIND_TEXT
            else {
                "activity_id": msg.plan_activity_id,
                "activity_title": None if activity is None else activity.title,
                "when": msg.plan_when,
                # The arrangement this line records, so a card in the chat can open the plan it
                # speaks about instead of guessing which of the pair's plans the idea became. Absent
                # for a line written before the plan entity existed: the sentence stays true, only
                # the tap target is missing.
                "plan_id": None if msg.plan_id is None else str(msg.plan_id),
                # The newest word the pair wrote about this idea. Not «still true of the moment»:
                # a cancellation is a newest word too, and the two kinds together are what lets a
                # card say «договорённость в силе» about one line and «отменена» about the next.
                "is_latest": is_latest,
            }
        ),
    }


class ChatService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = ChatRepository(session)
        self.social = SocialRepository(session)
        self.activities = ActivityRepository(session)

    async def _require_membership(self, match_id: uuid.UUID, user_id: uuid.UUID):
        match = await self.repo.get_match(match_id)
        # One answer for "this row is not yours" and "this row does not exist": a 403 on the
        # chat routes while `GET /matches/{id}` answers 404 for the same row on the same
        # condition turns the difference into an oracle that says which pairings are real.
        if match is None or not (match.user_a_id == user_id or match.user_b_id == user_id):
            raise NotFoundError("Match not found.")
        return match

    async def _require_membership_for_write(self, match_id: uuid.UUID, user_id: uuid.UUID):
        """Membership that still holds at the instant a write into the chat begins.

        A write into a match — a sent message, a read receipt — reads the pair to authorise itself
        and then inserts a child row whose foreign key points at a row the block cascade removes
        (`messages`, and `message_reads` through them). A block taken between the read and the insert
        deletes that parent, and the insert then raises ``ForeignKeyViolation`` — an HTTP 500 to a
        user whose only act was to open or write a chat while being blocked. ``block`` serialises on
        the pair advisory lock (see ``SafetyService.block``), so taking the same lock here makes the
        two transactions take turns: the write happens under the lock and the later block cascades
        its rows away, or the block lands first and the re-check finds no match and returns the same
        404 a write into an absent match already gives. The first read only names the pair to lock;
        the authoritative check is made under the lock, and it reads the database rather than the
        session's identity map, which still holds the match this connection loaded moments ago.
        """
        match = await self._require_membership(match_id, user_id)
        await self.social.lock_pair(match.user_a_id, match.user_b_id)
        if not await self.repo.match_still_present(match_id):
            raise NotFoundError("Match not found.")
        return match

    async def send(
        self,
        match_id: uuid.UUID,
        sender_id: uuid.UUID,
        body: str,
        client_msg_id: str | None = None,
    ) -> tuple[dict, bool]:
        """Write a send and report whether it is new, so a retry is not counted and shown twice."""
        body = (body or "").strip()
        if not body:
            raise ValidationError("Message cannot be empty.")
        if len(body) > 4000:
            raise ValidationError("Message is too long.")
        await self._require_membership_for_write(match_id, sender_id)
        msg, created = await self.repo.add_message(
            match_id, sender_id, body, (client_msg_id or "").strip() or None
        )
        await self.session.commit()
        if created:
            tracker.track(Event.MESSAGE_SENT, str(sender_id), match=str(match_id))
            await tracker.record(Event.MESSAGE_SENT)
        # A line written a moment ago has been seen by nobody except the one who wrote it, and
        # the receipts it already carries are its author's own.
        return message_dto(msg, sender_id, is_read=False), created

    async def recall(self, match_id: uuid.UUID, user_id: uuid.UUID, message_id: uuid.UUID) -> None:
        """End the line this person typed, or say that no line here is theirs to end.

        The write is one conditional UPDATE, so a second tap on a line the first tap already ended
        answers exactly as a stranger's line, a page of the pair's plan, or an absent id does: the
        same 404 the chat routes give for a match that is not yours. Nothing here tells the tapper
        which of those it was, and that is the point — a difference between them is an oracle over
        lines this account may not read.
        """
        await self._require_membership_for_write(match_id, user_id)
        ended = await self.repo.recall(match_id, user_id, message_id)
        await self.session.commit()
        if not ended:
            raise NotFoundError("Message not found.")

    async def history(
        self, match_id: uuid.UUID, user_id: uuid.UUID, *, limit: int = 50, before_id: uuid.UUID | None = None
    ) -> dict:
        """A page of the conversation ending at ``before_id``, and the receipt it earns.

        The receipt stops at the page's newest line: a reader who asked for older lines has not
        seen anything written after them, and marking the whole pair read because a history screen
        opened once would tell a sender «прочитано» about a sentence still below the fold.

        The page itself is not a membership write: it is read, then receipted. Under
        ``FOR KEY SHARE`` a delete of the match (a block, an account erasure) waits for this
        transaction to COMMIT instead of failing its child insert with a foreign-key violation,
        so the open can never be a 500. The only new row is the receipt, and either it lands in one
        of these two orders (before the delete, which then cascades it away) or the delete is already
        visible and no receipt is written at all.
        """
        await self._require_membership(match_id, user_id)
        lines = await self.repo.list_messages(
            match_id, reader_id=user_id, limit=limit + 1, before_id=before_id
        )
        has_more = len(lines) > limit
        lines = lines[-limit:]  # ascending window: the extra probe row sits at the front
        journal = [line for line in lines if line.message.kind != KIND_TEXT]
        if journal:
            newest = await self.repo.latest_plan_events(match_id)
            titles = await self.activities.get_by_ids(
                sorted({line.message.plan_activity_id for line in journal if line.message.plan_activity_id})
            )
        else:
            # A page of sentences somebody typed pays nothing for a plan it does not carry.
            newest, titles = {}, {}
        marked = await self.receipt_page(match_id, user_id, lines)
        await self.session.commit()
        page = [
            message_dto(
                line.message,
                user_id,
                is_read=line.is_read,
                delivery_status=line.delivery_status,
                activity=titles.get(line.message.plan_activity_id),
                is_latest=line.message.id == newest.get(line.message.plan_activity_id),
            )
            for line in lines
        ]
        return {
            "messages": page,
            "has_more": has_more,
            "next_seq": max((line.message.seq for line in lines), default=0),
            # The count is reported so the caller can broadcast the receipt: opening a chat
            # is how a reader consumes a backlog, and if the mark happens here in silence the
            # follow-up POST /read finds nothing left and the sender never sees «прочитано».
            "marked_read": marked,
        }

    async def receipt_page(self, match_id: uuid.UUID, user_id: uuid.UUID, lines) -> int:
        """Record that the reader opened this page of the conversation, and answer how many moved.

        A step of its own so the transaction boundary stays visible: the page read and the receipt
        it earns are two statements of one transaction, and the receipt's own write is a door a
        caller can stand at without also holding the read.
        """
        up_to = lines[-1].message.seq if lines else None
        inserted = await self.repo.mark_read(match_id, user_id, up_to_seq=up_to)
        if inserted:
            now = datetime.now(timezone.utc)
            by_id = {line.message.id: line for line in lines}
            for message_id in inserted:
                line = by_id.get(message_id)
                held_at = None if line is None else line.message.delivered_at
                if held_at is not None:
                    metrics.observe(
                        "befos_delivery_delivered_to_read_seconds",
                        max(0.0, (now - held_at).total_seconds()),
                    )
            metrics.inc("befos_delivery_reads_total", len(inserted))
        return len(inserted)

    async def mark_delivered(
        self, match_id: uuid.UUID, user_id: uuid.UUID, message_ids: list[uuid.UUID]
    ) -> list[str]:
        """Record that this person's device holds the named lines; answer the ids it moved.

        Idempotent by construction: an id already stamped, the reader's own line, a recalled one,
        or one from another conversation changes no row and names itself in no answer. The count of
        receipts and what changed both travel back, so the caller can tell the partner and the
        client can forget about a retry.
        """
        await self._require_membership_for_write(match_id, user_id)
        changed = await self.repo.mark_delivered(match_id, user_id, message_ids)
        await self.session.commit()
        now = datetime.now(timezone.utc)
        for _, created_at in changed:
            metrics.observe(
                "befos_delivery_created_to_delivered_seconds",
                max(0.0, (now - created_at).total_seconds()),
            )
        metrics.inc("befos_delivery_acks_total", len(changed))
        return [str(message_id) for message_id, _ in changed]

    async def sync(
        self,
        match_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        after_seq: int,
        limit: int = 100,
        mark: bool = True,
    ) -> dict:
        """What the pair wrote while this device was not listening, from its own last position.

        ``after_seq`` is the client's cursor, not a time: clocks drift, a timestamp can be equal
        twice, but a line's seq is its place in the conversation. Every pair write holds the pair's
        advisory lock until COMMIT, so for one conversation a higher seq becomes visible only after
        every lower one has committed — no hole for a cursor to step over.

        The answer has the shape the socket frame carries, so a client reconciles both through one
        path and deduplicates on the id it already has. Where the window stops is reported as
        DTO ``next_seq``, the same word on the wire; a device sends it back as its cursor. Repeating the
        request is safe: nothing is written except the already-existing row's replay mark.
        """
        await self._require_membership(match_id, user_id)
        lines = await self.repo.messages_since(
            match_id, after_seq, user_id, limit=limit + 1
        )
        has_more = len(lines) > limit
        lines = lines[:limit]
        if lines and mark:
            await self.repo.record_replays([line.message.id for line in lines])
        await self.session.commit()
        journal = [line for line in lines if line.message.kind != KIND_TEXT]
        if journal:
            newest = await self.repo.latest_plan_events(match_id)
            titles = await self.activities.get_by_ids(
                sorted({line.message.plan_activity_id for line in journal if line.message.plan_activity_id})
            )
        else:
            newest, titles = {}, {}
        page = [
            message_dto(
                line.message,
                user_id,
                is_read=line.is_read,
                delivery_status=line.delivery_status,
                activity=titles.get(line.message.plan_activity_id),
                is_latest=line.message.id == newest.get(line.message.plan_activity_id),
            )
            for line in lines
        ]
        return {
            "messages": page,
            "has_more": has_more,
            "next_seq": lines[-1].message.seq if lines else after_seq,
        }

    async def mark_read(self, match_id: uuid.UUID, user_id: uuid.UUID) -> int:
        await self._require_membership_for_write(match_id, user_id)
        inserted = await self.repo.mark_read(match_id, user_id)
        await self.session.commit()
        return len(inserted)
