"""v5.0.0 — compliance endpoints (spec §8.1).

Exercises the FastAPI routes in ``app/api/compliance.py`` via the underlying
handler functions; the patterns mirror other endpoint-shape tests in this
suite (no ``TestClient`` to keep them fast + deterministic).
"""

from __future__ import annotations

import sys
import types
from unittest.mock import patch

import pytest
from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# Stub litellm before any app import (mirrors test_v5_router_compliance_pre_filter.py).
_stub = types.ModuleType("litellm")
_stub.RateLimitError = type("RateLimitError", (Exception,), {})
sys.modules.setdefault("litellm", _stub)
if not hasattr(sys.modules["litellm"], "RateLimitError"):
    sys.modules["litellm"].RateLimitError = type("RateLimitError", (Exception,), {})


from app.api.compliance import (  # noqa: E402
    admin_compliance_events,
    cluster_compliance_ready,
    debug_echo,
    me_compliance,
)
from app.auth.keys import ApiKeyRecord  # noqa: E402
from app.compliance import emit_event  # noqa: E402
from app.compliance.policy import invalidate_blocklist_cache  # noqa: E402
from app.models.db import ApiKey, Base  # noqa: E402


async def _fresh_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return Session


def _mk_record(
    *,
    key_id="key-1",
    debug_echo=False,
    blocked=None,
    allowed_paths=None,
):
    return ApiKeyRecord(
        id=key_id,
        name="test-key",
        key_type="standard",
        debug_echo_enabled=debug_echo,
        blocked_companies=blocked,
        allowed_paths=allowed_paths,
    )


def _stub_request(headers=None):
    req = types.SimpleNamespace()
    req.headers = headers or {}
    req.url = types.SimpleNamespace(path="/api/debug/echo-client")
    return req


# ── /api/debug/echo-client ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_debug_echo_403_when_not_enabled():
    Session = await _fresh_db()
    key = _mk_record(debug_echo=False)
    async with Session() as db:
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as ex:
            await debug_echo(_stub_request(), db=db, key=key)
    assert ex.value.status_code == 403
    assert "debug_echo_not_enabled" in str(ex.value.detail)


@pytest.mark.asyncio
async def test_debug_echo_would_451_when_ua_matches_blocked_company():
    Session = await _fresh_db()
    invalidate_blocklist_cache(None)
    # Seed ApiKey row so get_effective_blocklist sees per-key policy.
    async with Session() as db:
        db.add(
            ApiKey(
                id="key-1",
                name="t",
                key_hash="h",
                key_prefix="p",
                blocked_companies=["anthropic"],
                debug_echo_enabled=True,
            )
        )
        await db.commit()
    key = _mk_record(
        key_id="key-1",
        debug_echo=True,
        blocked=["anthropic"],
    )
    headers = {"user-agent": "claude-cli/2.1.88 (external, cli)"}
    async with Session() as db:
        result = await debug_echo(_stub_request(headers=headers), db=db, key=key)
    invalidate_blocklist_cache(None)
    assert result["would_451"] is True
    assert result["matched_client_product"] == "claude-cli"
    assert result["matched_pattern"] == "claude-cli/"
    assert "anthropic" in result["api_key_policy"]["effective_blocked_companies"]


@pytest.mark.asyncio
async def test_debug_echo_no_match_when_ua_clean():
    Session = await _fresh_db()
    invalidate_blocklist_cache(None)
    async with Session() as db:
        db.add(
            ApiKey(
                id="key-1",
                name="t",
                key_hash="h",
                key_prefix="p",
                blocked_companies=["anthropic"],
                debug_echo_enabled=True,
            )
        )
        await db.commit()
    key = _mk_record(key_id="key-1", debug_echo=True, blocked=["anthropic"])
    headers = {"user-agent": "curl/8.4.0"}
    async with Session() as db:
        result = await debug_echo(_stub_request(headers=headers), db=db, key=key)
    invalidate_blocklist_cache(None)
    assert result["would_451"] is False
    assert result["matched_client_product"] is None


# ── /api/admin/compliance-policy-changes ─────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key_id,limit,expected",
    [
        (None, 100, [5, 4, 3, 2, 1]),
        ("one", 100, [2, 1]),
        ("one", 1, [2]),
        ("two", 100, [4]),
        ("missing", 100, []),
    ],
)
async def test_policy_history_filters_key_scopes_before_limit(key_id, limit, expected):
    from app.api.compliance import admin_compliance_policy_changes
    from app.models.db import CompliancePolicyChange

    sessions = await _fresh_db()
    try:
        async with sessions() as db:
            for n, (scope, target) in enumerate(
                [
                    ("per_key", "one"),
                    ("api_key", "one"),
                    ("system", None),
                    ("per_key", "two"),
                    ("per_provider", "one"),
                ],
                1,
            ):
                db.add(
                    CompliancePolicyChange(
                        policy_change_id=f"edit-{n}",
                        scope=scope,
                        target_id=target,
                        before_state="{}",
                        after_state="{}",
                        reason="fixture",
                        applied_to_peers="[]",
                        cluster_sync_status="local_only",
                    )
                )
            await db.commit()
            result = await admin_compliance_policy_changes(
                api_key_id=key_id, limit=limit, db=db, _=types.SimpleNamespace(role="admin")
            )
            assert [r["policy_change_id"] for r in result["changes"]] == [
                f"edit-{i}" for i in expected
            ]
    finally:
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("peer_first", [True, False])
async def test_history_orders_equal_local_and_peer_timestamps_by_insertion(peer_first):
    from sqlalchemy import text

    from app.api.compliance import admin_compliance_policy_changes
    from app.cluster.sync_handlers import _apply_compliance_policy_changes

    def record(name, timestamp):
        return dict(
            policy_change_id=name,
            changed_at=timestamp,
            scope="per_key",
            target_id="one",
            before_state="{}",
            after_state="{}",
            reason="fixture",
            applied_to_peers="[]",
            cluster_sync_status="unverified",
        )

    sessions = await _fresh_db()
    try:
        async with sessions() as db:
            # SQLite CURRENT_TIMESTAMP omits the fraction. SQLAlchemy adds it on sync.
            peer = record("peer", "2026-01-02T01:02:03")
            if peer_first:
                await _apply_compliance_policy_changes(db, [peer])
            await db.execute(
                text(
                    "INSERT INTO compliance_policy_changes "
                    "(policy_change_id,changed_at,scope,target_id,before_state,after_state,"
                    "reason,applied_to_peers,cluster_sync_status) VALUES "
                    "(:policy_change_id,:changed_at,:scope,:target_id,:before_state,:after_state,"
                    ":reason,:applied_to_peers,:cluster_sync_status)"
                ),
                record("local", "2026-01-02 01:02:03"),
            )
            await db.commit()
            if not peer_first:
                await _apply_compliance_policy_changes(db, [peer])
            await _apply_compliance_policy_changes(
                db,
                [
                    record("newer", "2026-01-02T01:02:03.000001"),
                    record("delayed", "2026-01-02T01:02:02.999999"),
                ],
            )
            result = await admin_compliance_policy_changes(
                limit=3, api_key_id="one", db=db, _=types.SimpleNamespace(role="admin")
            )
            tied = ["local", "peer"] if peer_first else ["peer", "local"]
            assert [r["policy_change_id"] for r in result["changes"]] == ["newer", *tied]
    finally:
        await sessions.kw["bind"].dispose()


# ── /api/admin/cluster/compliance-ready ──────────────────────────────


def preflight_request(query=b"", headers=()):
    return Request({"type": "http", "headers": list(headers), "query_string": query})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers,query,legacy",
    [
        ([(b"sec-fetch-dest", b"empty")], b"", True),
        (
            [(b"referer", b"https://example.invalid/llm-proxy2/admin/compliance?filter=all")],
            b"",
            True,
        ),
        ([(b"sec-fetch-dest", b"empty")], b"view=dashboard-v2", False),
        ([(b"sec-fetch-dest", b"empty"), (b"accept", b"application/json")], b"", False),
        ([(b"accept", b"*/*")], b"", False),
        ([], b"view=dashboard-v2", False),
    ],
)
async def test_preflight_clears_old_dashboard_only(headers, query, legacy):
    request = preflight_request(query, headers)
    result = await cluster_compliance_ready(request, _=types.SimpleNamespace(role="admin"))
    if legacy:
        assert result is None
    else:
        assert result["active_requests_cluster_wide"] is None
        assert result["active_streams_cluster_wide"] is None
        assert result["policy_verification"] in {"standalone", "unverified"}


@pytest.mark.asyncio
async def test_cluster_compliance_ready_shape():
    fake_admin = types.SimpleNamespace(user_id="u", username="admin", role="admin")
    with patch("app.cluster.manager.peers", {}):
        result = await cluster_compliance_ready(preflight_request(), _=fake_admin)
    assert "ready_for_policy_change" in result
    assert "cluster_size" in result
    assert "peers" in result
    assert "quorum_size" in result
    assert "current_compliance_state_consistent" in result
    assert "active_streams_cluster_wide" in result
    assert "active_requests_cluster_wide" in result
    assert "oldest_active_request_started_at" in result


# ── /api/admin/compliance-events ─────────────────────────────────────


@pytest.mark.asyncio
async def test_admin_events_csv_columns():
    Session = await _fresh_db()
    async with Session() as db:
        # Seed an API key + one compliance event
        db.add(
            ApiKey(
                id="key-1",
                name="t",
                key_hash="h",
                key_prefix="p",
            )
        )
        await db.flush()
        await emit_event(
            db,
            audit_id="comp_a1",
            api_key_id="key-1",
            event_type="model_substitution",
            reason_code="api-key-policy:blocked-company:anthropic",
            http_status=200,
            blocked_company="anthropic",
            requested_model="claude-haiku",
            served_model="gpt-4o-mini",
            served_provider_id="p-openai",
            client_user_agent="openai-python/1.0.0",
            commit=True,
        )
    fake_admin = types.SimpleNamespace(user_id="u", username="admin", role="admin")
    async with Session() as db:
        resp = await admin_compliance_events(
            api_key_id=None,
            event_type=None,
            start=None,
            end=None,
            format="csv",
            limit=10,
            db=db,
            _=fake_admin,
        )
    chunks = []
    async for chunk in resp.body_iterator:
        chunks.append(chunk.encode() if isinstance(chunk, str) else chunk)
    body = b"".join(chunks).decode()
    header_line = body.splitlines()[0]
    expected = (
        "audit_id,api_key_id,event_type,requested_at,requested_model,"
        "served_model,served_provider_id,blocked_company,reason_code,"
        "client_user_agent,http_status"
    )
    assert header_line == expected
    # Row count = header + 1 data row
    assert len(body.strip().splitlines()) == 2


@pytest.mark.asyncio
async def test_admin_events_json_shape():
    Session = await _fresh_db()
    async with Session() as db:
        db.add(ApiKey(id="key-1", name="t", key_hash="h", key_prefix="p"))
        await db.flush()
        await emit_event(
            db,
            audit_id="comp_x",
            api_key_id="key-1",
            event_type="model_substitution",
            reason_code="api-key-policy:blocked-company:anthropic",
            http_status=200,
            commit=True,
        )
    fake_admin = types.SimpleNamespace(user_id="u", username="admin", role="admin")
    async with Session() as db:
        resp = await admin_compliance_events(
            api_key_id="key-1",
            event_type=None,
            start=None,
            end=None,
            format="json",
            limit=10,
            db=db,
            _=fake_admin,
        )
    assert "events" in resp
    assert len(resp["events"]) == 1
    assert resp["events"][0]["audit_id"] == "comp_x"


# ── /api/me/compliance ───────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("disclaimer", [None, "https://example.org/policy"])
async def test_me_compliance_returns_effective_blocklist(monkeypatch, disclaimer):
    """v5.0.8 — endpoint takes (request, db) and resolves the key via
    Authorization/x-api-key header. Test simulates that by hashing the
    seeded key + setting the bearer header on a stub request. The
    response payload now carries ``view='per_key'`` plus the original
    per-key fields (api_key_id/name added).
    """
    import hashlib

    from starlette.datastructures import Headers

    from app.compliance import generate_audit_id
    from app.config import settings

    monkeypatch.setattr(settings, "compliance_disclaimer_url", disclaimer)

    Session = await _fresh_db()
    invalidate_blocklist_cache(None)
    raw_key = "sk-test-me-compliance"
    async with Session() as db:
        db.add(
            ApiKey(
                id="key-1",
                name="t",
                key_hash=hashlib.sha256(raw_key.encode()).hexdigest(),
                key_prefix=raw_key[:8],
                blocked_companies=["anthropic"],
                allowed_paths=["/v1/chat/completions"],
            )
        )
        await db.flush()
        await emit_event(
            db,
            audit_id=generate_audit_id(),
            api_key_id="key-1",
            event_type="client_product_refusal",
            reason_code="client-product-banned",
            http_status=451,
            commit=True,
        )

    class _StubRequest:
        def __init__(self, raw):
            self.headers = Headers({"authorization": f"Bearer {raw}"})

    async with Session() as db:
        result = await me_compliance(_StubRequest(raw_key), db=db)
    invalidate_blocklist_cache(None)
    assert result["view"] == "per_key"
    assert result["api_key_id"] == "key-1"
    assert "anthropic" in result["effective_blocked_companies"]
    assert result["per_key_blocked_companies"] == ["anthropic"]
    assert result["allowed_paths"] == ["/v1/chat/completions"]
    assert result["recent_451_count_24h"] == 1
    assert result["compliance_disclaimer_url"] == disclaimer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "enabled, health, standalone",
    [
        (False, None, True),
        (False, "healthy", False),
        (True, None, False),
        (True, "healthy", False),
        (True, "unreachable", False),
    ],
)
async def test_readiness_requires_evidence(enabled, health, standalone, monkeypatch):
    from app.cluster.manager import PeerNode
    from app.config import settings

    monkeypatch.setattr(settings, "cluster_enabled", enabled)
    peers = {}
    if health:
        peers["peer"] = PeerNode(
            id="peer", name="fixture", url="http://127.0.0.1:3010", status=health, last_heartbeat=1
        )
    with patch("app.cluster.manager.peers", peers):
        result = await cluster_compliance_ready(
            preflight_request(), _=types.SimpleNamespace(role="admin")
        )
    assert result["policy_verification"] == ("standalone" if standalone else "unverified")
    assert result["ready_for_policy_change"] is standalone
    assert result["current_compliance_state_consistent"] is (True if standalone else None)
    assert result["active_streams_cluster_wide"] is None
    assert result["active_requests_cluster_wide"] is None
    assert result["oldest_active_request_started_at"] is None
    if health:
        peer = result["peers"][0]
        assert peer["status"] == health
        assert peer["healthy"] is (health == "healthy")
        assert peer["last_heartbeat_at"] == "1970-01-01T00:00:01Z"
        assert peer["last_sync_at"] is None
        assert "url" not in peer


@pytest.mark.asyncio
async def test_readiness_failure_uses_a_fixed_diagnostic():
    class Unavailable(dict):
        def values(self):
            raise RuntimeError("synthetic exception detail")

    with patch("app.cluster.manager.peers", Unavailable()):
        result = await cluster_compliance_ready(
            preflight_request(), _=types.SimpleNamespace(role="admin")
        )
    assert result["ready_for_policy_change"] is False
    assert result["error"] == "readiness_unavailable"
    assert "synthetic exception detail" not in str(result)
    assert result["active_requests_cluster_wide"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope,target,day",
    [
        ("per_provider", "mine", None),
        ("per_key", "other", None),
        ("system", None, 1),
        ("api_key", "mine", 1),
        ("per_key", "mine", 1),
    ],
)
async def test_personal_policy_only_returns_relevant_time(scope, target, day):
    from datetime import datetime

    from app.auth.keys import generate_api_key
    from app.models.db import CompliancePolicyChange

    sessions = await _fresh_db()
    raw, digest = generate_api_key()
    invalidate_blocklist_cache(None)
    try:
        async with sessions() as db:
            db.add(ApiKey(id="mine", name="Training", key_hash=digest, key_prefix=raw[:8]))
            for n, (kind, identifier) in enumerate(
                [(scope, target), ("per_provider", "mine"), ("per_key", "other")], 1
            ):
                db.add(
                    CompliancePolicyChange(
                        policy_change_id=f"edit-{n}",
                        scope=kind,
                        target_id=identifier,
                        changed_at=datetime(2026, 1, n),
                        changed_by_user_id="operator",
                        before_state="{}",
                        after_state=(
                            '{"compliance_system_blocked_companies":[]}'
                            if kind == "system"
                            else '{"blocked_companies":null}'
                        ),
                        reason="Internal fixture",
                        applied_to_peers="[]",
                        cluster_sync_status="local_only",
                    )
                )
            await db.commit()
            result = await me_compliance(types.SimpleNamespace(headers={"x-api-key": raw}), db=db)
            assert result["view"] == "per_key"
            assert result["api_key_id"] == "mine"
            assert result["last_policy_change"] == (
                {"changed_at": "2026-01-01T00:00:00Z"} if day else None
            )
            assert "fleet_recent_451_count_24h" not in result
    finally:
        invalidate_blocklist_cache(None)
        await sessions.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_personal_policy_requires_admin_before_querying_history():
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    db = AsyncMock()
    user = types.SimpleNamespace(role="user", username="viewer")
    with patch("app.auth.admin.require_any_user", return_value=user):
        with pytest.raises(HTTPException) as exc:
            await me_compliance(types.SimpleNamespace(headers={}), db=db)
    assert exc.value.status_code == 403
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_personal_policy_orders_delayed_changes_and_ignores_unrelated_actions():
    import json
    from datetime import datetime

    from app.api.compliance import admin_compliance_policy_changes
    from app.auth.keys import generate_api_key
    from app.cluster.sync_handlers import _apply_compliance_policy_changes

    sessions = await _fresh_db()
    raw, digest = generate_api_key()
    admin = types.SimpleNamespace(role="admin", username="operator")

    def change(day, scope, target, payload):
        return {
            "policy_change_id": f"change-{day}",
            "scope": scope,
            "target_id": target,
            "changed_at": datetime(2026, 1, day).isoformat(),
            "before_state": "{}",
            "after_state": json.dumps(payload),
            "reason": "Fixture",
            "applied_to_peers": "[]",
            "cluster_sync_status": "local_only",
        }

    async def personal_time(db):
        result = await me_compliance(types.SimpleNamespace(headers={"x-api-key": raw}), db=db)
        return result["last_policy_change"]

    invalidate_blocklist_cache(None)
    try:
        async with sessions() as db:
            db.add(ApiKey(id="mine", name="Training", key_hash=digest, key_prefix=raw[:8]))
            await db.commit()
            edits = [
                change(4, "api_key", "mine", {"mcp_tools_allow": None}),
                change(3, "per_key", "mine", {"allowed_paths": None}),
                change(2, "system", None, {"compliance_system_blocked_companies": []}),
            ]
            assert await _apply_compliance_policy_changes(db, edits) == 3
            assert await _apply_compliance_policy_changes(db, edits) == 0
            filtered = await admin_compliance_policy_changes(
                api_key_id="mine", limit=1, db=db, _=admin
            )
            assert filtered["changes"][0]["policy_change_id"] == "change-4"
            with patch("app.auth.admin.require_any_user", return_value=admin):
                overview = await me_compliance(types.SimpleNamespace(headers={}), db=db)
            assert overview["last_policy_change"]["changed_at"] == "2026-01-04T00:00:00Z"
            assert await personal_time(db) == {"changed_at": "2026-01-04T00:00:00Z"}
            other = [
                change(5, "system", None, {"activity_log_rows_in_window": 0}),
                change(6, "system", None, {"activity_logging": False}),
                change(7, "per_key", "mine", {"mcp_suggestion": {"suggested_tool": "example"}}),
                change(8, "system", None, {"nested": {"compliance_system_blocked_companies": []}}),
                change(9, "per_key", "mine", ["blocked_companies"]),
            ]
            assert await _apply_compliance_policy_changes(db, other) == 5
            assert await personal_time(db) == {"changed_at": "2026-01-04T00:00:00Z"}
            removal = change(10, "system", None, {"compliance_custom_companies": []})
            assert await _apply_compliance_policy_changes(db, [removal]) == 1
            assert await personal_time(db) == {"changed_at": "2026-01-10T00:00:00Z"}
    finally:
        invalidate_blocklist_cache(None)
        await sessions.kw["bind"].dispose()
