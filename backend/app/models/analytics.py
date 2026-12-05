"""Daily product counters: what happened, never who made it happen.

One row is a day, an event and a canonical set of safe dimensions (``invite_applied=true``,
``cards=5``, ``reason=no_one_yet``). There is no user id, match id, email, message body or answer
text anywhere in this table, so it cannot become a profile of a person even by joining it to
another table. It is enough to count registrations, funnel steps and empty-deck reasons over time;
it is deliberately not enough to follow one account through the product.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import BigInteger, Date, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class AnalyticsDaily(Base):
    __tablename__ = "analytics_daily"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    event: Mapped[str] = mapped_column(String(64), primary_key=True)
    # Canonical `key=value` pairs, sorted and joined by `;`; empty for a bare event. The primary key
    # makes the daily increment one `INSERT … ON CONFLICT` instead of a read and a write.
    dimensions: Mapped[str] = mapped_column(
        String(200), primary_key=True, default="", server_default=""
    )
    count: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
