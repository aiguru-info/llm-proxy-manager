"""Deletion records must survive reordered and overlapping peer deliveries."""

import asyncio
import logging
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.auth.keys import generate_api_key
from app.cluster import sync, sync_handlers
from app.models.db import ApiKey, Base

REMOVED = datetime(2026, 1, 2, 12)


def identity(label="test"):
    return {
        "id": label,
        "key_hash": generate_api_key()[1],
        "name": label,
        "key_prefix": "test",
        "enabled": True,
        "last_user_edit_at": 1,
        "total_cost_usd": 0.5,
    }


def retired(key, when=REMOVED.isoformat()):
    return {**key, "deleted_at": when, "enabled": False}


@pytest_asyncio.fixture
async def sessions(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'peer.db'}")
    monkeypatch.setattr(sync, "_peer_key_costs", {})
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def deliver(sessions, *changes):
    async with sessions() as db:
        await sync.apply_sync(db, {"source_node": "test", "api_keys": list(changes)})


async def check_removed(sessions):
    async with sessions() as db:
        saved = (await db.scalars(select(ApiKey))).one()
        assert saved.deleted_at == REMOVED and not saved.enabled
        assert saved.encrypted_key is None


@pytest.mark.parametrize("first", ["active", "deleted", "same delivery"])
async def test_ordinary_edits_cannot_restore_deleted_keys(sessions, first):
    key = identity()
    deleted = retired(key)
    if first == "same delivery":
        await deliver(sessions, deleted, key)
    else:
        if first == "active":
            await deliver(sessions, key)
        await deliver(sessions, deleted)
        await deliver(sessions, {**key, "last_user_edit_at": 10})
    await check_removed(sessions)
    await deliver(sessions, {**retired(key, "2026-01-01T01:00:00"), "enabled": True})
    await check_removed(sessions)


@pytest.mark.parametrize("when", ["2026-01-02T12:00:00Z", "2026-01-02T14:00:00+02:00"])
async def test_repeated_deletions_are_compared_as_utc(sessions, when):
    key = identity()
    await deliver(sessions, key)
    await deliver(sessions, retired(key, REMOVED.replace(tzinfo=UTC)))
    await deliver(sessions, retired(key, when))
    await check_removed(sessions)


async def test_bad_timestamp_is_reported_without_including_its_value(sessions, caplog):
    key = identity()
    await deliver(sessions, key)
    assert sync._peer_key_costs == {"test": {"test": 0.5}}
    invalid = retired(identity("other"), {"unexpected": "fixture-marker"})
    with caplog.at_level(logging.WARNING):
        with pytest.raises(sync.PartialSyncError) as exc:
            await deliver(sessions, invalid, retired(key))
    assert exc.value.sections == ["api_keys"]
    assert "fixture-marker" not in caplog.text
    assert sync._peer_key_costs == {"test": {"test": 0.5}}
    await check_removed(sessions)


async def test_overlapping_creation_and_removal(sessions, monkeypatch):
    entering_commit = asyncio.Event()
    contender = asyncio.Event()

    class ObservedLock(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                contender.set()
            return await super().acquire()

    monkeypatch.setattr(sync, "_api_key_sync_lock", ObservedLock(), raising=False)
    key = identity()

    async def send(row, first):
        async with sessions() as db:
            commit = db.commit

            async def pause():
                if first and any(isinstance(item, ApiKey) for item in db.new):
                    entering_commit.set()
                    await contender.wait()
                await commit()

            db.commit = pause
            await sync.apply_sync(db, {"api_keys": [row]})
            contender.set()

    async with asyncio.timeout(5):
        async with asyncio.TaskGroup() as group:
            group.create_task(send(key, True))
            await entering_commit.wait()
            group.create_task(send(retired(key), False))
    await check_removed(sessions)


async def test_sparse_deletion_updates_known_key_without_accepting_incomplete_insert(sessions):
    key = identity()
    await deliver(sessions, key)
    when = REMOVED.isoformat()
    unknown = {"key_hash": identity("other")["key_hash"], "deleted_at": when}
    known = {"key_hash": key["key_hash"], "deleted_at": when}
    with pytest.raises(sync.PartialSyncError):
        await deliver(sessions, unknown, known)
    await check_removed(sessions)


async def test_same_batch_deletion_drops_earlier_peer_cost(sessions):
    key = identity()
    await deliver(sessions, key, retired(key))
    await check_removed(sessions)
    assert sync._peer_key_costs == {"test": {}}


def test_timestamp_warning_has_type_only(caplog):
    with caplog.at_level(logging.WARNING):
        assert sync_handlers._parse_iso_keep_naive({"unexpected": "fixture-marker"}) is None
    assert "dict" in caplog.text
    assert "fixture-marker" not in caplog.text
