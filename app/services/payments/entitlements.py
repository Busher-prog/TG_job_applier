"""Which features are premium and whether a user may use them.

Payments arrive in Phase 5. Until then ``PAYWALL_ENABLED`` stays false: premium features are
labelled as such in the UI but available to everyone. With the paywall on, access requires an
active subscription whose ``entitlements`` include the feature (or ``"all"``).
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database.models import Subscription, User


class PremiumFeature(StrEnum):
    CV_TRANSLATION = "cv_translation"
    LINKEDIN_PROFILE = "linkedin_profile"


async def has_access(session: AsyncSession, user: User, feature: PremiumFeature) -> bool:
    if not get_settings().paywall_enabled:
        return True
    now = datetime.now(UTC)
    subscriptions = await session.scalars(
        select(Subscription).where(Subscription.user_id == user.id, Subscription.status == "active")
    )
    for sub in subscriptions:
        if sub.expires_at is not None and sub.expires_at <= now:
            continue
        granted = (sub.entitlements or {}).get("features", ["all"])
        if "all" in granted or feature.value in granted:
            return True
    return False
