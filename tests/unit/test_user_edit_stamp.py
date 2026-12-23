"""Tests for the v3.2.11 auto-stamp event listener.

The listener auto-bumps ``Provider.last_user_edit_at`` whenever a
"user-meaningful" column changes during an UPDATE. Background
mutations (OAuth token refresh, deleted_at tombstone, updated_at
itself) must NOT trigger a bump — that would defeat the v3.0.11
design which exists specifically to distinguish admin edits from
background machinery.

This is the safety-net for direct DB writes; the v3.2.7 cluster-sync
fix made the LWW comparison correct, this stops the bug from being
generated in the first place.
"""

from __future__ import annotations

import time

import pytest
import pytest_asyncio
from sqlalchemy import delete, select


@pytest_asyncio.fixture
async def fresh_provider():
    """Insert a Provider row with a known last_user_edit_at; yield the
    AsyncSessionLocal so tests can run their own transactions."""
    from app.models.database import AsyncSessionLocal, engine
    from app.models.db import Base, Provider

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as cleanup:
        await cleanup.execute(delete(Provider).where(Provider.id == "stamp-test"))
        await cleanup.commit()
    async with AsyncSessionLocal() as db:
        p = Provider(
            id="stamp-test",
            name="orig-name",
            provider_type="openai",
            api_key="orig-key",
            priority=10,
            enabled=True,
            extra_config={"foo": "orig"},
            last_user_edit_at=1000.0,
        )
        db.add(p)
        await db.commit()

    yield AsyncSessionLocal

    async with AsyncSessionLocal() as cleanup:
        await cleanup.execute(delete(Provider).where(Provider.id == "stamp-test"))
        await cleanup.commit()


# ── Bumps on user-meaningful changes ─────────────────────────────────


@pytest.mark.asyncio
async def test_rename_bumps_stamp(fresh_provider):
    """Renaming a Provider is the canonical user-meaningful change."""
    from app.models.db import Provider

    AsyncSessionLocal = fresh_provider
    before = time.time()
    async with AsyncSessionLocal() as db:
        p = (await db.execute(select(Provider).where(Provider.id == "stamp-test"))).scalar_one()
        assert p.last_user_edit_at == 1000.0
        p.name = "new-name"
        await db.commit()
    async with AsyncSessionLocal() as db:
        p = (await db.execute(select(Provider).where(Provider.id == "stamp-test"))).scalar_one()
    assert p.last_user_edit_at >= before, "rename must bump last_user_edit_at"
    assert p.last_user_edit_at != 1000.0


@pytest.mark.asyncio
async def test_priority_change_bumps_stamp(fresh_provider):
    """Priority shuffles are admin actions; must bump."""
    from app.models.db import Provider

    AsyncSessionLocal = fresh_provider
    before = time.time()
    async with AsyncSessionLocal() as db:
        p = (await db.execute(select(Provider).where(Provider.id == "stamp-test"))).scalar_one()
        p.priority = 5
        await db.commit()
    async with AsyncSessionLocal() as db:
        p = (await db.execute(select(Provider).where(Provider.id == "stamp-test"))).scalar_one()
    assert p.last_user_edit_at >= before


@pytest.mark.asyncio
async def test_extra_config_change_bumps_stamp(fresh_provider):
    """The v3.2.7 trigger case: extra_config edit (e.g. bridge_url) is
    a real admin change and must propagate via the user-edit LWW path."""
    from app.models.db import Provider

    AsyncSessionLocal = fresh_provider
    before = time.time()
    async with AsyncSessionLocal() as db:
        p = (await db.execute(select(Provider).where(Provider.id == "stamp-test"))).scalar_one()
        p.extra_config = {"foo": "edited", "bridge_url": "https://example/bridge"}
        await db.commit()
    async with AsyncSessionLocal() as db:
        p = (await db.execute(select(Provider).where(Provider.id == "stamp-test"))).scalar_one()
    assert p.last_user_edit_at >= before


# ── Does NOT bump on background changes ──────────────────────────────


@pytest.mark.asyncio
async def test_api_key_rotation_does_not_bump(fresh_provider):
    """OAuth refresh / admin re-keying via the dedicated endpoint
    bumps via _stamp_user_edit; a bare api_key write is treated as a
    background rotation and must NOT bump last_user_edit_at."""
    from app.models.db import Provider

    AsyncSessionLocal = fresh_provider
    async with AsyncSessionLocal() as db:
        p = (await db.execute(select(Provider).where(Provider.id == "stamp-test"))).scalar_one()
        p.api_key = "rotated-token"
        await db.commit()
    async with AsyncSessionLocal() as db:
        p = (await db.execute(select(Provider).where(Provider.id == "stamp-test"))).scalar_one()
    assert p.last_user_edit_at == 1000.0, "api_key alone must not bump stamp"


@pytest.mark.asyncio
async def test_oauth_refresh_fields_do_not_bump(fresh_provider):
    """oauth_refresh_token + oauth_expires_at rotate on every refresh;
    they're pure background machinery and the whole point of the
    user-edit timestamp is to ignore them."""
    from app.models.db import Provider

    AsyncSessionLocal = fresh_provider
    async with AsyncSessionLocal() as db:
        p = (await db.execute(select(Provider).where(Provider.id == "stamp-test"))).scalar_one()
        p.oauth_refresh_token = "new-rt"
        p.oauth_expires_at = time.time() + 3600
        await db.commit()
    async with AsyncSessionLocal() as db:
        p = (await db.execute(select(Provider).where(Provider.id == "stamp-test"))).scalar_one()
    assert p.last_user_edit_at == 1000.0


@pytest.mark.asyncio
async def test_explicit_stamp_is_respected(fresh_provider):
    """If caller explicitly sets last_user_edit_at (e.g. data import
    preserving historical timestamps), the listener must NOT clobber
    that with the current wall-clock value."""
    from app.models.db import Provider

    AsyncSessionLocal = fresh_provider
    historic = 12345.0
    async with AsyncSessionLocal() as db:
        p = (await db.execute(select(Provider).where(Provider.id == "stamp-test"))).scalar_one()
        p.name = "imported"
        p.last_user_edit_at = historic
        await db.commit()
    async with AsyncSessionLocal() as db:
        p = (await db.execute(select(Provider).where(Provider.id == "stamp-test"))).scalar_one()
    assert p.last_user_edit_at == historic, "explicit caller stamp must win"


@pytest.mark.asyncio
async def test_no_change_no_bump(fresh_provider):
    """A flush with no actual column changes shouldn't fire the
    listener at all (SQLAlchemy skips the UPDATE, but defensively
    verify the stamp is preserved)."""
    from app.models.db import Provider

    AsyncSessionLocal = fresh_provider
    async with AsyncSessionLocal() as db:
        p = (await db.execute(select(Provider).where(Provider.id == "stamp-test"))).scalar_one()
        # Touch nothing; just commit
        await db.commit()
    async with AsyncSessionLocal() as db:
        p = (await db.execute(select(Provider).where(Provider.id == "stamp-test"))).scalar_one()
    assert p.last_user_edit_at == 1000.0


@pytest.mark.parametrize("stamp", [1000.0, None])
@pytest.mark.parametrize("change", ["priority", "default_model"])
async def test_delayed_peer_refresh_cannot_outrank_an_admin_edit(fresh_provider, stamp, change):
    from datetime import datetime, timedelta

    from app.cluster.sync_handlers import _apply_providers
    from app.models.db import Provider

    start = datetime(2026, 1, 1)
    later = start + timedelta(minutes=1)
    async with fresh_provider() as db:
        row = await db.get(Provider, "stamp-test")
        row.last_user_edit_at = stamp
        row.updated_at = start
        await db.commit()
        incoming = {
            "id": "stamp-test",
            "last_user_edit_at": stamp,
            "updated_at": later.isoformat(),
            change: 11 if change == "priority" else "new-model",
        }
        await _apply_providers(db, [incoming])
        await db.commit()
        await db.refresh(row)
        assert getattr(row, change) == incoming[change]
        assert row.last_user_edit_at == stamp and row.updated_at == later

        # An administrator acted after the original edit but before delivery.
        manual = dict(incoming, enabled=False, last_user_edit_at=1200.0)
        await _apply_providers(db, [manual])
        await db.commit()
        await db.refresh(row)
        assert not row.enabled and row.last_user_edit_at == 1200.0
        row.enabled = True
        await db.commit()
        await db.refresh(row)
        assert row.enabled and row.last_user_edit_at > 1200.0


@pytest.mark.parametrize("stamp", [1000.0, None])
async def test_peer_tombstone_is_not_a_new_local_edit(fresh_provider, stamp):
    from datetime import datetime, timedelta

    from app.cluster.sync_handlers import _apply_providers
    from app.models.db import Provider

    start = datetime(2026, 1, 1)
    async with fresh_provider() as db:
        row = await db.get(Provider, "stamp-test")
        row.last_user_edit_at = stamp
        row.updated_at = start
        await db.commit()
        removed = (start - timedelta(minutes=5)).isoformat()
        await _apply_providers(db, [{"id": row.id, "deleted_at": removed, "updated_at": removed}])
        await db.commit()
        await db.refresh(row)
        assert not row.enabled and row.deleted_at is not None
        assert row.last_user_edit_at == stamp and row.updated_at == start


async def test_legacy_replay_preserves_clocks_without_an_update(fresh_provider):
    from datetime import datetime

    from sqlalchemy import event

    from app.cluster.sync_handlers import _apply_providers
    from app.models.db import Provider

    instant = datetime(2026, 1, 1)
    async with fresh_provider() as db:
        row = await db.get(Provider, "stamp-test")
        row.last_user_edit_at = None
        row.updated_at = instant
        await db.commit()
        incoming = {"id": "stamp-test", "priority": 14, "updated_at": instant.isoformat()}
        await _apply_providers(db, [incoming])
        await db.commit()
        await db.refresh(row)
        assert row.priority == 14 and row.updated_at == instant
        assert row.last_user_edit_at is None

        writes = []
        conn = (await db.connection()).sync_connection

        @event.listens_for(conn, "before_cursor_execute")
        def track_updates(connection, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("UPDATE"):
                writes.append(True)

        await _apply_providers(db, [incoming])
        await db.flush()
        assert not writes


@pytest.mark.parametrize("field", ["priority", "oauth_expires_at"])
async def test_operator_edit_between_sync_lookup_and_write_wins(fresh_provider, monkeypatch, field):
    from datetime import datetime

    from app.cluster.sync_handlers import _apply_providers
    from app.models.db import Provider

    async with fresh_provider() as db:
        row = await db.get(Provider, "stamp-test")
        row.updated_at = datetime(2026, 1, 1)
        await db.commit()

    async with fresh_provider() as receiver:
        # Retain the identity to exercise the second read in the same session.
        cached = await receiver.get(Provider, "stamp-test")
        saved_stamp = None

        def after_first_lookup(read):
            async def interleave(statement, *args, **kwargs):
                nonlocal saved_stamp
                result = await read(statement, *args, **kwargs)
                if statement.is_select and saved_stamp is None:
                    async with fresh_provider() as operator:
                        row = await operator.get(Provider, "stamp-test")
                        row.enabled = False
                        row.priority = 72
                        await operator.commit()
                        saved_stamp = row.last_user_edit_at
                return result

            return interleave

        monkeypatch.setattr(receiver, "execute", after_first_lookup(receiver.execute))
        monkeypatch.setattr(receiver, "scalar", after_first_lookup(receiver.scalar))
        update = {
            "id": "stamp-test",
            "updated_at": "2026-01-02T00:00:00",
            "last_user_edit_at": 1000.0,
            field: 31,
        }
        await _apply_providers(receiver, [update])
        await receiver.commit()
        await receiver.refresh(cached)
        assert not cached.enabled and cached.priority == 72
        assert cached.last_user_edit_at == saved_stamp and saved_stamp > 1000.0
        assert cached.oauth_expires_at is None


async def test_stale_provider_batch_does_not_reserve_a_writer(fresh_provider):
    from sqlalchemy import event

    from app.cluster.sync_handlers import _apply_providers

    async with fresh_provider() as db:
        conn = (await db.connection()).sync_connection

        @event.listens_for(conn, "before_cursor_execute")
        def read_only(connection, cursor, statement, parameters, context, executemany):
            assert not statement.lstrip().upper().startswith("UPDATE")

        await _apply_providers(db, [{"id": "stamp-test", "last_user_edit_at": 500.0}])
        await db.flush()


async def test_complete_legacy_delivery_does_not_wait_for_an_unrelated_writer(fresh_provider):
    import asyncio

    from app.cluster.manager import _build_sync_payload
    from app.cluster.sync_handlers import _apply_providers
    from app.models.db import Provider

    async with fresh_provider() as db:
        row = await db.get(Provider, "stamp-test")
        row.last_user_edit_at = None
        await db.commit()
        await db.refresh(row)
        providers = (await _build_sync_payload(db))["providers"]
        payload = next(item for item in providers if item["id"] == row.id)

    async with fresh_provider() as writer, fresh_provider() as receiver:
        # Hold the SQLite writer while the receiver handles an exact replay.
        writer.add(Provider(id="hold", name="hold-transaction", provider_type="openai"))
        await writer.flush()
        try:
            await asyncio.wait_for(_apply_providers(receiver, [payload]), timeout=2)
            await receiver.commit()
        finally:
            await writer.rollback()
