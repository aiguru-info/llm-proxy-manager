"""Exercise tier concurrency through the gateway's actual HTTP middleware stack."""

import asyncio

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.auth import rate_limit_state as limits
from app.auth.keys import generate_api_key, verify_api_key
from app.main import app
from app.models.db import ApiKey


@pytest.fixture
async def service(monkeypatch):
    monkeypatch.setattr(limits, "active_node_count", lambda: 1)
    monkeypatch.setattr(limits, "_burst_counters", {})
    monkeypatch.setattr(limits, "_rpm_windows", {})
    monkeypatch.setattr(limits, "_rpd_buckets", {})
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(ApiKey.__table__.create)
    credentials = {}
    async with sessions() as db:
        for name in ("first", "second", "unlimited"):
            raw, digest = generate_api_key()
            credentials[name] = raw
            db.add(
                ApiKey(
                    id=name,
                    name=name,
                    key_hash=digest,
                    key_prefix=raw[:8],
                    rate_limit_tier="unlimited" if name == "unlimited" else "free",
                )
            )
        await db.commit()
    test_app = FastAPI(middleware=list(app.user_middleware))
    busy = [asyncio.Event(), asyncio.Event()]
    release = asyncio.Event()

    @test_app.get("/fixture/{name}/{mode}")
    async def request(name: str, mode: str):
        async with sessions() as db:
            await verify_api_key(db, credentials[name])
        if mode == "error":
            raise ValueError("fixture")
        if mode == "normal":
            return {"ok": True}

        async def chunks():
            yield b"first"
            busy[int(mode)].set()
            await release.wait()
            yield b"last"

        return StreamingResponse(chunks())

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=test_app), base_url="http://test"
        ) as client:
            yield client, sessions, busy, release
    finally:
        release.set()
        await engine.dispose()


@pytest.mark.asyncio
async def test_third_overlapping_request_rejected_until_stream_finishes(service):
    client, sessions, busy, release = service
    tasks = []
    try:
        for index, event in enumerate(busy):
            tasks.append(asyncio.create_task(client.get(f"/fixture/first/{index}")))
            await asyncio.wait_for(event.wait(), 3)
        refused = await client.get("/fixture/first/normal")
        assert refused.status_code == 429
        assert refused.headers["retry-after"] == "5"
        assert (await client.get("/fixture/second/normal")).status_code == 200
        assert len(limits._rpm_windows["first"]) == 2
        assert limits._rpd_buckets["first"][1] == 2
        async with sessions() as db:
            assert await db.scalar(select(ApiKey.total_requests).where(ApiKey.id == "first")) == 2
    finally:
        release.set()
        replies = await asyncio.gather(*tasks)
    assert [reply.content for reply in replies] == [b"firstlast", b"firstlast"]
    assert (await client.get("/fixture/first/normal")).status_code == 200
    assert not limits._burst_counters


@pytest.mark.asyncio
async def test_abort_error_and_unlimited_traffic_release_slots(service):
    client, _, busy, release = service
    task = asyncio.create_task(client.get("/fixture/first/0"))
    try:
        await asyncio.wait_for(busy[0].wait(), 3)
        assert limits._burst_counters == {"first": 1}
        assert (await client.get("/fixture/unlimited/normal")).status_code == 200
        assert limits._burst_counters == {"first": 1}
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        release.set()
    assert not limits._burst_counters
    with pytest.raises(ValueError, match="fixture"):
        await client.get("/fixture/first/error")
    assert not limits._burst_counters
    assert (await client.get("/fixture/first/normal")).status_code == 200


@pytest.mark.asyncio
async def test_slot_released_after_last_send_and_not_reopened_by_child(monkeypatch):
    monkeypatch.setattr(limits, "_burst_counters", {})
    done = asyncio.Event()

    async def later():
        await done.wait()
        limits.reserve_burst("one", 1)
        assert not limits._burst_counters

    async def endpoint(scope, receive, send):
        limits.reserve_burst("one", 1)
        limits.reserve_burst("one", 1)
        assert limits._burst_counters == {"one": 1}
        child = asyncio.create_task(later())
        try:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"a", "more_body": True})
            assert limits._burst_counters == {"one": 1}
            await send({"type": "http.response.body", "body": b"b"})
            assert not limits._burst_counters
        finally:
            done.set()
            await child

    async def transmit(message):
        assert limits._burst_counters == {"one": 1}

    await limits.KeyConcurrencyScope(endpoint)({"type": "http"}, None, transmit)
    assert not limits._burst_counters


@pytest.mark.asyncio
async def test_send_failure_releases_all_keys(monkeypatch):
    monkeypatch.setattr(limits, "_burst_counters", {})

    async def endpoint(scope, receive, send):
        limits.reserve_burst("one", 1)
        limits.reserve_burst("two", 2)
        await send({"type": "http.response.body", "body": b""})

    async def disconnect(message):
        assert limits._burst_counters == {"one": 1, "two": 1}
        raise OSError("disconnected")

    with pytest.raises(OSError, match="disconnected"):
        await limits.KeyConcurrencyScope(endpoint)({"type": "http"}, None, disconnect)
    assert not limits._burst_counters
    limits.reserve_burst("one", 1)
    assert not limits._burst_counters
