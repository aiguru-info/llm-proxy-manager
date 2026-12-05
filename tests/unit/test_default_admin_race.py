"""First-admin conflict handling across concurrent gateway sessions."""

import asyncio
import os
from datetime import UTC, datetime

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.auth.admin import ensure_default_admin
from app.models.db import Base, User


class _ReadBarrier:
    def __init__(self):
        self.arrived = 0
        self.ready = asyncio.Event()

    async def wait(self):
        self.arrived += 1
        if self.arrived == 2:
            self.ready.set()
        await asyncio.wait_for(self.ready.wait(), timeout=10)


class _RacingSession:
    """Pause each first SELECT after it has observed the empty table."""

    def __init__(self, session, barrier):
        self.session = session
        self.barrier = barrier
        self.first = True

    async def execute(self, statement):
        result = await self.session.execute(statement)
        if self.first:
            self.first = False
            await self.barrier.wait()
        return result

    def __getattr__(self, name):
        return getattr(self.session, name)


def test_postgres_two_first_admin_sessions_converge():
    url = os.environ.get("LLMPROXY_TEST_POSTGRES_ADMIN_RACE_URL")
    if not url:
        pytest.skip("LLMPROXY_TEST_POSTGRES_ADMIN_RACE_URL is not configured")
    parsed = make_url(url)
    assert parsed.drivername == "postgresql+asyncpg" and parsed.database.startswith(
        "llmproxy_test_"
    )

    async def run():
        engine = create_async_engine(url)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as conn:
                assert not await conn.run_sync(lambda c: inspect(c).get_table_names())
                await conn.run_sync(Base.metadata.create_all)
            barrier = _ReadBarrier()
            async with sessions() as a, sessions() as b:
                await asyncio.gather(
                    ensure_default_admin(_RacingSession(a, barrier)),
                    ensure_default_admin(_RacingSession(b, barrier)),
                )
            async with sessions() as session:
                users = (await session.execute(select(User))).scalars().all()
                assert len(users) == 1
                assert users[0].username == "admin" and users[0].deleted_at is None
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("username", ["retired", "admin"])
def test_tombstoned_users_are_not_revived(tmp_path, username):
    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///" + str(tmp_path / "fixture.db"))
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with sessions() as session:
                session.add(
                    User(
                        id="old",
                        username=username,
                        password_hash="original",
                        deleted_at=datetime.now(UTC),
                    )
                )
                await session.commit()
                if username == "admin":
                    with pytest.raises(IntegrityError):
                        await ensure_default_admin(session)
                else:
                    await ensure_default_admin(session)
            async with sessions() as session:
                old = await session.get(User, "old")
                assert old.deleted_at is not None and old.password_hash == "original"
                active = (
                    (await session.execute(select(User).where(User.deleted_at.is_(None))))
                    .scalars()
                    .all()
                )
                assert [u.username for u in active] == ([] if username == "admin" else ["admin"])
        finally:
            await engine.dispose()

    asyncio.run(run())
