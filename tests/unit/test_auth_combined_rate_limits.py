"""Exercise tier and key limits together through the actual verification transaction."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.auth import rate_limit_state as limits
from app.auth.keys import generate_api_key, verify_api_key
from app.models.db import ApiKey


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tier,override,nodes,accepted",
    [
        ("free", 1, 1, 1),
        ("free", 4, 1, 4),
        ("free", 4, 2, 2),
        ("free", 20, 1, 20),
        ("free", 100, 1, 20),
        ("free", None, 1, 20),
        ("unlimited", 3, 1, 3),
        (None, 2, 1, 2),
    ],
)
async def test_effective_rpm_counts_once(monkeypatch, tier, override, nodes, accepted):
    monkeypatch.setattr(limits, "active_node_count", lambda: nodes)
    monkeypatch.setattr(limits, "_rpm_windows", {})
    monkeypatch.setattr(limits, "_rpd_buckets", {})
    clock = SimpleNamespace(time=lambda: 1000.0, monotonic=lambda: 100.0)
    monkeypatch.setattr(limits, "time", clock)

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    raw, digest = generate_api_key()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(ApiKey.__table__.create)
        async with sessions() as db:
            key = ApiKey(
                name="rate-test",
                key_hash=digest,
                key_prefix=raw[:8],
                rate_limit_tier=tier,
                rate_limit_rpm=override,
            )
            db.add(key)
            await db.commit()
            key_id = key.id

        for _ in range(accepted):
            async with sessions() as db:
                assert (await verify_api_key(db, raw)).id == key_id
        async with sessions() as db:
            with pytest.raises(HTTPException) as caught:
                await verify_api_key(db, raw)
        assert caught.value.status_code == 429
        assert caught.value.headers["Retry-After"] == "60"

        assert len(limits._rpm_windows[key_id]) == accepted
        if tier == "free":
            assert limits._rpd_buckets[key_id][1] == accepted
        else:
            assert key_id not in limits._rpd_buckets
        async with sessions() as db:
            assert await db.scalar(select(ApiKey.total_requests)) == accepted

        clock.monotonic = lambda: 161.0
        async with sessions() as db:
            assert (await verify_api_key(db, raw)).id == key_id
        assert len(limits._rpm_windows[key_id]) == 1
    finally:
        await engine.dispose()
