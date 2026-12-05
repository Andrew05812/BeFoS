from __future__ import annotations

from collections.abc import AsyncGenerator

import asyncpg
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.core import metrics
from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""


# What a connection does with a statement it has already seen five times. Postgres plans a
# named prepared statement from the bound values for its first five executions and then may
# keep one generic plan for the rest of the connection's life, and the dialect names every
# statement, so the switch belongs to this engine rather than to whoever writes the SQL.
# Measured on the 50 000 stand (stage 57), for the deck's selection rule on a spent deck:
# 192.52 ms of execution time once the connection has switched, 65.84 ms while it plans from
# the values, with `pg_prepared_statements` reading 35 generic against 5 custom after 40
# calls — the generic shape is `Index Only Scan on the queue pair key, loops = candidates`,
# so the product of the candidate set and the deck is what the page pays. The price of
# forcing custom plans is the planning the switch had made once per connection: +0.05…+1.9 ms
# across the seven hot reads measured, none of them a tenth of the deck page's 124 ms. The
# alternative that also keeps the values — `prepared_statement_cache_size=0` — measured worse
# on every one of those paths (+4.1…+24.7 ms), because it pays a Parse round trip per call.
#
# It is a module constant rather than an argument of this call because the stand harness that
# publishes the latency table builds an engine of its own, and a table of the product's
# per-call costs measured on a connection that plans differently is not the product's table.
PLAN_MODE_CONNECT_ARGS = {"server_settings": {"plan_cache_mode": "force_custom_plan"}}

engine = create_async_engine(
    settings.database_url,
    echo=False,
    pool_pre_ping=True,
    # A connection an idle half hour has passed over is cheaper to throw away than to
    # discover dead on the first request after a quiet night.
    pool_recycle=1800,
    pool_size=10,
    max_overflow=20,
    # How long the 31st concurrent request of this process waits before it is refused. It is
    # SQLAlchemy's own default, and the number §7 of OPERATIONS.md tells an operator to plan
    # around, so it is written down rather than inherited: measured on the stand, 15 borrowers
    # past the ceiling were refused after 30.002 / 30.004 / 30.007 s. Shortening it would turn
    # served requests into refusals — at 45 concurrent borrowers holding 3 s each the last wave
    # waited up to 6.15 s and was still served — so the value stays and only its source changes.
    pool_timeout=30,
    connect_args=PLAN_MODE_CONNECT_ARGS,
)

# What asyncpg raises for a socket the server closed between two statements. It is not a
# DBAPI error, so pre-ping cannot classify it as a disconnection and the checkout fails
# instead of retrying; measured after `pg_terminate_backend`, the failed borrow is the
# only one — the pool throws the poisoned connection away, so the next attempt is fine.
_DROPPED_CONNECTION = (
    asyncpg.exceptions.InterfaceError,
    asyncpg.exceptions._base.InternalClientError,
)


AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


class DatabaseUnavailable(RuntimeError):
    """No connection could be taken for this request.

    Raised from the dependency rather than left as whatever the driver said, so the API
    answers one thing — the database is not there — instead of a bare 500 whose text names
    the host and the user of the connection string.
    """


async def checkout_connection(session: AsyncSession) -> None:
    """Take a pooled connection, and take another one if the server dropped the first.

    Kept separate from the dependency so the recovery is testable against a pool the
    caller controls.
    """
    for attempt in (0, 1):
        try:
            await session.connection()
            return
        except _DROPPED_CONNECTION as error:
            if attempt:
                raise
            metrics.inc("befos_db_connection_dropped_total")
            logger.warning(
                "discarded a database connection the server dropped (%s), retrying the checkout",
                type(error).__name__,
            )


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency that yields a database session.

    The pooled connection is taken before the handler starts rather than at its first
    query, so a connection the server dropped costs a second attempt instead of a
    half-executed request. Without the eager borrow the same error surfaces from inside a
    handler, where nothing can retry it without running the request again.
    """
    session = AsyncSessionLocal()
    try:
        try:
            await checkout_connection(session)
        except Exception as error:
            metrics.inc("befos_db_checkout_failures_total")
            logger.warning("no database connection for this request (%s)", type(error).__name__)
            raise DatabaseUnavailable from error
    except BaseException:
        await session.close()
        raise

    try:
        yield session
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()
