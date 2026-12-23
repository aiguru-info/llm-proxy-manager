"""Distinguish a cold model from other unsatisfied routing requirements."""

from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.models.db import Provider
from app.resources.errors import ResourceUnavailable
from app.resources.probe import HostSnapshot, OllamaResident
from app.routing.lmrh import parse_hint
from app.routing.router import select_provider
from tests.unit.test_local_batch import gateway as gateway


@pytest.fixture
async def local_route(gateway, monkeypatch):
    _, db, _ = gateway
    monkeypatch.setattr(settings, "local_accel_enabled", True)
    monkeypatch.setattr(settings, "local_accel_ollama_url", "http://127.0.0.1:11434")
    db.add(
        Provider(
            id="fixture",
            name="Local",
            provider_type="ollama",
            default_model="requested",
            base_url=settings.local_accel_ollama_url,
        )
    )
    await db.commit()
    snap = HostSnapshot(True, 0, ollama_ok=True, ollama_models=[OllamaResident("other")])
    monkeypatch.setattr("app.resources.routing.collect_snapshot", AsyncMock(return_value=snap))
    monkeypatch.setattr("app.routing.router.is_available", AsyncMock(return_value=True))
    admit = AsyncMock()
    monkeypatch.setattr("app.routing.router.admit_route", admit)

    async def route(raw, *, quote=False):
        return await select_provider(
            db,
            parse_hint(raw),
            pinned_provider_id="fixture",
            model_override="requested",
            dry_run=quote,
        )

    return route, snap, admit


@pytest.mark.parametrize("resident", [True, False])
async def test_cold_request_has_retry_contract(local_route, resident):
    route, snap, admit = local_route
    if not resident:
        snap.ollama_models.clear()
    with pytest.raises(ResourceUnavailable) as caught:
        await route("accelerator=local;require, residency=warm;require")
    failure = caught.value
    assert failure.status == 503
    assert failure.code == "residency_not_warm"
    assert failure.headers()["Retry-After"] == "30"
    assert failure.body()["error"]["type"] == "resource_unavailable"
    assert failure.resident_model is None
    assert failure.provider_id is None
    admit.assert_not_awaited()


@pytest.mark.parametrize("case", ["remote", "device", "unknown", "quote", "off"])
async def test_other_constraints_keep_existing_refusal(local_route, monkeypatch, case):
    route, snap, admit = local_route
    raw = "residency=warm;require"
    if case == "remote":
        raw += ", accelerator=remote;require"
    elif case == "device":
        raw += ", accelerator=local-gpu-0;require"
    elif case == "unknown":
        snap.ollama_ok = False
    elif case == "off":
        monkeypatch.setattr(settings, "local_accel_enabled", False)
    with pytest.raises(RuntimeError, match="required routing constraints"):
        await route(raw, quote=case == "quote")
    admit.assert_not_awaited()


@pytest.mark.parametrize("warm", [True, False])
async def test_warm_or_optional_still_reaches_admission(local_route, warm):
    route, snap, admit = local_route
    if warm:
        snap.ollama_models[:] = [OllamaResident("requested:latest")]
    result = await route("residency=warm;require" if warm else "residency=warm")
    assert result.provider.id == "fixture"
    admit.assert_awaited_once()
