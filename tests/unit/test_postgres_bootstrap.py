"""Bounded database bootstrap contract, with an optional real PostgreSQL fixture."""

import asyncio
import os

import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import database
from app.models.db import ModelCapability, Provider, User


async def _exercise_bootstrap(db_url, monkeypatch):
    engine = create_async_engine(db_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "AsyncSessionLocal", session_factory)
    try:
        async with engine.connect() as conn:
            existing = await conn.run_sync(lambda c: inspect(c).get_table_names())
            assert not existing, "test requires an empty disposable database"
        if engine.dialect.name == "postgresql":
            await asyncio.gather(database.init_db(), database.init_db())
        else:
            await database.init_db()
        async with session_factory() as session:
            session.add_all(
                [
                    User(id="fixture-user", username="fixture", password_hash="synthetic"),
                    Provider(
                        id="fixture-provider",
                        name="synthetic",
                        provider_type="grok-web",
                        enabled=False,
                        owner_company="manual",
                    ),
                    ModelCapability(
                        provider_id="fixture-provider",
                        model_id="synthetic-model",
                        native_tools=True,
                    ),
                ]
            )
            await session.commit()
        await database.init_db()
        await database.init_db()
        async with session_factory() as session:
            user = await session.get(User, "fixture-user")
            provider = await session.get(Provider, "fixture-provider")
            model = (
                await session.execute(
                    select(ModelCapability).where(ModelCapability.model_id == "synthetic-model")
                )
            ).scalar_one()
            assert user.username == "fixture"
            assert provider.owner_company == "manual"
            assert provider.enabled is False
            assert provider.manual_override_until is not None
            assert model.native_tools is False
            indexes = await session.execute(
                text("SELECT value FROM system_settings WHERE key='owner_company_backfill_applied'")
            )
            assert indexes.scalar_one() == "true"
    finally:
        await engine.dispose()


def test_sqlite_fresh_and_repeat_preserves_records(tmp_path, monkeypatch):
    asyncio.run(
        _exercise_bootstrap("sqlite+aiosqlite:///" + str(tmp_path / "fixture.db"), monkeypatch)
    )


def test_postgresql_fresh_and_repeat_preserves_records(monkeypatch):
    db_url = os.environ.get("LLMPROXY_TEST_POSTGRES_URL")
    if not db_url:
        pytest.skip("LLMPROXY_TEST_POSTGRES_URL is not configured")
    parsed = make_url(db_url)
    assert parsed.drivername == "postgresql+asyncpg" and parsed.database.startswith(
        "llmproxy_test_"
    )
    asyncio.run(_exercise_bootstrap(db_url, monkeypatch))


def test_postgresql_incomplete_schema_fails_without_modification(monkeypatch):
    db_url = os.environ.get("LLMPROXY_TEST_POSTGRES_PARTIAL_URL")
    if not db_url:
        pytest.skip("LLMPROXY_TEST_POSTGRES_PARTIAL_URL is not configured")
    parsed = make_url(db_url)
    assert parsed.drivername == "postgresql+asyncpg" and parsed.database.startswith(
        "llmproxy_test_"
    )

    async def run():
        engine = create_async_engine(db_url)
        monkeypatch.setattr(database, "engine", engine)
        try:
            async with engine.begin() as conn:
                existing = await conn.run_sync(lambda c: inspect(c).get_table_names())
                assert not existing, "test requires an empty disposable database"
                await conn.exec_driver_sql("CREATE TABLE users (id VARCHAR PRIMARY KEY)")
                await conn.exec_driver_sql("INSERT INTO users VALUES ('untouched')")
            with pytest.raises(RuntimeError, match="incomplete"):
                await database.init_db()
            async with engine.connect() as conn:
                assert (
                    await conn.exec_driver_sql("SELECT id FROM users")
                ).scalar_one() == "untouched"
                assert await conn.run_sync(lambda c: inspect(c).get_table_names()) == ["users"]
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_postgresql_existing_records_are_migrated_without_deletion(monkeypatch):
    db_url = os.environ.get("LLMPROXY_TEST_POSTGRES_EXISTING_URL")
    if not db_url:
        pytest.skip("LLMPROXY_TEST_POSTGRES_EXISTING_URL is not configured")
    parsed = make_url(db_url)
    assert parsed.drivername == "postgresql+asyncpg" and parsed.database.startswith(
        "llmproxy_test_"
    )

    async def run():
        engine = create_async_engine(db_url)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(database, "engine", engine)
        monkeypatch.setattr(database, "AsyncSessionLocal", session_factory)
        try:
            async with engine.begin() as conn:
                existing = await conn.run_sync(lambda c: inspect(c).get_table_names())
                assert not existing, "test requires an empty disposable database"
                await conn.run_sync(database.Base.metadata.create_all)
            async with session_factory() as session:
                session.add_all(
                    [
                        User(id="keep", username="keep", password_hash="synthetic"),
                        Provider(
                            id="codex",
                            name="old",
                            provider_type="codex-oauth",
                            enabled=False,
                            owner_company="manual",
                        ),
                        Provider(
                            id="grok",
                            name="old",
                            provider_type="grok-web",
                            enabled=True,
                        ),
                        ModelCapability(
                            provider_id="grok",
                            model_id="fixture-grok",
                            native_tools=True,
                        ),
                    ]
                )
                await session.commit()
            await database.init_db()
            await database.init_db()
            async with session_factory() as session:
                assert (await session.get(User, "keep")).username == "keep"
                provider = await session.get(Provider, "codex")
                assert provider.provider_type == "ChatGPT-oauth-plan"
                assert provider.owner_company == "manual"
                assert provider.manual_override_until is not None
                grok = await session.get(Provider, "grok")
                assert grok.owner_company is not None
                model = (
                    await session.execute(
                        select(ModelCapability).where(ModelCapability.model_id == "fixture-grok")
                    )
                ).scalar_one()
                assert model.native_tools is False
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_postgresql_wrong_named_unique_index_fails_closed(monkeypatch):
    db_url = os.environ.get("LLMPROXY_TEST_POSTGRES_BAD_INDEX_URL")
    if not db_url:
        pytest.skip("LLMPROXY_TEST_POSTGRES_BAD_INDEX_URL is not configured")
    parsed = make_url(db_url)
    assert parsed.drivername == "postgresql+asyncpg" and parsed.database.startswith(
        "llmproxy_test_"
    )

    async def run():
        engine = create_async_engine(db_url)
        monkeypatch.setattr(database, "engine", engine)
        try:
            async with engine.begin() as conn:
                assert not await conn.run_sync(lambda c: inspect(c).get_table_names())
                await conn.run_sync(database.Base.metadata.create_all)
                await conn.exec_driver_sql(
                    "CREATE INDEX ux_provider_ai_review_provider_id_captured_at ON pro"
                    "vider_ai_review(id)"
                )
            with pytest.raises(RuntimeError, match="unique index"):
                await database.init_db()
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_postgresql_missing_unique_constraint_fails_closed(monkeypatch):
    db_url = os.environ.get("LLMPROXY_TEST_POSTGRES_BAD_CONSTRAINT_URL")
    if not db_url:
        pytest.skip("LLMPROXY_TEST_POSTGRES_BAD_CONSTRAINT_URL is not configured")
    parsed = make_url(db_url)
    assert parsed.drivername == "postgresql+asyncpg" and parsed.database.startswith(
        "llmproxy_test_"
    )

    async def run():
        engine = create_async_engine(db_url)
        monkeypatch.setattr(database, "engine", engine)
        try:
            async with engine.begin() as conn:
                assert not await conn.run_sync(lambda c: inspect(c).get_table_names())
                await conn.run_sync(database.Base.metadata.create_all)
                await conn.exec_driver_sql("ALTER TABLE users DROP CONSTRAINT users_username_key")
            with pytest.raises(RuntimeError, match="unique constraints"):
                await database.init_db()
        finally:
            await engine.dispose()

    asyncio.run(run())
