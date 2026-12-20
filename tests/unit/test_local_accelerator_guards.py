import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.config import settings
from app.resources import admission, probe
from app.resources.errors import ResourceUnavailable
from app.resources.hysteresis import SwapPolicy
from app.resources.probe import OllamaResident
from app.resources.residency import ResidencyBusy, ResidencyManager, set_local_residency
from app.routing.lmrh import parse_hint, score_candidate
from app.routing.lmrh.types import CapabilityProfile


@pytest.mark.parametrize("dimension", ["accelerator=local", "residency=warm"])
def test_required_constraint_needs_positive_observation(dimension):
    unknown = CapabilityProfile("p", "openai", "hosted")
    assert score_candidate(unknown, parse_hint(dimension + ";require"))[0] == float("-inf")
    score, unmet = score_candidate(unknown, parse_hint(dimension))
    assert score != float("-inf")
    assert dimension.split("=")[0] in unmet


@pytest.mark.asyncio
async def test_manual_control_tracks_streams_without_memory_admission(monkeypatch):
    monkeypatch.setattr(settings, "local_accel_enabled", True)
    monkeypatch.setattr(settings, "local_accel_manage_residency", True)
    monkeypatch.setattr(settings, "local_accel_admission_enabled", False)
    provider = SimpleNamespace(provider_type="ollama", base_url=settings.local_accel_ollama_url)
    mutations = AsyncMock()
    monkeypatch.setattr(admission.residency, "set_desired", mutations)
    pending, drained = asyncio.Event(), asyncio.Event()

    async def dispatch(scope, receive, send):
        await admission.admit_route(provider, "ollama/model", None, "key")
        pending.set()
        await drained.wait()

    task = asyncio.create_task(
        admission.AcceleratorRequestScope(dispatch)(
            {"type": "http", "path": "/v1/responses"}, None, None
        )
    )
    try:
        await asyncio.wait_for(pending.wait(), 2)
        with pytest.raises(ResidencyBusy):
            await set_local_residency("other")
        mutations.assert_not_awaited()
        assert admission.local_requests_in_flight() == 1
    finally:
        drained.set()
        await task
    assert admission.local_requests_in_flight() == 0


@pytest.mark.asyncio
async def test_overlapping_probe_cannot_restore_stale_residency(monkeypatch):
    monkeypatch.setattr(settings, "local_accel_enabled", True)
    monkeypatch.setattr(probe, "_probe_gpus", lambda: ([], []))
    monkeypatch.setattr(probe, "_probe_ram", lambda: (1, 1, 0, 0, []))
    before, done = asyncio.Event(), asyncio.Event()
    model = "old"

    async def report(url):
        observed = model
        if observed == "old":
            before.set()
            await done.wait()
        return [OllamaResident(observed)], [], True

    monkeypatch.setattr(probe, "_probe_ollama_ps", report)
    probe.reset_probe_cache()
    manager = ResidencyManager()

    def backend(request):
        nonlocal model
        if request.method == "GET":
            rows = [{"name": model}] if model else []
            return httpx.Response(200, json={"models": rows})
        body = json.loads(request.content)
        model = "" if body.get("keep_alive") == 0 else body["model"]
        return httpx.Response(200, json={"done": True})

    old = asyncio.create_task(probe.collect_snapshot())
    try:
        await asyncio.wait_for(before.wait(), 2)
        async with httpx.AsyncClient(
            base_url="http://fixture/", transport=httpx.MockTransport(backend)
        ) as client:
            await manager.set_desired("new", client)
        done.set()
        stale = await old
        assert not stale.ollama_ok
        assert not stale.ollama_models
        assert [m.name for m in (await probe.collect_snapshot()).ollama_models] == ["new"]
    finally:
        done.set()
        await old
        probe.reset_probe_cache()


def test_dwell_restarts_after_recent_heavy_inference(monkeypatch):
    monkeypatch.setattr(settings, "local_accel_dwell_sec", 90)
    policy = SwapPolicy()
    policy.observe("heavy", now=1)
    policy.completed("heavy", now=100)
    assert policy.delay("small", None, now=101) == 89
    assert policy.delay("small", None, now=190) == 0


@pytest.mark.asyncio
async def test_occupied_model_prevents_conflicting_local_dispatch(monkeypatch):
    monkeypatch.setattr(settings, "local_accel_enabled", True)
    monkeypatch.setattr(settings, "local_accel_manage_residency", True)
    monkeypatch.setattr(settings, "local_accel_admission_enabled", False)
    provider = SimpleNamespace(provider_type="ollama", base_url=settings.local_accel_ollama_url)

    async def dispatch(scope, receive, send):
        await admission.admit_route(provider, "ollama/first", None, "key")
        with pytest.raises(ResourceUnavailable) as raised:
            await admission.admit_route(provider, "ollama/second", None, "key")
        assert raised.value.code == "accelerator_busy"

    await admission.AcceleratorRequestScope(dispatch)(
        {"type": "http", "path": "/v1/messages"}, None, None
    )
    assert admission.local_requests_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("management", [True, False])
async def test_warm_requirement_rechecked_without_admission(monkeypatch, management):
    from app.resources.probe import HostSnapshot

    monkeypatch.setattr(settings, "local_accel_enabled", True)
    monkeypatch.setattr(settings, "local_accel_admission_enabled", False)
    monkeypatch.setattr(settings, "local_accel_manage_residency", management)
    observed = AsyncMock(return_value=HostSnapshot(enabled=True, ts=0, ollama_ok=True))
    monkeypatch.setattr(admission, "collect_snapshot", observed)
    provider = SimpleNamespace(provider_type="ollama", base_url=settings.local_accel_ollama_url)

    async def dispatch(scope, receive, send):
        with pytest.raises(ResourceUnavailable) as raised:
            await admission.admit_route(
                provider, "ollama/old", parse_hint("residency=warm;require"), "key"
            )
        assert raised.value.code == "residency_not_warm"

    await admission.AcceleratorRequestScope(dispatch)(
        {"type": "http", "path": "/v1/messages"}, None, None
    )
    observed.assert_awaited_once_with(force=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base", "environment", "expected", "kind"),
    [
        (None, None, "http://127.0.0.1:11434", "local-gpu-0"),
        (None, "http://other:11434", "http://other:11434", "remote"),
        ("http://localhost:11434/", "http://other:11434", "http://127.0.0.1:11434", "local-gpu-0"),
    ],
)
async def test_ollama_dispatch_and_guards_use_same_endpoint(
    monkeypatch, base, environment, expected, kind
):
    from app.resources import routing
    from app.resources.probe import HostSnapshot
    from app.routing.litellm_binding import build_litellm_kwargs

    if environment:
        monkeypatch.setenv("OLLAMA_API_BASE", environment)
    else:
        monkeypatch.delenv("OLLAMA_API_BASE", raising=False)
    monkeypatch.setattr(settings, "local_accel_enabled", True)
    monkeypatch.setattr(settings, "local_accel_manage_residency", True)
    monkeypatch.setattr(settings, "local_accel_admission_enabled", False)
    monkeypatch.setattr(settings, "local_accel_ollama_url", "http://127.0.0.1:11434")
    observed = AsyncMock(return_value=HostSnapshot(enabled=True, ts=0, ollama_ok=True))
    monkeypatch.setattr(routing, "collect_snapshot", observed)
    p = SimpleNamespace(
        provider_type="ollama", base_url=base, api_key=None, timeout_sec=None, extra_config={}
    )
    assert build_litellm_kwargs(p)["api_base"] == expected
    profiles = [CapabilityProfile("p", "ollama", "example")]
    await routing.describe_accelerators(profiles, {"p": p}, "example", quote=True, hint=None)
    assert profiles[0].accelerator == kind

    async def dispatch(scope, receive, send):
        await admission.admit_route(p, "ollama/example", None, "test")
        assert admission.local_requests_in_flight() == int(kind == "local-gpu-0")

    await admission.AcceleratorRequestScope(dispatch)(
        {"type": "http", "path": "/v1/messages"}, None, None
    )


@pytest.mark.asyncio
async def test_interrupted_load_recovers_only_after_fresh_exclusive_confirmation(monkeypatch):
    from app.resources import residency as control

    manager = ResidencyManager()
    monkeypatch.setattr(control, "residency", manager)
    monkeypatch.setattr(settings, "local_accel_enabled", True)
    monkeypatch.setattr(probe, "_probe_gpus", lambda: ([], []))
    monkeypatch.setattr(probe, "_probe_ram", lambda: (1, 1, 0, 0, []))
    loading = asyncio.Event()

    async def backend(request):
        if request.method == "GET":
            return httpx.Response(200, json={"models": []})
        loading.set()
        await asyncio.Future()

    async def report(url):
        return [OllamaResident(name) for name in names], [], available

    monkeypatch.setattr(probe, "_probe_ollama_ps", report)
    try:
        async with httpx.AsyncClient(
            base_url="http://fixture/", transport=httpx.MockTransport(backend)
        ) as client:
            task = asyncio.create_task(manager.set_desired("coder", client))
            await asyncio.wait_for(loading.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        for names, available in (
            ([], True),
            (["coder"], False),
            (["other"], True),
            (["coder", "other"], True),
        ):
            await probe.collect_snapshot(force=True)
            assert manager.transition == "error"
        names, available = ["coder:latest"], True
        await probe.collect_snapshot(force=True)
        assert manager.transition is None
        assert manager.status(names, available)["state"] == "ready"
    finally:
        probe.reset_probe_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_row", [None, {}, {"name": 3}, {"name": " "}])
async def test_incomplete_probe_cannot_confirm_exclusive_load(monkeypatch, bad_row):
    def backend(request):
        return httpx.Response(200, json={"models": [{"name": "coder"}, bad_row]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(backend))
    monkeypatch.setattr(probe.httpx, "AsyncClient", lambda **kwargs: client)
    assert await probe._probe_ollama_ps("http://fixture") == (
        [],
        ["ollama_invalid_snapshot"],
        False,
    )
