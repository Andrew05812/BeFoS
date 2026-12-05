"""The one signal that wakes a process holding somebody's chat socket.

PostgreSQL is the source of truth for delivery, and this module holds almost nothing: no queue, no
message body, no recipient. LISTEN/NOTIFY is only how a *live* socket hears about a stored line
quickly instead of on its poll interval. A notification is not a fact — PostgreSQL drops it if no
process is listening, and a process that restarts misses whatever fired while it was down — so every
listener answers it by reading the outbox rows, which are the thing that cannot be lost.

The payload names the pair and the writing process. Nothing about the message itself travels on the
channel: a body does not belong on a signal that any connection with the right can subscribe to.
"""

from __future__ import annotations

import json
import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

DELIVERY_CHANNEL = "befos_delivery"

# LISTEN/NOTIFY reaches every listening backend, including the one that wrote the row. That process
# has already handed the frame to its own sockets, so its echo there would be a duplicate. The
# origin tag lets a listener drop its own echo and still answer every peer's.
PROCESS_ORIGIN = uuid.uuid4().hex


async def notify_message(session: AsyncSession, *, match_id: uuid.UUID, message_id: uuid.UUID):  # -> None:
    """Announce a stored line on the writer's transaction.

    PostgreSQL releases a notification on COMMIT and never on ROLLBACK, so a send that
    fails after this call announces nothing. The caller must pass the delivery row — that is what a
    listener fetches, not the notification.
    """
    await session.execute(
        text("SELECT pg_notify(:channel, :payload)"),
        {
            "channel": DELIVERY_CHANNEL,
            "payload": json.dumps(
                {
                    "match_id": str(match_id),
                    "message_id": str(message_id),
                    "origin": PROCESS_ORIGIN,
                }
            ),
        },
    )
