"""Budget enforcement + bucket maintenance.

Usage:
- `check_budget_pre_request(db, key)` — called from verify_api_key; resets
  stale buckets, raises HTTPException on hard-cap breach, returns
  BudgetStatus for header emission.
- Successful request accounting applies budget_increments with lifetime usage.
- record_cost applies the same increments for callers tracking only budgets.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import case, func, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.db import ApiKey

logger = logging.getLogger(__name__)


@dataclass
class BudgetStatus:
    """Snapshot after pre-request reset; used to emit X-Budget-* headers."""

    day_cost: float
    day_hard_cap: float | None
    day_soft_cap: float | None
    hour_cost: float
    hour_cap: float | None
    soft_warning: bool  # True if day cost >= soft cap

    @property
    def day_remaining(self) -> float | None:
        if self.day_hard_cap is None:
            return None
        return max(0.0, self.day_hard_cap - self.day_cost)

    @property
    def hour_remaining(self) -> float | None:
        if self.hour_cap is None:
            return None
        return max(0.0, self.hour_cap - self.hour_cost)


def _floor_hour(dt: datetime) -> datetime:
    return dt.replace(minute=0, second=0, microsecond=0)


def _floor_day(dt: datetime) -> datetime:
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


async def check_budget_pre_request(db: AsyncSession, key: ApiKey) -> BudgetStatus:
    """Reset stale buckets; enforce hard caps. Returns snapshot for header emission.

    Raises HTTPException(402) on daily hard cap breach.
    Raises HTTPException(429) on hourly burst cap breach.
    """
    now = datetime.now(UTC)
    current_hour = _floor_hour(now)
    current_day = _floor_day(now)

    # Normalize stored timestamps (strip tz for SQLite compatibility)
    hour_ts = key.hour_bucket_ts
    day_ts = key.day_bucket_ts
    if hour_ts is not None and hour_ts.tzinfo is None:
        hour_ts = hour_ts.replace(tzinfo=UTC)
    if day_ts is not None and day_ts.tzinfo is None:
        day_ts = day_ts.replace(tzinfo=UTC)

    # A parallel request can reset a bucket and record a charge between key
    # lookup and this write. Compare the stored times again under the write lock.
    if hour_ts != current_hour or day_ts != current_day:
        hour = current_hour.replace(tzinfo=None)
        day = current_day.replace(tzinfo=None)
        old_hour = ApiKey.hour_bucket_ts.is_(None) | (ApiKey.hour_bucket_ts < hour)
        old_day = ApiKey.day_bucket_ts.is_(None) | (ApiKey.day_bucket_ts < day)
        current = await db.scalar(
            update(ApiKey)
            .where(
                ApiKey.id == key.id,
                ApiKey.key_hash == key.key_hash,
                ApiKey.enabled.is_(True),
                ApiKey.deleted_at.is_(None),
            )
            .values(
                hour_bucket_ts=case((old_hour, hour), else_=ApiKey.hour_bucket_ts),
                hour_cost_usd=case((old_hour, 0.0), else_=ApiKey.hour_cost_usd),
                day_bucket_ts=case((old_day, day), else_=ApiKey.day_bucket_ts),
                day_cost_usd=case((old_day, 0.0), else_=ApiKey.day_cost_usd),
            )
            .returning(ApiKey)
            .execution_options(
                populate_existing=True,
                synchronize_session=False,
                proxy_write_operation="budget_reset",
            )
        )
        if current is None:
            raise HTTPException(401, "Invalid or disabled API key")
        key = current
        # Leave commit to the caller so a failed admission can still roll back.

    hour_cost = float(key.hour_cost_usd or 0.0)
    day_cost = float(key.day_cost_usd or 0.0)

    # Hourly burst cap — 429 (retriable)
    if key.hourly_cap_usd is not None and hour_cost >= key.hourly_cap_usd:
        raise HTTPException(
            429,
            f"Hourly budget exceeded: ${key.hourly_cap_usd:.2f}",
            headers={"Retry-After": "3600"},
        )

    # Daily hard cap — 402 (tenant must top up)
    if key.daily_hard_cap_usd is not None and day_cost >= key.daily_hard_cap_usd:
        raise HTTPException(
            402,
            f"Daily budget exceeded: ${key.daily_hard_cap_usd:.2f}",
        )

    soft_warning = key.daily_soft_cap_usd is not None and day_cost >= key.daily_soft_cap_usd

    return BudgetStatus(
        day_cost=day_cost,
        day_hard_cap=key.daily_hard_cap_usd,
        day_soft_cap=key.daily_soft_cap_usd,
        hour_cost=hour_cost,
        hour_cap=key.hourly_cap_usd,
        soft_warning=soft_warning,
    )


def budget_increments(cost_usd: float) -> dict:
    """SQL expressions for the current buckets established at admission."""
    if cost_usd <= 0:
        return {}
    return {
        "hour_cost_usd": func.coalesce(ApiKey.hour_cost_usd, 0.0) + cost_usd,
        "day_cost_usd": func.coalesce(ApiKey.day_cost_usd, 0.0) + cost_usd,
    }


async def record_cost(db: AsyncSession, key_id: str, cost_usd: float) -> None:
    """Increment just the hourly and daily counters in the caller's transaction."""
    if values := budget_increments(cost_usd):
        await db.execute(update(ApiKey).where(ApiKey.id == key_id).values(**values))


def warnings_for(status: BudgetStatus) -> dict[str, str]:
    """Build response headers reflecting current budget state."""
    headers: dict[str, str] = {}
    if status.day_remaining is not None:
        headers["X-Budget-Daily-Remaining"] = f"{status.day_remaining:.4f}"
    if status.hour_remaining is not None:
        headers["X-Budget-Hourly-Remaining"] = f"{status.hour_remaining:.4f}"
    if status.soft_warning and status.day_soft_cap is not None:
        headers["X-Budget-Warning"] = f"daily soft cap ${status.day_soft_cap:.2f} reached"
    return headers
