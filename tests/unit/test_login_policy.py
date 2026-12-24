"""Disposable database checks for the cluster's password sign-in policy."""

import asyncio
import json
import secrets
from datetime import datetime, timedelta
from types import SimpleNamespace

import bcrypt
import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import auth, cluster, login_policy, users
from app.api.admin_compliance_epoch_purge import FORBIDDEN_TABLES
from app.auth import admin, login_throttle
from app.auth.email_policy import PolicyConflict, change_policy
from app.cluster import login_policy as replication
from app.cluster import manager, sync
from app.cluster.auth import auth_headers_for, sign_payload
from app.config import settings
from app.models import database
from app.models.db import Base, ClusterPeer, User
from app.models.db_user import LoginPolicyChange

PATH = "/api/auth/local-email-policy"


def application(factory):
    app = FastAPI()
    app.include_router(auth.router)
    app.include_router(login_policy.router)

    async def session():
        async with factory() as db:
            yield db

    app.dependency_overrides[database.get_db] = session
    return app


@pytest.fixture
async def pair(tmp_path, monkeypatch):
    engines = []
    sessions = []
    password = secrets.token_urlsafe(18)
    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=4)).decode()
    login_throttle.reset()
    try:
        for node in ("left", "right"):
            engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / node}")
            engines.append(engine)
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(engine, expire_on_commit=False)
            sessions.append(factory)
            async with factory.begin() as db:
                for name in ("operator", "backup", "ordinary"):
                    db.add(
                        User(
                            id=name,
                            username=name,
                            role="user" if name == "ordinary" else "admin",
                            password_hash=hashed,
                            email="operator@example.test" if name == "operator" else None,
                        )
                    )
        monkeypatch.setattr(admin, "AsyncSessionLocal", sessions[0])
        monkeypatch.setattr(settings, "cluster_enabled", False)
        monkeypatch.setattr(settings, "cluster_node_id", "left")
        monkeypatch.setattr(settings, "cluster_sync_secret", secrets.token_hex(32))
        monkeypatch.setattr(manager, "_peers", {})
        monkeypatch.setattr(sync, "_peer_key_costs", {})
        yield SimpleNamespace(left=sessions[0], right=sessions[1], password=password, hashed=hashed)
    finally:
        login_throttle.reset()
        for engine in engines:
            await engine.dispose()


def client(pair):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application(pair.left)), base_url="https://left.test"
    )


async def login(web, pair, name):
    return await web.post("/api/auth/login", json={"username": name, "password": pair.password})


def update(pair, value=True, expected=None):
    return {
        "required": value,
        "expected_revision": expected,
        "current_password": pair.password,
    }


async def test_default_access_and_password_confirmation(pair):
    async with client(pair) as web:
        for path in (PATH, PATH + "/history"):
            assert (await web.get(path)).status_code == 401
        assert (await web.put(PATH, json=update(pair))).status_code == 401
        assert (await login(web, pair, "ordinary")).status_code == 200
        for path in (PATH, PATH + "/history"):
            assert (await web.get(path)).status_code == 403
        assert (await web.put(PATH, json=update(pair))).status_code == 403
        assert (await login(web, pair, "backup")).status_code == 200
        assert (await web.put(PATH, json=update(pair))).status_code == 403
        assert (await login(web, pair, "operator")).status_code == 200
        bad = await web.put(PATH, json={**update(pair), "current_password": "incorrect"})
        assert bad.status_code == 403
        invalid = await web.put(PATH, json={**update(pair), "required": "yes"})
        assert invalid.status_code == 422 and pair.password not in invalid.text
        for reply in (bad, invalid, await web.get(PATH), await web.get(PATH + "/history")):
            assert reply.headers["cache-control"] == "private, no-store"
        assert (await web.get(PATH)).json() == {
            "required": False,
            "revision": None,
            "delivery": "standalone",
            "recovery_warning": False,
        }
        assert (await web.get(PATH + "/history")).json()["changes"] == []


async def test_history_enforces_each_change_after_reopening(pair):
    async with client(pair) as web:
        await login(web, pair, "operator")
        saved = await web.put(PATH, json=update(pair))
        assert saved.status_code == 200 and saved.json()["required"] is True
        revision = saved.json()["revision"]
        assert (await web.put(PATH, json=update(pair, True, revision))).status_code == 200
        assert (await web.put(PATH, json=update(pair))).status_code == 409
    async with client(pair) as reopened:
        denied = await login(reopened, pair, "ordinary")
        assert denied.status_code == 401
        assert denied.json() == (await login(reopened, pair, "unknown")).json()
        assert (await login(reopened, pair, "operator")).status_code == 200
        assert (await reopened.get(PATH)).json()["revision"] == revision
        assert (await reopened.put(PATH, json=update(pair, False, revision))).status_code == 200
        history = await reopened.get(PATH + "/history")
        assert pair.password not in history.text and pair.hashed not in history.text
        assert "@example.test" not in history.text
        latest, first = history.json()["changes"]
        assert (first["previous"], first["required"]) == (False, True)
        assert (latest["previous"], latest["required"]) == (True, False)
        assert latest["actor_id"] == latest["actor_username"] == "operator"
        assert datetime.fromisoformat(latest["changed_at"]).utcoffset() == timedelta(0)
        assert latest["origin"] == "left"
        assert (await login(reopened, pair, "ordinary")).status_code == 200
    assert LoginPolicyChange.__tablename__ in FORBIDDEN_TABLES


async def enable(factory, pair, origin="left"):
    async with factory() as db:
        await change_policy(db, "operator", pair.hashed, None, True, origin)
        return await replication.journal(db)


async def test_account_edits_cannot_remove_last_email_admin(pair):
    await enable(pair.left, pair)
    admin_user = admin.AdminUser("backup", "backup", "admin")
    for edit in (
        users.UserUpdate(email=""),
        users.UserUpdate(email="bad"),
        users.UserUpdate(role="user"),
    ):
        with pytest.raises(HTTPException) as refused:
            async with pair.left() as db:
                await users.update_user("operator", edit, db, admin_user)
        assert refused.value.status_code == 400
    with pytest.raises(HTTPException) as refused:
        async with pair.left() as db:
            await users.delete_user("operator", db, admin_user)
    assert refused.value.status_code == 400
    async with pair.left() as db:
        result = await users.bulk_delete_users(
            users.BulkDeleteBody(ids=["operator"]), db, admin_user
        )
        assert result["errors"][0]["reason"] == "last_admin_with_email"


async def test_failed_write_is_not_a_policy_change(pair, monkeypatch):
    async with client(pair) as web:
        await login(web, pair, "operator")

        async def fail(_):
            raise OperationalError("fixture", {}, OSError())

        monkeypatch.setattr(database.AsyncSession, "commit", fail)
        assert (await web.put(PATH, json=update(pair))).status_code == 503
    async with pair.left() as db:
        assert await replication.journal(db) == []


async def test_concurrent_changes_and_reordered_history(pair):
    results = await asyncio.gather(
        enable(pair.left, pair), enable(pair.left, pair), return_exceptions=True
    )
    assert sum(isinstance(x, PolicyConflict) for x in results) == 1
    right = await enable(pair.right, pair, "right")
    async with pair.left() as db:
        left = await replication.journal(db)
        await change_policy(db, "operator", pair.hashed, left[0]["revision"], False, "left")
        left = await replication.journal(db)
    for factory, entries in ((pair.right, left), (pair.left, right)):
        async with factory.begin() as db:
            await replication.receive(db, entries + entries[::-1])
    async with pair.left() as db, pair.right() as other:
        rows = await replication.journal(db)
        assert rows == await replication.journal(other)
        assert len(rows) == 3 and not rows[0]["required"]
        assert {row["origin"] for row in rows} == {"left", "right"}
        with pytest.raises(ValueError, match="Conflicting"):
            await replication.receive(db, [{**rows[0], "actor_id": "different"}])


async def test_signed_receipt_outage_and_periodic_recovery(pair, monkeypatch):
    monkeypatch.setattr(settings, "cluster_enabled", True)
    peer = manager.PeerNode("right", "Right", "https://right.test")
    async with pair.left.begin() as db:
        db.add(ClusterPeer(id=peer.id, url=peer.url))
    app = application(pair.right)
    app.include_router(cluster.router)

    async def receiver(scope, receive, send):
        with monkeypatch.context() as remote:
            remote.setattr(settings, "cluster_node_id", "right")
            remote.setattr(admin, "AsyncSessionLocal", pair.right)
            await app(scope, receive, send)

    async def check_logins(left_status, right_status):
        for status, target in [(left_status, application(pair.left)), (right_status, receiver)]:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=target), base_url="https://gateway.test"
            ) as fresh:
                result = await login(fresh, pair, "ordinary")
                assert result.status_code == status
                if status == 401:
                    assert result.json() == (await login(fresh, pair, "unknown")).json()
                assert (await login(fresh, pair, "operator")).status_code == 200

    def connect(transport):
        monkeypatch.setattr(replication, "peer_http_options", lambda _: {"transport": transport})

    connect(httpx.ASGITransport(app=receiver))
    async with client(pair) as web:
        assert (await web.post("/cluster/login-policy", json={})).status_code == 403
        await login(web, pair, "operator")
        assert (await web.get(PATH)).json()["delivery"] == "confirmed"
        result = await web.put(PATH, json=update(pair))
        assert result.json()["delivery"] == "confirmed"
        revision = result.json()["revision"]
        async with pair.right() as db:
            assert (await replication.journal(db))[0]["revision"] == revision
        await check_logins(401, 401)

        # A legacy success response cannot stand in for the agreed history.
        connect(httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True})))
        assert (await web.get(PATH)).json()["delivery"] == "unverified"

        def unavailable(_):
            raise httpx.ConnectError("offline")

        connect(httpx.MockTransport(unavailable))
        result = await web.put(PATH, json=update(pair, False, revision))
        assert result.status_code == 200 and result.json()["delivery"] == "unverified"
        await check_logins(200, 401)
        connect(httpx.ASGITransport(app=receiver))
        assert (await web.get(PATH)).json()["delivery"] == "unverified"
        async with pair.right() as db:
            # Reading status must never rewrite a lagging peer.
            assert (await replication.journal(db))[0]["required"] is True
            async with pair.left() as primary:
                payload = await manager._build_sync_payload(primary)
            assert len(payload["login_policy_changes"]) == 2
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=receiver), base_url=peer.url
        ) as remote:
            body = json.dumps(payload, sort_keys=True).encode()
            assert (await remote.post("/cluster/sync", content=body)).status_code == 403
            for _ in range(2):
                reply = await remote.post(
                    "/cluster/sync", content=body, headers=auth_headers_for(payload)
                )
                assert reply.status_code == 200 and reply.json() == {"ok": True}
        async with pair.right() as db:
            assert await replication.journal(db) == payload["login_policy_changes"]
        assert (await web.get(PATH)).json()["delivery"] == "confirmed"
        await check_logins(200, 200)


async def test_every_peer_needs_current_history_and_recovery_access(pair, monkeypatch):
    rows = await enable(pair.left, pair)
    async with pair.right.begin() as db:
        await replication.receive(db, rows)
        (await db.get(User, "operator")).email = None
    async with pair.left.begin() as db:
        for name in ("right", "third"):
            db.add(ClusterPeer(id=name, url=f"https://{name}.test"))

    monkeypatch.setattr(settings, "cluster_enabled", True)
    right = application(pair.right)
    third_rows = rows

    async def receiver(scope, receive, send):
        with monkeypatch.context() as remote:
            remote.setattr(settings, "cluster_node_id", "right")
            await right(scope, receive, send)

    def third(request):
        body = replication.Delivery.model_validate_json(request.content)
        assert body.target == "third" and body.changes is None
        receipt = sign_payload(replication._receipt(body, third_rows))
        return httpx.Response(200, json={"receipt": receipt})

    def transport(peer):
        if peer.id == "right":
            return {"transport": httpx.ASGITransport(app=receiver)}
        return {"transport": httpx.MockTransport(third)}

    monkeypatch.setattr(replication, "peer_http_options", transport)

    async def delivery():
        async with pair.left() as db:
            return (await replication.policy_status(db, publish=False))["delivery"]

    assert await delivery() == "unverified"
    async with pair.right() as db:
        await users.update_user(
            "operator", users.UserUpdate(email="operator@example.test"), db, admin=None
        )
    assert await delivery() == "confirmed"
    third_rows = []
    assert await delivery() == "unverified"
    third_rows = rows
    assert await delivery() == "confirmed"
    for factory in (pair.left, pair.right):
        async with factory() as db:
            assert await replication.journal(db) == rows


async def test_incomplete_history_and_missing_admin_never_acknowledged(pair):
    entries = await enable(pair.left, pair)
    async with pair.right.begin() as db:
        operator = await db.get(User, "operator")
        operator.email = None
    async with pair.right() as db:
        with pytest.raises(sync.PartialSyncError) as refused:
            await sync.apply_sync(db, {"login_policy_changes": entries})
        assert refused.value.sections == ["login_policy_changes"]
        assert await replication.journal(db) == []
        operator = await db.get(User, "operator")
        operator.email = "operator@example.test"
        await db.commit()
        with pytest.raises(sync.PartialSyncError):
            await sync.apply_sync(db, {"login_policy_changes": [{**entries[0], "generation": 2}]})
        assert await replication.journal(db) == []
        await sync.apply_sync(db, {"login_policy_changes": entries})
        assert await replication.journal(db) == entries


async def test_history_outlives_administrator_and_recent_sync_window(pair):
    template = (await enable(pair.left, pair))[0]
    history = []
    for i in range(1, 1003):
        history.append(
            {
                **template,
                "revision": f"{i:032x}",
                "parent": history[-1]["revision"] if history else None,
                "generation": i,
                "previous": i % 2 == 0,
                "required": i % 2 == 1,
            }
        )
    async with pair.right.begin() as db:
        await replication.receive(db, history[::-1])
    async with pair.right() as db:
        payload = await manager._build_sync_payload(db)
        assert len(payload["login_policy_changes"]) == len(history)
        await db.delete(await db.get(User, "operator"))
        await db.commit()
        assert len(await replication.journal(db)) == len(history)
        first = await login_policy.history(db=db)
        second = await login_policy.history(before=first["next_before"], db=db)
        assert first["changes"] + second["changes"] == history[::-1][:100]
        assert (await db.scalar(select(LoginPolicyChange.actor_username))) == "operator"


async def test_recovery_warning_keeps_revocations_and_withholds_confirmation(pair, monkeypatch):
    for factory in (pair.left, pair.right):
        async with factory.begin() as db:
            backup = await db.get(User, "backup")
            backup.email = "backup@example.test"
    rows = await enable(pair.left, pair)
    async with pair.right.begin() as db:
        await replication.receive(db, rows)

    # Both decisions were locally safe, while the other node was disconnected.
    edits = []
    for factory, uid in ((pair.left, "operator"), (pair.right, "backup")):
        async with factory() as db:
            await users.update_user(uid, users.UserUpdate(email=""), db, admin=None)
            edits.append(manager._user_row(await db.get(User, uid)))
    for factory, edit in ((pair.left, edits[1]), (pair.right, edits[0])):
        async with factory() as db:
            await sync.apply_sync(db, {"users": [edit], "user_edits_only": True})
            result = await replication.policy_status(db, publish=False)
            assert result["recovery_warning"] and result["required"]
            assert await replication.journal(db) == rows
            assert all(not user.email for user in await db.scalars(select(User)))

    monkeypatch.setattr(settings, "cluster_enabled", True)
    monkeypatch.setattr(settings, "cluster_node_id", "right")
    request = replication.Delivery(target="right", challenge=secrets.token_hex(16), changes=rows)
    async with pair.right() as db:
        with pytest.raises(ValueError, match="recovery"):
            await replication.acknowledge(db, request)


@pytest.mark.parametrize("change", ["policy", "membership"])
async def test_delivery_confirmation_cannot_outlive_concurrent_changes(pair, monkeypatch, change):
    monkeypatch.setattr(settings, "cluster_enabled", True)
    async with pair.left.begin() as db:
        db.add(ClusterPeer(id="right", url="https://right.test"))
    # A stale in-memory peer must never receive an audit update.
    removed = manager.PeerNode("removed", "Removed", "https://removed.test")
    monkeypatch.setattr(manager, "_peers", {removed.id: removed})

    async def in_flight(rows, peers, *, publish):
        assert [p.id for p in peers] == ["right"]
        if change == "policy":
            await enable(pair.left, pair)
        else:
            async with pair.left.begin() as db:
                db.add(ClusterPeer(id="extra", url="https://extra.test"))
        return "confirmed"

    monkeypatch.setattr(replication, "_deliver", in_flight)
    async with pair.left() as db:
        result = await replication.policy_status(db, publish=False)
    assert result["delivery"] == "unverified"
    assert result["required"] == (change == "policy")
