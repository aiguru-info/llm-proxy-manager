"""Real SQLite reads for candidate profile selection. No provider dispatch."""

from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.db import Base, ModelCapability, Provider, ProviderMetric
from app.routing.router import _load_profiles


@pytest_asyncio.fixture
async def store():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        reads = []

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def count_reads(conn, cursor, statement, *args):
            if statement.startswith("SELECT"):
                reads.append(statement)

        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            yield db, reads
    finally:
        await engine.dispose()


def provider(i, budget=None):
    return Provider(
        id=str(i),
        name=f"sample-{i}",
        provider_type="openai",
        default_model="gpt-4o",
        daily_budget_usd=budget,
    )


@pytest.mark.parametrize("size,count", [(0, 0), (1, 2), (7, 2), (400, 2), (401, 4)])
async def test_bounded_reads_and_candidate_order(store, size, count):
    db, reads = store
    candidates = [provider(i) for i in reversed(range(size))]
    db.add_all(candidates)
    await db.commit()
    reads.clear()
    profiles = await _load_profiles(db, candidates)
    assert len(reads) == count
    assert [p.provider_id for p in profiles] == [p.id for p in candidates]
    assert all(not p.over_daily_budget for p in profiles)


async def test_budget_latest_metric_and_duplicate_capabilities(store):
    db, reads = store
    a, b, c, d = provider(1, 3), provider(2, 1), provider(3), provider(4, 0)
    db.add_all([a, b, c, d])
    await db.flush()

    def cap(model, source, size):
        return ModelCapability(provider_id=a.id, model_id=model, source=source, context_length=size)

    midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)

    def metric(item, minutes, cost, ttft):
        return ProviderMetric(
            provider_id=item.id,
            bucket_ts=midnight + timedelta(minutes=minutes),
            total_cost_usd=cost,
            avg_ttft_ms=ttft,
        )

    db.add_all(
        [
            cap("gpt-4o", "manual", 1000),
            cap("gpt-4o", "manual", 2000),
            cap("gpt-4o", "inferred", 3000),
            cap("other", "manual", 4000),
            metric(a, 5, 2, 42),
            metric(a, 0, 1, 84),
            metric(b, -1, 2, 40),
            metric(c, 0, 50, 0),
        ]
    )
    await db.commit()
    reads.clear()
    profiles = await _load_profiles(db, [b, a, c, d])
    assert len(reads) == 3
    assert profiles[1].context_length == 2000
    assert [p.avg_ttft_ms for p in profiles] == [40, 42, 0, 0]
    assert [p.over_daily_budget for p in profiles] == [False, True, False, True]
    profiles[1].cost_tier = "mutated"
    assert (await _load_profiles(db, [a]))[0].cost_tier != "mutated"
