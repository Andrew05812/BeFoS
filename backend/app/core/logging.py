from __future__ import annotations

import json
import logging
import re
import sys
from datetime import datetime, timezone

from app.core.config import settings
from app.core.context import request_id

_CONFIGURED = False

# The socket handshake authorises with ?token=<jwt>, so uvicorn's own connection line
# echoes a live access token. A record of the request is useful; the credential is not.
_REDACT = re.compile(
    r"""(?i)
    (?P<q>\b(?:access_token|refresh_token|token|password|secret|authorization)=)(?P<qv>[^\s&"']+)
    | "(?P<k>access_token|refresh_token|token|password|secret|authorization)"\s*:\s*"(?P<kv>[^"]*)"
    """,
    re.VERBOSE,
)


def redact(text: str) -> str:
    def swap(match: re.Match[str]) -> str:
        if match.group("q"):
            return match.group("q") + "[redacted]"
        return '"%s": "[redacted]"' % match.group("k")

    return _REDACT.sub(swap, text)


class SensitiveFilter(logging.Filter):
    """Redacts secrets/tokens that must never reach the logs, keeping the rest of the line."""

    def filter(self, record: logging.LogRecord) -> bool:
        text = record.getMessage()
        scrubbed = redact(text)
        if scrubbed != text:
            record.msg = scrubbed
            record.args = ()
        return True


class RequestIdFilter(logging.Filter):
    """Puts the current correlation id on every record, so lines of one request sort together."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id.get() or "-"
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object per line, with the fields a collector can filter on.

    `event` is the formatted message, so existing call sites keep their sentence and a log query
    still finds it. `duration_ms`, `status`, `route`, `method` and `error_code` appear only when a
    caller attached them; nothing is invented for a record that has no request behind it. The
    filter above has already redacted credentials, and no formatter here adds a body, an address or
    a token.
    """

    _OPTIONAL = ("event_name", "duration_ms", "status", "route", "method", "error_code")

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "service": "befos-backend",
            "environment": settings.environment,
            "logger": record.name,
            "request_id": getattr(record, "request_id", "-"),
            "event": record.getMessage(),
        }
        for name in self._OPTIONAL:
            value = getattr(record, name, None)
            if value is not None:
                payload[name] = value
        if record.exc_info:
            # The traceback stays in the server log, beside its request id, and never enters an
            # API response. It is formatted here rather than passed through the message.
            payload["traceback"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def setup_logging() -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return

    level = logging.DEBUG if settings.debug else logging.INFO
    handler = logging.StreamHandler(sys.stdout)
    if settings.resolved_log_format == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter(
                fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(request_id)s | %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
    handler.addFilter(SensitiveFilter())
    handler.addFilter(RequestIdFilter())

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)

    # uvicorn installs handlers on its own loggers and does not propagate, which is how
    # its lines escaped the filter above.
    for name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True

    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    setup_logging()
    return logging.getLogger(name)
