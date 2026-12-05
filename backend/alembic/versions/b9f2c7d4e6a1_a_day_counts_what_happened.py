"""A day counts what happened, and names nobody who made it happen.

Stage 134. Product analytics used to be a log line: it existed only in the process that wrote it,
vanished with a restart, and carried the account id of whoever acted. This revision gives the
product a small durable aggregate: one row per day, event and canonical set of safe dimensions.

The key is the whole row, so a daily increment is one `INSERT … ON CONFLICT DO UPDATE` and a read
for a funnel is one indexed range scan. There is no user id, match id, address, message body or test
answer in the table by construction — the store accepts only a closed vocabulary of dimensions — so
retention can be a volume decision rather than a privacy erasure decision.

Downgrade drops the table and nothing else: no message, receipt or delivery row is touched.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b9f2c7d4e6a1"
down_revision: Union[str, None] = "a7d3c6e1f9b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "analytics_daily",
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("event", sa.String(length=64), nullable=False),
        sa.Column("dimensions", sa.String(length=200), nullable=False, server_default=""),
        sa.Column("count", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("day", "event", "dimensions"),
    )


def downgrade() -> None:
    op.drop_table("analytics_daily")
