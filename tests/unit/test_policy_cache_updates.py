"""Keep system and key restrictions current across policy reads and peer updates."""

from contextlib import nullcontext
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.cluster import sync
from app.compliance import policy
from app.config import settings
from app.models.db import ApiKey, Base


@pytest.fixture(autouse=True)
def isolate_policy(monkeypatch):
    monkeypatch.setattr(settings, "compliance_system_blocked_companies", "")
    monkeypatch.setattr(policy, "_BLOCKLIST_CACHE", {})
    monkeypatch.setattr(sync, "_peer_key_costs", {"peer": {"fixture": 3.0}})


def result(blocked):
    row = Mock()
    row.scalar_one_or_none.return_value = blocked
    return row


@pytest.mark.asyncio
async def test_reuse_key_without_freezing_system_policy(monkeypatch):
    db = AsyncMock()
    db.execute.return_value = result(["cohere"])
    assert await policy.get_effective_blocklist(db, "key") == {"cohere"}
    monkeypatch.setattr(settings, "compliance_system_blocked_companies", '["openai"]')
    assert await policy.get_effective_blocklist(db, "key") == {"cohere", "openai"}
    monkeypatch.setattr(settings, "compliance_system_blocked_companies", '["anthropic"]')
    assert await policy.get_effective_blocklist(db, "key") == {"cohere", "anthropic"}
    monkeypatch.setattr(settings, "compliance_system_blocked_companies", "[]")
    assert await policy.get_effective_blocklist(db, "key") == {"cohere"}
    db.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_blocklist_callers_do_not_share_mutable_results():
    db = AsyncMock()
    db.execute.return_value = result('["openai"]')
    first = await policy.get_effective_blocklist(db, "key")
    first.clear()
    assert await policy.get_effective_blocklist(db, "key") == {"openai"}
    db.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_retry_policy_read_after_transient_failure(monkeypatch):
    monkeypatch.setattr(settings, "compliance_system_blocked_companies", '["anthropic"]')
    db = AsyncMock()
    db.execute.side_effect = [RuntimeError("temporary fixture failure"), result(["openai"])]
    assert await policy.get_effective_blocklist(db, "key") == {"anthropic"}
    assert await policy.get_effective_blocklist(db, "key") == {"anthropic", "openai"}
    assert db.execute.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["key", None])
async def test_invalidated_pending_lookup_does_not_repopulate_cache(scope):
    db = AsyncMock()

    async def overlapping_read(query):
        policy.invalidate_blocklist_cache(scope)
        return result(["cohere"])

    db.execute.side_effect = overlapping_read
    await policy.get_effective_blocklist(db, "key")
    db.execute.side_effect = None
    db.execute.return_value = result(["openai"])
    assert await policy.get_effective_blocklist(db, "key") == {"openai"}
    assert db.execute.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_peer_commit_discards_a_concurrent_read(tmp_path, monkeypatch, partial):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'updates.sqlite'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with sessions() as db:
            db.add(
                ApiKey(
                    id="fixture",
                    name="fixture",
                    key_hash="fixture",
                    key_prefix="fixture",
                    blocked_companies=["cohere"],
                    last_user_edit_at=1.0,
                )
            )
            await db.commit()

        original = sync._apply_api_keys
        observed = []

        async def concurrent_read(db, rows):
            merged = await original(db, rows)
            async with sessions() as reader:
                observed.append(await policy.get_effective_blocklist(reader, "fixture"))
            return merged

        monkeypatch.setattr(sync, "_apply_api_keys", concurrent_read)
        rows = [
            {
                "id": "fixture",
                "key_hash": "fixture",
                "blocked_companies": ["openai"],
                "last_user_edit_at": 2.0,
                "total_cost_usd": 4.0,
            }
        ]
        if partial:
            rows.append({"id": "incomplete"})
        async with sessions() as writer:
            with (
                pytest.raises(sync.PartialSyncError, match="api_keys") if partial else nullcontext()
            ):
                await sync.apply_sync(writer, {"source_node": "peer", "api_keys": rows})
        # An incomplete snapshot retains old cost totals. Its valid key
        # edit still committed, so the next reader needs the new policy.
        assert sync.get_peer_total_cost("fixture") == (3.0 if partial else 4.0)
        assert observed == [{"cohere"}]
        async with sessions() as reader:
            assert await policy.get_effective_blocklist(reader, "fixture") == {"openai"}
    finally:
        await engine.dispose()
