"""v3.9.8 — pool diagnostics in /health (P3 defense-in-depth).

After the 2026-05-14 www01 pool exhaustion, the only way to read
SQLAlchemy QueuePool state was via ``sudo docker exec`` inside the
container — surfacing it on /health closes that gap so operators can
diagnose live pool state from the canonical URL.
"""

from __future__ import annotations

from pathlib import Path


def test_health_endpoint_emits_dbPool_field():
    src = Path("app/api/cluster.py").read_text()
    assert '"dbPool"' in src
    assert "_db_pool_snapshot()" in src


def test_dbPool_snapshot_function_pulls_from_engine():
    src = Path("app/api/cluster.py").read_text()
    assert "def _db_pool_snapshot" in src
    assert "from app.models.database import engine" in src
    assert "pool.checkedout" in src
    assert "pool.overflow" in src
    assert "pool.size" in src


def test_dbPool_snapshot_never_raises():
    """Pool introspection must be wrapped in try/except so health
    endpoint never 500s on a pool query error."""
    src = Path("app/api/cluster.py").read_text()
    idx = src.find("def _db_pool_snapshot")
    # v4.4.22 — extract the full function body, not a fixed 1500-char
    # slice. The prior slice was outgrown by the v4.4.22 async-tracer
    # surfacing added inside the try block, pushing the matching
    # ``except Exception`` past the window and breaking this test.
    end = src.find("\n\n\n", idx)
    if end == -1:
        end = idx + 4000
    fn = src[idx:end]
    assert "try:" in fn
    assert "except Exception" in fn


async def test_health_cache_excludes_dbPool(monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from fastapi import Response

    from app.api import cluster
    from app.models import database
    from app.monitoring import worker_heartbeat

    db = AsyncMock()
    db.scalars.return_value = ["fixture"]
    factory = Mock()
    factory.return_value.__aenter__ = AsyncMock(return_value=db)
    factory.return_value.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(database, "AsyncSessionLocal", factory)
    monkeypatch.setattr(cluster, "_HEALTH_CACHE", {"ts": 0, "body": None})
    monkeypatch.setattr(
        cluster, "_db_pool_snapshot", Mock(side_effect=[{"in_use": 1}, {"in_use": 2}])
    )
    monkeypatch.setattr(cluster, "_oauth_accounts_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        worker_heartbeat, "snapshot_all", AsyncMock(side_effect=[["before"], ["after"]])
    )
    states = {"fixture": {"state": "half-open"}}
    monkeypatch.setattr(cluster, "get_all_states", lambda: states.copy())
    first = await cluster.health_diagnostics(Response())
    states["fixture"] = {"state": "closed"}
    second = await cluster.health_diagnostics(Response())
    db.scalars.assert_awaited_once()
    assert [first["dbPool"]["in_use"], second["dbPool"]["in_use"]] == [1, 2]
    assert [first["workers"], second["workers"]] == [["before"], ["after"]]
    assert first["circuitBreakers"]["fixture"]["state"] == "half-open"
    assert first["healthyProviders"] == 0 and first["status"] == "degraded"
    assert second["healthyProviders"] == 1 and second["status"] == "healthy"


def test_snapshot_function_runs_against_live_engine():
    """Smoke check: the helper produces a dict when called against
    the real configured engine."""
    from app.api.cluster import _db_pool_snapshot

    snap = _db_pool_snapshot()
    assert isinstance(snap, dict)
    # Either the function returned a real snapshot OR an error key —
    # both are acceptable. Live engine is configured at import time.
    assert any(k in snap for k in ("size", "error"))
