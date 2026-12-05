"""Where a product event becomes a durable daily count, never a row about a person.

The tracker still writes its readable log line, because that is what a developer follows while
working. This store is the second, quieter half: one `INSERT … ON CONFLICT` per event, into a table
whose key is the day, the event and a canonical set of safe dimensions. A crash loses at most the
event that was being written; a restart does not lose yesterday's count.

Only a fixed set of dimension names is persisted, and only bounded values: booleans, small
integers, and the reason words the product already shows. A user id, a match id, an address, a city,
a message body or a test answer is not a dimension this file accepts — it is dropped, and the drop
is the design, not an oversight.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models import AnalyticsDaily

logger = logging.getLogger("analytics")

# The closed vocabulary of dimensions. A value outside this list is not persisted, so a future
# caller cannot accidentally turn a sensitive string into an analytics bucket.
_SAFE = {
    "invite_applied",
    "cards",
    "matched",
    "valid",
    "via",
    "reason",
    "audience",
    "nearby",
    "someone_preparing_here",
    "can_widen_filters",
    "waitlist_joined",
    "count",
    "categories",
    "kind",
}

_last_purge: date | None = None

# Events are counted in memory and written in a short periodic batch. A product event must not add
# a database round trip to the request that produced it — the read paths this stage measures are
# exactly the ones a synchronous analytics INSERT would charge again — and a crash loses at most
# one flush window of counts, which is a witness, not product data. The delivery worker is not the
# clock here: this buffer has its own loop because it must flush even when no socket exists.
_buffer: dict[tuple[date, str, str], int] = {}
_stop: asyncio.Event | None = None
_task: asyncio.Task | None = None
FLUSH_SECONDS = 5.0


def _render(key: str, value: object) -> str | None:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value) if -1_000_000 <= value <= 1_000_000 else None
    if isinstance(value, str):
        cleaned = value.strip()
        # Reason words are short and stable; a longer string is not a bucket and does not belong here.
        if cleaned and len(cleaned) <= 40 and cleaned.replace("_", "").isalnum():
            return cleaned
    return None


def dimensions_of(properties: dict) -> str:
    """Canonical `key=value;…` for the safe part of a property set, or an empty string."""
    pairs = []
    for key in sorted(properties):
        if key not in _SAFE:
            continue
        value = _render(key, properties[key])
        if value is not None:
            pairs.append(f"{key}={value}")
    return ";".join(pairs)[:200]


def reset() -> None:
    """Forget counts not yet flushed. Used by tests between cases; no request path calls it."""
    _buffer.clear()


def record(event: str, **properties: object) -> None:
    """Count one event in this process's buffer. No database call, so no request pays for it."""
    today = datetime.now(timezone.utc).date()
    key = (today, event[:64], dimensions_of(properties))
    _buffer[key] = _buffer.get(key, 0) + 1


async def flush() -> bool:
    """Write the buffered counts as daily aggregates; answer whether the write committed."""
    if not _buffer:
        return True
    batch = dict(_buffer)
    _buffer.clear()
    now = datetime.now(timezone.utc)
    today = now.date()
    try:
        async with AsyncSessionLocal() as session:
            for (day, event, dimensions), count in batch.items():
                await session.execute(
                    pg_insert(AnalyticsDaily)
                    .values(
                        day=day,
                        event=event,
                        dimensions=dimensions,
                        count=count,
                        updated_at=now,
                    )
                    .on_conflict_do_update(
                        index_elements=[
                            AnalyticsDaily.day,
                            AnalyticsDaily.event,
                            AnalyticsDaily.dimensions,
                        ],
                        set_={
                            "count": AnalyticsDaily.count + count,
                            "updated_at": now,
                        },
                    )
                )
            await _purge_once(session, today)
            await session.commit()
        return True
    except Exception:
        # Analytics is a witness, not a dependency: a request that succeeded stays succeeded.
        logger.warning("analytics flush failed", exc_info=True)
        return False


async def _flush_loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=FLUSH_SECONDS)
        except asyncio.TimeoutError:
            pass
        await flush()


async def start() -> None:
    """Start the flush loop once. A second call is a no-op."""
    global _stop, _task
    if _task is not None and not _task.done():
        return
    _stop = asyncio.Event()
    _task = asyncio.create_task(_flush_loop(_stop))


async def shutdown() -> None:
    """Stop the loop and make one last flush, so a clean stop does not drop the counts in memory."""
    global _stop, _task
    if _task is None:
        return
    if _stop is not None:
        _stop.set()
    _task.cancel()
    try:
        await _task
    except asyncio.CancelledError:
        pass
    _task = None
    _stop = None
    await flush()


async def _purge_once(session, today: date) -> None:
    """Drop rows past retention, at most once a day in this process. The PK starts with `day`."""
    global _last_purge
    if _last_purge == today:
        return
    _last_purge = today
    cutoff = today - timedelta(days=settings.analytics_retention_days)
    await session.execute(delete(AnalyticsDaily).where(AnalyticsDaily.day < cutoff))
