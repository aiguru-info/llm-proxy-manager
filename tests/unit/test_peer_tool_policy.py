"""A key must enforce the same tool restrictions after peer delivery."""

import json
import secrets
from types import SimpleNamespace

import pytest
from sqlalchemy import JSON, func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.admin_mcp_policy import (
    McpPolicyPutBody,
    clear_mcp_policy,
    get_mcp_policy,
    put_mcp_policy,
)
from app.auth.admin import AdminUser
from app.auth.keys import generate_api_key, verify_api_key
from app.capability_scout.accept_handler import _append_to_allow_list
from app.cluster import manager, sync
from app.config import settings
from app.integration.chat import _provision_api_key
from app.mcp_server.policy import check_token_budget, is_tool_allowed_for_key
from app.models.db import ApiKey, Base

ADMIN = AdminUser(user_id="fixture", username="fixture", role="admin")


@pytest.fixture
async def nodes(isolated_sessions, monkeypatch):
    monkeypatch.setattr(sync, "_peer_key_costs", {})
    monkeypatch.setattr(sync, "_peer_cost_snapshot_at", {})
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        raw, digest = generate_api_key()
        async with isolated_sessions.begin() as db:
            db.add(ApiKey(id="key", name="fixture", key_hash=digest, key_prefix=raw[:8]))
        yield isolated_sessions, async_sessionmaker(engine, expire_on_commit=False), raw
    finally:
        await engine.dispose()


async def deliver(receiver, raw, payload):
    async with receiver() as db:
        await sync.apply_sync(db, payload)
    async with receiver() as db:
        return await verify_api_key(db, raw)


@pytest.mark.parametrize("allowed", [None, [], ["read_*"]])
async def test_integration_key_policy_is_stored_once_and_delivered(nodes, monkeypatch, allowed):
    sender, receiver, _ = nodes
    monkeypatch.setattr(settings, "secret_key", secrets.token_urlsafe(32))
    async with sender() as db:
        issued = await _provision_api_key(
            db, project_name="fixture", tool_input={"mcp_tools_allow": allowed}
        )
        key_id = issued["key_id"]
        stored = await db.scalar(
            text("SELECT mcp_tools_allow FROM api_keys WHERE id=:id"), {"id": key_id}
        )
        assert json.loads(stored) == allowed
        row = await db.get(ApiKey, key_id)
        row.total_cost_usd = 0.125
        await db.commit()
        body = await manager._build_sync_payload(db)
        body["source_node"] = "fixture"
    for _ in range(2):
        await deliver(receiver, issued["api_key"], body)
    assert sync.get_peer_total_cost(key_id) == 0.125
    for database in (sender, receiver):
        async with database() as db:
            policy = await get_mcp_policy(key_id, db, ADMIN)
            record = await verify_api_key(db, issued["api_key"])
            assert policy.mcp_tools_allow == record.mcp_tools_allow == allowed
            assert is_tool_allowed_for_key("read_public", record.mcp_tools_allow, None) == (
                allowed != []
            )
            assert is_tool_allowed_for_key("write", record.mcp_tools_allow, None) == (
                allowed is None
            )


@pytest.mark.parametrize("allowed", [[], ["read_*"]])
async def test_older_integration_lists_survive_reads_and_mixed_sync(nodes, allowed):
    sender, receiver, raw = nodes
    encoded = json.dumps(allowed)
    stored = json.dumps(encoded)
    async with sender.begin() as db:
        await db.execute(
            text("UPDATE api_keys SET mcp_tools_allow=:value WHERE id='key'"),
            {"value": stored},
        )
    async with sender() as db:
        # Backup projections must see the original JSON value, even after a
        # policy read. Only policy consumers should decode the legacy list.
        column = ApiKey.__table__.c.mcp_tools_allow
        assert isinstance(column.type, JSON)
        assert (await get_mcp_policy("key", db, ADMIN)).mcp_tools_allow == allowed
        assert await db.scalar(select(column)) == encoded
        body = await manager._build_sync_payload(db)
        assert body["api_keys"][0]["mcp_tools_allow"] == allowed
        await db.commit()
        assert await db.scalar(text("SELECT mcp_tools_allow FROM api_keys")) == stored
    incoming = body["api_keys"][0]
    incoming["mcp_tools_allow"] = encoded
    assert (await deliver(receiver, raw, body)).mcp_tools_allow == allowed
    assert incoming["mcp_tools_allow"] == encoded
    incoming["last_user_edit_at"] = 1
    incoming["mcp_tools_allow"] = "[]"
    assert (await deliver(receiver, raw, body)).mcp_tools_allow == []
    for invalid in ("null", "{}", "[1]", stored, "invalid"):
        incoming.update(last_user_edit_at=2, mcp_tools_allow=invalid)
        with pytest.raises(sync.PartialSyncError):
            await deliver(receiver, raw, body)
        async with receiver() as db:
            assert (await db.get(ApiKey, "key")).mcp_tools_allow == []


@pytest.mark.parametrize("allowed", [[], ["read_*"]])
async def test_extend_legacy_tool_list_as_names(nodes, allowed):
    sender, _, _ = nodes
    async with sender.begin() as db:
        key = await db.get(ApiKey, "key")
        key.mcp_tools_allow = json.dumps(allowed)
    async with sender() as db:
        before, after = await _append_to_allow_list(db, "key", ["list_public"])
        assert before == allowed
        assert after == [*allowed, "list_public"]
    async with sender() as db:
        assert (await db.get(ApiKey, "key")).mcp_tools_allow == after


async def test_unsupported_legacy_value_is_not_extended(nodes):
    sender, _, _ = nodes
    async with sender.begin() as db:
        key = await db.get(ApiKey, "key")
        key.mcp_tools_allow = "invalid"
    async with sender() as db:
        with pytest.raises(ValueError, match="invalid tool list"):
            await _append_to_allow_list(db, "key", ["list_public"])
    async with sender() as db:
        assert (await db.get(ApiKey, "key")).mcp_tools_allow == "invalid"


@pytest.mark.parametrize("invalid", ["[]", {}, ["read_*", 0]])
async def test_invalid_tool_request_never_creates_an_unrestricted_key(
    isolated_sessions, monkeypatch, invalid
):
    monkeypatch.setattr(settings, "secret_key", secrets.token_urlsafe(32))
    async with isolated_sessions() as db:
        with pytest.raises(ValueError, match="Tool permissions"):
            await _provision_api_key(
                db, project_name="fixture", tool_input={"mcp_tools_allow": invalid}
            )
        assert await db.scalar(select(func.count()).select_from(ApiKey)) == 0


async def test_insert_edit_repeat_save_and_explicit_clear(nodes):
    sender, receiver, raw = nodes
    body = McpPolicyPutBody(
        mcp_tools_allow=["read_*"], mcp_tools_deny=["read_private"], mcp_schema_token_budget=0
    )
    async with sender() as db:
        await put_mcp_policy("key", body, db, ADMIN)
        initial = await manager._build_sync_payload(db)
        await put_mcp_policy("key", body, db, ADMIN)
        repeated = await manager._build_sync_payload(db)
        first_edit = initial["api_keys"][0]["last_user_edit_at"]
        assert repeated["api_keys"][0]["last_user_edit_at"] > first_edit
        await put_mcp_policy("key", McpPolicyPutBody(mcp_tools_allow=[]), db, ADMIN)
        restricted = await manager._build_sync_payload(db)
        await clear_mcp_policy("key", db, ADMIN)
        cleared = await manager._build_sync_payload(db)

    key = await deliver(receiver, raw, initial)
    assert is_tool_allowed_for_key("read_public", key.mcp_tools_allow, key.mcp_tools_deny)
    assert not is_tool_allowed_for_key("read_private", key.mcp_tools_allow, key.mcp_tools_deny)
    assert not is_tool_allowed_for_key("write", key.mcp_tools_allow, key.mcp_tools_deny)
    tools = [SimpleNamespace(inputSchema={"type": "object"})]
    assert not check_token_budget(tools, key.mcp_schema_token_budget)[0]
    for snapshot in (restricted, restricted, repeated):
        key = await deliver(receiver, raw, snapshot)
        assert key.mcp_tools_allow == []
        assert key.mcp_tools_deny is None
    for snapshot in (cleared, restricted):
        key = await deliver(receiver, raw, snapshot)
        assert key.mcp_tools_allow is None
        assert key.mcp_schema_token_budget is None


async def test_missing_old_fields_and_unordered_edits_keep_local_decision(nodes):
    sender, receiver, raw = nodes
    async with sender() as db:
        row = await db.get(ApiKey, "key")
        row.mcp_tools_allow = []
        await db.commit()
        payload = await manager._build_sync_payload(db)
    await deliver(receiver, raw, payload)
    incoming = payload["api_keys"][0]
    incoming["mcp_tools_allow"] = None
    assert (await deliver(receiver, raw, payload)).mcp_tools_allow == []
    del incoming["mcp_tools_allow"]
    incoming["last_user_edit_at"] = 1
    assert (await deliver(receiver, raw, payload)).mcp_tools_allow == []
    incoming["mcp_tools_allow"] = None
    assert (await deliver(receiver, raw, payload)).mcp_tools_allow == []
    incoming.update(last_user_edit_at=2, mcp_tools_allow="invalid")
    with pytest.raises(sync.PartialSyncError):
        await deliver(receiver, raw, payload)
    async with receiver() as db:
        assert (await db.get(ApiKey, "key")).mcp_tools_allow == []


async def test_adoption_updates_policy_once(nodes):
    sender, receiver, raw = nodes
    async with sender() as db:
        await deliver(receiver, raw, await manager._build_sync_payload(db))
        await _append_to_allow_list(db, "key", ["read_public"])
        row = await db.get(ApiKey, "key")
        first = row.last_user_edit_at
        assert first is not None
        await _append_to_allow_list(db, "key", ["read_public"])
        assert row.last_user_edit_at == first
        snapshot = await manager._build_sync_payload(db)
    key = await deliver(receiver, raw, snapshot)
    assert key.mcp_tools_allow == ["read_public"]
