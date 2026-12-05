"""Stage 134: the operator can see the service without reading its bodies.

The checks here are deliberately about signals a person on call would use: liveness must survive a
dead database, readiness must not, the delivery probe must say degraded before it says fine, and a
scrape must contain numbers a collector can parse without containing an id, a token or a message.
The product journal is checked beside them because it is a different system with different rules.
"""

from __future__ import annotations

import json
import logging
import uuid

from sqlalchemy import select

from app.core import metrics
from app.core.config import settings
from app.core.logging import JsonFormatter, RequestIdFilter
from app.models import AnalyticsDaily
from app.services import delivery_service
from app.services import analytics_store
from app.services.analytics_store import dimensions_of

from .conftest import auth_headers, register_and_auth


def _reset_metrics() -> None:
    metrics.reset()


async def test_liveness_answers_when_the_database_is_gone(client, monkeypatch) -> None:
    """Liveness is the process, not its dependency: restarting it cannot bring PostgreSQL back."""
    from app.api.v1 import health

    async def dead(_session) -> None:
        raise ConnectionRefusedError("database is away")

    monkeypatch.setattr(health, "checkout_connection", dead)
    response = await client.get("/api/v1/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


async def test_readiness_refuses_when_the_database_is_gone(client, monkeypatch) -> None:
    from app.api.v1 import health

    async def dead(_session) -> None:
        raise ConnectionRefusedError("database is away")

    monkeypatch.setattr(health, "checkout_connection", dead)
    response = await client.get("/api/v1/health/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "degraded",
        "state": "unavailable",
        "database": "unavailable",
    }
    assert "ConnectionRefused" not in response.text


async def test_readiness_does_not_wait_out_a_slow_database(client, monkeypatch) -> None:
    """The probe's two-second budget is the answer: a monitor must not become the outage's load."""
    import asyncio
    import time

    from app.api.v1 import health

    async def slow(_session) -> None:
        await asyncio.sleep(5)

    monkeypatch.setattr(health, "checkout_connection", slow)
    started = time.perf_counter()
    response = await client.get("/api/v1/health/ready")
    elapsed = time.perf_counter() - started

    assert response.status_code == 503
    assert elapsed < 3.5, f"readiness waited {elapsed:.1f}s for a database past its budget"


async def test_metrics_still_answer_when_the_database_is_gone(client, monkeypatch) -> None:
    from app.api import observability

    async def dead(_session) -> None:
        raise ConnectionRefusedError("database is away")

    monkeypatch.setattr(observability, "checkout_connection", dead)
    response = await client.get("/metrics")

    assert response.status_code == 200
    assert "befos_db_up 0" in response.text
    assert "ConnectionRefused" not in response.text


async def test_readiness_says_ready_when_the_database_answers(client) -> None:
    response = await client.get("/api/v1/health/ready")

    assert response.status_code == 200
    assert response.json()["state"] == "healthy"


async def test_delivery_probe_names_a_degraded_queue(client, monkeypatch) -> None:
    from app.api.v1 import health

    async def queue(_self) -> dict:
        return {
            "pending": 7,
            "delivered": 0,
            "read": 0,
            "cancelled": 0,
            "retried": 0,
            "reused_client_ids": 0,
            "replay_deliveries": 0,
            "oldest_pending_seconds": 900.0,
            "replays": 0,
            "replayed_rows": 0,
        }

    monkeypatch.setattr(health.ChatRepository, "delivery_metrics", queue)
    monkeypatch.setitem(delivery_service.worker_state, "running", True)
    monkeypatch.setitem(delivery_service.worker_state, "listener", True)
    monkeypatch.setattr(settings, "delivery_degraded_pending", 100)
    monkeypatch.setattr(settings, "delivery_degraded_oldest_seconds", 300)

    response = await client.get("/api/v1/health/delivery")

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "degraded"
    assert body["delivery"]["oldest_pending_seconds"] == 900.0


async def test_delivery_probe_says_healthy_under_the_thresholds(client, monkeypatch) -> None:
    from app.api.v1 import health

    async def queue(_self) -> dict:
        return {
            "pending": 0,
            "delivered": 3,
            "read": 9,
            "cancelled": 0,
            "retried": 0,
            "reused_client_ids": 0,
            "replay_deliveries": 0,
            "oldest_pending_seconds": None,
            "replays": 0,
            "replayed_rows": 0,
        }

    monkeypatch.setattr(health.ChatRepository, "delivery_metrics", queue)
    monkeypatch.setitem(delivery_service.worker_state, "running", True)
    monkeypatch.setitem(delivery_service.worker_state, "listener", True)

    body = (await client.get("/api/v1/health/delivery")).json()

    assert body["state"] == "healthy"
    assert body["delivery"]["pending"] == 0


async def test_metrics_counts_a_request_and_its_status(client) -> None:
    _reset_metrics()
    await client.get("/api/v1/users/me")
    scrape = (await client.get("/metrics")).text

    assert 'befos_http_requests_total{method="GET",route="/api/v1/users/me",status="401"} 1' in scrape
    assert "befos_http_requests_in_flight 0" in scrape
    assert "befos_metrics_series_dropped_total 0" in scrape


async def test_metrics_never_labels_a_request_with_an_object_id(client) -> None:
    _reset_metrics()
    missing = uuid.uuid4()
    # An unauthenticated read is refused before the handler, but the path still reaches the
    # middleware: this is exactly the shape that could turn every probe into a new series.
    await client.get(f"/api/v1/users/{missing}")
    scrape = (await client.get("/metrics")).text

    assert str(missing) not in scrape
    # The router's own template is preferred over the fallback spellings; either way the id is
    # folded into a placeholder rather than becoming a series of its own.
    assert 'route="/api/v1/users/{' in scrape and "{id}" in scrape or "{user_id}" in scrape


async def test_metrics_do_not_carry_a_bearer_token_or_an_address(client) -> None:
    _reset_metrics()
    viewer = await register_and_auth(client, "s134_metrics@befos.app")
    await client.get("/api/v1/users/me", headers=auth_headers(viewer["token"]))
    scrape = (await client.get("/metrics")).text

    assert viewer["token"] not in scrape
    assert viewer["user_id"] not in scrape
    assert viewer["email"] not in scrape
    assert "Bearer" not in scrape


async def test_metrics_are_closed_in_production_and_behind_a_token(client, monkeypatch) -> None:
    monkeypatch.setattr(settings, "metrics_token", "s134-secret")
    monkeypatch.setattr(settings, "environment", "development")

    refused = await client.get("/metrics")
    assert refused.status_code == 401

    allowed = await client.get("/metrics", headers={"X-Metrics-Token": "s134-secret"})
    assert allowed.status_code == 200
    assert "befos_http_requests_total" in allowed.text

    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "metrics_token", "")
    hidden = await client.get("/metrics")
    assert hidden.status_code == 404
    assert "befos_" not in hidden.text


def test_json_logger_carries_the_operational_fields_and_no_extra_ones() -> None:
    record = logging.LogRecord(
        name="befos.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="request GET /api/v1/users/me -> 200 in 4.2 ms",
        args=(),
        exc_info=None,
    )
    RequestIdFilter().filter(record)
    record.method = "GET"
    record.route = "/api/v1/users/me"
    record.status = 200
    record.duration_ms = 4.2
    record.event_name = "http_request"

    payload = json.loads(JsonFormatter().format(record))

    assert payload["service"] == "befos-backend"
    assert payload["environment"] == settings.environment
    assert payload["request_id"] == "-"
    assert payload["status"] == 200 and payload["duration_ms"] == 4.2
    assert "token" not in json.dumps(payload).lower()


async def test_a_refused_discovery_is_a_business_error_scenario(client) -> None:
    _reset_metrics()
    await client.get("/api/v1/discover")
    scrape = (await client.get("/metrics")).text

    assert 'befos_business_errors_total{scenario="discovery",status="401"}' in scrape


async def test_a_registration_is_counted_once_in_the_durable_day(client, session) -> None:
    creds = await register_and_auth(client, "s134_analytics@befos.app")
    assert creds["user_id"]
    # The event is counted in the process buffer first; the flush is the batch the loop would do.
    assert await analytics_store.flush()
    await session.rollback()
    rows = list(
        (
            await session.execute(
                select(AnalyticsDaily).where(AnalyticsDaily.event == "registration_completed")
            )
        ).scalars()
    )
    assert rows and sum(row.count for row in rows) == 1


async def test_analytics_keeps_no_identifier_and_no_answer_text() -> None:
    dimensions = dimensions_of(
        {
            "invite_applied": True,
            "reason": "no_one_yet",
            "cards": 5,
            "user_id": "5d2b2e08-1af1-4dcd-815f-1d633d09c1e5",
            "email": "person@befos.app",
            "body": "a private sentence",
        }
    )

    assert "invite_applied=true" in dimensions
    assert "reason=no_one_yet" in dimensions
    assert "cards=5" in dimensions
    assert "5d2b2e08" not in dimensions
    assert "person@befos.app" not in dimensions
    assert "private sentence" not in dimensions


async def test_analytics_route_is_a_different_door_from_metrics(client, monkeypatch) -> None:
    await register_and_auth(client, "s134_analytics_page@befos.app")
    monkeypatch.setattr(settings, "metrics_token", "s134-secret")

    refused = await client.get("/api/v1/health/analytics")
    assert refused.status_code == 401

    page = await client.get(
        "/api/v1/health/analytics",
        params={"days": 7},
        headers={"X-Metrics-Token": "s134-secret"},
    )
    assert page.status_code == 200
    body = page.json()
    assert body["window_days"] == 7
    events = {row["event"]: row["count"] for row in body["events"]}
    assert events.get("registration_completed", 0) >= 1
    assert "s134_analytics_page@befos.app" not in page.text
