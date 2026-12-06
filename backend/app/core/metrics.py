"""A small Prometheus-compatible registry, kept in this process and exported as text.

The deployment needs numbers an operator can scrape, not another service to run. This module is
deliberately a few hundred lines instead of a dependency: counters, gauges and histograms are
enough for the four questions stage 134 asks — is the API answering, is PostgreSQL reachable, is
the delivery queue moving, and which product steps are failing — and the text format is the one
Prometheus has kept stable for a decade.

What the registry will not do is guess. A metric exists only when a caller records it; a value
computed from the database is read at scrape time through an explicit call, and a series that
would exceed ``MAX_SERIES`` is dropped rather than allowed to turn memory into an outage. Every
label is chosen by the caller and must be a route template, a status class, a scenario name or a
result — never an identifier, an address, a token or a message body.

The registry is per process. With several backend instances each one answers for its own sockets
and its own counters; the database-derived gauges (queue, oldest wait) are the only cluster-wide
numbers here, and the documentation says so at every endpoint that exposes them.
"""

from __future__ import annotations

import re
import threading
from collections import defaultdict

# Labels are a closed set by construction; the cap is the backstop for a caller that invents one.
# Two thousand series is far more than this product needs and far less than a leak can hurt.
MAX_SERIES = 2000

# Seconds. The upper bucket is deliberately past the pool timeout so a request that waited for a
# connection is visibly slow rather than silently in the last bucket with everything else.
DEFAULT_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)

_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_NUMBER = re.compile(r"^\d+$")

_lock = threading.Lock()
_counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)
_gauges: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
_histograms: dict[
    tuple[str, tuple[tuple[str, str], ...]],
    tuple[tuple[float, ...], list[int], float, int],
] = {}
_series_dropped = 0


def _key(name: str, labels: dict[str, str]) -> tuple[str, tuple[tuple[str, str], ...]]:
    return name, tuple(sorted((str(k), str(v)) for k, v in labels.items()))


def _admit(key) -> bool:
    """Whether one more series may exist. Called with the lock held."""
    global _series_dropped
    if (
        key in _counters
        or key in _gauges
        or key in _histograms
        or len(_counters) + len(_gauges) + len(_histograms) < MAX_SERIES
    ):
        return True
    _series_dropped += 1
    return False


def inc(name: str, amount: float = 1.0, **labels: str) -> None:
    """Add to a counter. Counters only go up; a negative amount is ignored as a caller bug."""
    if amount < 0:
        return
    key = _key(name, labels)
    with _lock:
        if _admit(key):
            _counters[key] += amount


def observe(name: str, seconds: float, *, buckets: tuple[float, ...] = DEFAULT_BUCKETS, **labels: str) -> None:
    """Record one observation in a histogram, in seconds."""
    if seconds < 0:
        seconds = 0.0
    key = _key(name, labels)
    with _lock:
        if not _admit(key):
            return
        if key not in _histograms:
            _histograms[key] = (buckets, [0] * len(buckets), 0.0, 0)
        bounds, counts, total, number = _histograms[key]
        for index, bound in enumerate(bounds):
            if seconds <= bound:
                counts[index] += 1
                break
        _histograms[key] = (bounds, counts, total + seconds, number + 1)


def set_gauge(name: str, value: float, **labels: str) -> None:
    """Set a gauge to its current value. Gauges may go up and down."""
    key = _key(name, labels)
    with _lock:
        if _admit(key):
            _gauges[key] = float(value)


def add_gauge(name: str, amount: float, **labels: str) -> None:
    key = _key(name, labels)
    with _lock:
        if _admit(key):
            _gauges[key] = _gauges.get(key, 0.0) + float(amount)


def normalize_path(path: str) -> str:
    """A path with every object identifier folded to ``{id}``, so labels cannot grow with users.

    Route templates are preferred (``scope["route"].path``); this is the fallback for a request
    that was refused before a route matched, and it is the reason a 404 for a random UUID and a
    404 for a random slug are one series rather than a memory leak.
    """
    parts = []
    for part in path.split("/"):
        if not part:
            parts.append(part)
        elif _UUID.match(part) or _NUMBER.match(part) or len(part) > 48:
            parts.append("{id}")
        else:
            parts.append(part)
    return "/".join(parts) or "/"


# The product steps worth counting away from their status codes. A 422 on registration and a 422
# on reading a page are the same status but not the same product problem; these names are static,
# so the label set stays small however many people use the app.
_SCENARIOS = (
    ("/auth/register", "registration"),
    ("/auth/email-confirmation", "email_confirmation"),
    ("/auth/password-reset", "account_recovery"),
    ("/discover", "discovery"),
    ("/referrals", "invitations"),
    ("/invites", "invitations"),
    ("/waitlist", "waitlist"),
    ("/matches/{id}/messages/delivered", "delivery_ack"),
    ("/matches/{id}/messages", "messages"),
    ("/matches/{id}/read", "read_receipt"),
    ("/matches", "matches"),
    # Stage 135. Three lists that became pages this stage, and whose failures are product answers
    # rather than infrastructure: a refused link on the block list or on «Наши планы» is a screen
    # holding a frontier the server will not open, and folded into `status=422` alone it reads as
    # somebody sending a bad request.
    ("/users/me/blocks", "blocks"),
    ("/plans", "plans"),
)


def scenario_for(route: str, method: str) -> str | None:
    """The product step a failed request belongs to, or None for an infrastructure route.

    The route is already a template. Matching is by suffix because the deployment may mount the
    API under a prefix other than ``/api/v1``; nothing here reads a request body or an id.
    """
    path = route
    if path.startswith("/api/v1"):
        path = path[len("/api/v1") :]
    for suffix, scenario in _SCENARIOS:
        if path == suffix or path.startswith(suffix + "/"):
            if scenario == "messages" and method != "POST":
                return None
            return scenario
    return None


def record_http(method: str, route: str, status: int, seconds: float) -> None:
    """One request: a counter, a latency observation, an error counter when it failed."""
    labels = {"method": method, "route": route, "status": str(status)}
    inc("befos_http_requests_total", **labels)
    observe("befos_http_request_duration_seconds", seconds, method=method, route=route)
    if status >= 500:
        inc("befos_http_server_errors_total", method=method, route=route, status=str(status))
    elif status >= 400:
        inc("befos_http_client_errors_total", method=method, route=route, status=str(status))
    if status == 504:
        inc("befos_http_timeouts_total", method=method, route=route)
    scenario = scenario_for(route, method)
    if scenario and status >= 400:
        inc("befos_business_errors_total", scenario=scenario, status=str(status))


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(labels: tuple[tuple[str, str], ...], extra: tuple[tuple[str, str], ...] = ()) -> str:
    pairs = list(labels) + list(extra)
    if not pairs:
        return ""
    return "{" + ",".join(f'{key}="{_escape(value)}"' for key, value in pairs) + "}"


def _number(value: float) -> str:
    if value == int(value):
        return str(int(value))
    return repr(float(value))


def render() -> str:
    """The whole registry in Prometheus text exposition format 0.0.4."""
    lines: list[str] = []
    with _lock:
        counters = dict(_counters)
        gauges = dict(_gauges)
        histograms = dict(_histograms)
        dropped = _series_dropped

    lines.append("# HELP befos_build_info The BeFoS backend process answering this scrape.")
    lines.append("# TYPE befos_build_info gauge")
    lines.append('befos_build_info{component="backend"} 1')

    by_name: dict[str, list[tuple[tuple[tuple[str, str], ...], float]]] = defaultdict(list)
    for (name, labels), value in counters.items():
        by_name[name].append((labels, value))
    for name in sorted(by_name):
        lines.append(f"# TYPE {name} counter")
        for labels, value in sorted(by_name[name]):
            lines.append(f"{name}{_labels(labels)} {_number(value)}")

    by_gauge: dict[str, list[tuple[tuple[tuple[str, str], ...], float]]] = defaultdict(list)
    for (name, labels), value in gauges.items():
        by_gauge[name].append((labels, value))
    for name in sorted(by_gauge):
        lines.append(f"# TYPE {name} gauge")
        for labels, value in sorted(by_gauge[name]):
            lines.append(f"{name}{_labels(labels)} {_number(value)}")

    by_hist: dict[str, list[tuple[tuple[tuple[str, str], ...], tuple[tuple[float, ...], list[int], float, int]]]] = defaultdict(list)
    for (name, labels), data in histograms.items():
        by_hist[name].append((labels, data))
    for name in sorted(by_hist):
        lines.append(f"# TYPE {name} histogram")
        for labels, (bounds, counts, total, number) in sorted(by_hist[name]):
            for bound, count in zip(bounds, counts):
                lines.append(f"{name}_bucket{_labels(labels, (('le', _number(bound)),))} {count}")
            lines.append(f"{name}_bucket{_labels(labels, (('le', '+Inf'),))} {number}")
            lines.append(f"{name}_sum{_labels(labels)} {_number(total)}")
            lines.append(f"{name}_count{_labels(labels)} {number}")

    lines.append("# TYPE befos_metrics_series_dropped_total counter")
    lines.append(f"befos_metrics_series_dropped_total {dropped}")
    return "\n".join(lines) + "\n"


def reset() -> None:
    """Forget every series. Used by tests between cases; no request path calls it."""
    global _series_dropped
    with _lock:
        _counters.clear()
        _gauges.clear()
        _histograms.clear()
        _series_dropped = 0
