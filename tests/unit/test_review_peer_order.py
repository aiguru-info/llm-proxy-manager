"""Manual block decisions survive delayed claims, retries and peer replays."""

from datetime import datetime, timedelta
from itertools import permutations
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.cluster.sync_handlers import _apply_blocked_ips
from app.models.db import BlockedIp
from app.monitoring.ai_rate_limiter import _apply_review_block

IP = "192.0.2.19"
START = datetime(2026, 2, 1)


def _time(second):
    return START + timedelta(seconds=second)


def _manual(added=1, removed=None):
    return {
        "ip": IP,
        "added_by": "operator",
        "added_at": _time(added).isoformat(),
        "deleted_at": _time(removed).isoformat() if removed else None,
        "reason": "manual",
    }


@pytest_asyncio.fixture
async def sessions():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(BlockedIp.__table__.create)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def _decision(sessions, *, manual=False, previous=None, stamp=20, undo=False):
    review = SimpleNamespace(api_key_id="sample", captured_at=_time(stamp), suggested_block_ip=IP)
    async with sessions() as db:
        if previous:
            await _apply_blocked_ips(db, [previous])
            await db.flush()
        assert await _apply_review_block(db, review, _time(stamp), manual=manual)
        await db.flush()
        row = await db.get(BlockedIp, IP)
        return {
            "ip": IP,
            "added_by": row.added_by,
            "added_at": row.added_at.isoformat(),
            "reason": row.reason,
            "review_context": row.review_context,
            "deleted_at": _time(stamp + 1).isoformat() if undo else None,
        }


async def _all_orders(sessions, rows, winner):
    for order in permutations(rows):
        async with sessions() as db:
            for event in order:
                await _apply_blocked_ips(db, [event])
                await db.flush()
                db.expire_all()
            assert not await _apply_blocked_ips(db, list(reversed(order)))
            row = await db.get(BlockedIp, IP)
            assert row.added_by == winner["added_by"]
            assert row.added_at.isoformat() == winner["added_at"]
            deleted = row.deleted_at.isoformat() if row.deleted_at else None
            assert deleted == winner["deleted_at"]
            assert row.review_context == winner.get("review_context")


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("removed", [None, 2])
async def test_unaware_peer_cannot_replace_manual_action(sessions, manual, removed):
    claim = await _decision(sessions, manual=manual)
    decision = _manual(removed=removed)
    await _all_orders(sessions, [claim, decision], decision)


async def test_explicit_review_can_replace_only_the_known_removal(sessions):
    removal = _manual(removed=2)
    approved = await _decision(sessions, manual=True, previous=removal)
    await _all_orders(sessions, [_manual(), removal, approved], approved)
    # Both direct edits happened before the late approval, on another node.
    for newer in (_manual(3), _manual(3, 4)):
        await _all_orders(sessions, [approved, removal, newer], newer)


async def test_undo_and_reapproval_do_not_erase_another_operators_block(sessions):
    removal = _manual(removed=2)
    claim = await _decision(sessions, manual=True, previous=removal)
    undo = await _decision(sessions, manual=True, previous=removal, undo=True)
    retry = await _decision(sessions, manual=True, previous=undo, stamp=30)
    await _all_orders(sessions, [claim, undo, removal], undo)
    await _all_orders(sessions, [claim, undo, retry], retry)
    await _all_orders(sessions, [undo, _manual(3), retry], _manual(3))


async def test_incomplete_or_older_peer_cannot_prove_reapproval(sessions):
    removal = _manual(removed=2)
    claim = await _decision(sessions, manual=True, previous=removal)
    legacy = dict(claim)
    del legacy["review_context"]
    await _all_orders(sessions, [legacy, removal], removal)
    async with sessions() as db:
        await _apply_blocked_ips(db, [removal])
        await db.flush()
        for invalid in ({}, "unknown", {**claim["review_context"], "manual": "bad"}):
            assert not await _apply_blocked_ips(db, [{**claim, "review_context": invalid}])
        assert (await db.get(BlockedIp, IP)).deleted_at == _time(2)


async def test_undo_cannot_remove_a_different_newer_review(sessions):
    older = await _decision(sessions, stamp=5)
    undone = await _decision(sessions, stamp=5, undo=True)
    newer = await _decision(sessions, stamp=8)
    await _all_orders(sessions, [older, undone, newer], newer)
