"""A refresh must preserve ownership and valid neighboring catalog entries."""

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import insert, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import database
from app.models.db_model_pricing import ModelPricingEntry
from app.monitoring import model_cost_map_worker as worker
from app.monitoring import pricing


@pytest.fixture
def refresh(isolated_sessions, monkeypatch):
    monkeypatch.setattr(database, "AsyncSessionLocal", isolated_sessions)
    monkeypatch.setattr(pricing, "_CATALOG_CACHE", {})
    monkeypatch.setattr(pricing, "_MAX_OUTPUT_CACHE", {})
    monkeypatch.setattr(pricing, "_CATALOG_LOADED", False)

    async def apply(payload):
        async def get(self, url):
            return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

        monkeypatch.setattr(httpx.AsyncClient, "get", get)
        return await worker._fetch_and_upsert()

    return apply


def rates(price=0.25, cap=80):
    return {"input_cost_per_token": price, "max_output_tokens": cap}


async def test_refresh_preserves_local_rows_and_counts_cap_changes(isolated_sessions, refresh):
    stamp = datetime(2025, 1, 1)
    async with isolated_sessions() as db:
        for source in ("manual_override", "local"):
            db.add(ModelPricingEntry(model_key=source, source=source, synced_at=stamp, **rates()))
        await db.commit()
    payload = {k: rates(0.5, 100) for k in ("manual_override", "local", "managed", "same")}
    assert await refresh(payload) == (2, 0, 2)
    async with isolated_sessions() as db:
        for key in ("managed", "same"):
            (await db.get(ModelPricingEntry, key)).synced_at = stamp
        await db.commit()
    payload["managed"]["max_output_tokens"] = 99
    assert await refresh(payload) == (0, 1, 3)
    async with isolated_sessions() as db:
        for source in ("manual_override", "local"):
            row = await db.get(ModelPricingEntry, source)
            assert row.source == source and row.synced_at == stamp
            assert row.input_cost_per_token == 0.25 and row.max_output_tokens == 80
        assert (await db.get(ModelPricingEntry, "same")).synced_at == stamp
        changed = await db.get(ModelPricingEntry, "managed")
        assert changed.max_output_tokens == 99 and changed.synced_at > stamp


async def test_owner_can_take_over_after_worker_reads(isolated_sessions, refresh, monkeypatch):
    assert await refresh({"existing": rates()}) == (1, 0, 0)
    execute = AsyncSession.execute

    async def after_read(session, stmt, *args, **kwargs):
        result = await execute(session, stmt, *args, **kwargs)
        if stmt.is_select:
            values = {"source": "manual_override", **rates(0.75)}
            table = ModelPricingEntry.__table__
            await execute(session, update(table).where(table.c.model_key == "existing"), values)
            await execute(session, insert(table), dict(values, model_key="arrived"))
        return result

    with monkeypatch.context() as change:
        change.setattr(AsyncSession, "execute", after_read)
        assert await refresh({k: rates(1) for k in ("existing", "arrived", "new")}) == (1, 0, 2)
    async with isolated_sessions() as db:
        for key in ("existing", "arrived"):
            row = await db.get(ModelPricingEntry, key)
            assert row.source == "manual_override" and row.input_cost_per_token == 0.75


@pytest.mark.parametrize("value", [True, [], {}, "", -1, "NaN", "Infinity", 10**400])
def test_reject_malformed_price(value):
    assert worker._parse_entry("a", rates(value)) is None


@pytest.mark.parametrize("value", [False, 1.2, -1, "bad", 2**63, {}])
def test_reject_malformed_limit(value):
    assert worker._parse_entry("a", rates(cap=value)) is None


async def test_invalid_entries_do_not_undo_valid_neighbors(isolated_sessions, refresh):
    assert await refresh({"keep": rates()}) == (1, 0, 0)
    payload = {
        "keep": rates("NaN"),
        "wide": rates(cap=2**80),
        "bad": dict(rates(), litellm_provider={}),
        "": rates(),
        "a" * 257: rates(),
        "ok": rates(0, 0),
        "priced": rates("0.3", "10"),
    }
    assert await refresh(payload) == (2, 0, 5)
    async with isolated_sessions() as db:
        assert (await db.get(ModelPricingEntry, "keep")).input_cost_per_token == 0.25
        assert (await db.get(ModelPricingEntry, "ok")).max_output_tokens == 0
        assert (await db.get(ModelPricingEntry, "priced")).input_cost_per_token == 0.3


def test_invalid_saved_rates_do_not_hide_prices_or_limits(tmp_path, monkeypatch, refresh):
    import sqlite3
    from contextlib import closing

    from app.config import settings

    path = tmp_path / "catalog.db"
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{path}")
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "CREATE TABLE model_pricing_catalog (model_key, input_cost_per_token, "
            "output_cost_per_token, max_output_tokens)"
        )
        db.executemany(
            "INSERT INTO model_pricing_catalog VALUES (?, ?, ?, ?)",
            [("bad", None, 0, 9), ("negative", -1, 1, 0), ("ok", 0.5, 0, 1.5)],
        )
        db.commit()
    assert pricing._catalog_lookup("bad") is None
    assert pricing.max_output_tokens_for("bad") == 9
    assert pricing._catalog_lookup("negative") is None
    assert pricing._catalog_lookup("ok") == (0.5, 0)
    assert pricing.max_output_tokens_for("ok") is None


@pytest.mark.parametrize("value", [-1, float("nan"), float("inf")])
def test_invalid_fallback_cannot_create_a_bad_estimate(monkeypatch, value):
    monkeypatch.setattr(pricing, "_catalog_lookup", lambda model: None)
    monkeypatch.setattr(pricing.litellm, "cost_per_token", lambda **kwargs: (value, 1))
    assert pricing.estimate_cost_split("model", 1, 1) == (0, 0)


async def test_worker_failure_does_not_log_payload(monkeypatch, caplog):
    marker = "synthetic-pricing-detail"
    fetch = AsyncMock(side_effect=ValueError(marker))
    wait = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(worker, "_fetch_and_upsert", fetch)
    monkeypatch.setattr(worker.asyncio, "sleep", wait)
    with pytest.raises(asyncio.CancelledError):
        await worker._sync_worker_loop(31)
    wait.assert_awaited_once_with(31)
    assert "model_cost_map.sync_failed" in caplog.text
    assert marker not in caplog.text
