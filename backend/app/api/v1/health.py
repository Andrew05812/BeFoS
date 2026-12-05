from __future__ import annotations

from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.core.config import settings
from app.core.database import AsyncSessionLocal, checkout_connection
from app.core.logging import get_logger
from app.core.rate_limit import probe_rate_limit_dependency
from app.repositories.chat_repo import ChatRepository
from app.services.delivery_service import worker_state

router = APIRouter(tags=["health"])
logger = get_logger("health")


@router.get("/health")
async def health() -> dict:
    return {"status": "ok", "app": settings.app_name, "environment": settings.environment}


@router.get("/health/db", dependencies=[Depends(probe_rate_limit_dependency)])
async def health_db():
    """Ask the database whether it is there, and answer the way a probe needs.

    A probe that replies 200 while the database is down is worse than no probe at all:
    the container reads healthy, so the traffic keeps arriving and every real request
    fails. The error text stays out of the response for a second reason — it names the
    host and the user of the connection string, and this route answers unauthenticated.

    The session is taken here rather than through the request dependency so the probe
    reports one shape whether the borrow or the query fails, and still answers when the
    dependency pipeline is what is broken. It borrows through the same helper the
    requests use, so a connection the server dropped costs the probe a retry rather than
    an unhealthy reading the traffic never needed.
    """
    session = AsyncSessionLocal()
    try:
        await checkout_connection(session)
        await session.execute(text("SELECT 1"))
    except Exception:
        logger.exception("database probe failed")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "degraded", "database": "unavailable"},
        )
    finally:
        await session.close()
    return {"status": "ok", "database": "connected"}

@router.get("/health/delivery")
async def health_delivery() -> dict:
    """The delivery channel's own health: queue aggregates, and this process's worker.

    Two questions, answered apart on purpose. The database part is the queue at large and is what an
    alert should watch — rows pending, the age of the oldest, replays. The worker part is what *this*
    process is doing, and with more than one backend instance it is a sample, not a global truth: each
    process frames only to the sockets it holds. So `delivery` carries the aggregates and `worker` carries
    this process's counters, and neither contains a person, a body or a recipient.

    The queue part is read unauthenticated like the other probes, so it must stay aggregate: no ids, no
    bodies, no per-user anything. If the database cannot be read, the whole answer is 503 — a probe that
    claims health while its queue is unreadable is worse than no probe.
    """
    session = AsyncSessionLocal()
    try:
        await checkout_connection(session)
        metrics = await ChatRepository(session).delivery_metrics()
    except Exception:
        logger.exception("delivery probe failed")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "degraded", "database": "unavailable"},
        )
    finally:
        await session.close()
    worker = {
        "running": worker_state["running"],
        "listener": worker_state["listener"],
        "sweeps": worker_state["sweeps"],
        "frames": worker_state["frames"],
        "notifies": worker_state["notifies"],
        "failures": worker_state["failures"],
        "last_sweep_at": worker_state["last_sweep_at"],
        # A class name, never an exception message: the same rule the queue row keeps.
        "last_error": worker_state["last_error"],
    }
    return {"status": "ok", "delivery": metrics, "worker": worker}
