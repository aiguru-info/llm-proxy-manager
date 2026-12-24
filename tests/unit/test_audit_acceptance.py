"""Offline acceptance checks for dashboard changes, key policy and operator alerts."""

import secrets

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import cluster, users
from app.auth import admin
from app.auth.keys import generate_api_key
from app.cluster import manager, sync
from app.config import settings
from app.middleware.allowed_paths import allowed_paths_middleware
from app.models import database
from app.models.db import ActivityLog, ApiKey, Base, User
from app.monitoring import cluster_sync_403_monitor, cluster_sync_metrics


@pytest.fixture
async def nodes(monkeypatch):
    engines = [create_async_engine("sqlite+aiosqlite:///:memory:") for _ in range(2)]
    try:
        for engine in engines:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        sender, receiver = [async_sessionmaker(e, expire_on_commit=False) for e in engines]
        monkeypatch.setattr(database, "AsyncSessionLocal", receiver)
        monkeypatch.setattr(admin, "AsyncSessionLocal", receiver)
        yield sender, receiver
    finally:
        for engine in engines:
            await engine.dispose()


@pytest.mark.parametrize("action", ["demote", "delete", "bulk"])
async def test_signed_edit_revokes_existing_peer_session(nodes, monkeypatch, action):
    sender, receiver = nodes
    for factory in nodes:
        async with factory.begin() as db:
            for name in ("operator", "target"):
                db.add(User(id=name, username=name, role="admin", password_hash="unused"))

    token = await admin.create_session("target", "target", "admin", None)
    peer = manager.PeerNode("receiver", "Receiver", "https://receiver.test")
    monkeypatch.setattr(manager, "_peers", {peer.id: peer})
    monkeypatch.setattr(settings, "cluster_enabled", True)
    monkeypatch.setattr(settings, "cluster_sync_secret", secrets.token_hex(32))
    monkeypatch.setattr(sync, "_peer_key_costs", {"sender": {"k": 1.5}})
    app = FastAPI()
    app.include_router(cluster.router)
    app.include_router(users.router)

    async def get_receiver_db():
        async with receiver() as db:
            yield db

    app.dependency_overrides[database.get_db] = get_receiver_db
    transport = httpx.ASGITransport(app=app)
    options = manager.peer_http_options
    monkeypatch.setattr(
        manager, "peer_http_options", lambda p: {**options(p), "transport": transport}
    )
    async with httpx.AsyncClient(transport=transport, base_url=peer.url) as client:
        headers = {"authorization": f"Bearer {token}"}
        assert (await client.get("/api/users", headers=headers)).status_code == 200
        assert (await client.post("/cluster/sync", json={"users": []})).status_code == 403
        async with sender() as db:
            if action == "demote":
                result = await users.update_user("target", users.UserUpdate(role="user"), db, None)
            elif action == "delete":
                result = await users.delete_user("target", db, None)
            else:
                actor = admin.AdminUser(user_id="operator", username="operator", role="admin")
                result = await users.bulk_delete_users(
                    users.BulkDeleteBody(ids=["target"]), db, actor
                )
        assert "pending_user_sync_peers" not in result
        assert (await client.get("/api/users", headers=headers)).status_code == 401
        assert sync._peer_key_costs == {"sender": {"k": 1.5}}


async def test_unavailable_peer_reports_pending_after_commit(nodes, monkeypatch):
    sender, _ = nodes
    peer = manager.PeerNode("other", "Other", "https://other.test")
    monkeypatch.setattr(manager, "_peers", {peer.id: peer})
    monkeypatch.setattr(settings, "cluster_enabled", True)
    monkeypatch.setattr(settings, "cluster_sync_secret", None)
    async with sender.begin() as db:
        db.add(User(id="target", username="target", role="user", password_hash="unused"))
    async with sender() as db:
        assert await users.delete_user("target", db, None) == {
            "ok": True,
            "pending_user_sync_peers": 1,
        }
    async with sender() as db:
        assert (await db.get(User, "target")).deleted_at is not None


async def test_restricted_request_replayed_during_policy_store_failure(nodes, monkeypatch):
    _, receiver = nodes
    raw, digest = generate_api_key()
    async with receiver.begin() as db:
        db.add(
            ApiKey(
                name="fixture", key_hash=digest, key_prefix="fixture", allowed_paths=["/v1/models"]
            )
        )
    app = FastAPI()
    app.middleware("http")(allowed_paths_middleware)
    calls = []

    @app.get("/v1/models")
    @app.get("/v1/embeddings")
    async def dispatch():
        calls.append(True)
        return {}

    def offline():
        raise ConnectionError("fixture store offline")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers={"x-api-key": raw}
    ) as client:
        assert (await client.get("/v1/models")).status_code == 200
        assert (await client.get("/v1/embeddings")).status_code == 403
        with monkeypatch.context() as patch:
            patch.setattr(database, "AsyncSessionLocal", offline)
            assert (await client.get("/v1/models")).status_code == 503
            assert (await client.get("/v1/embeddings")).status_code == 503
            assert calls == [True]
        assert (await client.get("/v1/models")).status_code == 200


async def test_sync_rejection_alert_reaches_activity_log(nodes, monkeypatch):
    _, receiver = nodes
    monkeypatch.setattr(cluster_sync_403_monitor, "_last_fired_at", 0)
    monkeypatch.setattr(
        cluster_sync_metrics,
        "snapshot",
        lambda: {
            "attempts_1h": 100,
            "status_403_1h": 100,
            "status_200_1h": 0,
            "recent_403_pct": 100,
            "cluster_sync_fresh": False,
        },
    )
    assert (await cluster_sync_403_monitor._scan_once())["fired"]
    async with receiver() as db:
        row = (await db.scalars(select(ActivityLog))).one()
        assert row.event_type == "cluster_sync.403_rate_elevated"
        assert row.event_meta["status_403_1h"] == 100


async def test_browser_probe_deadline_and_overlap(nodes, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from app.models.db import Provider
    from app.monitoring import keepalive
    from app.providers import grok_web
    from app.routing import node_auth_state, router

    _, db = nodes
    provider = Provider(
        id="browser",
        name="fixture",
        provider_type="grok-web",
        enabled=True,
        extra_config={"bridge_url": "https://bridge.test"},
    )
    monkeypatch.setattr(keepalive, "AsyncSessionLocal", db)
    monkeypatch.setattr(
        router, "resolve_chat_model_for_provider", AsyncMock(return_value=("fixture", None))
    )
    monkeypatch.setattr(node_auth_state, "write_local_state", AsyncMock())
    outcome = AsyncMock()
    monkeypatch.setattr(keepalive, "record_outcome", outcome)
    deadlines = []

    async def bridge(*args, timeout, **kwargs):
        deadlines.append(timeout)
        await asyncio.sleep(0)
        return {"choices": [{"message": {"content": "ok"}}], "usage": {}}

    async def deadline(task, timeout):
        deadlines.append(timeout)
        return await task

    monkeypatch.setattr(grok_web, "bridge_challenge", lambda: ("test", "ok"))
    monkeypatch.setattr(grok_web, "complete_grok_web", bridge)
    monkeypatch.setattr(asyncio, "wait_for", deadline)
    await asyncio.gather(keepalive._probe_one(provider), keepalive._probe_one(provider))
    assert deadlines == [120, 120]
    outcome.assert_awaited_once()
    assert outcome.await_args.kwargs["success"]
    provider.extra_config = {}
    await keepalive._probe_one(provider)
    assert deadlines == [120, 120, 60, 60]


def test_direct_probe_respects_sweep_policy(monkeypatch):
    from datetime import UTC, datetime, timedelta

    from app.models.db import Provider
    from app.monitoring import keepalive

    monkeypatch.setattr(settings, "keepalive_probe_per_call_providers", False)
    provider = Provider(id="fixture", provider_type="openai", enabled=True)
    assert not keepalive._probe_allowed(provider)
    provider.provider_type = "grok-web"
    assert keepalive._probe_allowed(provider)
    provider.enabled = False
    assert not keepalive._probe_allowed(provider)
    provider.enabled = True
    provider.auto_skip_until = datetime.now(UTC) + timedelta(hours=1)
    assert not keepalive._probe_allowed(provider)
    provider.auto_skip_until = None
    monkeypatch.setattr(keepalive, "_probe_backoff_until", {provider.id: float("inf")})
    assert not keepalive._probe_allowed(provider)


async def test_signed_demotion_outage_then_full_sync_revokes_session(nodes, monkeypatch):
    """A disconnected peer keeps its local role until the next successful sync."""
    import json

    from app.cluster.auth import verify_cluster_request

    sender, receiver = nodes
    for factory in nodes:
        async with factory.begin() as db:
            for name in ("operator", "target"):
                db.add(User(id=name, username=name, role="admin", password_hash="unused"))

    peer = manager.PeerNode("receiver", "Receiver", "https://receiver.test")
    monkeypatch.setattr(manager, "_peers", {peer.id: peer})
    monkeypatch.setattr(settings, "cluster_enabled", True)
    monkeypatch.setattr(settings, "cluster_node_id", "sender")
    monkeypatch.setattr(settings, "cluster_sync_secret", secrets.token_hex(32))
    monkeypatch.setattr(sync, "_peer_key_costs", {})
    monkeypatch.setattr(cluster_sync_metrics, "record_attempt", lambda *_: None)
    app = FastAPI()
    app.include_router(cluster.router)
    app.include_router(users.router)

    async def get_receiver_db():
        async with receiver() as db:
            yield db

    app.dependency_overrides[database.get_db] = get_receiver_db
    receiver_transport = httpx.ASGITransport(app=app)
    deliveries = []
    offline = True

    async def peer_link(request):
        assert request.url.path == "/cluster/sync"
        assert verify_cluster_request(request.content, request.headers["x-cluster-sig"])
        body = json.loads(request.content)
        deliveries.append(bool(body.get("user_edits_only")))
        assert any(row["id"] == "target" and row["role"] == "user" for row in body["users"])
        if offline:
            raise httpx.ConnectError("synthetic partition", request=request)
        return await receiver_transport.handle_async_request(request)

    options = manager.peer_http_options
    monkeypatch.setattr(
        manager,
        "peer_http_options",
        lambda p: {**options(p), "transport": httpx.MockTransport(peer_link)},
    )
    token = await admin.create_session("target", "target", "admin", None)
    async with httpx.AsyncClient(
        transport=receiver_transport,
        base_url=peer.url,
        cookies={admin.SESSION_COOKIE_NAME: token},
    ) as client:
        assert (await client.get("/api/users")).status_code == 200
        async with sender() as db:
            result = await users.update_user("target", users.UserUpdate(role="user"), db, None)
        assert result["pending_user_sync_peers"] == 1
        assert deliveries == [True]
        async with sender() as db:
            assert (await db.get(User, "target")).role == "user"
        assert (await client.get("/api/users")).status_code == 200

        offline = False
        assert await manager.push_sync(peer, sender)
        assert deliveries == [True, False]
        async with receiver() as db:
            assert (await db.get(User, "target")).role == "user"
        assert (await client.get("/api/users")).status_code == 401
