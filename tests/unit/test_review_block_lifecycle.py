"""Block reviews can undo only their own still-current action."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.ai_rate_limiter import apply_review, revert_review
from app.api.blocked_ips import BlockedIpAdd, add_blocked_ip, remove_blocked_ip
from app.auth.keys import generate_api_key
from app.cluster.sync_handlers import _apply_blocked_ips
from app.middleware import ip_block
from app.models.db import ApiKey, ApiKeyAiReview, BlockedIp

IP = "192.0.2.26"
ADMIN = SimpleNamespace(username="operator")
KEY = "example"


@pytest_asyncio.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'reviews.db'}")
    try:
        async with engine.begin() as conn:
            for table in (ApiKey, ApiKeyAiReview, BlockedIp):
                await conn.run_sync(table.__table__.create)
        make = async_sessionmaker(engine, expire_on_commit=False)
        async with make() as db:
            db.add(ApiKey(id=KEY, key_prefix="sample", key_hash=generate_api_key()[1], name=KEY))
            db.add(
                ApiKeyAiReview(
                    id=1,
                    api_key_id=KEY,
                    suggested_block_ip=IP,
                    llm_verdict="block_ip",
                    suggested_action="block_ip",
                    llm_reasoning="test model input",
                )
            )
            await db.commit()
        yield make
    finally:
        await engine.dispose()


async def test_rollback_preserves_removal_for_peer_replay(sessions):
    async with sessions() as db:
        assert (await apply_review(KEY, 1, db))["review"]["applied_at"]
        assert (await apply_review(KEY, 1, db))["already_applied"]
    async with sessions() as db:
        row = await db.get(BlockedIp, IP)
        assert row.deleted_at is None and row.added_by.startswith("ai-rate-limiter")
        sent = {"ip": IP, "added_at": row.added_at.isoformat(), "added_by": row.added_by}
        assert (await revert_review(KEY, 1, db))["review"]["reverted_at"]
        assert (await revert_review(KEY, 1, db))["already_reverted"]
    async with sessions() as db:
        row = await db.get(BlockedIp, IP)
        assert row and row.deleted_at >= row.added_at
        assert not await _apply_blocked_ips(db, [sent])


async def test_review_cannot_claim_existing_operator_block(sessions):
    async with sessions() as db:
        await add_blocked_ip(BlockedIpAdd(ip=IP, reason="manual"), db, ADMIN)
    async with sessions() as db:
        with pytest.raises(HTTPException) as conflict:
            await apply_review(KEY, 1, db)
    assert conflict.value.status_code == 409
    async with sessions() as db:
        assert (await db.get(ApiKeyAiReview, 1)).applied_at is None
        assert (await db.get(BlockedIp, IP)).added_by == ADMIN.username


@pytest.mark.parametrize("remove_first", [False, True])
async def test_newer_admin_action_survives_undo(sessions, remove_first):
    async with sessions() as db:
        await apply_review(KEY, 1, db)
    async with sessions() as db:
        original = (await db.get(BlockedIp, IP)).added_at
        if remove_first:
            await remove_blocked_ip(IP, db)
        await add_blocked_ip(BlockedIpAdd(ip=IP, reason="operator edit"), db, ADMIN)
    async with sessions() as db:
        with pytest.raises(HTTPException) as conflict:
            await revert_review(KEY, 1, db)
    assert conflict.value.status_code == 409
    async with sessions() as db:
        current = await db.get(BlockedIp, IP)
        assert current.added_by == ADMIN.username and current.deleted_at is None
        assert current.added_at > original
        assert (await db.get(ApiKeyAiReview, 1)).reverted_at is None


async def test_older_unverifiable_review_preserves_live_block(sessions):
    async with sessions() as db:
        stamp = datetime.now(UTC) - timedelta(minutes=5)
        review = await db.get(ApiKeyAiReview, 1)
        review.applied_at = stamp
        review.applied_action = "block_ip"
        db.add(BlockedIp(ip=IP, added_by="ai-rate-limiter (review 1)", added_at=stamp))
        await db.commit()
    async with sessions() as db:
        with pytest.raises(HTTPException) as conflict:
            await revert_review(KEY, 1, db)
    assert conflict.value.status_code == 409
    async with sessions() as db:
        assert (await db.get(BlockedIp, IP)).deleted_at is None


@pytest.mark.parametrize("undo", [False, True])
async def test_cache_preserved_on_failed_commit(sessions, monkeypatch, undo):
    if undo:
        async with sessions() as db:
            await apply_review(KEY, 1, db)
    clear = Mock()
    monkeypatch.setattr(ip_block, "_clear_cache_for_tests", clear)
    async with sessions() as db:
        with pytest.raises(RuntimeError, match="test failure"):
            monkeypatch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("test failure")))
            await (revert_review if undo else apply_review)(KEY, 1, db)
    clear.assert_not_called()
    async with sessions() as db:
        row = await db.get(BlockedIp, IP)
        assert (row is not None and row.deleted_at is None) is undo


async def test_review_revert_works_on_peer_with_another_review_id(sessions):
    async with sessions() as db:
        await apply_review(KEY, 1, db)
    async with sessions() as db:
        row = await db.get(ApiKeyAiReview, 1)
        row.id = 42
        await db.commit()
    async with sessions() as db:
        await revert_review(KEY, 42, db)
    async with sessions() as db:
        assert (await db.get(BlockedIp, IP)).deleted_at


async def test_operator_takes_ownership_even_without_reason(sessions):
    async with sessions() as db:
        await apply_review(KEY, 1, db)
    async with sessions() as db:
        await add_blocked_ip(BlockedIpAdd(ip=IP), db, ADMIN)
    async with sessions() as db:
        with pytest.raises(HTTPException) as conflict:
            await revert_review(KEY, 1, db)
        assert conflict.value.status_code == 409
        assert (await db.get(BlockedIp, IP)).added_by == ADMIN.username


async def test_only_an_admin_can_reapply_after_removal(sessions):
    from app.monitoring.ai_rate_limiter import _apply_suggestion

    async with sessions() as db:
        await add_blocked_ip(BlockedIpAdd(ip=IP), db, ADMIN)
        await remove_blocked_ip(IP, db)
    async with sessions() as db:
        key, review = await db.get(ApiKey, KEY), await db.get(ApiKeyAiReview, 1)
        assert not await _apply_suggestion(db, key, review, 5)
        assert review.applied_at is review.applied_action is None
        await db.commit()
    async with sessions() as db:
        assert (await db.get(BlockedIp, IP)).deleted_at
        await apply_review(KEY, 1, db)
    async with sessions() as db:
        row = await db.get(BlockedIp, IP)
        assert row.deleted_at is None and row.reason != "test model input"
        assert row.added_at == (await db.get(ApiKeyAiReview, 1)).applied_at


@pytest.mark.parametrize("action", ["throttle_rpm", "disable"])
async def test_key_actions_still_revert(sessions, action):
    async with sessions() as db:
        (await db.get(ApiKey, KEY)).rate_limit_rpm = 90
        (await db.get(ApiKeyAiReview, 1)).suggested_action = action
        await db.commit()
    async with sessions() as db:
        await apply_review(KEY, 1, db)
        row = await db.get(ApiKey, KEY)
        assert row.rate_limit_rpm < 90 if action == "throttle_rpm" else not row.enabled
    async with sessions() as db:
        await revert_review(KEY, 1, db)
        row = await db.get(ApiKey, KEY)
        assert row.rate_limit_rpm == 90 and row.enabled


@pytest.mark.parametrize("existing", [False, True])
async def test_operator_edit_during_delivery_survives(sessions, existing):
    """A decision made while the receiver is reading must still win."""
    from app.monitoring.ai_rate_limiter import _apply_review_block

    async with sessions() as origin:
        review = await origin.get(ApiKeyAiReview, 1)
        stamp = datetime(2026, 1, 1)
        assert await _apply_review_block(origin, review, stamp, manual=False)
        row = await origin.get(BlockedIp, IP)
        delivery = {
            "ip": IP,
            "added_at": row.added_at.isoformat(),
            "added_by": row.added_by,
            "review_context": row.review_context,
        }
        if existing:
            row.added_at = stamp - timedelta(days=1)
            await origin.commit()

    async with sessions() as peer:
        execute = peer.execute
        edited = False

        async def interleave(statement, *args, **kwargs):
            nonlocal edited
            result = await execute(statement, *args, **kwargs)
            if statement.is_select and not edited:
                edited = True
                async with sessions() as operator:
                    await add_blocked_ip(BlockedIpAdd(ip=IP, reason="operator"), operator, ADMIN)
            return result

        peer.execute = interleave
        await _apply_blocked_ips(peer, [delivery])
        await peer.commit()
        assert edited
    async with sessions() as db:
        row = await db.get(BlockedIp, IP)
        assert row.added_by == ADMIN.username and row.review_context is None
        assert row.reason == "operator" and row.deleted_at is None


async def test_unchanged_delivery_needs_no_writer(sessions):
    delivery = {"ip": IP, "added_at": "2026-01-01T00:00:00", "added_by": "operator"}
    async with sessions() as db:
        assert await _apply_blocked_ips(db, [delivery])
        await db.commit()
        execute = db.execute

        async def read_only(statement, *args, **kwargs):
            assert statement.is_select
            return await execute(statement, *args, **kwargs)

        db.execute = read_only
        assert not await _apply_blocked_ips(db, [delivery, delivery])
        assert not db.dirty and not db.new
