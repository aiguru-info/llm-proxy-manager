"""Public heartbeat and dashboard diagnostics must remain separate."""

import time
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.__version__ import __version__
from app.api import cluster
from app.auth import admin
from app.models.db import Base, User
from app.monitoring import worker_heartbeat


@pytest.fixture
async def health_client(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(admin, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(cluster, "_HEALTH_CACHE", {"ts": time.time(), "body": ["fixture"]})
    monkeypatch.setattr(cluster, "get_all_states", lambda: {"fixture": {"state": "closed"}})
    app = FastAPI()
    app.include_router(cluster.router)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://fixture"
        ) as client:
            yield client, sessions
    finally:
        await engine.dispose()


@pytest.mark.parametrize("timing_enabled", [False, True])
async def test_public_and_private_health_across_role_changes(
    health_client, monkeypatch, timing_enabled
):
    monkeypatch.setattr(cluster.settings, "hold_down_sec", 4)
    monkeypatch.setattr(cluster.settings, "circuit_breaker_threshold", 1)
    monkeypatch.setattr(cluster.settings, "circuit_breaker_timeout_sec", 95)
    from app.models import database

    timings = Mock()
    timings.snapshot.return_value = [
        {"operation": "key_usage", "phase": "execute_busy", "bucket": "lt_100ms", "count": 1}
    ]
    monkeypatch.setattr(database, "sqlite_write_timings", timings if timing_enabled else None)
    client, sessions = health_client
    pool = Mock(return_value={"checked_out": 0})
    sync = Mock(return_value={"attempts_1h": 4})
    workers = AsyncMock(return_value={"fixture": {"note": "private"}})
    oauth = AsyncMock(return_value={"totalAccounts": 2})
    monkeypatch.setattr(cluster, "_db_pool_snapshot", pool)
    monkeypatch.setattr(cluster, "_cluster_sync_snapshot", sync)
    monkeypatch.setattr(worker_heartbeat, "snapshot_all", workers)
    monkeypatch.setattr(cluster, "_oauth_accounts_snapshot", oauth)
    summary = {
        "status": "healthy",
        "version": __version__,
        "totalProviders": 1,
        "healthyProviders": 1,
    }
    path = "/cluster/health"
    for headers in ({}, {"X-Cluster-Node": "peer"}, {"x-api-key": "fixture"}):
        assert (await client.get("/health", headers=headers)).json() == summary
        assert (await client.get(path, headers=headers)).status_code == 401
    async with sessions() as db:
        user = User(username="fixture", role="admin", password_hash="unused")
        db.add(user)
        await db.commit()
        token = await admin.create_session(
            user.id, user.username, user.role, user.last_user_edit_at
        )
        client.cookies.set(admin.SESSION_COOKIE_NAME, token)
        assert (await client.get("/health")).json() == summary
        for snapshot in (workers, oauth, pool, sync):
            snapshot.assert_not_called()

        timings.snapshot.assert_not_called()
        response = await client.get(path)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "private, no-store"
        expected_timing = {"sqliteWriteTimings": timings.snapshot.return_value}
        assert response.json() == {
            **(expected_timing if timing_enabled else {}),
            **summary,
            "nodeId": cluster.settings.cluster_node_id,
            "breakerDefaults": {"failureThreshold": 1, "holdDownSec": 4, "openTimeoutSec": 95},
            "dbPool": pool.return_value,
            "workers": workers.return_value,
            "clusterSync": sync.return_value,
            "oauthAccounts": oauth.return_value,
            "circuitBreakers": {"fixture": {"state": "closed"}},
        }
        assert (await client.get("/health")).json() == summary
        user.role = "user"
        await db.commit()
        assert (await client.get(path)).status_code == 403
        await admin.destroy_session(token)
        assert (await client.get(path)).status_code == 401
        for snapshot in (workers, oauth, pool, sync):
            snapshot.assert_called_once()
        assert timings.snapshot.call_count == int(timing_enabled)


async def test_diagnostics_do_not_echo_database_errors(monkeypatch):
    from app.api._oauth_accounts_health import snapshot_oauth_accounts
    from app.models import database

    db = AsyncMock()
    db.execute.side_effect = RuntimeError("private fixture")
    monkeypatch.setattr("app.api._oauth_accounts_health._cache", {"ts": 0, "body": None})
    assert await snapshot_oauth_accounts(db) == {"error": "unavailable"}
    monkeypatch.setattr(database, "AsyncSessionLocal", Mock(side_effect=RuntimeError("private")))
    assert await cluster._oauth_accounts_snapshot() == {"error": "unavailable"}
