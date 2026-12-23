"""Usage must survive an optional or interrupted activity log."""

from collections import deque
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select, update

from app.models.db import ActivityLog, ApiKey, ProviderMetric
from app.monitoring import activity, helpers, logging_controls, metrics


@pytest.fixture
async def usage_db(isolated_sessions, monkeypatch):
    async with isolated_sessions() as db:
        db.add(ApiKey(id="fixture", key_hash="local", key_prefix="test", name="fixture"))
        await db.commit()
    monkeypatch.setattr(activity, "_ring", deque())
    monkeypatch.setattr(activity, "_subscribers", [])
    monkeypatch.setattr(helpers, "record_success", AsyncMock())
    monkeypatch.setattr(helpers, "estimate_cost_split", lambda *args: (0.25, 0.75))
    return isolated_sessions


@pytest.mark.parametrize("mode", ["enabled", "silent", "interrupted"])
async def test_charge_is_independent_of_activity(usage_db, monkeypatch, mode):
    enabled = mode == "enabled"
    monkeypatch.setattr(logging_controls, "is_logging_enabled", AsyncMock(return_value=enabled))
    if mode == "interrupted":
        monkeypatch.setattr(helpers, "log_event", AsyncMock(side_effect=RuntimeError("fixture")))
    async with usage_db() as db:
        outcome = helpers.record_outcome(
            db, "provider", "model", success=True, in_tok=2, out_tok=3, key_record_id="fixture"
        )
        if mode == "interrupted":
            with pytest.raises(RuntimeError, match="fixture"):
                await outcome
        else:
            await outcome

    async with usage_db() as db:
        key = await db.get(ApiKey, "fixture")
        assert (key.total_cost_usd, key.hour_cost_usd, key.day_cost_usd) == (1, 1, 1)
        assert key.total_tokens == 5
        assert await db.scalar(select(ProviderMetric.total_cost_usd)) == 1
        assert await db.scalar(select(func.count()).select_from(ActivityLog)) == int(enabled)
        assert len(activity._ring) == int(enabled)


async def test_successful_charge_handles_legacy_nulls(usage_db):
    async with usage_db() as db:
        await db.execute(
            update(ApiKey)
            .where(ApiKey.id == "fixture")
            .values(total_cost_usd=None, total_tokens=None, day_cost_usd=None, hour_cost_usd=None)
        )
        await db.commit()
        for _ in range(2):
            await metrics.record_request(db, "p", True, 2, 3, 5, 0.5, "fixture")
    async with usage_db() as db:
        key = await db.get(ApiKey, "fixture")
        assert (key.total_cost_usd, key.hour_cost_usd, key.day_cost_usd) == (1, 1, 1)
        assert key.total_tokens == 10


async def test_probes_failures_and_free_successes_do_not_charge(usage_db):
    async with usage_db() as db:
        await metrics.record_request(db, "p", True, 1, 1, 5, 1, "fixture", is_probe=True)
        await metrics.record_request(db, "p", False, 0, 0, 5, 0, "fixture")
        await metrics.record_request(db, "p", True, 1, 2, 5, 0, "fixture")
    async with usage_db() as db:
        key = await db.get(ApiKey, "fixture")
        assert (key.total_cost_usd, key.hour_cost_usd, key.day_cost_usd) == (0, 0, 0)
        assert key.total_tokens == 3
        assert await db.scalar(select(func.sum(ProviderMetric.requests))) == 2


async def test_accounting_commit_failure_rolls_back_all_totals(usage_db, monkeypatch):
    async with usage_db() as db:
        monkeypatch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("interrupted")))
        with pytest.raises(RuntimeError, match="interrupted"):
            await metrics.record_request(db, "p", True, 2, 3, 5, 1, "fixture")
    async with usage_db() as db:
        key = await db.get(ApiKey, "fixture")
        assert (key.total_cost_usd, key.hour_cost_usd, key.day_cost_usd) == (0, 0, 0)
        assert key.total_tokens == 0
        assert await db.scalar(select(func.count()).select_from(ProviderMetric)) == 0
