"""Exercise local reset links across two isolated nodes with synthetic mail."""

import asyncio
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import auth, users
from app.cluster.manager import _user_row
from app.cluster.sync import PartialSyncError, apply_sync
from app.models.db import Base, Session
from app.models.db_user import PasswordResetToken, User

REQUEST = SimpleNamespace(
    client=SimpleNamespace(host="192.0.2.1"), base_url="https://example.invalid/", headers={}
)


@pytest.fixture
async def nodes(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "_reset_attempts", {})
    for module in (auth, users):
        monkeypatch.setattr(module, "push_user_edits", AsyncMock(return_value={}))
    monkeypatch.setattr("app.auth.admin.hash_password", lambda _: "changed")
    monkeypatch.setattr(users, "hash_password", lambda _: "changed")
    engines = [create_async_engine(f"sqlite+aiosqlite:///{tmp_path / node}") for node in ("a", "b")]
    sessions = [async_sessionmaker(engine, expire_on_commit=False) for engine in engines]
    try:
        for engine, factory in zip(engines, sessions, strict=True):
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with factory.begin() as db:
                for name in ("left", "right"):
                    db.add(
                        User(
                            id=name,
                            username=name,
                            email=f"{name}@example.invalid",
                            password_hash="initial",
                            last_user_edit_at=1.0,
                        )
                    )
        yield sessions
    finally:
        for engine in engines:
            await engine.dispose()


@pytest.fixture
def issue(monkeypatch):
    mail = AsyncMock(return_value=True)
    monkeypatch.setattr("app.utils.mailer.send_email_async", mail)
    monkeypatch.setattr("app.utils.mailer.render_password_reset_email", lambda url, *_: url)

    async def request_link(factory, username="left", email=None):
        mail.reset_mock()
        async with factory() as db:
            result = await auth.password_reset_request(
                auth.PasswordResetRequest(identifier=username), REQUEST, db
            )
        assert result == auth._RESET_GENERIC
        assert mail.await_count == 1
        to, _, url = mail.await_args.args
        assert to == (email or f"{username}@example.invalid")
        return parse_qs(urlsplit(url).query)["token"][0]

    return request_link


async def confirm(factory, link):
    async with factory() as db:
        try:
            result = await auth.password_reset_confirm(
                auth.PasswordResetConfirm(token=link, new_password="synthetic"), REQUEST, db
            )
        except HTTPException as exc:
            assert exc.detail == "This reset link is invalid or has expired"
            return exc.status_code
        assert result["ok"]
        return 200


async def deliver(factory, *rows):
    async with factory() as db:
        await apply_sync(db, {"user_edits_only": True, "users": list(rows)})


@pytest.mark.parametrize("edit", ["password", "email", "legacy", "role", "restore"])
async def test_accepted_peer_edit_revokes_only_older_local_links(nodes, issue, edit):
    sender, receiver = nodes
    old = await issue(receiver)
    other = await issue(receiver, "right")
    async with sender.begin() as db:
        user = await db.get(User, "left")
        user.last_user_edit_at = 2.0  # Even when the sending clock lags local issuance.
        if edit in ("password", "legacy"):
            user.password_hash = "replacement"
        elif edit == "email":
            user.email = "replacement@example.invalid"
        elif edit == "role":
            user.role = "admin"
        else:
            user.deleted_at = datetime(2026, 1, 1)
        row = _user_row(user)
    if edit == "legacy":
        row.pop("email")
        row["id"] = "different-peer-id"  # Receiver recovers the account by username.
    await deliver(receiver, row)
    if edit == "restore":
        assert await confirm(receiver, old) == 400
        row.update(deleted_at=None, last_user_edit_at=3.0)
        await deliver(receiver, row)
    assert await confirm(receiver, old) == 400
    async with receiver() as db:
        assert (await db.get(User, "left")).password_hash == row["password_hash"]
    fresh = await issue(receiver, email=row.get("email"))
    await deliver(
        receiver, row, dict(row, last_user_edit_at=1.0), dict(row, last_user_edit_at=None)
    )
    assert await confirm(receiver, fresh) == 200
    assert await confirm(receiver, other) == 200


@pytest.mark.parametrize("edit", ["email", "clear", "delete", "bulk"])
async def test_local_account_edits_spend_outstanding_links(nodes, issue, edit):
    _, factory = nodes
    old = await issue(factory)
    async with factory() as db:
        if edit in ("delete", "bulk"):
            if edit == "delete":
                await users.delete_user("left", db)
            else:
                await users.bulk_delete_users(
                    users.BulkDeleteBody(ids=["left"]), db, admin=SimpleNamespace(username="right")
                )
            assert await db.scalar(select(PasswordResetToken.used_at)) is not None
            await users.create_user(
                users.UserCreate(
                    username="left", password="synthetic", email="new@example.invalid"
                ),
                db,
            )
        else:
            address = "" if edit == "clear" else "new@example.invalid"
            await users.update_user("left", users.UserUpdate(email=address), db)
    assert await confirm(factory, old) == 400


@pytest.mark.parametrize("same_link", [False, True])
async def test_concurrent_confirmations_allow_exactly_one_success(nodes, issue, same_link):
    _, factory = nodes
    first = await issue(factory)
    second = first if same_link else await issue(factory)
    async with factory.begin() as db:
        db.add(
            Session(
                token="legacy",
                user_id="left",
                username="left",
                role="user",
                created_at=time.time() + 2,
                last_seen_at=time.time(),
            )
        )
    outcomes = await asyncio.gather(confirm(factory, first), confirm(factory, second))
    assert sorted(outcomes) == [200, 400]
    async with factory() as db:
        assert await db.get(Session, "legacy") is None
    assert await confirm(factory, first) == 400
    assert await confirm(factory, second) == 400


@pytest.mark.parametrize("offset", [0.0, 60.0])
async def test_pre_upgrade_link_and_new_link_after_equal_or_future_edit(nodes, issue, offset):
    _, factory = nodes
    old = await issue(factory)
    async with factory.begin() as db:
        # Simulate old code applying an edit without spending reset tokens.
        issued = await db.scalar(select(PasswordResetToken.created_at))
        user = await db.get(User, "left")
        user.last_user_edit_at = issued + offset
    assert await confirm(factory, old) == 400
    fresh = await issue(factory)
    async with factory() as db:
        token = await db.scalar(
            select(PasswordResetToken).where(
                PasswordResetToken.token_hash == auth._hash_reset_token(fresh)
            )
        )
        assert token.created_at > issued + offset
        assert token.expires_at <= time.time() + auth.RESET_TTL_MINUTES * 60
    assert await confirm(factory, fresh) == 200
    async with factory() as db:
        assert (await db.get(User, "left")).last_user_edit_at > issued + offset


async def test_late_duplicate_cannot_revoke_newer_link(nodes, issue):
    _, factory = nodes
    async with factory() as slow:
        cached = await slow.get(User, "left")
        row = dict(_user_row(cached), last_user_edit_at=2.0)
        await deliver(factory, row)
        fresh = await issue(factory)
        await apply_sync(slow, {"user_edits_only": True, "users": [row]})
    assert await confirm(factory, fresh) == 200


async def test_rolled_back_peer_edit_and_noop_local_edit_preserve_link(nodes, issue, monkeypatch):
    _, factory = nodes
    link = await issue(factory)
    async with factory() as db:
        row = dict(_user_row(await db.get(User, "left")), last_user_edit_at=2.0, role="admin")
        monkeypatch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("fixture")))
        with pytest.raises(PartialSyncError):
            await apply_sync(db, {"user_edits_only": True, "users": [row]})
    async with factory() as db:
        user = await db.get(User, "left")
        assert user.role == "user"
        await users.update_user("left", users.UserUpdate(email=user.email), db)
    assert await confirm(factory, link) == 200
