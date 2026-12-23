"""Distinguish a cold model from other unsatisfied routing requirements."""

from types import SimpleNamespace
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
    assert failure.headers()["X-LLMP-Accelerator"] == "local"
    assert failure.body()["llmp"]["accelerator"] == "local"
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


@pytest.mark.parametrize("transition", ["loading", "unloading"])
@pytest.mark.parametrize("local", [True, False])
async def test_required_warm_during_transition_has_retry_delay(
    local_route, monkeypatch, transition, local
):
    from app.resources.residency import residency

    route, snap, admit = local_route
    snap.ollama_models[:] = [OllamaResident("requested:latest")]
    monkeypatch.setattr(residency, "transition", transition)
    hint = "residency=warm;require"
    if local:
        hint += ", accelerator=local;require"
    async with residency.lock:
        with pytest.raises(ResourceUnavailable) as caught:
            await route(hint)
        assert caught.value.status == 503
        assert caught.value.code == "residency_not_warm"
        assert caught.value.headers()["Retry-After"] == "30"
        assert caught.value.provider_id is None
        assert caught.value.resident_model is None
        assert caught.value.endpoint is None
        with pytest.raises(RuntimeError, match="required routing constraints"):
            await route(hint, quote=True)
    admit.assert_not_awaited()


@pytest.mark.parametrize("accelerator", ["remote", "local-gpu-0"])
async def test_transition_does_not_relax_another_requirement(local_route, monkeypatch, accelerator):
    from app.resources.residency import residency

    route, _, admit = local_route
    monkeypatch.setattr(residency, "transition", "loading")
    async with residency.lock:
        with pytest.raises(RuntimeError, match="required routing constraints"):
            await route(f"accelerator={accelerator};require, residency=warm;require")
    admit.assert_not_awaited()


@pytest.mark.parametrize("collection", [True, False])
def test_refusal_depth_is_independent_of_collection(monkeypatch, collection):
    from app.resources import admission
    from app.resources.batch_capacity import admit_batch
    from app.resources.errors import resource_unavailable
    from app.resources.queue import waiting_room

    monkeypatch.setattr(settings, "local_accel_admission_metrics_enabled", collection)
    ticket = waiting_room.reserve(2)
    try:
        for reason in ("residency_not_warm", "model_loading", "accelerator_busy", "queue_full"):
            err = resource_unavailable(reason, "Fixture")
            admission.record_refusal(err)
            assert err.headers()["X-LLMP-Queue-Depth"] == "1"
            assert err.body()["llmp"]["queue_depth"] == 1
            assert err.headers()["X-LLMP-Accelerator"] == "local"
            assert err.body()["llmp"]["accelerator"] == "local"
        batch = SimpleNamespace(
            extra_config={"local_batch_single_slot": True}, base_url="http://batch.invalid"
        )
        with pytest.raises(ResourceUnavailable) as refused:
            admit_batch(batch)
        cpu = refused.value
        admission.record_refusal(cpu)
        assert cpu.headers()["X-LLMP-Accelerator"] == "local"
        assert cpu.headers()["X-LLMP-Queue-Depth"] == "0"
        assert cpu.body()["llmp"]["queue_depth"] == 0
    finally:
        waiting_room.release(ticket)
    idle = resource_unavailable("residency_not_warm", "Fixture")
    admission.record_refusal(idle)
    assert idle.headers()["X-LLMP-Queue-Depth"] == "0"
