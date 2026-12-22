"""Contention must not authorize a request or expose database details."""

import sqlite3
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import Depends, FastAPI
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.auth.keys import generate_api_key, resolve_api_key_dep, verify_api_key
from app.models.database import get_db
from app.models.db import ApiKey


@pytest.mark.asyncio
@pytest.mark.parametrize("fresh_budget", [False, True])
async def test_locked_key_write_returns_retryable_error(tmp_path, fresh_budget):
    path = tmp_path / "locked.sqlite"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}", connect_args={"timeout": 0.01})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    raw, digest = generate_api_key()
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            await conn.run_sync(ApiKey.__table__.create)
        async with sessions() as db:
            db.add(ApiKey(name="fixture", key_hash=digest, key_prefix=raw[:8]))
            await db.commit()
            if fresh_budget:
                # Prime the buckets so contention is on the request count itself.
                await verify_api_key(db, raw)

        async def get_session():
            async with sessions() as session:
                yield session

        app = FastAPI()
        app.dependency_overrides[get_db] = get_session
        dispatched = []

        @app.get("/fixture")
        async def protected(record=Depends(resolve_api_key_dep())):
            dispatched.append(record.id)
            return {"ok": True}

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            headers = {"x-api-key": raw}
            writer = sqlite3.connect(path)
            try:
                writer.execute("BEGIN IMMEDIATE")
                invalid = await client.get("/fixture", headers={"x-api-key": "unknown"})
                assert invalid.status_code == 401
                response = await client.get("/fixture", headers=headers)
                assert response.status_code == 503
                assert response.headers["retry-after"] == "1"
                assert response.json() == {"detail": "API key verification temporarily unavailable"}
                assert dispatched == []
            finally:
                writer.close()
            assert (await client.get("/fixture", headers=headers)).status_code == 200
            assert len(dispatched) == 1
        async with sessions() as db:
            key = (await db.execute(select(ApiKey))).scalar_one()
            assert key.total_requests == int(fresh_budget) + 1
            assert key.total_cost_usd == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_other_operational_errors_are_not_reclassified():
    db = AsyncMock()
    error = sqlite3.OperationalError("disk I/O error")
    db.execute.side_effect = OperationalError(None, None, error)
    with pytest.raises(OperationalError):
        await verify_api_key(db, "fixture")


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [sqlite3.SQLITE_BUSY_SNAPSHOT, sqlite3.SQLITE_LOCKED])
async def test_locked_session_rolls_back(code):
    from fastapi import HTTPException

    db = AsyncMock()
    error = sqlite3.OperationalError("fixture")
    error.sqlite_errorcode = code
    db.execute.side_effect = OperationalError(None, None, error)
    with pytest.raises(HTTPException) as caught:
        await verify_api_key(db, "fixture")
    assert caught.value.status_code == 503
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()
