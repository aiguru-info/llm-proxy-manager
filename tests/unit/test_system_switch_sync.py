"""Signed, two-database checks for the emergency stop and activity capture."""

import asyncio
import json
import secrets
from collections import deque
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import config_runtime
from app.api import cluster, settings_api
from app.api._compliance_handler import raise_if_llm_emergency_stopped
from app.cluster import manager, sync
from app.config import settings
from app.models import database
from app.models.db import (
    ActivityLog,
    ApiKey,
    Base,
    CompliancePolicyChange,
    SystemSetting,
)
from app.monitoring import activity
from app.monitoring import llm_emergency_stop as stop
from app.monitoring import logging_controls as logs
from app.routing import retry


def restart():
    stop.invalidate_cache()
    logs.invalidate_cache()


@pytest.fixture
async def nodes(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "cluster_enabled", True)
    monkeypatch.setattr(settings, "cluster_node_id", "receiver")
    monkeypatch.setattr(settings, "cluster_sync_secret", secrets.token_hex(32))
    monkeypatch.setattr(activity, "_subscribers", [])
    monkeypatch.setattr(activity, "_ring", deque(maxlen=200))
    monkeypatch.setattr(sync, "_peer_key_costs", {})
    restart()
    engines = [create_async_engine(f"sqlite+aiosqlite:///{tmp_path / name}") for name in ("a", "b")]
    try:
        for engine in engines:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        yield [async_sessionmaker(engine, expire_on_commit=False) for engine in engines]
    finally:
        restart()
        for engine in engines:
            await engine.dispose()


async def receive(sessions, payload, *, signed=True):
    app = FastAPI()
    app.include_router(cluster.router)

    async def session():
        async with sessions() as db:
            yield db

    app.dependency_overrides[cluster.get_db] = session
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://fixture.invalid"
    ) as client:
        return await client.post(
            "/cluster/sync",
            content=json.dumps(payload, sort_keys=True).encode(),
            headers=manager.auth_headers_for(payload) if signed else {},
        )


def switch_rows(stamp, restrictive):
    return [
        {"key": k, "value_type": "bool", "value": str(v).lower(), "updated_at": stamp}
        for k, v in (
            (stop.SETTING_KEY, restrictive),
            (logs.SETTING_KEY, not restrictive),
        )
    ]


async def test_bidirectional_effective_switches_and_audit(nodes, monkeypatch):
    upstream = AsyncMock(return_value="ok")
    monkeypatch.setattr(retry.litellm, "acompletion", upstream)
    queue = activity.subscribe()
    original_ids = set()
    for source, destination, restrictive in ((*nodes, True), (*reversed(nodes), False)):
        async with source() as db:
            changed = await stop.set_llm_stopped(db, restrictive, "operator")
            logging = await logs.set_logging_enabled(db, not restrictive, "operator")
            original_ids.update((changed["audit_id"], logging["audit_id"]))
            payload = await manager._build_sync_payload(db)

        # Model a different process with warm caches and its own session factory.
        restart()
        monkeypatch.setattr(database, "AsyncSessionLocal", destination)
        async with destination() as db:
            assert await stop.is_llm_stopped(db) is not restrictive
            assert await logs.is_logging_enabled(db) is restrictive
        assert (await receive(destination, payload, signed=False)).status_code == 403
        assert (await receive(destination, payload)).status_code == 200
        assert (await receive(destination, payload)).status_code == 200

        async with destination() as db:
            key = ApiKey(
                id=f"fixture-{restrictive}",
                key_hash=secrets.token_hex(24),
                key_prefix="fixture",
                name="fixture",
            )
            db.add(key)
            await db.commit()
            if restrictive:
                with pytest.raises(HTTPException) as exc:
                    await raise_if_llm_emergency_stopped(db, key, endpoint="messages")
                assert exc.value.status_code == 503
                with pytest.raises(stop.LLMEmergencyStopError):
                    await retry.acompletion_with_retry("fixture", [])
                upstream.assert_not_awaited()
            else:
                await raise_if_llm_emergency_stopped(db, key, endpoint="messages")
                assert await retry.acompletion_with_retry("fixture", []) == "ok"
                upstream.assert_awaited_once()
            await activity.log_event(db, "fixture", "fixture")
            assert queue.empty() is restrictive
            assert bool(activity.get_recent()) is not restrictive
            assert bool(await db.scalar(select(ActivityLog.id))) is not restrictive
            changes = (await db.scalars(select(CompliancePolicyChange))).all()
            assert original_ids == {r.policy_change_id for r in changes if r.changed_by_user_id}
            receipts = [r for r in changes if r.changed_by_user_id is None]
            assert len(receipts) == len(original_ids)
            assert all(r.reason.startswith("Peer application of ") for r in receipts)

        restart()
        await destination.kw["bind"].dispose()
        async with destination() as db:
            assert await stop.is_llm_stopped(db) is restrictive
            assert await logs.is_logging_enabled(db) is not restrictive


async def test_stale_and_equal_revisions_cannot_relax_switches(nodes):
    target = nodes[0]
    assert (await receive(target, {"settings": switch_rows(11, False)})).status_code == 200
    for rows in (
        switch_rows(11, False) + switch_rows(11, True),
        switch_rows(11, True) + switch_rows(11, False),
        switch_rows(10, False),
        switch_rows(11, False),
    ):
        assert (await receive(target, {"settings": rows})).status_code == 200
    async with target() as db:
        assert await stop.is_llm_stopped(db)
        assert not await logs.is_logging_enabled(db)
        assert await db.scalar(select(func.count()).select_from(CompliancePolicyChange)) == 4
    assert (await receive(target, {"settings": switch_rows(12, False)})).status_code == 200
    async with target() as db:
        assert not await stop.is_llm_stopped(db)
        assert await logs.is_logging_enabled(db)


@pytest.mark.parametrize(
    "bad",
    [{"value": "yes"}, {"value_type": "str"}, {"updated_at": None}, {"updated_at": -1}],
)
async def test_malformed_switch_is_partial_and_generic_settings_cannot_bypass(nodes, bad):
    target = nodes[0]
    rows = switch_rows(20, True)
    rows[1].update(bad)
    reply = await receive(target, {"settings": rows})
    assert reply.status_code == 503
    assert reply.json()["detail"]["failed_sections"] == ["system_switches"]
    async with target() as db:
        assert await stop.is_llm_stopped(db)
        assert await logs.is_logging_enabled(db)
        for row in rows:
            assert row["key"] not in config_runtime.SCHEMA
            with pytest.raises(HTTPException) as exc:
                await settings_api.put_settings({row["key"]: False}, db=db)
            assert exc.value.status_code == 400


async def test_failed_receipt_rolls_back_only_its_switch_then_retries(nodes, monkeypatch):
    target = nodes[0]
    commit = AsyncSession.commit
    payload = {"settings": switch_rows(15, True)}

    async def reject_first_receipt(db):
        if any(isinstance(r, CompliancePolicyChange) for r in db.new):
            monkeypatch.setattr(AsyncSession, "commit", commit)
            raise RuntimeError("fixture")
        await commit(db)

    monkeypatch.setattr(AsyncSession, "commit", reject_first_receipt)
    reply = await receive(target, payload)
    assert reply.status_code == 503
    async with target() as db:
        assert await db.get(SystemSetting, stop.SETTING_KEY) is None
        assert not await stop.is_llm_stopped(db)
        assert not await logs.is_logging_enabled(db)
        assert await db.scalar(select(func.count()).select_from(CompliancePolicyChange)) == 1
        assert not await db.scalar(select(ActivityLog.id))
    assert (await receive(target, payload)).status_code == 200
    async with target() as db:
        assert await stop.is_llm_stopped(db)
        assert await db.scalar(select(func.count()).select_from(CompliancePolicyChange)) == 2


async def test_overlapping_deliveries_and_local_edits_preserve_latest_version(nodes):
    target = nodes[0]
    newer = 2208988800  # 2040, simulating a peer clock ahead of this node
    replies = await asyncio.gather(
        receive(target, {"settings": switch_rows(newer, True)}),
        receive(target, {"settings": switch_rows(newer - 1, False)}),
    )
    assert all(r.status_code == 200 for r in replies)
    async with target() as db:
        assert await stop.is_llm_stopped(db)
        assert not await logs.is_logging_enabled(db)
        await stop.set_llm_stopped(db, False, "operator")
        await logs.set_logging_enabled(db, True, "operator")
    assert (await receive(target, {"settings": switch_rows(newer, True)})).status_code == 200
    async with target() as db:
        assert not await stop.is_llm_stopped(db)
        assert await logs.is_logging_enabled(db)


async def test_slow_read_cannot_repopulate_invalidated_cache(nodes, monkeypatch):
    target = nodes[0]
    started, resume = asyncio.Event(), asyncio.Event()

    async def delayed(db):
        started.set()
        await resume.wait()
        return False

    async with target() as db:
        with monkeypatch.context() as patch:
            patch.setattr(stop._setting, "_read_from_db", delayed)
            task = asyncio.create_task(stop.is_llm_stopped(db))
            await started.wait()
            assert (await receive(target, {"settings": switch_rows(19, True)})).status_code == 200
            resume.set()
            await task
        assert await stop.is_llm_stopped(db)
