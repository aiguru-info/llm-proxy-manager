import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

from app.config import settings
from app.resources import admission
from app.resources.admission import AdmissionRequest, Admit, evaluate
from app.resources.errors import ResourceUnavailable
from app.resources.probe import GpuSnapshot, HostSnapshot, OllamaResident


@pytest.fixture
def snap(monkeypatch):
    monkeypatch.setattr(settings, "local_accel_enabled", True)
    monkeypatch.setattr(settings, "local_accel_admission_enabled", True)
    return HostSnapshot(
        enabled=True,
        ts=0,
        ollama_ok=True,
        ram_available_mb=13000,
        gpus=[GpuSnapshot("local-gpu-0", "fixture", vram_free_mb=3000)],
    )


def test_host_watermarks_precede_cold_load(snap):
    req = AdmissionRequest("coder", estimated_ram_mb=8000, estimated_vram_mb=5000)
    assert evaluate(req, snap).code == "ram_watermark"
    snap.ram_available_mb = 25000
    assert evaluate(req, snap).code == "vram_exhausted"
    snap.ollama_models = [OllamaResident("coder:latest")]
    assert isinstance(evaluate(req, snap), Admit)


@pytest.mark.asyncio
async def test_stream_slot_scoped_to_request_and_caller(monkeypatch, snap):
    snap.ollama_models = [OllamaResident("coder")]

    async def snapshot():
        return snap

    monkeypatch.setattr(admission, "collect_snapshot", snapshot)
    app = FastAPI()
    app.add_middleware(admission.AcceleratorRequestScope)
    started, release = asyncio.Event(), asyncio.Event()
    provider = SimpleNamespace(provider_type="ollama", base_url=settings.local_accel_ollama_url)

    @app.exception_handler(ResourceUnavailable)
    async def refused(_, exc):
        return exc.to_response()

    @app.post("/v1/messages")
    async def endpoint(request: Request):
        await admission.admit_route(provider, "ollama/coder", None, request.headers["x-test-key"])

        async def chunks():
            started.set()
            await release.wait()
            yield b"done"

        return StreamingResponse(chunks())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:

        def post(key):
            return client.post("/v1/messages", headers={"x-test-key": key})

        first = asyncio.create_task(post("key1"))
        try:
            await asyncio.wait_for(started.wait(), 2)
            for key, status in [("key1", 429), ("key2", 503)]:
                resp = await post(key)
                assert resp.status_code == status
                assert int(resp.headers["retry-after"]) > 0
                assert resp.json()["error"]["type"] == "resource_unavailable"
        finally:
            release.set()
            assert (await first).status_code == 200
        assert (await post("key2")).content == b"done"
    assert admission.local_requests_in_flight() == 0


def test_swap_policy_observes_dwell_conversation_cooldown_and_budget(monkeypatch):
    from app.resources.hysteresis import SwapPolicy

    policy = SwapPolicy()
    monkeypatch.setattr(settings, "local_accel_max_swaps_per_hour", 1)
    policy.observe("small", 10)
    assert policy.delay("large", None, 20) == 80
    policy.remember("small", ("one", b"conv"), 20)
    assert policy.delay("large", ("one", b"conv"), 110) == 510
    assert policy.delay("large", ("two", b"conv"), 110) == 0
    policy.observe(None, 112)
    assert policy.delay("large", None, 120) == 22
    policy.observe("large", 150)
    assert policy.delay("small", None, 152, allow_cold=True) == 3598
    assert policy.delay("large", None, 152) == 0
    assert policy.delay("small", None, 3751) == 0


@pytest.mark.asyncio
async def test_cancelled_request_releases_capacity(snap, monkeypatch):
    snap.ollama_models = [OllamaResident("coder")]

    async def snapshot():
        return snap

    monkeypatch.setattr(admission, "collect_snapshot", snapshot)
    started = asyncio.Event()
    provider = SimpleNamespace(provider_type="ollama", base_url=settings.local_accel_ollama_url)

    async def inner(scope, receive, send):
        await admission.admit_route(provider, "ollama/coder", None, "test")
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(
        admission.AcceleratorRequestScope(inner)(
            {"type": "http", "path": "/v1/messages"}, None, None
        )
    )
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert admission.local_requests_in_flight() == 0


@pytest.mark.asyncio
async def test_lmrh_required_warm_excludes_cold_and_remote(monkeypatch, snap):
    from app.resources import routing
    from app.routing.lmrh import parse_hint, score_candidate
    from app.routing.lmrh.types import CapabilityProfile

    snap.ollama_models = [OllamaResident("small:latest")]

    async def snapshot():
        return snap

    monkeypatch.setattr(routing, "collect_snapshot", snapshot)
    local = SimpleNamespace(provider_type="ollama", base_url=settings.local_accel_ollama_url)
    cloud = SimpleNamespace(provider_type="openai", base_url=None)
    providers = {"a": local, "b": cloud}
    profiles = [
        CapabilityProfile("a", "ollama", "small"),
        CapabilityProfile("b", "openai", "other"),
    ]
    hint = parse_hint("accelerator=local;require, residency=warm;require")
    await routing.describe_accelerators(profiles, providers, None, quote=True, hint=hint)
    assert score_candidate(profiles[0], hint)[0] > 0
    assert score_candidate(profiles[1], hint)[0] == float("-inf")
    assert profiles[0].predicted_load_ms == 0
    profiles[0] = CapabilityProfile("a", "ollama", "small")
    await routing.describe_accelerators(profiles, providers, "large", quote=True, hint=hint)
    assert profiles[0].residency == "cold"
    assert profiles[0].predicted_load_ms is None
    assert score_candidate(profiles[0], hint)[0] == float("-inf")


@pytest.mark.parametrize(
    ("guard", "start", "duration"),
    [
        ("dwell", 64.000000004, 90),
        ("cooldown", 30.000000001, 30),
        ("affinity", 512.000000027, 600),
        ("budget", 512.000000001, 3600),
        # Subtracting this start at the preceding clock tick rounds to 3600.
        ("budget", 64.000000021, 3600),
    ],
)
def test_fractional_clock_retry_deadline(monkeypatch, guard, start, duration):
    from math import nextafter

    from app.resources.hysteresis import SwapPolicy

    policy = SwapPolicy()
    key = ("caller", b"session")
    monkeypatch.setattr(settings, "local_accel_dwell_sec", 90)
    monkeypatch.setattr(settings, "local_accel_cooldown_sec", 30)
    monkeypatch.setattr(settings, "local_accel_sticky_ttl_sec", 600)
    monkeypatch.setattr(settings, "local_accel_max_swaps_per_hour", 1)
    policy.observe("first", start)
    if guard == "cooldown":
        policy.observe(None, start)
    elif guard == "affinity":
        policy.remember("first", key, start)
    elif guard == "budget":
        policy.observe("second", start)

    deadline = start + duration
    assert policy.delay("third", key, start) == duration
    assert policy.delay("third", key, start + 0.25) == duration
    last_tick = nextafter(deadline, start)
    if guard == "budget":
        policy.observe("second", last_tick)
    assert policy.delay("third", key, last_tick) == 1
    assert policy.delay("third", key, deadline) == 0
