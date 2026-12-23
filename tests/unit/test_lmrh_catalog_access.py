"""LMRH visibility while discovery snapshots are shared between clients."""

import json
from collections import defaultdict
from dataclasses import replace
from datetime import datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, Request

from app.api import lmrh_v2
from app.auth.keys import ApiKeyRecord, generate_api_key
from app.config import settings
from app.models.database import get_db
from app.models.db import ApiKey, Provider
from app.routing.lmrh import snapshot
from tests.unit.test_local_batch import gateway as gateway
from tests.unit.test_v3718_lmrh_q1_q6 import _make_snap


def test_private_route_cannot_influence_shared_model_summary():
    snap = _make_snap()
    shared, second = snap.providers
    private_model = replace(second.models[0], aliases=["personal"], variant="private")
    owner = replace(
        second, owned_by_key_id="second", models=[private_model], regions=["private-region"]
    )
    shared = replace(shared, circuit="open")
    expected = replace(snap, providers=[shared]).to_public_view()
    assert replace(snap, providers=[owner, shared]).to_public_view() == expected
    assert replace(snap, providers=[owner]).to_public_view()["models"] == []


@pytest.fixture
async def discovery(gateway, monkeypatch):
    caller, db, owned = gateway
    other, digest = generate_api_key()
    db.add(ApiKey(id="other", name="other", key_hash=digest, key_prefix="fixture"))
    await db.commit()
    monkeypatch.setattr(lmrh_v2, "_rate_state", defaultdict(list))
    monkeypatch.setattr(lmrh_v2, "DEFAULT_PROVIDERS_RPM", 50)
    monkeypatch.setattr(settings, "lmrh_v2_node_override", "on")
    monkeypatch.setattr(snapshot, "_current", await snapshot._build_snapshot(db))
    app = FastAPI()
    app.include_router(lmrh_v2.router)
    app.dependency_overrides[get_db] = lambda: db
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://proxy.invalid"
    ) as client:
        yield client, db, owned, dict(caller.headers), {"Authorization": "Bearer " + other}


def _assert_private(response):
    assert "private" in response.headers["cache-control"]
    assert {"authorization", "x-api-key"} <= {
        name.strip().lower() for name in response.headers["vary"].split(",")
    }


async def test_public_discovery_only_lists_shared_models(discovery):
    client, _, owned, owner, _ = discovery
    for headers in ({}, owner):
        public = await client.get("/lmrh/public", headers=headers)
        assert public.status_code == 200
        assert owned.default_model not in public.text
        assert "gpt-4o" in public.text
        assert "no-store" in public.headers["cache-control"]
    assert (await client.get("/lmrh/providers")).status_code == 401


async def test_etag_tracks_only_the_visible_provider_representation(discovery, monkeypatch):
    client, db, owned, owner, other = discovery
    path = "/lmrh/providers"
    full = await client.get(path, headers=owner)
    assert full.status_code == 200 and owned.name in full.text
    tag = {"If-None-Match": full.headers["etag"]}
    same = await client.get(path, headers=owner | tag)
    assert same.status_code == 304 and not same.content
    separate = await client.get(path, headers=other | tag)
    assert separate.status_code == 200 and owned.name not in separate.text
    for query in ("?type=openai", "?capability=embedding"):
        filtered = await client.get(path + query, headers=owner | tag)
        assert filtered.status_code == 200 and owned.name not in filtered.text
        _assert_private(filtered)
    owned.name = "new-private-name"
    await db.commit()
    monkeypatch.setattr(snapshot, "_current", await snapshot._build_snapshot(db))
    unchanged = await client.get(path, headers=other | {"If-None-Match": separate.headers["etag"]})
    assert unchanged.status_code == 304
    changed = await client.get(path, headers=owner | tag)
    assert changed.status_code == 200 and owned.name in changed.text
    for reply in (full, same, separate, unchanged, changed):
        _assert_private(reply)
        assert "no-cache" in reply.headers["cache-control"]


@pytest.mark.parametrize("change", ["assign", "reassign", "share", "disable", "retire"])
async def test_stale_snapshot_cannot_extend_access(discovery, change):
    client, db, owned, owner, other = discovery
    shared = await db.get(Provider, "regular")
    target = owned if change in ("reassign", "share") else shared
    headers = owner if target is owned else other
    path = "/lmrh/providers"
    before = await client.get(path, headers=headers)
    assert target.name in before.text
    if change == "disable":
        target.enabled = False
    elif change == "retire":
        target.deleted_at = datetime(2020, 1, 1)
    elif change == "share":
        target.owned_by_key_id = None
    else:
        target.owned_by_key_id = "other" if target is owned else "batch"
    await db.commit()
    # Hold the metrics snapshot fixed while the database changes. Even a new
    # owner waits for a fresh snapshot before receiving the previous owner's data.
    after = await client.get(path, headers=headers | {"If-None-Match": before.headers["etag"]})
    assert after.status_code == 200 and target.name not in after.text
    assert target.default_model not in (await client.get("/lmrh/public")).text
    for caller in (owner, other):
        missing = await client.get(f"{path}/{target.id}", headers=caller)
        assert missing.status_code == 404
        _assert_private(missing)
    health = await client.get("/lmrh/health", headers=headers)
    assert health.json()["total_providers"] == len(before.json()["providers"]) - 1


async def test_private_detail_health_and_quote_use_private_cache_policy(discovery):
    client, _, owned, owner, _ = discovery
    for path in (f"/lmrh/providers/{owned.id}", "/lmrh/health", "/lmrh/quotes?model=gpt-4o"):
        reply = await client.get(path, headers=owner)
        assert reply.status_code == 200
        _assert_private(reply)
        assert "no-store" in reply.headers["cache-control"]


@pytest.mark.parametrize("revocation", ["disable", "retire", "replace", "deny-path"])
async def test_stream_rechecks_key_before_sending_a_new_frame(discovery, monkeypatch, revocation):
    client, db, owned, owner, _ = discovery
    req = Request({"type": "http", "headers": [(b"x-api-key", owner["x-api-key"].encode())]})
    req.is_disconnected = AsyncMock(side_effect=[False, True])
    key = ApiKeyRecord(id="batch", name="test", key_type="standard")
    stream = await lmrh_v2.stream_snapshot(req, heartbeat_sec=25, key=key)
    first = await anext(stream.body_iterator)
    providers = json.loads(first.partition(b"data: ")[2])["providers"]
    assert owned.name in {p["name"] for p in providers}
    row = await db.get(ApiKey, key.id)
    if revocation == "disable":
        row.enabled = False
    elif revocation == "retire":
        row.deleted_at = datetime(2020, 1, 1)
    elif revocation == "deny-path":
        row.allowed_paths = ["/v1/models"]
    else:
        _, row.key_hash = generate_api_key()
    owned.name = "later-private-name"
    await db.commit()
    monkeypatch.setattr(snapshot, "_current", await snapshot._build_snapshot(db))
    with pytest.raises(StopAsyncIteration):
        await anext(stream.body_iterator)
    _assert_private(stream)


async def test_stream_ignores_hidden_changes_and_sends_visible_updates(discovery, monkeypatch):
    client, db, owned, _, other = discovery
    req = Request(
        {"type": "http", "headers": [(b"authorization", other["Authorization"].encode())]}
    )
    key = ApiKeyRecord(id="other", name="other", key_type="standard")
    poll = await client.get("/lmrh/providers", headers=other)
    stream = await lmrh_v2.stream_snapshot(req, heartbeat_sec=25, key=key)
    first = await anext(stream.body_iterator)
    assert owned.name.encode() not in first
    identity = first.splitlines()[1].removeprefix(b"id: ").decode()
    assert poll.headers["etag"] == f'W/"{identity}"'
    initial_calls = (await db.get(ApiKey, key.id)).total_requests
    updates = []

    async def next_revision():
        if not updates:
            owned.name = "invisible-change"
        elif len(updates) == 1:
            shared = await db.get(Provider, "regular")
            shared.name = "visible-change"
        else:
            return True
        await db.commit()
        monkeypatch.setattr(snapshot, "_current", await snapshot._build_snapshot(db))
        updates.append(True)
        return False

    req.is_disconnected = next_revision
    second = await anext(stream.body_iterator)
    assert len(updates) == 2 and b"visible-change" in second
    assert b"invisible-change" not in second
    assert (await db.get(ApiKey, key.id)).total_requests == initial_calls
    with pytest.raises(StopAsyncIteration):
        await anext(stream.body_iterator)


@pytest.mark.parametrize("path", ["providers", "providers/missing", "quotes", "health", "stream"])
async def test_missing_key_is_private_on_discovery_routes(discovery, path):
    client, *_ = discovery
    response = await client.get(f"/lmrh/{path}")
    assert response.status_code == 401
    _assert_private(response)
    assert "no-store" in response.headers["cache-control"]


async def test_quote_errors_are_private(discovery, monkeypatch):
    from app.routing import router

    client, _, _, owner, _ = discovery

    async def unavailable(*args, **kwargs):
        raise RuntimeError("No eligible provider")

    monkeypatch.setattr(router, "select_provider", unavailable)
    for params, status in [
        ({}, 400),
        ({"model": "fixture", "has_tools": "invalid"}, 422),
        ({"model": "fixture"}, 503),
    ]:
        response = await client.get("/lmrh/quotes", headers=owner, params=params)
        assert response.status_code == status
        _assert_private(response)
        assert "no-store" in response.headers["cache-control"]


async def test_quota_error_retains_retry_time_and_key_scope(discovery, monkeypatch):
    client, _, _, owner, other = discovery
    monkeypatch.setattr(lmrh_v2, "DEFAULT_PROVIDERS_RPM", 1)
    first = await client.get("/lmrh/providers", headers=owner)
    assert first.status_code == 200 and "no-cache" in first.headers["cache-control"]
    denied = await client.get("/lmrh/health", headers=owner)
    assert denied.status_code == 429
    _assert_private(denied)
    assert "no-store" in denied.headers["cache-control"]
    assert 0 < int(denied.headers["retry-after"]) <= 60
    assert (await client.get("/lmrh/health", headers=other)).status_code == 200


async def test_disabled_discovery_is_private_without_hiding_public_metadata(discovery, monkeypatch):
    client, _, _, owner, _ = discovery
    monkeypatch.setattr(settings, "lmrh_v2_node_override", "off")
    reply = await client.get("/lmrh/providers", headers=owner)
    assert reply.status_code == 404
    _assert_private(reply)
    assert "no-store" in reply.headers["cache-control"]
    assert (await client.get("/.well-known/lmrh-config")).status_code == 200
