"""The local admission feed belongs to current dashboard administrators."""

from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from prometheus_client import generate_latest
from prometheus_client.parser import text_string_to_metric_families

from app.api import local_accelerators
from app.auth.admin import require_admin
from app.config import settings
from app.resources import admission
from app.resources.batch_capacity import admit_batch
from app.resources.errors import ResourceUnavailable
from app.resources.probe import HostSnapshot, OllamaResident
from app.resources.queue import waiting_room

PATH = "/api/local/accelerators/metrics"


def read_counts(text):
    return {
        (s.labels["decision"], s.labels["reason"]): s.value
        for family in text_string_to_metric_families(text)
        for s in family.samples
        if s.name == "llmp_local_admission_total"
    }


@pytest.fixture
async def reader():
    app = FastAPI()
    app.include_router(local_accelerators.router)
    app.dependency_overrides[require_admin] = lambda: object()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://proxy.invalid"
    ) as client:
        yield client


async def test_general_scrape_and_default_installation_exclude_admission_data(reader):
    assert not getattr(settings, "local_accel_admission_metrics_enabled", False)
    assert (await reader.get(PATH)).status_code == 404
    assert b"llmp_local_admission_total" not in generate_latest()
    assert b"llmp_local_queue_depth" not in generate_latest()


@pytest.fixture
def counting(monkeypatch):
    from app.observability import local_admission

    for name in ("enabled", "admission_enabled", "admission_metrics_enabled"):
        monkeypatch.setattr(settings, "local_accel_" + name, True)
    monkeypatch.setattr(local_admission, "_counts", Counter())
    return local_admission


@pytest.mark.parametrize("missing", ["enabled", "admission_enabled", "admission_metrics_enabled"])
async def test_each_flag_gates_access_and_collection(reader, counting, monkeypatch, missing):
    monkeypatch.setattr(settings, "local_accel_" + missing, False)
    counting.observe("admit", "direct")
    assert not counting._counts
    assert (await reader.get(PATH)).status_code == 404


async def test_queue_depth_is_current_and_only_fixed_labels_are_exported(reader, counting):
    counting.observe("admit", "direct")
    counting.observe("reject", "ram_watermark")
    counting.observe("queued", "wait")
    counting.observe("queued", "wait")
    counting.observe("fixture-caller", "queue_full")
    counting.observe("reject", "fixture-model")
    counting.observe("admit", "fixture-provider")
    ticket = waiting_room.reserve(1)
    try:
        before = await reader.get(PATH)
        assert before.status_code == 200
        assert "llmp_local_queue_depth 1.0" in before.text
    finally:
        waiting_room.release(ticket)
    after = await reader.get(PATH)
    assert "llmp_local_queue_depth 0.0" in after.text
    assert after.headers["cache-control"] == "private, no-store"
    assert read_counts(after.text) == {
        ("admit", "direct"): 1,
        ("reject", "ram_watermark"): 1,
        ("queued", "wait"): 2,
    }
    for marker in ("fixture-", "_created", "python_info", "http://", "key_id"):
        assert marker not in after.text
    assert b"llmp_local_admission_total" not in generate_latest()
    assert b"llmp_local_queue_depth" not in generate_latest()


@pytest.mark.parametrize("timings", [False, True])
async def test_no_access_with_an_inference_key_or_ordinary_session(counting, monkeypatch, timings):
    monkeypatch.setattr(settings, "local_accel_admission_metrics_enabled", not timings)
    monkeypatch.setattr(settings, "local_accel_timings_enabled", timings)
    app = FastAPI()
    app.include_router(local_accelerators.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://proxy.invalid"
    ) as client:
        for headers in ({}, {"X-API-Key": "fixture"}):
            reply = await client.get(PATH, headers=headers)
            assert reply.status_code == 401
            assert "llmp_local_" not in reply.text
        monkeypatch.setattr("app.auth.admin._get_session", AsyncMock(return_value={"role": "user"}))
        ordinary = await client.get(PATH, headers={"Authorization": "Bearer fixture"})
        assert ordinary.status_code == 403 and "llmp_local_" not in ordinary.text


@pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions", "/v1/responses"])
async def test_one_decision_per_request_and_no_double_count_inside_worker(
    reader, counting, monkeypatch, path
):
    monkeypatch.delenv("OLLAMA_API_BASE", raising=False)
    snap = HostSnapshot(
        enabled=True,
        ts=0,
        ollama_ok=True,
        ram_available_mb=15000,
        ollama_models=[OllamaResident("sample")],
    )
    monkeypatch.setattr(admission, "collect_snapshot", AsyncMock(return_value=snap))
    provider = SimpleNamespace(provider_type="ollama", base_url=settings.local_accel_ollama_url)
    app = FastAPI()
    app.add_middleware(admission.AcceleratorRequestScope)

    @app.exception_handler(ResourceUnavailable)
    async def refuse(_, exc):
        admission.record_refusal(exc)
        return exc.to_response()

    @app.post(path)
    async def endpoint(batch: bool = False):
        if batch:
            admit_batch(
                SimpleNamespace(
                    extra_config={"local_batch_single_slot": True}, base_url="http://batch.invalid"
                )
            )
        for _ in range(2):
            await admission.admit_route(provider, "ollama/sample", None, "example")
        return {"ok": True}

    with admission.request_slot():
        await admission.admit_route(provider, "ollama/sample", None, "background")
    assert not counting._counts
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://proxy.invalid"
    ) as client:
        assert (await client.post(path)).status_code == 200
        busy = await client.post(path + "?batch=true")
        snap.ram_available_mb = 0
        low_ram = await client.post(path)
        for response in (busy, low_ram):
            assert response.status_code == 503
            assert response.headers["x-llmp-accelerator"] == "local"
            assert response.json()["llmp"]["accelerator"] == "local"
    assert read_counts((await reader.get(PATH)).text) == {
        ("admit", "direct"): 1,
        ("reject", "ram_watermark"): 1,
    }


def times_of(text, operation):
    prefix = f"llmp_local_{operation}_seconds_"
    return {
        sample.labels.get("le", sample.name.removeprefix(prefix)): sample.value
        for family in text_string_to_metric_families(text)
        for sample in family.samples
        if sample.name.startswith(prefix)
    }


@pytest.fixture
def timing(monkeypatch):
    from app.observability import local_admission

    monkeypatch.setattr(settings, "local_accel_enabled", True)
    monkeypatch.setattr(settings, "local_accel_timings_enabled", True)
    monkeypatch.setattr(local_admission, "_times", {})
    return local_admission


async def test_default_timing_does_not_read_the_clock(reader, counting, monkeypatch):
    assert not settings.local_accel_timings_enabled
    monkeypatch.setattr(counting, "monotonic", lambda: pytest.fail("disabled timer"))
    with counting.measure("model_load"):
        pass
    reply = await reader.get(PATH)
    assert "llmp_local_queue_depth" in reply.text
    assert "_seconds_" not in reply.text


async def test_timing_alone_reports_bounded_ranges(reader, timing, monkeypatch):
    clock = iter([1.0, 1.5, 2.0, 4102.0])
    monkeypatch.setattr(timing, "monotonic", lambda: next(clock))
    with timing.measure("model_load"):
        pass
    timing.finish_timing("fixture-caller", 0)
    with pytest.raises(TimeoutError), timing.measure("model_load"):
        raise TimeoutError
    response = await reader.get(PATH)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    samples = times_of(response.text, "model_load")
    assert samples["count"] == 2 and samples["sum"] == 4100.5
    assert samples["0.1"] == 0 and samples["0.5"] == 1 and samples["+Inf"] == 2
    assert times_of(response.text, "model_unload")["count"] == 0
    assert times_of(response.text, "queue_wait")["count"] == 0
    for forbidden in ("fixture", "decision", "queue_depth", "_created", "python_info"):
        assert forbidden not in response.text
    assert b"llmp_local_model_load_seconds" not in generate_latest()
    monkeypatch.setattr(settings, "local_accel_enabled", False)
    assert (await reader.get(PATH)).status_code == 404
    assert timing.start_timing() is None


async def test_queue_wait_once_on_release_even_if_cancelled(reader, timing, counting, monkeypatch):
    times = iter([1.0, 4.0])
    monkeypatch.setattr(timing, "monotonic", lambda: next(times))
    uncommitted = waiting_room.reserve(1)
    waiting_room.release(uncommitted)
    committed = waiting_room.reserve(1)
    try:
        committed.mark_queued()
        assert times_of((await reader.get(PATH)).text, "queue_wait")["count"] == 0
    finally:
        waiting_room.release(committed)
    waiting_room.release(committed)
    reply = await reader.get(PATH)
    assert "llmp_local_queue_depth 0.0" in reply.text
    wait = times_of(reply.text, "queue_wait")
    assert wait["count"] == 1 and wait["sum"] == 3


async def test_residency_records_only_actual_transitions(reader, timing, monkeypatch):
    from app.resources.residency import ResidencyManager

    models = ["fixture-first"]
    ticks = iter([0.0, 1.0, 2.0, 10.0])
    monkeypatch.setattr(timing, "monotonic", lambda: next(ticks))

    def backend(request):
        if request.method == "GET":
            return httpx.Response(200, json={"models": [{"name": m} for m in models]})
        if models:
            models.clear()
        else:
            models.append("fixture-next")
        return httpx.Response(200)

    manager = ResidencyManager()
    async with httpx.AsyncClient(
        base_url="http://local.invalid", transport=httpx.MockTransport(backend)
    ) as client:
        await manager.set_desired("fixture-first", client)
        await manager.set_desired("fixture-next", client)
        await manager.set_desired("fixture-next", client)
    text = (await reader.get(PATH)).text
    assert "fixture" not in text
    for operation, seconds in (("model_unload", 1), ("model_load", 8)):
        samples = times_of(text, operation)
        assert samples["count"] == 1 and samples["sum"] == seconds
