"""Retry behavior for Run creation in a disposable gateway database."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import runs
from app.models.db import Run, RunEvent, RunIdempotency, RunMessage
from app.runs import idempotency, worker

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def gateway(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'retries.db'}")
    tables = [m.__table__ for m in (Run, RunMessage, RunEvent, RunIdempotency)]
    async with engine.begin() as conn:
        await conn.run_sync(Run.metadata.create_all, tables=tables)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    starts = []
    monkeypatch.setattr(worker, "spawn", starts.append)
    monkeypatch.setattr(idempotency, "_GLOBAL_CACHE", idempotency._IdempotencyCache())
    try:
        yield sessions, starts
    finally:
        await engine.dispose()


async def post(db, owner="first", token="again"):
    body = {
        "deadline_ts": time.time() + 60,
        "idempotency_key": token,
        "max_turns": 500,
        "messages": [{"role": "user", "content": "example"}],
    }
    req = SimpleNamespace(json=AsyncMock(return_value=body))
    response = await runs.create_run(req, db, SimpleNamespace(id=owner))
    return json.loads(response.body)


@pytest.mark.parametrize("prior", ["new", "expired", "missing"])
async def test_concurrent_retries_share_one_new_run(gateway, prior):
    sessions, starts = gateway
    if prior != "new":
        async with sessions() as db:
            stamp = time.time() - (idempotency.TTL_SEC if prior == "expired" else 0)
            if prior == "expired":
                original = await post(db)
                old_id = original["run_id"]
                starts.clear()
                idempotency.clear()
                await db.execute(update(RunIdempotency).values(created_at=stamp))
            else:
                old_id = "missing"
                db.add(
                    RunIdempotency(
                        api_key_id="first", idempotency_key="again", run_id=old_id, created_at=stamp
                    )
                )
            await db.commit()
    ready = asyncio.Barrier(6)

    async def submit():
        async with sessions() as db:
            await ready.wait()
            return await post(db)

    results = await asyncio.gather(*(submit() for _ in range(6)))
    assert len(starts) == 1
    assert {r["run_id"] for r in results} == {starts[0]}
    assert sum(r.get("idempotent", False) for r in results) == 5
    async with sessions() as db:
        for model in (RunMessage, RunEvent):
            count = select(func.count()).select_from(model).where(model.run_id == starts[0])
            assert await db.scalar(count) == 1
        if prior != "new":
            assert starts[0] != old_id
        if prior == "expired":
            assert await db.get(Run, old_id) is not None


async def test_restart_and_different_key(gateway):
    sessions, starts = gateway
    async with sessions() as db:
        first = await post(db)
        other = await post(db, "second")
        assert first["run_id"] != other["run_id"]
    idempotency.clear()
    async with sessions() as db:
        for owner, expected in (("first", first), ("second", other)):
            assert await post(db, owner) == {**expected, "idempotent": True}
    assert len(starts) == 2


async def test_commit_failure_leaves_no_claim(gateway, monkeypatch):
    sessions, starts = gateway
    async with sessions() as db:
        monkeypatch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("write failed")))
        with pytest.raises(RuntimeError, match="write failed"):
            await post(db)
    assert idempotency.size() == 0 and not starts
    async with sessions() as db:
        for model in (Run, RunIdempotency, RunMessage, RunEvent):
            assert await db.scalar(select(func.count()).select_from(model)) == 0
        assert "idempotent" not in await post(db)
    assert len(starts) == 1


async def test_no_token_still_creates_distinct_runs(gateway):
    sessions, starts = gateway
    async with sessions() as db:
        for _ in range(2):
            assert "idempotent" not in await post(db, token=None)
    assert len(set(starts)) == 2
    assert idempotency.size() == 0
