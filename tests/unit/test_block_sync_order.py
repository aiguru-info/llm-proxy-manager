"""A delayed peer must not revert a newer administrator block or removal."""

import asyncio
from datetime import datetime, timedelta
from itertools import permutations

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.cluster import sync
from app.models.db import Base, BlockedIp

ADDRESS = "192.0.2.31"
TIMES = [datetime(2026, 1, 1) + timedelta(hours=i) for i in range(4)]


def change(start, end=None):
    return {
        "ip": ADDRESS,
        "added_at": TIMES[start].isoformat(),
        "deleted_at": None if end is None else TIMES[end].isoformat(),
        "reason": f"change {start}",
        "added_by": f"operator {start}",
    }


@pytest_asyncio.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'blocks.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def deliver(sessions, *rows):
    async with sessions() as db:
        changed = await sync._apply_blocked_ips(db, list(rows))
        await db.commit()
        return changed


async def current(sessions):
    async with sessions() as db:
        row = await db.get(BlockedIp, ADDRESS)
        return row.added_at, row.deleted_at, row.reason, row.added_by


@pytest.mark.parametrize("removed", [False, True])
async def test_every_delivery_order_and_replay(sessions, removed):
    events = [change(0), change(0, 1), change(2)]
    if removed:
        events.append(change(2, 3))
    for order in permutations(events):
        async with sessions() as db:
            await db.execute(BlockedIp.__table__.delete())
            await db.commit()
        for event in order:
            await deliver(sessions, event)
        state = await current(sessions)
        assert state == (TIMES[2], TIMES[3] if removed else None, "change 2", "operator 2")
        assert not await deliver(sessions, *order)
        assert await current(sessions) == state


async def test_offset_normalization_and_removal_at_same_instant(sessions):
    assert await deliver(sessions, change(0))
    live = {**change(2), "added_at": "2026-01-01T05:00:00+03:00"}
    assert await deliver(sessions, live)
    assert (await current(sessions))[0] == TIMES[2]
    assert not await deliver(sessions, {**change(0, 1), "deleted_at": "2026-01-01T01:00:00Z"})
    assert await deliver(sessions, change(2, 2))
    assert not await deliver(sessions, live)
    assert (await current(sessions))[1] == TIMES[2]


async def test_newer_time_is_saved_even_when_metadata_is_unchanged(sessions):
    assert await deliver(sessions, change(0))
    assert await deliver(sessions, {**change(0), "added_at": TIMES[2]})
    assert not await deliver(sessions, change(0, 1))
    assert (await current(sessions))[:2] == (TIMES[2], None)


async def test_invalid_times_do_not_invent_a_new_change(sessions):
    assert not await deliver(sessions, change(0, 1))
    for bad in ("broken", 123, True):
        assert not await deliver(sessions, {**change(2), "deleted_at": bad})
        assert not await deliver(sessions, {**change(2), "added_at": bad})
    assert (await current(sessions))[1] == TIMES[1]


async def test_overlapping_deliveries_see_the_previous_commit(sessions, monkeypatch):
    entering_commit = asyncio.Event()
    contender = asyncio.Event()

    class ObservedLock(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                contender.set()
            return await super().acquire()

    monkeypatch.setattr(sync, "_block_sync_lock", ObservedLock(), raising=False)

    async def send(row, first):
        async with sessions() as db:
            commit = db.commit

            async def pause_before_insert():
                if any(isinstance(item, BlockedIp) for item in db.new):
                    if first:
                        entering_commit.set()
                        await contender.wait()
                    else:
                        contender.set()
                await commit()

            db.commit = pause_before_insert
            await sync.apply_sync(db, {"blocked_ips": [row]})

    async with asyncio.timeout(5):
        async with asyncio.TaskGroup() as group:
            group.create_task(send(change(2), True))
            await entering_commit.wait()
            group.create_task(send(change(0, 1), False))
    assert (await current(sessions))[:2] == (TIMES[2], None)


async def test_cache_invalidation_waits_for_commit_and_ignores_replay(sessions, monkeypatch):
    from app.middleware import ip_block

    cleared = []
    monkeypatch.setattr(ip_block, "_clear_cache_for_tests", lambda: cleared.append(True))
    payload = {"blocked_ips": [change(0)]}
    async with sessions() as db:
        commit = db.commit

        async def fail_write():
            if any(isinstance(item, BlockedIp) for item in db.new):
                await db.flush()
                raise RuntimeError("fixture commit interrupted")
            await commit()

        db.commit = fail_write
        with pytest.raises(sync.PartialSyncError):
            await sync.apply_sync(db, payload)
    assert not cleared
    async with sessions() as db:
        assert await db.get(BlockedIp, ADDRESS) is None
        await sync.apply_sync(db, payload)
        assert len(cleared) == 1
        await sync.apply_sync(db, payload)
        assert len(cleared) == 1
        await sync.apply_sync(db, {"blocked_ips": [change(0, 1)]})
        assert len(cleared) == 2
