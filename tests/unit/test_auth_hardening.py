import time
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request

from app.auth import admin
from app.auth.bootstrap import bootstrap_admin
from app.cluster.sync import apply_sync
from app.models.db import Base, User


@pytest.fixture
async def accounts(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(admin, "AsyncSessionLocal", factory)
    yield factory
    await engine.dispose()


async def test_explicit_first_login_and_no_bootstrap_after_tombstone(accounts):
    async with accounts() as db:
        assert await db.scalar(select(User.id)) is None
        with pytest.raises(ValueError, match="12 to 72"):
            await bootstrap_admin(db, "short")
        await bootstrap_admin(db, "test-initial-password")
        user = (await db.scalars(select(User))).one()
        assert user.username == "admin"
        assert admin.verify_password("test-initial-password", user.password_hash)
        with pytest.raises(ValueError, match="empty user table"):
            await bootstrap_admin(db, "test-second-password")
        user.deleted_at = datetime.now(UTC)
        await db.commit()
        with pytest.raises(ValueError, match="empty user table"):
            await bootstrap_admin(db, "test-second-password")


async def test_session_uses_current_role_and_live_user(accounts):
    async with accounts() as db:
        user = User(username="test-session", role="admin", password_hash="unused")
        db.add(user)
        await db.commit()
        token = await admin.create_session(user.id, user.username, user.role)
        request = Request(
            {"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]}
        )
        assert (await admin.require_admin(request)).role == "admin"
        user.role = "user"
        await db.commit()
        assert (await admin.require_any_user(request)).role == "user"
        with pytest.raises(HTTPException) as denied:
            await admin.require_admin(request)
        assert denied.value.status_code == 403
        user.deleted_at = datetime.now(UTC)
        await db.commit()
        with pytest.raises(HTTPException) as expired:
            await admin.require_any_user(request)
        assert expired.value.status_code == 401
        user.deleted_at = None
        user.role = "admin"
        user.last_user_edit_at = time.time()
        await db.commit()
        with pytest.raises(HTTPException) as stale:
            await admin.require_any_user(request)
        assert stale.value.status_code == 401


async def test_peer_role_edit_invalidates_existing_receiver_session(accounts):
    row = {
        "id": "test-replicated",
        "username": "test-peer",
        "role": "admin",
        "password_hash": "unused",
        "last_user_edit_at": time.time(),
    }
    async with accounts() as receiver:
        await apply_sync(receiver, {"source_node": "test-sender", "users": [row]})
        token = await admin.create_session(row["id"], row["username"], row["role"])
        assert (await admin._get_session(token))["role"] == "admin"
        row.update(role="user", last_user_edit_at=time.time())
        await apply_sync(receiver, {"source_node": "test-sender", "users": [row]})
        assert await admin._get_session(token) is None
