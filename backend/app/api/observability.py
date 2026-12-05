"""The operator's two read-only doors: Prometheus metrics and daily product aggregates.

Neither route answers a person's question. `/metrics` answers a scraper's, and the analytics read
answers an operator's, so both are closed unless the deployment named ``METRICS_TOKEN``. In
production an empty token means the routes do not exist (404); in development the stand opens them
so the numbers can be read without a ceremony nobody configured.

The scrape reads PostgreSQL at most once, with a short timeout, and it still answers when the
database is down: `befos_db_up 0` is the signal, not a 500 from the monitor. The analytics read is
aggregate rows only — no user id was ever stored in them, so there is nothing personal to leak.
"""

from __future__ import annotations

import asyncio
import secrets
import time

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy import func, select, text

from app.core import metrics
from app.core.config import settings
from app.core.database import AsyncSessionLocal, checkout_connection, engine
from app.models import AnalyticsDaily
from app.repositories.chat_repo import ChatRepository
from app.services import analytics_store
from app.services.delivery_service import worker_state

router = APIRouter(tags=["observability"])

# A probe that waits longer than this is a probe that has already answered the question.
_SCRAPE_TIMEOUT = 2.0


def require_operator(
    x_metrics_token: str | None = Header(default=None, alias="X-Metrics-Token"),
    authorization: str | None = Header(default=None),
) -> None:
    """Let the operator in; hide the door from everyone else.

    A configured token is compared in constant time and may arrive either as its own header or as
    a bearer token, so a scraper does not have to special-case this service. With no token, a
    development stand is open and a production deployment is closed — a metrics page that lists
    every route is a map, and a map is not public by default.
    """
    if not settings.metrics_token:
        if settings.is_production:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        return
    supplied = x_metrics_token
    if supplied is None and authorization:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() == "bearer":
            supplied = value.strip()
    if supplied is None or not secrets.compare_digest(supplied, settings.metrics_token):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="A metrics token is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def _collect_database() -> tuple[dict, bool]:
    """One short read of the database, its pool and the delivery queue.

    Returns the queue aggregates and whether PostgreSQL answered. Nothing here runs per user
    request; it runs once per scrape, and a scrape is the one caller that is allowed to pay for it.
    """
    session = AsyncSessionLocal()
    started = time.perf_counter()
    try:
        await asyncio.wait_for(checkout_connection(session), timeout=_SCRAPE_TIMEOUT)
        await asyncio.wait_for(session.execute(text("SELECT 1")), timeout=_SCRAPE_TIMEOUT)
        metrics.set_gauge("befos_db_up", 1)
        metrics.set_gauge(
            "befos_db_latency_seconds", time.perf_counter() - started
        )
        pool = engine.pool
        for name, read in (
            ("checked_out", getattr(pool, "checkedout", None)),
            ("size", getattr(pool, "size", None)),
            ("overflow", getattr(pool, "overflow", None)),
            ("checked_in", getattr(pool, "checkedin", None)),
        ):
            if callable(read):
                try:
                    metrics.set_gauge(f"befos_db_pool_{name}", float(read()))
                except Exception:
                    pass
        queue = await asyncio.wait_for(
            ChatRepository(session).delivery_metrics(), timeout=_SCRAPE_TIMEOUT
        )
    except Exception:
        metrics.set_gauge("befos_db_up", 0)
        metrics.inc("befos_db_probe_failures_total")
        return {}, False
    finally:
        await session.close()

    metrics.set_gauge("befos_delivery_pending", queue["pending"])
    metrics.set_gauge("befos_delivery_delivered_rows", queue["delivered"])
    metrics.set_gauge("befos_delivery_read_rows", queue["read"])
    metrics.set_gauge("befos_delivery_cancelled_rows", queue["cancelled"])
    metrics.set_gauge("befos_delivery_retried_rows", queue["retried"])
    metrics.set_gauge(
        "befos_delivery_oldest_pending_seconds",
        queue["oldest_pending_seconds"] or 0.0,
    )
    metrics.set_gauge("befos_delivery_replayed_messages_total", queue["replays"])
    metrics.set_gauge("befos_delivery_replayed_rows", queue["replayed_rows"])
    metrics.set_gauge("befos_delivery_reused_client_ids_total", queue["reused_client_ids"])
    return queue, True


def _collect_worker() -> None:
    metrics.set_gauge("befos_delivery_worker_running", 1 if worker_state["running"] else 0)
    metrics.set_gauge("befos_delivery_listener_running", 1 if worker_state["listener"] else 0)
    metrics.set_gauge("befos_delivery_sweeps_total", worker_state["sweeps"])
    metrics.set_gauge("befos_delivery_frames_total", worker_state["frames"])
    metrics.set_gauge("befos_delivery_notifies_total", worker_state["notifies"])
    metrics.set_gauge("befos_delivery_worker_failures_total", worker_state["failures"])


@router.get("/metrics", response_class=PlainTextResponse)
async def metrics_page(_: None = Depends(require_operator)) -> PlainTextResponse:
    """Prometheus text exposition. Authenticated by ``require_operator`` when a token exists."""
    await _collect_database()
    _collect_worker()
    return PlainTextResponse(
        metrics.render(), media_type="text/plain; version=0.0.4; charset=utf-8"
    )


@router.get("/api/v1/health/analytics")
async def analytics_page(
    days: int = Query(default=30, ge=1, le=400),
    _: None = Depends(require_operator),
) -> JSONResponse:
    """Daily product aggregates, without a person in any row.

    Events are counted per day and per safe dimension set (a boolean, a bucket, a reason). The
    read answers what happened, not who did it; a conversion here is a ratio of event counts, not
    a cohort of identified people, and the document says so rather than implying more.
    """
    # The operator asked now: make the counts this process already holds visible before reading,
    # rather than showing a five-second-old aggregate. This route is read rarely; the request paths
    # that produce the events never pay for this write.
    await analytics_store.flush()
    session = AsyncSessionLocal()
    try:
        rows = (
            await session.execute(
                select(
                    AnalyticsDaily.event,
                    func.sum(AnalyticsDaily.count).label("count"),
                )
                .where(AnalyticsDaily.day >= func.current_date() - days)
                .group_by(AnalyticsDaily.event)
                .order_by(AnalyticsDaily.event)
            )
        ).all()
    except Exception:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "degraded", "database": "unavailable"},
        )
    finally:
        await session.close()
    return JSONResponse(
        {
            "status": "ok",
            "window_days": days,
            "events": [{"event": row.event, "count": int(row.count)} for row in rows],
        }
    )
