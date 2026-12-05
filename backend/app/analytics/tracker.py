from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol

from app.core.logging import get_logger
from app.services.analytics_store import dimensions_of, record as store_record

logger = get_logger("analytics")


class AnalyticsBackend(Protocol):
    def track(self, event: str, user_id: str | None, props: dict[str, Any]) -> None: ...


@dataclass
class LogAnalyticsBackend:
    """Default backend: structured logs only. No external analytics is sent,
    keeping the abstraction honest (nothing pretends to reach a 3rd party)."""

    def track(self, event: str, user_id: str | None, props: dict[str, Any]) -> None:
        # The journal is read by a developer, not joined to an account: the id the caller passed
        # stays out of the line, and the dimensions are the same safe set the durable store keeps.
        logger.info("analytics event=%s dimensions=%s", event, dimensions_of(props))


class Event:
    ONBOARDING_COMPLETED = "onboarding_completed"
    PROFILE_COMPLETED = "profile_completed"
    TEST_STARTED = "test_started"
    TEST_COMPLETED = "test_completed"
    EMAIL_CONFIRMED = "email_confirmed"
    PROFILE_VIEWED = "profile_viewed"
    DISCOVERY_FEED = "discovery_feed"
    LIKE = "like"
    PASS = "pass"
    MATCH = "match"
    MESSAGE_SENT = "message_sent"
    RECOMMENDATION_VIEWED = "recommendation_viewed"
    RECOMMENDATION_SELECTED = "recommendation_selected"
    # Stage 132. One line for each rung of the growth ladder the empty deck exposes: the reason a
    # screen had nothing to show, a link being opened and a link being spent, a waiting mark being
    # left and taken back. None of them carries an address, a city string, a profile or a code —
    # properties are buckets and booleans, which is enough to count people and not enough to name
    # one.
    DISCOVERY_EMPTY = "discovery_empty"
    # The denominator of the invitation funnel: every account that finished registering, whether
    # it carried a code or not. Its only property is whether one was spent, so the journal can say
    # «one in nine newcomers walked through a door» without ever naming the door or the friend.
    REGISTRATION_COMPLETED = "registration_completed"
    INVITE_OPENED = "invite_opened"
    INVITE_CREATED = "invite_created"
    INVITE_ACCEPTED = "invite_accepted"
    INVITE_REVOKED = "invite_revoked"
    WAITLIST_JOINED = "waitlist_joined"
    WAITLIST_LEFT = "waitlist_left"


@dataclass
class AnalyticsTracker:
    backend: AnalyticsBackend = field(default_factory=LogAnalyticsBackend)

    def track(self, event: str, user_id: str | None = None, **props: Any) -> None:
        """Write the readable journal line. Kept synchronous because call sites are already past
        their commit and the line is only a witness."""
        try:
            self.backend.track(event, user_id, {**props, "ts": datetime.now(timezone.utc).isoformat()})
        except Exception:  # analytics must never break the request path
            logger.warning("analytics backend failed for event=%s", event, exc_info=True)

    async def record(self, event: str, **props: Any) -> None:
        """Count this event in the process buffer; the flush loop makes it durable. No user id is
        accepted here by design."""
        store_record(event, **props)


tracker = AnalyticsTracker()
