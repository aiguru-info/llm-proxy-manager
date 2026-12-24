"""A reset uses the current interval totals even when a key was read earlier."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import update

from app.budget import tracker
from app.models.db import ApiKey


@pytest.fixture
def now(monkeypatch):
    fixed = datetime(2026, 1, 1, 12, 20, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)

    monkeypatch.setattr(tracker, "datetime", Clock)
    return fixed.replace(tzinfo=None)


@pytest.mark.parametrize("scope", ["hour", "day", "new"])
@pytest.mark.parametrize("limit", ["hour", "day", "soft"])
async def test_overlapping_resets_preserve_charges(isolated_sessions, now, scope, limit):
    hour = now.replace(minute=0)
    day = hour.replace(hour=0)
    before = day - timedelta(days=1)
    key = ApiKey(
        id="fixture",
        key_hash="local",
        key_prefix="test",
        name="fixture",
        day_bucket_ts=day if scope == "hour" else before if scope == "day" else None,
        hour_bucket_ts=before if scope != "new" else None,
        hourly_cap_usd=1 if limit == "hour" else 4,
        daily_hard_cap_usd=1 if limit == "day" else 5,
        daily_soft_cap_usd=0.5,
    )
    async with isolated_sessions() as first, isolated_sessions() as later:
        first.add(key)
        await first.commit()
        snapshot = await later.get(ApiKey, "fixture")
        await tracker.check_budget_pre_request(first, key)
        await tracker.record_cost(first, "fixture", 1)
        await first.commit()

        if limit == "soft":
            report = await tracker.check_budget_pre_request(later, snapshot)
            assert report.soft_warning and (report.hour_cost, report.day_cost) == (1, 1)
            assert (report.hour_remaining, report.day_remaining) == (3, 4)
        else:
            with pytest.raises(HTTPException) as denied:
                await tracker.check_budget_pre_request(later, snapshot)
            assert denied.value.status_code == (429 if limit == "hour" else 402)
        await later.commit()

    async with isolated_sessions() as db:
        saved = await db.get(ApiKey, "fixture")
        assert saved.day_bucket_ts == day and saved.hour_bucket_ts == hour
        assert (saved.hour_cost_usd, saved.day_cost_usd) == (1, 1)


async def test_old_check_cannot_rewind_a_newer_interval(isolated_sessions, now):
    later = now.replace(hour=0, minute=0) + timedelta(days=1)
    async with isolated_sessions() as db:
        key = ApiKey(
            id="fixture",
            key_hash="local",
            key_prefix="test",
            name="fixture",
            day_bucket_ts=later,
            hour_bucket_ts=later,
            day_cost_usd=2,
            hour_cost_usd=1,
        )
        db.add(key)
        await db.commit()
        report = await tracker.check_budget_pre_request(db, key)
        assert (report.hour_cost, report.day_cost) == (1, 2)
        await db.commit()
        await db.refresh(key)
        assert key.hour_bucket_ts == key.day_bucket_ts == later


@pytest.mark.parametrize("change", [{"enabled": False}, {"key_hash": "replacement"}])
async def test_reset_requires_the_same_active_key(isolated_sessions, now, change):
    async with isolated_sessions() as first, isolated_sessions() as later:
        first.add(ApiKey(id="fixture", key_hash="local", key_prefix="test", name="fixture"))
        await first.commit()
        snapshot = await later.get(ApiKey, "fixture")
        await first.execute(update(ApiKey).where(ApiKey.id == "fixture").values(**change))
        await first.commit()
        with pytest.raises(HTTPException) as denied:
            await tracker.check_budget_pre_request(later, snapshot)
        assert denied.value.status_code == 401
        await later.rollback()
