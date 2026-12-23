"""v5.0.0 — API keys CRUD: compliance policy fields.

Verifies:
- POST persists ``blocked_companies`` / ``allowed_paths`` / ``debug_echo_enabled``
  and emits a ``compliance_policy_changes`` row.
- PATCH with unknown company ID returns 400.
- PATCH without ``reason`` when ``blocked_companies`` changes returns 422.
- ``invalidate_blocklist_cache`` is invoked after a successful policy edit.
"""

from __future__ import annotations

import secrets
import sys
import types
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

_stub = types.ModuleType("litellm")
_stub.RateLimitError = type("RateLimitError", (Exception,), {})
sys.modules.setdefault("litellm", _stub)
if not hasattr(sys.modules["litellm"], "RateLimitError"):
    sys.modules["litellm"].RateLimitError = type("RateLimitError", (Exception,), {})


from app.api.apikeys import (  # noqa: E402
    KeyCreate,
    KeyUpdate,
    create_key,
    update_key,
)
from app.config import settings  # noqa: E402
from app.models.db import ApiKey, Base, CompliancePolicyChange  # noqa: E402


@pytest.fixture(autouse=True)
def configured_gateway(monkeypatch):
    monkeypatch.setattr(settings, "secret_key", secrets.token_urlsafe(48))


async def _fresh_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return Session


def _admin():
    return types.SimpleNamespace(user_id="u-1", username="admin", role="admin")


# ── POST ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_post_persists_compliance_fields_and_emits_policy_row():
    Session = await _fresh_db()
    async with Session() as db:
        with (
            patch("app.api.apikeys.invalidate_blocklist_cache") as inv,
            patch("app.api.apikeys._push_compliance_sync") as push,
        ):
            push.return_value = None
            body = KeyCreate(
                name="prod-key",
                blocked_companies=["anthropic"],
                allowed_paths=["/v1/chat/completions"],
                debug_echo_enabled=False,
                reason="govt-compliance ban anthropic",
            )
            result = await create_key(body=body, db=db, user=_admin())

    assert result["blocked_companies"] == ["anthropic"]
    assert result["allowed_paths"] == ["/v1/chat/completions"]
    assert result["debug_echo_enabled"] is False
    inv.assert_called_once()

    # Verify the policy-change row was committed.
    async with Session() as db:
        rs = await db.execute(select(CompliancePolicyChange))
        rows = rs.scalars().all()
    assert len(rows) == 1
    assert rows[0].scope == "per_key"
    assert rows[0].reason == "govt-compliance ban anthropic"


@pytest.mark.asyncio
async def test_post_rejects_unknown_company_id():
    Session = await _fresh_db()
    async with Session() as db:
        from fastapi import HTTPException

        body = KeyCreate(
            name="bad-key",
            blocked_companies=["unknown-co"],
            reason="test",
        )
        with pytest.raises(HTTPException) as ex:
            await create_key(body=body, db=db, user=_admin())
    assert ex.value.status_code == 400
    assert "unknown-co" in str(ex.value.detail)


@pytest.mark.asyncio
async def test_post_requires_reason_when_blocked_companies_set():
    Session = await _fresh_db()
    async with Session() as db:
        from fastapi import HTTPException

        body = KeyCreate(
            name="no-reason",
            blocked_companies=["anthropic"],
            # missing reason
        )
        with pytest.raises(HTTPException) as ex:
            await create_key(body=body, db=db, user=_admin())
    assert ex.value.status_code == 422


# ── PATCH ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_patch_emits_policy_change_and_invalidates_cache():
    Session = await _fresh_db()
    # Seed a key with no compliance policy
    async with Session() as db:
        db.add(
            ApiKey(
                id="k-1",
                name="t",
                key_hash="h",
                key_prefix="p",
            )
        )
        await db.commit()

    async with Session() as db:
        with (
            patch("app.api.apikeys.invalidate_blocklist_cache") as inv,
            patch("app.api.apikeys._push_compliance_sync"),
        ):
            body = KeyUpdate(
                blocked_companies=["openai"],
                reason="block openai for sandbox A",
            )
            result = await update_key(
                key_id="k-1",
                body=body,
                db=db,
                user=_admin(),
            )
    assert result["blocked_companies"] == ["openai"]
    inv.assert_called_once_with("k-1")

    async with Session() as db:
        rs = await db.execute(select(CompliancePolicyChange))
        rows = rs.scalars().all()
    assert len(rows) == 1
    assert rows[0].reason == "block openai for sandbox A"
    assert rows[0].target_id == "k-1"


@pytest.mark.asyncio
async def test_patch_requires_reason_when_policy_changes():
    Session = await _fresh_db()
    async with Session() as db:
        db.add(ApiKey(id="k-1", name="t", key_hash="h", key_prefix="p"))
        await db.commit()

    async with Session() as db:
        from fastapi import HTTPException

        body = KeyUpdate(
            blocked_companies=["openai"],
            # missing reason
        )
        with pytest.raises(HTTPException) as ex:
            await update_key(
                key_id="k-1",
                body=body,
                db=db,
                user=_admin(),
            )
    assert ex.value.status_code == 422


@pytest.mark.asyncio
async def test_patch_rejects_unknown_company_id():
    Session = await _fresh_db()
    async with Session() as db:
        db.add(ApiKey(id="k-1", name="t", key_hash="h", key_prefix="p"))
        await db.commit()

    async with Session() as db:
        from fastapi import HTTPException

        body = KeyUpdate(
            blocked_companies=["bogus-co"],
            reason="x",
        )
        with pytest.raises(HTTPException) as ex:
            await update_key(
                key_id="k-1",
                body=body,
                db=db,
                user=_admin(),
            )
    assert ex.value.status_code == 400


@pytest.mark.asyncio
async def test_patch_no_policy_change_skips_audit_row():
    """PATCH that only changes ``name`` does NOT require ``reason`` and does
    NOT emit a CompliancePolicyChange."""
    Session = await _fresh_db()
    async with Session() as db:
        db.add(ApiKey(id="k-1", name="t", key_hash="h", key_prefix="p"))
        await db.commit()

    async with Session() as db:
        body = KeyUpdate(name="new-name")
        result = await update_key(
            key_id="k-1",
            body=body,
            db=db,
            user=_admin(),
        )
    assert result["name"] == "new-name"

    async with Session() as db:
        rs = await db.execute(select(CompliancePolicyChange))
        rows = rs.scalars().all()
    assert rows == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["create", "update", "system", "two-settings", "storage"])
async def test_policy_save_error_leaves_no_change(kind, monkeypatch):
    from sqlalchemy import event

    from app.api.settings_api import put_settings
    from app.config import settings
    from app.models.db import SystemSetting

    companies = "compliance_system_blocked_companies"
    custom = "compliance_custom_companies"
    monkeypatch.setattr(settings, "cluster_enabled", False)
    for name in (companies, custom):
        monkeypatch.setattr(settings, name, "")
    sessions = await _fresh_db()
    calls = 0

    class StorageFailure(Exception):
        """Synthetic write error."""

    def reject(*_):
        nonlocal calls
        calls += 1
        if kind != "two-settings" or calls == 2:
            raise StorageFailure()

    target = SystemSetting if kind == "storage" else CompliancePolicyChange
    try:
        async with sessions() as db:
            db.add(ApiKey(id="seed", name="Seed", key_hash="fixture", key_prefix="test"))
            await db.commit()
        event.listen(target, "before_insert", reject)
        try:
            with pytest.raises(StorageFailure):
                async with sessions() as db:
                    if kind == "create":
                        body = KeyCreate(
                            name="Created", blocked_companies=["openai"], reason="fixture"
                        )
                        await create_key(body, db=db, user=_admin())
                    elif kind == "update":
                        update = KeyUpdate(blocked_companies=["openai"], reason="fixture")
                        await update_key("seed", update, db=db, user=_admin())
                    else:
                        data = {companies: '["openai"]', "reason": "fixture"}
                        if kind == "two-settings":
                            data[custom] = "[]"
                        await put_settings(data, db=db, _user=_admin())
        finally:
            event.remove(target, "before_insert", reject)
        async with sessions() as db:
            assert (await db.scalars(select(CompliancePolicyChange))).all() == []
            assert (await db.scalars(select(SystemSetting))).all() == []
            key = (await db.scalars(select(ApiKey))).one()
            assert key.id == "seed" and not key.blocked_companies
            assert getattr(settings, companies) == "" and getattr(settings, custom) == ""
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["disabled", "empty", "healthy", "unreachable"])
async def test_policy_save_records_only_local_confirmation(mode, monkeypatch):
    import asyncio
    import json
    from unittest.mock import AsyncMock

    from sqlalchemy import event

    from app.api.settings_api import put_settings
    from app.cluster import manager
    from app.config import settings

    companies = "compliance_system_blocked_companies"
    monkeypatch.setattr(settings, companies, "")
    monkeypatch.setattr(settings, "cluster_enabled", mode != "disabled")
    peers = {}
    if mode in ("healthy", "unreachable"):
        peers["fixture"] = manager.PeerNode(
            id="fixture", name="fixture", url="https://127.0.0.1", status=mode
        )
    monkeypatch.setattr(manager, "peers", peers)
    monkeypatch.setattr(manager, "_peers", peers)
    notice = AsyncMock(return_value={"applied_to_peers": [], "pending_peers": []})
    full = AsyncMock()
    monkeypatch.setattr(manager, "push_policy_change_with_quorum", notice)
    monkeypatch.setattr(manager, "push_sync", full)
    sessions = await _fresh_db()
    commits = []
    try:
        async with sessions() as db:
            event.listen(db.sync_session, "after_commit", lambda _: commits.append(1))
            body = KeyCreate(name="Training", allowed_paths=["/v1/messages"], reason="fixture")
            created = await create_key(body, db=db, user=_admin())
            await update_key(
                created["id"],
                KeyUpdate(blocked_companies=["openai"], reason="fixture"),
                db=db,
                user=_admin(),
            )
            await put_settings(
                {companies: '["cohere"]', "reason": "fixture"}, db=db, _user=_admin()
            )
            await asyncio.sleep(0)
            assert len(commits) == 3
            rows = (
                await db.scalars(select(CompliancePolicyChange).order_by(CompliancePolicyChange.id))
            ).all()
            assert [r.target_id for r in rows] == [created["id"], created["id"], None]
            assert all(r.changed_by_user_id == "u-1" and r.reason == "fixture" for r in rows)
            expected = "local_only" if mode == "disabled" else "unverified"
            assert all(r.cluster_sync_status == expected for r in rows)
            assert all(
                json.loads(r.applied_to_peers) == [] and r.pending_peers is None for r in rows
            )
            assert full.await_count == (3 if mode == "healthy" else 0)
            notice.assert_not_called()
    finally:
        await sessions.kw["bind"].dispose()
