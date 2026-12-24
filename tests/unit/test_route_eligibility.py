"""Capacity fallback must preserve the provider eligibility checks."""

from datetime import UTC, datetime, timedelta

import pytest

from app.models.db import Provider, ProviderNodeAuthState
from app.routing import node_auth_state
from app.routing.router import select_provider


def provider(name, *, busy=False):
    return Provider(
        id=name,
        name=name,
        provider_type="openai",
        default_model="gpt-4o",
        enabled=True,
        auto_skip_until=datetime.now(UTC) + timedelta(hours=1) if busy else None,
    )


async def candidates(db, **kwargs):
    result = await select_provider(db, None, sort_mode="exacto", dry_run=True, **kwargs)
    return {row["provider"].id for row in result}


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["missing", "expired", "peer", "unreadable", "bridge_down"])
@pytest.mark.parametrize("busy", [False, True])
async def test_unready_session_stays_out_of_fallback(isolated_sessions, monkeypatch, state, busy):
    async def unavailable(*args):
        raise RuntimeError("fixture")

    item = provider("target", busy=busy)
    item.extra_config = {"node_local_session": True}
    async with isolated_sessions() as db:
        db.add(item)
        if state == "unreadable":
            monkeypatch.setattr(node_auth_state, "read_state", unavailable)
        elif state != "missing":
            db.add(
                ProviderNodeAuthState(
                    provider_id=item.id,
                    node_id="fixture-peer" if state == "peer" else node_auth_state._own_node_id(),
                    auth_state="ok" if state == "peer" else state,
                    last_check_at=datetime.now(UTC),
                )
            )
        await db.commit()
        with pytest.raises(RuntimeError, match="No providers available"):
            await candidates(db)
        db.add(provider("alternative", busy=True))
        await db.commit()
        assert await candidates(db) == {"alternative"}
        with pytest.raises(RuntimeError, match="not enabled"):
            await candidates(db, pinned_provider_id=item.id)


@pytest.mark.asyncio
async def test_busy_session_can_still_be_used_after_local_confirmation(isolated_sessions):
    item = provider("target", busy=True)
    item.extra_config = {"node_local_session": True}
    async with isolated_sessions() as db:
        db.add(item)
        await node_auth_state.write_local_state(db, item.id, "ok")
        await db.commit()
        assert await candidates(db) == {item.id}
        db.add(provider("available"))
        await db.commit()
        assert await candidates(db) == {"available"}


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [False, True])
async def test_deleted_row_never_participates_even_if_enabled(isolated_sessions, busy):
    item = provider("removed", busy=busy)
    item.deleted_at = datetime.now(UTC)
    async with isolated_sessions() as db:
        db.add_all([item, provider("other", busy=True)])
        await db.commit()
        assert await candidates(db, model_override=item.default_model) == {"other"}
        with pytest.raises(RuntimeError, match="not enabled"):
            await candidates(db, pinned_provider_id=item.id)
