"""Concurrent writes to one provider interval keep all samples."""

import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.db import ProviderMetric
from app.monitoring import metrics

BUCKET = datetime(2026, 1, 1)


@pytest.fixture
async def sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(metrics, "_bucket", lambda: BUCKET)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'metrics.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(ProviderMetric.__table__.create)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.mark.parametrize("existing", [0, 1, 2])
async def test_simultaneous_completions(sessions, monkeypatch, existing):
    async with sessions() as db:
        for _ in range(existing):
            db.add(ProviderMetric(provider_id="p", bucket_ts=BUCKET))
        await db.commit()

    # Coordinate independent sessions. If a read-before-write path returns,
    # all readers will use the same snapshot before any can flush it.
    start = asyncio.Barrier(4)
    reads = asyncio.Barrier(4)
    execute = AsyncSession.execute

    async def coordinated(db, stmt, *args, **kwargs):
        result = await execute(db, stmt, *args, **kwargs)
        if stmt.is_select:
            await reads.wait()
        return result

    async def record(i):
        async with sessions() as db:
            await start.wait()
            await metrics.record_request(
                db,
                "p",
                success=i != 4,
                input_tokens=i,
                output_tokens=2 * i,
                latency_ms=i * 10,
                cost_usd=0.25 * i,
                cost_split=(0.1 * i, 0.15 * i),
                ttft_ms=0 if i == 1 else 2 * i,
            )

    with monkeypatch.context() as change:
        change.setattr(AsyncSession, "execute", coordinated)
        async with asyncio.timeout(15), asyncio.TaskGroup() as group:
            for i in range(1, 5):
                group.create_task(record(i))

    async with sessions() as db:
        rows = (await db.scalars(select(ProviderMetric).order_by(ProviderMetric.id))).all()
        assert len(rows) == max(1, existing)
        row = rows[0]
        assert (row.requests, row.successes, row.failures) == (4, 3, 1)
        assert (row.input_tokens, row.output_tokens, row.total_tokens) == (10, 20, 30)
        assert row.input_cost_usd == pytest.approx(1.0)
        assert row.output_cost_usd == pytest.approx(1.5)
        assert row.total_cost_usd == pytest.approx(2.5)
        assert row.avg_latency_ms == pytest.approx(25)
        assert row.ttft_requests == 2 and row.avg_ttft_ms == pytest.approx(5)
        if existing == 2:
            assert rows[1].requests == 0


async def test_first_failure_has_no_time_to_first_token(sessions):
    async with sessions() as db:
        await metrics.record_request(db, "p", False, 0, 0, 40, 0, ttft_ms=99)
        row = await db.scalar(select(ProviderMetric))
        assert row.ttft_requests == 0 and row.avg_ttft_ms == 0
        await metrics.record_request(db, "p", True, 1, 2, 10, 3, ttft_ms=8)
        assert row.ttft_requests == 1 and row.avg_ttft_ms == 8
        assert row.requests == 2 and row.avg_latency_ms == 25
        assert (row.input_cost_usd, row.output_cost_usd) == (1, 2)


async def test_statement_reuse_keeps_providers_and_intervals_separate(sessions, monkeypatch):
    async with sessions() as db:
        for offset in (0, 5):
            start = BUCKET + timedelta(minutes=offset)
            monkeypatch.setattr(metrics, "_bucket", lambda start=start: start)
            for name, amount in [("a", 1), ("b", 2)]:
                for _ in range(3):
                    await metrics.record_request(db, name, True, amount + offset, 1, 7, amount)
        rows = (await db.scalars(select(ProviderMetric))).all()
        assert len(rows) == 4
        for row in rows:
            amount = 1 if row.provider_id == "a" else 2
            assert row.input_tokens == 3 * (amount + row.bucket_ts.minute)
            assert row.total_cost_usd == 3 * amount
            assert row.requests == 3
