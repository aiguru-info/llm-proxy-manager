"""A key must enforce the same tool restrictions after peer delivery."""

from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.admin_mcp_policy import McpPolicyPutBody, clear_mcp_policy, put_mcp_policy
from app.auth.admin import AdminUser
from app.auth.keys import generate_api_key, verify_api_key
from app.capability_scout.accept_handler import _append_to_allow_list
from app.cluster import manager, sync
from app.mcp_server.policy import check_token_budget, is_tool_allowed_for_key
from app.models.db import ApiKey, Base

ADMIN = AdminUser(user_id="fixture", username="fixture", role="admin")


@pytest.fixture
async def nodes(isolated_sessions, monkeypatch):
    monkeypatch.setattr(sync, "_peer_key_costs", {})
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
