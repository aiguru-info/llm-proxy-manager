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


def test_hourly_delay_accounts_for_switches_beyond_the_limit(monkeypatch):
    from app.resources.hysteresis import SwapPolicy

    monkeypatch.setattr(settings, "local_accel_max_swaps_per_hour", 2)
    monkeypatch.setattr(settings, "local_accel_dwell_sec", 0)
    monkeypatch.setattr(settings, "local_accel_cooldown_sec", 0)
    policy = SwapPolicy()
    for model, when in [("one", 0), ("two", 10), ("one", 20.5), ("two", 40)]:
        policy.observe(model, when)
    assert policy.delay("two", None, 60) == 0
    assert policy.delay("one", None, 60) == 3561
    assert policy.delay("one", None, 3610) == 11
    assert policy.delay("one", None, 3620.5) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions", "/v1/responses"])
@pytest.mark.parametrize("conversation", [None, b"synthetic-thread"])
async def test_first_cold_reply_keeps_only_its_own_affinity(monkeypatch, snap, path, conversation):
    import hashlib

    from app.config import AcceleratorModelMemory
    from app.resources.hysteresis import SwapPolicy

    policy = SwapPolicy()
    monkeypatch.setattr(admission, "swap_policy", policy)
    monkeypatch.setattr(settings, "local_accel_hysteresis_enabled", True)
    monkeypatch.setattr(settings, "local_accel_dwell_sec", 0)
    monkeypatch.setattr(settings, "local_accel_cooldown_sec", 0)
    monkeypatch.setattr(settings, "local_accel_sticky_ttl_sec", 600)
    now = 101.25
    monkeypatch.setattr(admission, "time", SimpleNamespace(monotonic=lambda: now))
    models = {n: AcceleratorModelMemory(ram_mb=50, vram_mb=50) for n in ("small", "big")}
    monkeypatch.setattr(settings, "local_accel_model_memory", models)
    provider = SimpleNamespace(provider_type="ollama", base_url=settings.local_accel_ollama_url)
    snap.ollama_models = [OllamaResident("small")]

    async def snapshot():
        return snap

    monkeypatch.setattr(admission, "collect_snapshot", snapshot)
    caller = ("fixture", hashlib.sha256(conversation).digest() if conversation else b"")
    headers = [(b"x-conversation-id", conversation)] if conversation else []

    async def serve(scope, receive, send):
        await admission.admit_route(provider, "ollama/big", None, "fixture")
        await send({"type": "http.response.start", "status": 200})
        await send({"type": "http.response.body", "body": b"part", "more_body": True})
        assert not policy.affinities
        await send({"type": "http.response.body", "body": b"done"})

    async def accept(event):
        nonlocal now
        if event["type"] == "http.response.body":
            now += 15.0

    scope = {"type": "http", "path": path, "headers": headers}
    await admission.AcceleratorRequestScope(serve)(scope, None, accept)
    assert admission.local_requests_in_flight() == 0
    assert policy.resident == "small:latest"
    assert policy.delay("big", caller, now) == 0
    policy.observe("big:latest", now)
    assert policy.delay("small", caller, now) == 600
    assert policy.delay("small", ("other", caller[1]), now) == 0
    assert policy.delay("small", ("fixture", b"other"), now) == 0
    assert policy.delay("small", caller, now + 600) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["failed", "cancelled", "incomplete", "anonymous"])
async def test_no_affinity_for_an_unserved_or_unowned_turn(monkeypatch, snap, case):
    from app.resources.hysteresis import SwapPolicy

    policy = SwapPolicy()
    monkeypatch.setattr(admission, "swap_policy", policy)
    monkeypatch.setattr(settings, "local_accel_hysteresis_enabled", True)
    snap.ollama_models = [OllamaResident("small")]

    async def snapshot():
        return snap

    monkeypatch.setattr(admission, "collect_snapshot", snapshot)
    provider = SimpleNamespace(provider_type="ollama", base_url=settings.local_accel_ollama_url)

    async def serve(scope, receive, send):
        key = None if case == "anonymous" else "fixture"
        await admission.admit_route(provider, "ollama/small", None, key)
        await send({"type": "http.response.start", "status": 502 if case == "failed" else 200})
        await send({"type": "http.response.body", "body": b"", "more_body": case == "incomplete"})

    async def accept(event):
        if case == "cancelled" and event["type"] == "http.response.body":
            raise asyncio.CancelledError

    scope = {"type": "http", "path": "/v1/messages", "headers": []}
    task = admission.AcceleratorRequestScope(serve)(scope, None, accept)
    if case == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await task
    assert admission.local_requests_in_flight() == 0
    assert not policy.affinities


def test_zero_ttl_disables_affinity_records(monkeypatch):
    from app.resources.hysteresis import SwapPolicy

    monkeypatch.setattr(settings, "local_accel_sticky_ttl_sec", 0)
    policy = SwapPolicy()
    policy.observe("fixture", 10)
    policy.remember("fixture", ("fixture", b""), 15)
    assert not policy.affinities
