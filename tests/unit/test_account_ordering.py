"""An accepted account change must outrank the state it edits on either node."""

import asyncio
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import auth, users
from app.auth import admin
from app.cluster.manager import _user_row
from app.cluster.sync import apply_sync
from app.models import database
from app.models.db import Session, User
from app.models.db_user import LoginPolicyChange, PasswordResetToken

NOW = 10_000.0


@pytest.fixture
async def pair(tmp_path, monkeypatch):
    engines = [create_async_engine(f"sqlite+aiosqlite:///{tmp_path / n}") for n in ("a", "b")]
    factories = [async_sessionmaker(engine, expire_on_commit=False) for engine in engines]
    for module in (users, admin):
        monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: NOW))
    monkeypatch.setattr(users, "hash_password", lambda _: "replacement")
    monkeypatch.setattr(users, "push_user_edits", AsyncMock(return_value={}))
    monkeypatch.setattr(admin, "AsyncSessionLocal", factories[1])
    monkeypatch.setattr(auth, "verify_password", lambda _, saved: saved == "initial")
    try:
        for engine, factory in zip(engines, factories, strict=True):
            async with engine.begin() as conn:
                for model in (Session, User, PasswordResetToken, LoginPolicyChange):
                    await conn.run_sync(model.__table__.create)
            async with factory.begin() as db:
                db.add(
                    User(
                        id="one",
                        username="one",
                        password_hash="initial",
                        created_at=datetime(2025, 1, 1),
                    )
                )
        yield factories
    finally:
        for engine in engines:
            await engine.dispose()


async def deliver(factory, row):
    async with factory() as db:
        await apply_sync(db, {"user_edits_only": True, "users": [row]})


async def snapshot(factory):
    async with factory() as db:
        return _user_row(await db.get(User, "one"))


@pytest.mark.parametrize("edit", ["password", "email", "reset", "delete", "bulk", "restore"])
async def test_local_edit_after_a_fast_peer_survives_replay(pair, edit):
    peer, local = pair
    async with peer.begin() as db:
        user = await db.get(User, "one")
        user.last_user_edit_at = NOW + 2
        if edit == "restore":
            user.deleted_at = datetime(2026, 1, 1)
        prior = _user_row(user)
    async with local() as db:
        # Retain an old ORM object across delivery to check the locked re-read.
        cached = await db.get(User, "one")
        await deliver(local, prior)
        async with local.begin() as legacy:
            legacy.add(
                Session(
                    token="legacy",
                    user_id="one",
                    username="one",
                    role="user",
                    created_at=NOW + 5,
                    last_seen_at=NOW,
                )
            )
        if edit == "restore":
            await users.create_user(users.UserCreate(username="one", password="synthetic"), db)
        elif edit == "bulk":
            await users.bulk_delete_users(
                users.BulkDeleteBody(ids=["one"]), db, admin=SimpleNamespace(username="operator")
            )
        elif edit == "delete":
            await users.delete_user("one", db)
        elif edit == "reset":
            await users.admin_reset_password("one", users.AdminResetBody(password="synthetic"), db)
        else:
            value = "synthetic" if edit == "password" else "one@example.invalid"
            await users.update_user("one", users.UserUpdate(**{edit: value}), db)
        assert cached.last_user_edit_at > prior["last_user_edit_at"]
        assert await db.get(Session, "legacy") is None
    changed = await snapshot(local)
    await deliver(peer, changed)
    await deliver(local, prior)
    for factory in pair:
        assert await snapshot(factory) == changed


async def test_concurrent_local_edits_advance_twice_after_fast_peer(pair):
    _, local = pair
    await deliver(local, dict(await snapshot(local), last_user_edit_at=NOW + 2))

    async def change(**fields):
        async with local() as db:
            user = await db.get(User, "one")
            await users.update_user("one", users.UserUpdate(**fields), db)
            return user.last_user_edit_at

    first, second = sorted(
        await asyncio.gather(change(password="synthetic"), change(email="one@example.invalid"))
    )
    assert NOW + 2 < first < second
    row = await snapshot(local)
    assert row["email"] == "one@example.invalid" and row["password_hash"] == "replacement"


async def login(factory):
    async with factory() as db:
        await auth.login(auth.LoginRequest(username="one", password="synthetic"), Response(), db)
    async with factory() as db:
        return (await db.scalars(select(Session))).one()


@pytest.mark.parametrize("stamp", [NOW + 2, NOW - 2, None])
async def test_session_bound_to_authenticated_edit_and_local_idle_time(pair, stamp):
    _, local = pair
    row = dict(await snapshot(local), last_user_edit_at=stamp)
    await deliver(local, row)
    session = await login(local)
    assert session.authenticated_user_edit_at == (stamp or 0.0)
    assert session.created_at == session.last_seen_at == NOW
    await deliver(local, row)
    assert await admin._get_session(session.token)
    await admin.touch_session(session.token)
    # Even when the peer is behind our login time, an accepted edit revokes.
    await deliver(local, dict(row, last_user_edit_at=(stamp or 0) + 1, password_hash="changed"))
    assert await admin._get_session(session.token) is None


async def test_edit_between_authentication_and_session_insert(pair, monkeypatch):
    _, local = pair
    row = dict(await snapshot(local), last_user_edit_at=NOW - 2)
    await deliver(local, row)

    async def interleave(*args):
        await deliver(local, dict(row, last_user_edit_at=NOW - 1, password_hash="changed"))
        return await admin.create_session(*args)

    monkeypatch.setattr(auth, "create_session", interleave)
    session = await login(local)
    assert await admin._get_session(session.token) is None


async def test_idle_expiry_ignores_peer_clock(pair, monkeypatch):
    _, local = pair
    await deliver(local, dict(await snapshot(local), last_user_edit_at=NOW + 2))
    session = await login(local)
    monkeypatch.setattr(admin.time, "time", lambda: NOW + admin.SESSION_TTL_SEC + 1)
    assert await admin._get_session(session.token) is None


async def test_legacy_session_upgrade_old_writer_and_lagging_peer(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'legacy'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "AsyncSessionLocal", factory)
    monkeypatch.setattr(admin, "AsyncSessionLocal", factory)
    now = time.time()
    insert = (
        "INSERT INTO sessions(token,user_id,username,role,created_at,last_seen_at) "
        "VALUES (?, 'one', 'one', 'user', ?, ?)"
    )
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql(
                "CREATE TABLE sessions(token TEXT PRIMARY KEY, user_id TEXT, username TEXT, "
                "role TEXT, created_at REAL, last_seen_at REAL)"
            )
            await conn.exec_driver_sql(insert, ("valid", now, now))
            await conn.exec_driver_sql(insert, ("stale", now - 4, now))
        await database.init_db()
        await database.init_db()
        async with engine.begin() as conn:
            await conn.exec_driver_sql(insert, ("rollback", now, now))
        async with factory.begin() as db:
            db.add(
                User(id="one", username="one", password_hash="initial", last_user_edit_at=now - 2)
            )
        assert await admin._get_session("stale") is None
        await deliver(factory, await snapshot(factory))
        assert await admin._get_session("valid")
        assert await admin._get_session("rollback")
        await deliver(factory, dict(await snapshot(factory), last_user_edit_at=now - 1))
        assert await admin._get_session("valid") is None
        assert await admin._get_session("rollback") is None
    finally:
        await engine.dispose()
