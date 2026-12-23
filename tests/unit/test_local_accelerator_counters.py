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


async def test_no_access_with_an_inference_key_or_ordinary_session(counting, monkeypatch):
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
