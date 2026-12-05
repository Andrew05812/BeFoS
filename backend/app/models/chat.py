from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.base import TimestampMixin

# What the two a line of a conversation can be: something a person typed, or something the pair's
# plan did. A plan is not a message from one of them — it stands only while both halves say the same
# thing about it — so it cannot be smuggled into `body` as if somebody had written it.
#
# The plan kinds are the things a plan does that the pair has to be told about. The two oldest
# (`plan_agreed`, `plan_voided`) say what happened to the hour the pair stands on; the rest name the
# states the hour cannot express — an idea put to the pair, an answer to it, a move being asked for,
# a meeting kept, a plan called off, a card whose place or note moved. A client that groups lines by
# `sender_id` still has to read `kind`: a plan line names the person whose tap produced it, and that
# person is not the author of the sentence.
KIND_TEXT = "text"
KIND_PLAN_AGREED = "plan_agreed"
KIND_PLAN_VOIDED = "plan_voided"
KIND_PLAN_PROPOSED = "plan_proposed"
KIND_PLAN_ACCEPTED = "plan_accepted"
KIND_PLAN_DECLINED = "plan_declined"
KIND_PLAN_RESCHEDULED = "plan_rescheduled"
KIND_PLAN_CANCELLED = "plan_cancelled"
KIND_PLAN_COMPLETED = "plan_completed"
KIND_PLAN_CHANGED = "plan_changed"
PLAN_KINDS = (
    KIND_PLAN_AGREED,
    KIND_PLAN_VOIDED,
    KIND_PLAN_PROPOSED,
    KIND_PLAN_ACCEPTED,
    KIND_PLAN_DECLINED,
    KIND_PLAN_RESCHEDULED,
    KIND_PLAN_CANCELLED,
    KIND_PLAN_COMPLETED,
    KIND_PLAN_CHANGED,
)


class Message(TimestampMixin, Base):
    __tablename__ = "messages"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    match_id: Mapped[uuid.UUID] = mapped_column(
        # ix_message_match_created already covers match_id as its leading column.
        ForeignKey("matches.id", ondelete="CASCADE"), nullable=False
    )
    # Stage 133. A monotonic position in the conversation, used as the reconnect cursor and never
    # as a clock. The value comes from the database's own identity sequence, assigned at INSERT; rows
    # that share one transaction commit together, and one transaction is one send. Every send into a
    # pair holds that pair's lock (``SocialRepository.lock_pair``) from before the insert until
    # COMMIT, so a higher ``seq`` of the conversation becomes visible only after every lower one has
    # committed: ``seq > cursor`` has no hole for one pair. Existing rows are numbered by revision
    # ``a7d3c6e1f9b2`` in stored order, and a client reconciles a socket frame with a sync page on the
    # id and the seq, which is also how it deduplicates what was carried twice.
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)
    # Stage 133. The moment the recipient's device acknowledged holding this line. Null is the honest
    # answer for a stored line nobody confirmed: «sent» is not «delivered». The line's own column answers
    # history and the match card without a join; `message_deliveries` below is the durable per-recipient
    # record the server's own backlog and reconciliation read from.
    delivered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    sender_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    body: Mapped[str] = mapped_column(Text, nullable=False)
    is_deleted: Mapped[bool] = mapped_column(default=False, nullable=False)
    # The client's own id for the message it is sending. A send whose response never
    # arrived is retried with the same value, and the row has to exist once: without a
    # key the retry is a second identical message to the peer, and the user — who cannot
    # tell "lost" from "refused" — is the one who finds out.
    client_msg_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Which of the two a line is: something a person typed, or something the pair's plan did.
    # A plan is not a message from one of them — it stands only while both rows name the same
    # instant — so it cannot be smuggled into `body` as if somebody had written it, and the idea
    # it belongs to has to stay a number rather than a phrase: `body` is the sentence the line was
    # born with, these fields are the ones a client renders from, and a catalogue that renames
    # the activity is seen in the title the read carries, not in a frozen copy.
    kind: Mapped[str] = mapped_column(
        String(32), nullable=False, default="text", server_default="text"
    )
    plan_activity_id: Mapped[int | None] = mapped_column(
        # SET NULL, not CASCADE: a card leaving the catalogue must not take a pair's conversation
        # with it. The line stays readable on its own sentence, and the tap target is simply gone.
        ForeignKey("activities.id", ondelete="SET NULL"),
        nullable=True,
    )
    # The plan this line is about, once a pair's arrangement has a name of its own. The activity id
    # above says what the idea was; this says which arrangement of it the line records, which is what
    # lets a chat card open the plan's details and a plan's history be read back without guessing
    # from the idea's name. SET NULL for the same reason as the activity: a plan that goes away — the
    # card leaves the catalogue, the pair dissolves — must not un-say what the conversation already
    # said; the line loses its tap target and keeps its sentence.
    plan_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("shared_plans.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    plan_when: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    match: Mapped["Match"] = relationship(back_populates="messages")
    reads: Mapped[list["MessageRead"]] = relationship(
        back_populates="message", cascade="all, delete-orphan"
    )

    __table_args__ = (
        Index("ix_message_match_created", "match_id", "created_at"),
        # Partial because the key is optional: messages written before it existed, and
        # any client that sends without one, must not collide on NULL.
        Index(
            "uq_message_sender_client_id",
            "match_id",
            "sender_id",
            "client_msg_id",
            unique=True,
            postgresql_where=text("client_msg_id IS NOT NULL"),
        ),
        # The reconnect read asks for one pair's lines above a position and takes them in sequence
        # order. Without this key it sorts the whole conversation on every dial.
        Index("ix_message_match_seq", "match_id", "seq"),
    )


# The states of one durable delivery attempt, as the server's own backlog sees them. A pending row is
# not an error: it is a line waiting for the other device to fetch it, and waiting is the normal state of a
# recipient who is not holding the phone. `delivered` and `read` are written only by that device's ack.
DELIVERY_PENDING = "pending"
DELIVERY_DELIVERED = "delivered"
DELIVERY_READ = "read"
# The line was taken back before anyone could fetch it. A cancelled row is not a lost line: it is
# the record of a send whose words the sender erased, and the peer has already been told so.
DELIVERY_CANCELLED = "cancelled"



class MessageDelivery(TimestampMixin, Base):
    """One stored line's durable path to the other device, per recipient.

    `messages` is the source of truth and this table never restates its body, sender or time. It
    exists so the promise «you may close the app» survives the process that carried the send: the row
    is written in the same transaction as the message (``ChatRepository.add_message``), so either both
    commit or neither does, and a backend restarted after the commit finds the row where a lost
    WebSocket frame would have left nothing. The delivered state is the recipient's ack, never a
    socket write: a frame handed to a socket is not a frame seen by a person.

    One message has one recipient in this product — a match is two people — so the unique key is the
    message and not a (message, recipient) pair. If group conversations ever arrive, the key becomes
    that pair.
    """

    __tablename__ = "message_deliveries"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("messages.id", ondelete="CASCADE"), nullable=False
    )
    # Carried beside the message so a pair's backlog is one indexed read and a dissolved pair takes
    # its queue rows with it through the same cascade as its chat.
    match_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("matches.id", ondelete="CASCADE"), nullable=False
    )
    recipient_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=DELIVERY_PENDING, server_default=DELIVERY_PENDING
    )
    # Live-notification attempts, not user attempts. A recipient who is offline costs none: there is
    # no socket to send to, and the next sync is the delivery.
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # How many sends reused this message's client id. A lost answer is a retry, not a second line;
    # this is the number an operator reads when the client swears it pressed once.
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # How many reconnect syncs handed this line back. The dedup is the client's job, but a spike here
    # says the live channel is dropping frames, which is the thing to fix.
    replay_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # When a live notification to this recipient may next be attempted. NULL is «not scheduled»:
    # the row is waiting for the recipient's phone, not for a retry clock.
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # A class name, never an exception message: driver text can carry a DSN or a sentence from a private conversation.
    last_error: Mapped[str | None] = mapped_column(String(120), nullable=True)

    message: Mapped["Message"] = relationship()

    __table_args__ = (
        UniqueConstraint("message_id", name="uq_message_delivery_message"),
        # The dispatcher's only query: waiting rows whose retry time has come.
        Index("ix_message_delivery_due", "status", "next_attempt_at"),
        # The per-pair read behind a reconnect: this recipient, this conversation, not yet acked.
        Index(
            "ix_message_delivery_recipient",
            "recipient_id",
            "match_id",
            "status",
        ),
    )


class MessageRead(Base):
    __tablename__ = "message_reads"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    message_id: Mapped[uuid.UUID] = mapped_column(
        # uq_message_read already covers message_id as its leading column.
        ForeignKey("messages.id", ondelete="CASCADE"), nullable=False
    )
    reader_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    read_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    message: Mapped["Message"] = relationship(back_populates="reads")

    __table_args__ = (
        UniqueConstraint("message_id", "reader_id", name="uq_message_read"),
        # The unread count filters reader_id alone, which this table's other keys
        # never led with.
        Index("ix_message_reads_reader_message", "reader_id", "message_id"),
    )
