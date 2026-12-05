"""The push channel as an adapter beside delivery, and honest while it has no provider.

Push is a signal to open the app — never the record that a message arrived. The record is the
``messages`` row and the recipient's ack; a push that is lost, late or duplicated changes neither.
So this module is shaped as an interface with one shipped implementation, ``NoneTransport``, which
answers exactly what the deployment can do: nothing. It does not invent a token, queue a payload or
promise a delivery, and ``PUSH_TRANSPORT`` refuses at startup to name an adapter this build lacks.

When a provider is configured (FCM today), it joins ``TRANSPORTS`` as another class with the three
methods below and its own credential from the environment. The business logic must not learn its name:
a caller asks ``push.send(user_id, match_id)`` after the message committed, the adapter either writes an
alert or does nothing, and delivery is unaffected either way — the outbox row is already in PostgreSQL
and the recipient's next sync reads it.

Consent lives on the account (``users.push_consent_at``), not in the app's preferences, because the
provider is addressed by the account. Withdrawing sets it to NULL and stops every future send; this
build keeps nothing that could deliver a withdrawn alert.
"""

from __future__ import annotations

import uuid
from typing import Protocol

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

# What a client may expect to hear back. `unavailable` is a fact about the deployment, not about the
# person, and a screen must say «уведомления не подключены», never «вы отключили уведомления».
PUSH_AVAILABLE = "available"
PUSH_DISABLED = "disabled"
PUSH_UNAVAILABLE = "push_unavailable"


class PushTransport(Protocol):
    """What any provider adapter has to answer, so the service never names a vendor."""

    name: str

    def is_available(self) -> bool:
        ...

    async def send(self, *, user_id: uuid.UUID, match_id: uuid.UUID) -> bool:
        ...


class NoneTransport:
    """The only adapter this build ships: a deployment with no provider, said out loud.

    It is not a mock standing in for a missing service, and it never pretends to have sent anything.
    A call to `send` answers False, which the caller turns into log line «nothing to notify through» —
    never into a delivered status, never into a token.
    """

    name = "none"

    def is_available(self) -> bool:
        return False

    async def send(self, *, user_id: uuid.UUID, match_id: uuid.UUID) -> bool:
        logger.debug("push not configured; alert for a stored line was not attempted")
        return False


TRANSPORTS: dict[str, PushTransport] = {NoneTransport.name: NoneTransport()}


def transport() -> PushTransport:
    """The adapter the deployment named, resolved once per call from the validated setting."""
    return TRANSPORTS[settings.push_transport]


def state_for(user_consent_at) -> dict:
    """The push channel as one account can honestly see it, for ``GET /users/me/push``."""
    adapter = transport()
    available = adapter.is_available()
    consent = available and user_consent_at is not None
    state = PUSH_UNAVAILABLE
    if available:
        # One nullable stamp cannot tell «never asked» from «took it back», so the state names what
        # the row proves: no consent is «disabled», not a withdrawal this build did not witness.
        state = PUSH_AVAILABLE if consent else PUSH_DISABLED
    reason = None
    if not available:
        reason = (
            "No push provider is configured on this deployment. Alerts are announced over the live "
            "channel while the app is open; a message that arrives while it is closed appears after "
            "the next sync."
        )
    return {
        "available": available,
        "state": state,
        "provider": None if not available else adapter.name,
        "consent": consent,
        "consent_at": user_consent_at if consent else None,
        "reason": reason,
    }


async def notify(user_id: uuid.UUID, match_id: uuid.UUID) -> bool:
    """Ask the adapter to announce a stored line; answer whether it claims to have.

    A body is deliberately not passed: each adapter builds the smallest alert it is allowed to carry,
    and the phone fetches the line itself. A sender's sentence never enters a provider's payload from
    here.
    """
    adapter = transport()
    if not adapter.is_available():
        return False
    return await adapter.send(user_id=user_id, match_id=match_id)
