"""Provider summaries describe requests and first-token samples, not typical intervals."""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.db import Provider, ProviderMetric
from app.monitoring import metrics


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Provider.__table__.create)
            await connection.run_sync(ProviderMetric.__table__.create)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            yield db
    finally:
        await engine.dispose()


def sample(age, requests, latency, ttft_count, first_token, provider="busy"):
    return ProviderMetric(
        provider_id=provider,
        bucket_ts=NOW - timedelta(minutes=age),
        requests=requests,
        successes=requests,
        avg_latency_ms=latency,
        ttft_requests=ttft_count,
        avg_ttft_ms=first_token,
        total_tokens=10 * requests,
    )


NOW = datetime.utcnow()


async def test_summary_weights_each_measurement_and_respects_window(session):
    session.add_all(
        [
            sample(5, 90, 100, 80, 15),
            sample(10, 8, 600, 4, 120),
            sample(10, 2, 1000, 0, 0),  # An existing duplicate still holds real samples.
            sample(15, 0, 0, 0, 0),
            sample(75, 3, 9000, 3, 4500),
            sample(5, 1, 42, 0, 0, "other"),
        ]
    )
    await session.commit()
    result = await metrics.get_all_provider_summary(session, hours=1)
    summary = {item["provider_id"]: item for item in result}
    assert set(summary) == {"busy", "other"}
    assert summary["busy"]["requests"] == 100
    assert summary["busy"]["total_tokens"] == 1000
    assert summary["busy"]["latency_samples"] == 100
    assert summary["busy"]["avg_latency_ms"] == 158
    assert summary["busy"]["avg_ttft_ms"] == 20
    assert summary["other"]["avg_latency_ms"] == 42
    assert summary["other"]["avg_ttft_ms"] == 0
    assert len((await session.scalars(select(ProviderMetric))).all()) == 6


async def test_summary_skips_missing_timing_without_losing_real_zero(session):
    first = sample(5, 3, 0, 0, 0)
    session.add_all([first, sample(10, 1, 100, 1, 10), sample(15, 4, 0, 2, 0)])
    await session.flush()
    await session.execute(
        update(ProviderMetric)
        .where(ProviderMetric.bucket_ts == NOW - timedelta(minutes=15))
        .values(avg_latency_ms=None, avg_ttft_ms=None)
    )
    await session.commit()
    (result,) = await metrics.get_all_provider_summary(session)
    assert result["requests"] == 8
    assert result["latency_samples"] == 4
    assert result["avg_latency_ms"] == 25
    assert result["avg_ttft_ms"] == 10


async def test_summary_without_measurements_is_numeric(session):
    session.add_all([sample(5, 0, 150, 0, 123), sample(10, 0, 999, 0, 42)])
    await session.commit()
    (result,) = await metrics.get_all_provider_summary(session)
    assert result["latency_samples"] == 0
    assert result["avg_latency_ms"] == result["avg_ttft_ms"] == 0
