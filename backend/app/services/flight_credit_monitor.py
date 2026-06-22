"""Flight credit monitor — surfaces live-provider budget health and alerts
admins when a tenant runs out of credits.

Today the credit budget gate silently returns empty results once a tenant's
monthly FlightAPI allotment is spent, so searches quietly degrade with no
signal to anyone. This monitor:

  1. Reports remaining credits + degraded/low flags into the search response
     metadata (so the UI can show "showing fewer options — budget low").
  2. Notifies company admins once per day when the budget is exhausted.

It is a no-op for historical providers (DB1B) and for searches without a
tenant context.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings

logger = logging.getLogger(__name__)

# How long to suppress repeat exhaustion alerts to the same tenant (seconds).
_ALERT_DEDUPE_TTL = 24 * 60 * 60


@dataclass
class CreditStatus:
    applicable: bool = False
    credits_remaining: int | None = None
    pricing_degraded: bool = False
    credits_low: bool = False

    def as_metadata(self) -> dict:
        # Only emit the fields that are meaningful for a live, tenant-scoped search.
        if not self.applicable:
            return {}
        return {
            "credits_remaining": self.credits_remaining,
            "pricing_degraded": self.pricing_degraded,
            "credits_low": self.credits_low,
        }


class FlightCreditMonitor:
    async def assess(
        self,
        db: AsyncSession,
        company_id: uuid.UUID | None,
        *,
        is_live: bool,
    ) -> CreditStatus:
        """Assess a tenant's live-credit health and alert admins if exhausted."""
        if not is_live or company_id is None:
            return CreditStatus(applicable=False)

        from app.services.providers.flightapi.credit_gate import credit_budget_gate

        try:
            remaining = await credit_budget_gate.remaining(company_id)
        except Exception as e:
            logger.warning("Credit assessment failed for company %s: %s", company_id, e)
            return CreditStatus(applicable=False)

        low_threshold = settings.flightapi_low_credit_threshold
        degraded = remaining <= 0
        low = 0 < remaining <= low_threshold

        status = CreditStatus(
            applicable=True,
            credits_remaining=remaining,
            pricing_degraded=degraded,
            credits_low=low,
        )

        if degraded:
            await self._alert_admins_once(db, company_id)

        return status

    async def _alert_admins_once(self, db: AsyncSession, company_id: uuid.UUID) -> None:
        """Notify active company admins, deduped to once per day per tenant."""
        from app.services.cache_service import cache_service
        from app.services.notification_service import notification_service
        from app.models.user import User

        bucket = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        flag_key = f"creditalert:{company_id.hex}:{bucket}"
        if await cache_service.get(flag_key):
            return
        # Set the dedupe flag first so concurrent searches don't double-alert.
        await cache_service.set(flag_key, True, _ALERT_DEDUPE_TTL)

        try:
            result = await db.execute(
                select(User).where(
                    User.company_id == company_id,
                    User.role == "admin",
                    User.is_active == True,  # noqa: E712
                )
            )
            admins = result.scalars().all()
            for admin in admins:
                await notification_service._create(
                    db,
                    user_id=admin.id,
                    type="credit_budget_exhausted",
                    title="Flight search budget exhausted",
                    body=(
                        "This month's live flight-price budget is used up. New "
                        "searches will show fewer or cached options until the "
                        "budget resets or is increased."
                    ),
                )
            await db.commit()
        except Exception as e:
            logger.warning("Failed to alert admins of credit exhaustion: %s", e)
            await db.rollback()


credit_monitor = FlightCreditMonitor()
