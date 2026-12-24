"""Peer spend follows the source's key read, independently of policy revisions."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.auth.keys import generate_api_key, verify_api_key
from app.cluster import manager, sync
from app.models.db import ApiKey, Provider


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setattr(sync, "_peer_key_costs", {})
    monkeypatch.setattr(sync, "_peer_cost_snapshot_at", {})
    raw, digest = generate_api_key()
    return raw, {
        "id": "key",
        "name": "fixture",
        "key_prefix": raw[:8],
        "key_hash": digest,
        "spending_cap_usd": 1,
        "total_cost_usd": 0,
        "last_user_edit_at": 1,
    }


async def deliver(sessions, rows, **metadata):
    async with sessions() as db:
        await sync.apply_sync(db, {"source_node": "peer", "api_keys": rows, **metadata})


async def check_cap(sessions, raw):
    async with sessions() as db:
        with pytest.raises(HTTPException) as exc:
            await verify_api_key(db, raw)
    assert exc.value.status_code == 429


async def test_charge_repeat_older_policy_and_newer_correction(isolated_sessions, key):
    raw, row = key
    await deliver(isolated_sessions, [row], timestamp=1)
    charged = dict(row, total_cost_usd=1)
    await deliver(isolated_sessions, [charged, charged], timestamp=2)
    await check_cap(isolated_sessions, raw)
    await deliver(isolated_sessions, [charged], timestamp=3)
    await check_cap(isolated_sessions, raw)
    # A delayed pre-charge delivery or an older client cannot reopen the cap.
    for meta in ({"timestamp": 1}, {"timestamp": 3}, {}):
        await deliver(isolated_sessions, [row], **meta)
        assert sync.get_peer_total_cost("key") == 1
    # A fresh spend report can come from a peer behind on policy edits.
    older = dict(charged, total_cost_usd=2, last_user_edit_at=0.5, spending_cap_usd=None)
    await deliver(isolated_sessions, [older], timestamp=4)
    assert sync.get_peer_total_cost("key") == 2
    await check_cap(isolated_sessions, raw)
    # Do not pin a historic maximum after a later accounting correction.
    await deliver(isolated_sessions, [row], timestamp=5)
    await deliver(isolated_sessions, [older], timestamp=4)
    assert sync.get_peer_total_cost("key") == 0
    async with isolated_sessions() as db:
        assert (await verify_api_key(db, raw)).id == "key"


async def test_different_local_identity_and_sparse_updates(isolated_sessions, key):
    raw, row = key
    async with isolated_sessions.begin() as db:
        db.add(ApiKey(**dict(row, id="local")))
    await deliver(isolated_sessions, [dict(row, total_cost_usd=1)], timestamp=1)
    assert sync.get_peer_total_cost("local") == 1
    assert sync.get_peer_total_cost("key") == 0
    await deliver(isolated_sessions, [{"key_hash": row["key_hash"]}], timestamp=4)
    async with isolated_sessions() as db:
        await sync.apply_sync(db, {"source_node": "peer", "timestamp": 5, "users": []})
    await check_cap(isolated_sessions, raw)
    await deliver(isolated_sessions, [dict(row, total_cost_usd=2)], timestamp=2)
    assert sync.get_peer_total_cost("local") == 2


async def test_sparse_removal_keeps_other_charges_and_late_delivery_cannot_restore(
    isolated_sessions, key
):
    raw, row = key
    other, digest = generate_api_key()
    second = dict(row, id="other", key_hash=digest, key_prefix=other[:8], total_cost_usd=1)
    full = [dict(row, total_cost_usd=1), second]
    await deliver(isolated_sessions, full, timestamp=1)
    removal = {"key_hash": digest, "deleted_at": "2026-01-02T12:00:00"}
    await deliver(isolated_sessions, [removal], timestamp=2)
    await check_cap(isolated_sessions, raw)
    await deliver(isolated_sessions, full, timestamp=3)
    assert sync.get_peer_total_cost("other") == 0
    async with isolated_sessions() as db:
        with pytest.raises(HTTPException) as exc:
            await verify_api_key(db, other)
        assert exc.value.status_code == 401


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1, True])
async def test_invalid_times_and_totals_do_not_replace_snapshot(isolated_sessions, key, bad):
    raw, row = key
    await deliver(isolated_sessions, [dict(row, total_cost_usd=1)], timestamp=1)
    with pytest.raises(sync.PartialSyncError, match="api_keys"):
        await deliver(isolated_sessions, [row], timestamp=bad)
    with pytest.raises(sync.PartialSyncError, match="api_keys"):
        await deliver(isolated_sessions, [dict(row, total_cost_usd=bad)], timestamp=3)
    await check_cap(isolated_sessions, raw)
    await deliver(isolated_sessions, [row], timestamp=2)
    assert sync.get_peer_total_cost("key") == 0


async def test_failed_key_commit_is_retryable(isolated_sessions, key):
    raw, row = key
    await deliver(isolated_sessions, [dict(row, total_cost_usd=1)], timestamp=1)
    async with isolated_sessions() as db:
        commit = db.commit

        async def fail_key_update():
            if any(isinstance(item, ApiKey) for item in db.dirty):
                raise RuntimeError("fixture")
            await commit()

        db.commit = fail_key_update
        changed = dict(row, last_user_edit_at=2)
        with pytest.raises(sync.PartialSyncError, match="api_keys"):
            message = {"source_node": "peer", "timestamp": 2, "api_keys": [changed]}
            await sync.apply_sync(db, message)
    await check_cap(isolated_sessions, raw)
    await deliver(isolated_sessions, [changed], timestamp=2)
    assert sync.get_peer_total_cost("key") == 0


async def test_sender_dates_the_key_read_before_other_sections(isolated_sessions, monkeypatch):
    now = 1
    monkeypatch.setattr(manager, "time", SimpleNamespace(time=lambda: now))
    async with isolated_sessions() as db:
        execute = db.execute

        async def observe(statement, *args, **kwargs):
            nonlocal now
            entity = statement.column_descriptions[0].get("entity")
            if entity is ApiKey:
                now = 2
            elif entity is Provider:
                now = 3
            return await execute(statement, *args, **kwargs)

        db.execute = observe
        snapshot = await manager._build_sync_payload(db)
        assert now == 3
        assert snapshot["timestamp"] == 2
