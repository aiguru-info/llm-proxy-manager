"""The settings UI and the signed comparison have no need for credentials."""

import asyncio
import json
import secrets
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import config_runtime
from app.api import cluster, settings_api
from app.auth.admin import AdminUser, require_admin
from app.cluster import manager
from app.config import settings
from app.models.db import Base, SystemSetting

PRIVATE = {
    "smtp_pass",
    "sso_client_secret",
    "ai_rate_limiter_internal_api_key",
    "ai_provider_supervisor_internal_api_key",
    "ai_tool_prober_internal_api_key",
    "audit_export_s3_access_key",
    "audit_export_s3_secret_key",
    "integration_passphrase",
}


@pytest.fixture
async def browser(monkeypatch):
    app = FastAPI()
    app.include_router(settings_api.router)
    app.include_router(cluster.router)
    monkeypatch.setattr(settings, "cluster_enabled", True)
    monkeypatch.setattr(settings, "cluster_sync_secret", secrets.token_hex(32))
    monkeypatch.setattr(manager, "peers", {})
    for key in PRIVATE:
        monkeypatch.setattr(settings, key, secrets.token_hex(24))
        monkeypatch.setitem(config_runtime.SCHEMA[key], "default", secrets.token_hex(24))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://example.invalid"
    ) as client:
        yield app, client


async def test_admin_and_signed_views_keep_credentials_private(browser, monkeypatch):
    ordinary = {"user_id": "fixture", "username": "reader", "role": "user"}
    monkeypatch.setattr("app.auth.admin._get_session", AsyncMock(return_value=ordinary))
    app, client = browser
    for path in ("/api/settings", "/api/settings/schema", "/api/settings/cluster-diff"):
        reply = await client.get(path)
        assert reply.status_code == 401
        assert reply.headers["cache-control"] == "private, no-store"
        ordinary_reply = await client.get(path, headers={"Authorization": "Bearer fixture"})
        assert ordinary_reply.status_code == 403
    denied = await client.get("/cluster/settings")
    assert denied.status_code == 403
    assert denied.headers["cache-control"] == "private, no-store"

    app.dependency_overrides[require_admin] = lambda: AdminUser("actor", "operator", "admin")
    current = await client.get("/api/settings")
    schema = await client.get("/api/settings/schema")
    signed = await client.get(
        "/cluster/settings",
        headers={"X-Cluster-Node": "peer", "X-Cluster-Sig": manager.sign_payload(b"peer")},
    )
    for reply in (current, schema, signed):
        assert reply.status_code == 200
        assert reply.headers["cache-control"] == "private, no-store"
        assert all(getattr(settings, k) not in reply.text for k in PRIVATE)
        assert all(config_runtime.SCHEMA[k]["default"] not in reply.text for k in PRIVATE)
    assert all(current.json()[k] == settings_api._MASK for k in PRIVATE)
    fields = {field["key"]: field for field in schema.json()}
    assert all(fields[k]["secret"] and fields[k]["default"] is None for k in PRIVATE)
    assert PRIVATE.isdisjoint(signed.json()["settings"])
    assert signed.json()["settings"]["smtp_port"] == settings.smtp_port


@pytest.mark.parametrize("mode", ["match", "different", "missing", "failed", "unreachable", "none"])
async def test_comparison_filters_legacy_replies_and_reports_failures(browser, monkeypatch, mode):
    app, client = browser
    app.dependency_overrides[require_admin] = lambda: AdminUser("actor", "operator", "admin")
    marker = secrets.token_hex(24)
    remote = {k: getattr(settings, k, meta["default"]) for k, meta in config_runtime.SCHEMA.items()}
    remote.update(dict.fromkeys(PRIVATE | {"unrecognized"}, marker))
    if mode == "different":
        remote["smtp_port"] += 1
    if mode == "missing":
        remote["smtp_port"] = {"field": marker}
    if mode != "none":
        status = "unreachable" if mode == "unreachable" else "healthy"
        manager.peers["p"] = manager.PeerNode("p", "p", "https://peer.invalid", status=status)

    def respond(request):
        assert mode != "unreachable"
        if mode == "failed":
            raise RuntimeError(marker)
        return httpx.Response(200, json={"settings": remote})

    def mock_client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    monkeypatch.setattr(settings_api, "httpx", SimpleNamespace(AsyncClient=mock_client))
    reply = await client.get("/api/settings/cluster-diff")
    assert reply.status_code == 200
    assert reply.headers["cache-control"] == "private, no-store"
    assert marker not in reply.text
    assert all(k not in reply.text and getattr(settings, k) not in reply.text for k in PRIVATE)
    data = reply.json()
    assert data["all_synced"] is (mode == "match")
    assert data["comparison_complete"] is (mode in {"match", "different"})
    if mode == "different":
        assert data["peers"][0]["diffs"] == ["smtp_port"]


async def test_mask_preserves_credentials_and_explicit_updates_still_sync(browser, monkeypatch):
    monkeypatch.setattr(settings, "cluster_enabled", False)
    monkeypatch.setattr(settings, "smtp_port", 2525)
    engine = create_async_engine("sqlite+aiosqlite://")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions() as db:
            unchanged = dict.fromkeys(PRIVATE, settings_api._MASK)
            assert await settings_api.put_settings(unchanged, db=db) == {"saved": []}
            edited = await settings_api.put_settings({**unchanged, "smtp_port": 2526}, db=db)
            assert edited["saved"] == ["smtp_port"]
            assert (await db.scalars(select(SystemSetting.key))).all() == ["smtp_port"]
            replacements = {key: secrets.token_hex(24) for key in PRIVATE}
            await settings_api.put_settings(replacements.copy(), db=db)
            transfer = await manager._build_sync_payload(db)
            rows = {r["key"]: r["value"] for r in transfer["settings"]}
            assert all(rows[k] == value for k, value in replacements.items())
        async with sessions() as db:
            for key in PRIVATE:
                setattr(settings, key, "")
            await config_runtime.load(db)
            assert all(getattr(settings, k) == value for k, value in replacements.items())
            assert await settings_api.put_settings(unchanged, db=db) == {"saved": []}
            masked = await manager._build_sync_payload(db)
            assert masked["settings"] == transfer["settings"]
            await settings_api.put_settings({"smtp_pass": "", "sso_client_secret": None}, db=db)
            cleared = await manager._build_sync_payload(db)
            assert settings.smtp_pass is None and settings.sso_client_secret is None
            assert (await db.get(SystemSetting, "smtp_pass")).value == ""
    finally:
        await engine.dispose()

    # A signed functional transfer must still install the actual saved values.
    app, client = browser
    settings.cluster_enabled = True
    peer = create_async_engine("sqlite+aiosqlite://")
    try:
        async with peer.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        receiver = async_sessionmaker(peer, expire_on_commit=False)

        async def deliver(snapshot):
            payload = {"settings": snapshot["settings"]}
            reply = await client.post(
                "/cluster/sync",
                content=json.dumps(payload, sort_keys=True).encode(),
                headers=manager.auth_headers_for(payload),
            )
            assert reply.status_code == 200
            assert all(value not in reply.text for value in replacements.values())

        async with receiver() as db:
            app.dependency_overrides[cluster.get_db] = lambda: db
            await deliver(transfer)
            await deliver(masked)
            applied = {r.key: r.value for r in await db.scalars(select(SystemSetting))}
            assert all(applied[k] == value for k, value in replacements.items())
            assert settings.smtp_pass and settings.sso_client_secret
            await deliver(cleared)
            assert settings.smtp_pass is None and settings.sso_client_secret is None
        app.dependency_overrides[require_admin] = lambda: AdminUser("actor", "operator", "admin")
        async with receiver() as db:
            app.dependency_overrides[cluster.get_db] = lambda: db
            for key in ("smtp_pass", "sso_client_secret"):
                setattr(settings, key, replacements[key])
            await config_runtime.load(db)
            assert settings.smtp_pass is None and settings.sso_client_secret is None
            await deliver(transfer)  # A delayed older replacement cannot undo an explicit clear.
            for key in ("smtp_pass", "sso_client_secret"):
                assert (await db.get(SystemSetting, key)).value == ""
                assert getattr(settings, key) is None
            view = await client.get("/api/settings")
            assert view.json()["smtp_pass"] is None and view.json()["sso_client_secret"] is None
            assert view.json()["integration_passphrase"] == settings_api._MASK
            assert all(value not in view.text for value in replacements.values())
    finally:
        await peer.dispose()


@pytest.mark.parametrize("change", ["add", "remove", "url", "transport"])
async def test_membership_change_during_comparison_requires_refresh(browser, monkeypatch, change):
    app, client = browser
    app.dependency_overrides[require_admin] = lambda: AdminUser("actor", "operator", "admin")
    for key in ("first", "second"):
        manager.peers[key] = manager.PeerNode(key, key, f"https://{key}.invalid", status="healthy")
    started = asyncio.Event()
    resume = asyncio.Event()
    queried = []

    async def respond(request):
        queried.append(request.url.host)
        started.set()
        await resume.wait()
        return httpx.Response(200, json={"settings": config_runtime.comparable_settings()})

    def mock_client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    monkeypatch.setattr(settings_api, "httpx", SimpleNamespace(AsyncClient=mock_client))
    comparison = asyncio.create_task(client.get("/api/settings/cluster-diff"))
    await asyncio.wait_for(started.wait(), timeout=2)
    if change == "add":
        manager.peers["new"] = manager.PeerNode("new", "new", "https://new.invalid")
    elif change == "remove":
        manager.peers.pop("second")
    elif change == "url":
        manager.peers["first"].url = "https://replacement.invalid"
    else:
        manager.peers["first"].legacy_transport_url = manager.peers["first"].url
    resume.set()
    response = await comparison
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert response.json()["comparison_complete"] is False
    assert response.json()["all_synced"] is False
    assert response.json()["peers"] == []
    assert queried == ["first.invalid"]
    # A new comparison against the updated, stable peer set can confirm the match.
    fresh = await client.get("/api/settings/cluster-diff")
    assert fresh.json()["comparison_complete"] and fresh.json()["all_synced"]
