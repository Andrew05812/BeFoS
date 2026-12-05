"""A line keeps its way home: a position in the conversation, and a queue row beside its body.

Stage 133. The chat said «stored», and storing was all it promised. A WebSocket frame was written
into an in-memory room once, after the commit, and a peer connected to another process, or to nobody
while the process was restarting, never learned the line existed until it reloaded a page. This
revision gives the conversation the two things a retry needs: a position and a record.

* `messages.seq` — a place in the conversation assigned by the database's own identity. It is not a
  date and is not read as one: a reconnect asks «what is newer than N» and gets an answer with no clock
  in it. Existing rows are numbered afterwards in stored order `(created_at, id)`, which is the order
  every page already used.
* `messages.delivered_at` — the moment the recipient's device acknowledged holding the line. Null is
  not an error: it is a phone that has not come back, or a line written before this existed. A
  frame written to a socket never sets it.
* `users.push_consent_at` — when this account last said yes to system notifications. Null is «no», and
  the column exists before any provider does: a consent question is a product fact, not a capability
  of the channel that will carry it.
* `message_deliveries` — one durable queue row per line whose recipient is not its author, written in
  the same transaction as the message. `pending` means «nobody's device has acknowledged it». It
  survives a restart of the process that framed it, a dropped socket, and an app never opened. The
  counters describe paths, never a person, and no column here holds a body.

What the upgrade backfills and what it refuses to claim:

* `delivered_at` for a line that already has a receipt in `message_reads` — somebody's device read it,
  so it certainly held it a moment before.
* A queue row for every line written before the queue: `read` where a receipt exists, `delivered` for a
  line with `delivered_at` and no receipt, `pending` otherwise. Without them every older line would be
  invisible to the sender's status read, and a receipt taken before this revision would look unread.

The downgrade is a table and three columns going away, and is verified on both an empty database and one
that already had the Stage 132 head. Nothing here deletes a message or a receipt.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a7d3c6e1f9b2"
down_revision: Union[str, None] = "d2f8a4c9b1e7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SEQUENCE_SQL = """
ALTER TABLE messages
    ADD COLUMN seq BIGINT,
    ADD COLUMN delivered_at TIMESTAMP WITH TIME ZONE
"""

# Existing rows are ranked in the order every page already used, so a cursor built from this column
# walks the conversation the same way a history read does. The column becomes an identity only after
# the rows are numbered: PostgreSQL gives an identity added to a populated table positions in heap
# order, and heap order is not the order the reader was promised. `setval` above the largest backfilled
# position is what keeps the first new line after the last old one, on both an empty and a full table.
NUMBER_SQL = """
UPDATE messages AS m
SET seq = numbered.position::BIGINT
FROM (
    SELECT id, ROW_NUMBER() OVER (ORDER BY created_at ASC, id ASC) AS position
    FROM messages
) AS numbered
WHERE m.id = numbered.id
"""

NOT_NULL_SQL = "ALTER TABLE messages ALTER COLUMN seq SET NOT NULL"

IDENTITY_SQL = "ALTER TABLE messages ALTER COLUMN seq ADD GENERATED ALWAYS AS IDENTITY"

# The identity's own sequence starts one past the last backfilled position; `is_called = false` makes
# the very next insert take that value, so an empty table starts at 1 and a full one continues.
NEXT_POSITION_SQL = """
SELECT setval(pg_get_serial_sequence('messages', 'seq'),
              COALESCE((SELECT MAX(seq) FROM messages), 0) + 1,
              false)
"""

BACKFILL_RECEIVED_SQL = """
UPDATE messages
SET delivered_at = receipts.read_at
FROM (
    SELECT message_id, MIN(read_at) AS read_at
    FROM message_reads
    GROUP BY message_id
) AS receipts
WHERE messages.id = receipts.message_id
  AND messages.delivered_at IS NULL
"""

BACKFILL_QUEUE_SQL = """
INSERT INTO message_deliveries (
    id, message_id, match_id, recipient_id, status, attempts,
    retry_count, replay_count, notified_at, delivered_at, read_at,
    created_at, updated_at
)
SELECT
    gen_random_uuid(),
    m.id,
    m.match_id,
    CASE WHEN m.sender_id = mt.user_a_id THEN mt.user_b_id ELSE mt.user_a_id END,
    CASE
        WHEN m.is_deleted = TRUE THEN 'cancelled'
        WHEN m.delivered_at IS NOT NULL THEN 'read'
        ELSE 'pending'
    END,
    0, 0, 0,
    NULL, m.delivered_at, m.delivered_at,
    NOW(), NOW()
FROM messages AS m
JOIN matches AS mt ON mt.id = m.match_id
WHERE m.sender_id IN (mt.user_a_id, mt.user_b_id)
ON CONFLICT (message_id) DO NOTHING
"""


def upgrade() -> None:
    # The column is added plain, numbered in read order, and only then told it is an identity: an
    # identity added to a table with rows numbers them in heap order, which is not the order a page
    # showed and not a cursor a client can walk without stepping over an earlier line.
    op.execute(SEQUENCE_SQL)
    op.execute(NUMBER_SQL)
    op.execute(NOT_NULL_SQL)
    op.execute(IDENTITY_SQL)
    op.execute(NEXT_POSITION_SQL)
    op.create_index("ix_message_match_seq", "messages", ["match_id", "seq"])

    op.add_column(
        "users", sa.Column("push_consent_at", sa.DateTime(timezone=True), nullable=True)
    )

    op.create_table(
        "message_deliveries",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("message_id", sa.Uuid(), nullable=False),
        sa.Column("match_id", sa.Uuid(), nullable=False),
        sa.Column("recipient_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("replay_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        # Set when a frame carrying this row was written to a socket of the recipient: a hint against
        # repeating the frame on every sweep, never a record of delivery. `delivered_at` is that record.
        sa.Column("notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=120), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["message_id"], ["messages.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["match_id"], ["matches.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["recipient_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("message_id", name="uq_message_delivery_message"),
    )
    op.create_index(
        "ix_message_delivery_due", "message_deliveries", ["status", "next_attempt_at"]
    )
    op.create_index(
        "ix_message_delivery_recipient",
        "message_deliveries",
        ["recipient_id", "match_id", "status"],
    )

    op.execute(BACKFILL_RECEIVED_SQL)
    op.execute(BACKFILL_QUEUE_SQL)


def downgrade() -> None:
    """Take back what this revision added, and nothing this revision did not add.

    The queue goes first,  because it is the only thing whose rows exist nowhere else. `seq` was a
    column the upgrade filled; dropping it does not renumber anything, and the order it encoded was
    already served by `(created_at, id)`, which is how every page was read before it. No message and no
    receipt is touched.
    """
    op.drop_index("ix_message_delivery_recipient", table_name="message_deliveries")
    op.drop_index("ix_message_delivery_due", table_name="message_deliveries")
    op.drop_table("message_deliveries")

    op.drop_column("users", "push_consent_at")

    op.drop_index("ix_message_match_seq", table_name="messages")
    op.drop_column("messages", "delivered_at")
    op.drop_column("messages", "seq")
