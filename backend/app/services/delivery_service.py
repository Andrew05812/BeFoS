"""The outbox worker: how a stored line reaches a socket that was not open when it was written.

A send writes the message and the recipient's queue row in one transaction ending with a
``pg_notify``, then commits. This module is the other half of that: it listens for the word and hands
the row to whatever socket of *this process* belongs to the recipient.

What a row means is narrow. ``pending`` is «not yet handed to the recipient's socket here». It is not
«not stored»: the frame is an optimisation over the recipient's next sync, and the sync reads the
``messages`` table. Three rules follow.

* ``delivered`` is written by the recipient's ack alone (``ChatRepository.mark_delivered``), never by
  this worker. It cannot know whether a frame reached a phone or died in a closed socket.
* Duplicate frames are normal. Several processes share one queue and none claims a row exclusively;
  the frame is idempotent for the client, which keys on the message id, and so is the ack.
* A pair with no socket in this process is left for the next pass. Its owner may come back any moment.

The NOTIFY is the fast path and the interval is the ceiling. PostgreSQL may drop a notification when
nobody is listening, and a process that restarts misses whatever fired while it was down, so a sweep
runs every ``DELIVERY_POLL_SECONDS``. Neither carries a body: the payload names a pair and the writing
process, never a sentence.

Nothing about a line enters a log — not the body, not the sender, not the peer. A failure logs its
exception type.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.delivery import DELIVERY_CHANNEL, PROCESS_ORIGIN
from app.core.logging import get_logger
from app.models import MessageDelivery
from app.models.chat import DELIVERY_PENDING
from app.repositories.chat_repo import ChatRepository
from app.services.chat_service import message_dto, message_frame
from app.websocket.manager import manager

logger = get_logger(__name__)

# How many queue rows one pass answers. Small on purpose: a pass holds one connection, and a backlog
# is better walked in short steps that let the loop hear «stop» than in one long step that cannot.
BATCH = 50

# A frame already written and not yet acked is not rewritten on every sweep: it is retried after this
# many seconds, so a peer who keeps a socket open and never acks costs a row, not a row per tick.
RETRY_AFTER_SECONDS = 20.0

# What ``GET /health/delivery`` reads about this process. Counters since start; every age it reports
# is computed from the queue at read time, never from here.
worker_state: dict[str, Any] = {
    "running": False,
    "listener": False,
    "sweeps": 0,
    "frames": 0,
    "notifies": 0,
    "failures": 0,
    "last_sweep_at": None,
    "last_error": None,
}

wake = asyncio.Event()
tasks: list = []
_stop: asyncio.Event | None = None


def database_dsn() -> str | None:
    """The database URL as asyncpg takes it, or None when none is configured."""
    url = settings.database_url
    if not url:
        return None
    return (
        url.replace("postgresql+asyncpg://", "postgresql://")
        .replace("postgresql+psycopg://", "postgresql://")
    )


async def max_seq(match_id: uuid.UUID) -> int:
    """The conversation's high-water mark as stored, so a sync frame says where the socket starts."""
    async with AsyncSessionLocal() as session:
        return await ChatRepository(session).max_seq(match_id)


async def deliver_due(
    session: AsyncSession,
    *,
    match_id: uuid.UUID | None = None,
    recipient_id: uuid.UUID | None = None,
    after_seq: int | None = None,
) -> int:
    """Frame this process's due queue rows to their sockets; answer how many frames went out.

    Zero is a normal answer: a row is written whether or not its recipient holds a socket here, and
    such a row stays pending at no cost until the recipient returns and syncs. ``recipient_id`` and
    ``after_seq`` narrow one pass to a returning device that asks only for what it missed.

    A row whose recipient holds no socket here is left exactly as it was. A row that was handed to a
    socket is stamped ``notified_at`` so the next sweep waits ``RETRY_AFTER_SECONDS`` before offering
    it again — the ack, not the stamp, is what finally closes it.
    """
    repo = ChatRepository(session)
    due = await repo.pending_deliveries(
        match_id=match_id,
        recipient_id=recipient_id,
        limit=BATCH,
        after_seq=after_seq,
        skip_notified=None if after_seq is not None else datetime.now(timezone.utc) - timedelta(seconds=RETRY_AFTER_SECONDS),
    )
    frames = 0
    for delivery in due:
        msg = await repo.message_for_frame(delivery.message_id)
        if msg is None:
            # Recalled between the row's write and this pass; the recall cancelled this row itself.
            continue
        dto = message_dto(msg, msg.sender_id, is_read=False)
        sent = await manager.send_to_user(
            delivery.recipient_id, message_frame(dto), match_id=delivery.match_id
        )
        if sent:
            delivery.notified_at = datetime.now(timezone.utc)
            # One pass that reached a socket, however many of the person's devices it reached.
            # `retried` in the probe is the rows whose count is above one: the queue tried to
            # announce this line more than once, which is the number an operator acts on.
            delivery.attempts += 1
        frames += sent
    return frames


async def dispatch_pending() -> int:
    """One pass over the queue, on a session of this module's own, so it sends only what committed."""
    async with AsyncSessionLocal() as session:
        frames = await deliver_due(session)
        await session.commit()
    return frames


async def note_connected(match_id: uuid.UUID, user_id: uuid.UUID) -> None:
    """Say that this device is being handed a cursor, so the room's old rows are its sync's work.

    The greeting that follows carries the conversation's high-water mark; the client answers it by
    asking for what it missed (`after_seq`). Frames the outbox accumulated while that device was away
    are not replayed down the socket on top of the page — the page is the one ordered answer, and a
    frame from an old row would arrive out of order. Only lines committed after this mark are the
    live channel's to push.
    """
    async with AsyncSessionLocal() as session:
        await session.execute(
            update(MessageDelivery)
            .where(
                MessageDelivery.match_id == match_id,
                MessageDelivery.recipient_id == user_id,
                MessageDelivery.status == DELIVERY_PENDING,
                MessageDelivery.notified_at.is_(None),
            )
            .values(notified_at=datetime.now(timezone.utc))
        )
        await session.commit()


async def note_framed(match_id: uuid.UUID, message_id: uuid.UUID) -> None:
    """Say that the writing request framed this line itself, so the sweep waits before repeating it.

    The REST send, the socket send and the plan taps broadcast a committed line to the sockets in
    their own process. Without this mark the periodic sweep would find the same queue row a moment
    later and hand the peer a second copy of a line it already has. Only a process that holds a socket
    of the recipient marks the row: a send to someone who was not there writes no frame, and that row
    stays for the sweep and their next sync, exactly as before. The mark is written before the
    broadcast, so a process that dies between the two leaves the row to the sweep after
    ``RETRY_AFTER_SECONDS`` — late, not lost. It is a hint, never the record of delivery: only the
    recipient's ack closes the row.
    """
    async with AsyncSessionLocal() as session:
        recipient_id = (
            await session.execute(
                select(MessageDelivery.recipient_id).where(
                    MessageDelivery.message_id == message_id
                )
            )
        ).scalar_one_or_none()
        if recipient_id is None or not manager.is_watching(match_id, recipient_id):
            return
        await session.execute(
            update(MessageDelivery)
            .where(
                MessageDelivery.message_id == message_id,
                MessageDelivery.status == DELIVERY_PENDING,
            )
            .values(notified_at=datetime.now(timezone.utc))
        )
        await session.commit()


async def on_notify(
    connection: asyncpg.Connection, pid: int, channel: str, payload: str
) -> None:
    """Answer a NOTIFY: hand a just-committed row to this process's socket of the recipient.

    The payload names the pair and the writing process, nothing else. A process that wrote the row
    already framed it inside its own request and drops the echo on the origin tag; every other process
    reads the row, because the notification is a hint and the row is the fact. A payload this process
    cannot read is not guessed at: the sweep is asked to look.
    """
    try:
        data = json.loads(payload)
        origin = data.get("origin")
        match_id = uuid.UUID(str(data["match_id"]))
    except (ValueError, KeyError, TypeError) as exc:
        worker_state["last_error"] = type(exc).__name__
        wake.set()
        return
    if origin == PROCESS_ORIGIN:
        return
    try:
        async with AsyncSessionLocal() as session:
            await deliver_due(session, match_id=match_id)
            await session.commit()
        worker_state["notifies"] += 1
    except Exception as exc:
        worker_state["last_error"] = type(exc).__name__
        logger.warning("delivery notify pass failed", exc_info=True)
        wake.set()


async def listener_loop(stop: asyncio.Event) -> None:
    """Hold one dedicated connection that receives NOTIFYs, retrying it, until ``stop``.

    asyncpg delivers a notification only on a connection in QUERY mode, which a pooled request
    connection is not between requests; one small connection per process buys the fast path.
    Losing it is not losing delivery: the periodic sweep still finds every row, only later.
    """
    dsn = database_dsn()
    if dsn is None:
        logger.info("delivery listener off: no database URL in settings")
        return
    while not stop.is_set():
        conn = None
        try:
            conn = await asyncpg.connect(dsn=dsn)
            await conn.add_listener(DELIVERY_CHANNEL, on_notify)
            worker_state["listener"] = True
            logger.info("delivery listener on")
            await stop.wait()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            worker_state["listener"] = False
            worker_state["last_error"] = type(exc).__name__
            logger.warning("delivery listener lost; the poll still carries rows", exc_info=True)
            try:
                await asyncio.wait_for(stop.wait(), timeout=settings.delivery_poll_seconds)
            except asyncio.TimeoutError:
                pass
        finally:
            worker_state["listener"] = False
            if conn is not None:
                try:
                    await conn.close()
                except Exception:
                    pass


async def _sweep_loop(stop: asyncio.Event) -> None:
    """Look at the queue on an interval, and at once whenever a pass asks it to.

    The NOTIFY of another process sets ``wake``, so its line leaves this process's sockets in
    milliseconds rather than in a poll. The interval is what still holds when no listener could
    attach, when a notification was dropped for lack of listeners, or when this process was
    restarted while rows were being written.
    """
    while not stop.is_set():
        try:
            await asyncio.wait_for(wake.wait(), timeout=settings.delivery_poll_seconds)
        except asyncio.TimeoutError:
            pass
        wake.clear()
        try:
            frames = await dispatch_pending()
            worker_state["sweeps"] += 1
            worker_state["frames"] += frames
            worker_state["last_sweep_at"] = datetime.now(timezone.utc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            worker_state["failures"] += 1
            worker_state["last_error"] = type(exc).__name__
            logger.warning("delivery sweep failed", exc_info=True)


async def start() -> None:
    """Start this process's listener and sweep, once. A second call is a no-op.

    Delivery is per process, not per request: the sockets live in this process's ``manager``, and a
    row handed over anywhere else is no more delivered to them than an unframed one. The rows stay
    in PostgreSQL, so a process that is not running loses nothing — the next sync carries it.
    """
    global _stop
    if not settings.delivery_worker_enabled:
        logger.info("delivery worker off by setting")
        return
    if worker_state["running"]:
        return
    _stop = asyncio.Event()
    worker_state["running"] = True
    tasks.append(asyncio.create_task(listener_loop(_stop)))
    tasks.append(asyncio.create_task(_sweep_loop(_stop)))


async def shutdown() -> None:
    """Ask the loops to end, and wait for them to leave before the process does."""
    global _stop
    if _stop is None:
        return
    _stop.set()
    wake.set()
    running = [task for task in tasks if not task.done()]
    for task in running:
        task.cancel()
    if running:
        await asyncio.gather(*running, return_exceptions=True)
    tasks.clear()
    _stop = None
    worker_state["running"] = False
    worker_state["listener"] = False
