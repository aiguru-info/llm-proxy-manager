"""A slow request can outlive its hour, day, or both."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from starlette.requests import Request

from app.budget import tracker
from app.models.db import ApiKey
from app.monitoring.metrics import record_request


@pytest.fixture
def clock(monkeypatch):
    class Clock(datetime):
        tick = datetime(2026, 1, 31, 23, 59, 59, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.tick.astimezone(tz) if tz else cls.tick.replace(tzinfo=None)

    monkeypatch.setattr(tracker, "datetime", Clock)
    return Clock


async def serve(callback, *, child=True):
    from app.main import log_requests

    # Use a separate task as the server would. The caller cannot choose a clock.
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/health",
            "headers": [(b"date", b"Wed, 01 Jan 2020 00:00:00 GMT")],
        }
    )
    if child:
        return await asyncio.create_task(log_requests(request, callback))
    return await log_requests(request, callback)


async def admit(sessions):
    async with sessions() as db:
        key = await db.get(ApiKey, "fixture")
        status = await tracker.check_budget_pre_request(db, key)
        await db.commit()
        return status


async def complete(sessions, cost):
    async with sessions() as db:
        await record_request(db, "provider", True, 3, 5, 8.0, cost, "fixture")


@pytest.mark.parametrize("hour", [12, 23])
@pytest.mark.parametrize("intervening", [False, True])
@pytest.mark.parametrize("stream", [False, True])
async def test_completion_uses_request_start(isolated_sessions, clock, hour, intervening, stream):
    clock.tick = clock.tick.replace(hour=hour)
    async with isolated_sessions() as db:
        db.add(ApiKey(id="fixture", key_hash="local", key_prefix="test", name="fixture"))
        await db.commit()

    async def second(request):
        await admit(isolated_sessions)
        await complete(isolated_sessions, 2)

    async def finish():
        clock.tick += timedelta(seconds=2)
        if intervening:
            await serve(second)
        await complete(isolated_sessions, 1)

    async def first(request):
        await admit(isolated_sessions)
        if stream:
            # Response task outlives the call that returns its headers.
            return asyncio.create_task(finish())
        await finish()

    pending = await serve(first)
    if stream:
        await pending
    newer = 2 if intervening else 0
    expected = (newer, newer + int(hour == 12))
    async with isolated_sessions() as db:
        saved = await db.get(ApiKey, "fixture")
        assert saved.total_cost_usd == newer + 1
        assert saved.total_tokens == (16 if intervening else 8)
    report = await admit(isolated_sessions)
    assert (report.hour_cost, report.day_cost) == expected


@pytest.mark.parametrize("hour", [12, 23])
async def test_key_details_hide_only_expired_periods(isolated_sessions, clock, hour):
    from app.api.apikeys import _serialize

    clock.tick = clock.tick.replace(hour=hour)
    async with isolated_sessions() as db:
        key = ApiKey(id="fixture", key_hash="local", key_prefix="test", name="fixture")
        db.add(key)
        await db.commit()
        await tracker.check_budget_pre_request(db, key)
        await tracker.record_cost(db, key.id, 1)
        await db.commit()
        await db.refresh(key)
        assert _serialize(key)["hour_cost_usd"] == 1
        clock.tick += timedelta(seconds=2)
        details = _serialize(key)
        assert details["hour_cost_usd"] == 0
        assert details["day_cost_usd"] == int(hour == 12)
        assert key.day_cost_usd == key.hour_cost_usd == 1
        assert not db.dirty


async def test_failed_request_restores_prior_period(clock):
    outer = clock.tick

    async def failure(request):
        assert tracker._request_start.get() == clock.tick
        raise RuntimeError("fixture")

    with tracker.request_period():
        clock.tick += timedelta(days=1)
        with pytest.raises(RuntimeError, match="fixture"):
            await serve(failure, child=False)
        assert tracker._request_start.get() == outer
    assert tracker._request_start.get() is None
