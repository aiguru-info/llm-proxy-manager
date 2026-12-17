"""Delivery acknowledgments and TLS trust on the actual cluster request path."""

import asyncio
import json
import ssl
import subprocess
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import cluster
from app.cluster import manager
from app.models.db import ActivityLog, Base, User


@pytest.mark.asyncio
async def test_partial_sync_reports_section_and_recovers_on_next_push(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            commit = db.commit
            calls = 0

            async def interrupt_first_commit():
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise RuntimeError("injected write failure")
                await commit()

            monkeypatch.setattr(db, "commit", interrupt_first_commit)
            monkeypatch.setattr(cluster.settings, "cluster_enabled", True)
            monkeypatch.setattr(cluster, "verify_cluster_request", lambda *_: True)
            req = AsyncMock()
            req.headers = {}
            req.body.return_value = json.dumps(
                {"users": [{"id": "1", "username": "test-peer", "password_hash": "fixture"}]}
            ).encode()
            with pytest.raises(HTTPException) as result:
                await cluster.cluster_sync(req, db)
            assert result.value.status_code == 503
            assert result.value.detail == {"failed_sections": ["users"]}
            assert calls > 1
            warning = await db.get(ActivityLog, 1)
            assert warning.event_type == "cluster_sync.partial"
            assert warning.event_meta == {"failed_sections": ["users"]}
            assert await db.get(User, "1") is None
            assert await cluster.cluster_sync(req, db) == {"ok": True}
            assert (await db.get(User, "1")).username == "test-peer"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_signed_push_checks_peer_transport(monkeypatch, tmp_path):
    monkeypatch.setattr(manager, "sign_payload", lambda _: "fixture")
    peer = manager.PeerNode("test-peer", "Test", "http://localhost")
    with pytest.raises(ValueError, match="require HTTPS"):
        await manager._push_to_peer(peer, {}, 2)

    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(cert, key)
    requests = []

    async def reply(reader, writer):
        request = await reader.readuntil(b"\r\n\r\n")
        requests.append(request.splitlines()[0])
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    monkeypatch.setenv("NO_PROXY", "*")
    async with await asyncio.start_server(reply, "127.0.0.1", 0, ssl=server_ctx) as server:
        port = server.sockets[0].getsockname()[1]
        peer.url = f"https://localhost:{port}"
        with pytest.raises(httpx.ConnectError):
            await manager._push_to_peer(peer, {}, 3)
        peer.legacy_transport_url = peer.url
        acknowledged, _ = await manager._push_to_peer(peer, {}, 3)
        assert acknowledged == peer
        peer.legacy_transport_url = None
        monkeypatch.setenv("SSL_CERT_FILE", str(cert))
        peer.url = f"https://127.0.0.1:{port}"
        with pytest.raises(httpx.ConnectError):
            await manager._push_to_peer(peer, {}, 3)
        peer.url = f"https://localhost:{port}"
        acknowledged, _ = await manager._push_to_peer(peer, {}, 3)
        assert acknowledged == peer
        assert requests == [b"POST /cluster/sync HTTP/1.1"] * 2


@pytest.mark.asyncio
async def test_plain_http_exception_is_per_peer_and_reversible(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setattr(manager, "sign_payload", lambda _: "fixture-signature")
    received = []

    async def reply(reader, writer):
        request = await reader.readuntil(b"\r\n\r\n")
        received.append(request.lower())
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async with await asyncio.start_server(reply, "127.0.0.1", 0) as server:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        legacy = manager.PeerNode("legacy", "Legacy", url, legacy_transport_url=url)
        strict = manager.PeerNode("strict", "Strict", url)
        await manager._push_to_peer(legacy, {}, 2)
        with pytest.raises(ValueError, match="require HTTPS"):
            await manager._push_to_peer(strict, {}, 2)
        legacy.legacy_transport_url = None
        with pytest.raises(ValueError, match="require HTTPS"):
            await manager._push_to_peer(legacy, {}, 2)
    assert len(received) == 1
    assert b"x-cluster-sig: fixture-signature" in received[0]


@pytest.mark.asyncio
async def test_legacy_peer_setting_is_local_and_bound_to_url(monkeypatch):
    from app.cluster.sync_handlers import _apply_cluster_peers
    from app.cluster.transport import peer_http_options
    from app.models.db import ClusterPeer

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    session = async_sessionmaker(engine, expire_on_commit=False)
    url = "http://legacy.test"
    peer_id = "test-legacy"
    monkeypatch.setattr(manager, "_peers", {})
    monkeypatch.setattr(manager, "peers", manager._peers)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session() as db:
            form = cluster._PeerCreate(id=peer_id, url=url)
            with pytest.raises(HTTPException) as denied:
                await cluster.add_cluster_peer(form, db)
            assert denied.value.status_code == 400
            form.allow_legacy_transport = True
            await cluster.add_cluster_peer(form, db)
            assert (await cluster.list_cluster_peers(db))[0]["allow_legacy_transport"]
        await manager._reload_peers_from_db(session)
        peer = manager.peers[peer_id]
        assert peer_http_options(peer)["verify"] is False
        async with session() as db:
            await cluster.set_peer_transport(
                peer_id, cluster._PeerTransport(url=url, allow_legacy_transport=False), db
            )
            with pytest.raises(ValueError):
                peer_http_options(peer)
            await cluster.set_peer_transport(
                peer_id, cluster._PeerTransport(url=url, allow_legacy_transport=True), db
            )
            row = await db.get(ClusterPeer, peer_id)
            await _apply_cluster_peers(
                db,
                [
                    {
                        "id": peer_id,
                        "url": "https://replacement.test",
                        "last_user_edit_at": row.last_user_edit_at + 1,
                        "legacy_transport_url": "https://replacement.test",
                    }
                ],
            )
            await db.commit()
            assert not (await cluster.list_cluster_peers(db))[0]["allow_legacy_transport"]
            with pytest.raises(HTTPException) as moved:
                await cluster.set_peer_transport(
                    peer_id, cluster._PeerTransport(url=url, allow_legacy_transport=True), db
                )
            assert moved.value.status_code == 409
        await manager._reload_peers_from_db(session)
        assert peer_http_options(manager.peers[peer_id])["verify"] is True
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_manual_sync_reports_rejected_and_retried_peer(monkeypatch):
    from app.models import database
    from app.monitoring import cluster_sync_metrics

    client_type = httpx.AsyncClient
    statuses = iter([503, 200])
    transport = httpx.MockTransport(lambda req: httpx.Response(next(statuses)))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client_type(transport=transport, **kw))
    peer = manager.PeerNode("test-manual", "Test", "https://peer.test")
    monkeypatch.setattr(manager, "peers", {peer.id: peer})
    monkeypatch.setattr(manager, "cluster_auth_configured", lambda: True)
    monkeypatch.setattr(manager, "sign_payload", lambda _: "fixture")
    monkeypatch.setattr(manager, "_build_sync_payload", AsyncMock(return_value={}))
    monkeypatch.setattr(database, "AsyncSessionLocal", lambda: AsyncMock())
    attempts = []
    monkeypatch.setattr(cluster_sync_metrics, "record_attempt", lambda *args: attempts.append(args))
    for expected in (False, True):
        response = await cluster.force_sync_now()
        assert response["pushed_to"][peer.id] is expected
    assert attempts == [(peer.id, 503), (peer.id, 200)]
