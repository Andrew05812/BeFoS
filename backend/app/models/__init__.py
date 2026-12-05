"""ORM models package.

Importing every model module here ensures all mappers are registered on the
shared ``Base.metadata`` so Alembic autogenerate and relationship resolution
work correctly.
"""

from app.core.database import Base
from app.models.base import TimestampMixin, utcnow
from app.models.enums import (
    ChallengePurpose,
    CompatibilityCategory,
    DatingGoal,
    Gender,
    InterestCategory,
    ReportStatus,
)
from app.models.user import PHOTO_DISPLAY_ORDER, Interest, Photo, Profile, User, UserInterest
from app.models.test import (
    CompatibilityProfile,
    TestAnswer,
    TestOption,
    TestQuestion,
    TestResult,
)
from app.models.social import Block, Like, Match, Pass, Report, ReportReview
from app.models.chat import Message, MessageDelivery, MessageRead
from app.models.discovery import DiscoveryQueue
from app.models.activity import Activity, ActivityPreference, Recommendation
from app.models.plan import SharedPlan, SharedPlanMember
from app.models.referral import Invitation, WaitlistEntry
from app.models.token import AuthChallenge, RefreshToken
from app.models.analytics import AnalyticsDaily

__all__ = [
    "Base",
    "TimestampMixin",
    "utcnow",
    "Gender",
    "DatingGoal",
    "InterestCategory",
    "ReportStatus",
    "ChallengePurpose",
    "CompatibilityCategory",
    "User",
    "Profile",
    "Photo",
    "PHOTO_DISPLAY_ORDER",
    "Interest",
    "UserInterest",
    "TestQuestion",
    "TestOption",
    "TestAnswer",
    "TestResult",
    "CompatibilityProfile",
    "Like",
    "Pass",
    "Match",
    "Block",
    "Report",
    "ReportReview",
    "Message",
    "MessageDelivery",
    "MessageRead",
    "DiscoveryQueue",
    "Activity",
    "ActivityPreference",
    "Recommendation",
    "SharedPlan",
    "SharedPlanMember",
    "RefreshToken",
    "AuthChallenge",
    "Invitation",
    "WaitlistEntry",
    "AnalyticsDaily",
]
