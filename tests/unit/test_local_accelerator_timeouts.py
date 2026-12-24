"""A failed request stays failed when Ollama finishes loading later."""

import asyncio

import httpx
import pytest

from app.config import settings
from app.resources import probe
from app.resources import residency as control
from app.resources.probe import OllamaResident


@pytest.mark.asyncio
@pytest.mark.parametrize("during_poll", [False, True])
@pytest.mark.parametrize("failure", [TimeoutError, httpx.ReadTimeout, httpx.WriteTimeout])
async def test_late_load_requires_fresh_exclusive_confirmation(monkeypatch, during_poll, failure):
    manager = control.ResidencyManager()
    monkeypatch.setattr(control, "residency", manager)
    monkeypatch.setattr(settings, "local_accel_enabled", True)
    monkeypatch.setattr(probe, "_probe_gpus", lambda: ([], []))
    monkeypatch.setattr(probe, "_probe_ram", lambda: (1, 1, 0, 0, []))
    commands = []

    async def backend(request):
        if request.method == "GET" and not commands:
            return httpx.Response(200, json={"models": []})
        if request.method == "POST":
            commands.append(request.method)
            if during_poll:
                return httpx.Response(200, json={"done": True})
        if failure is TimeoutError:
            async with asyncio.timeout(0):
                await asyncio.sleep(0)
        raise failure("fixture")

    async def report(url):
        return [OllamaResident(name) for name in names], [], available

    monkeypatch.setattr(probe, "_probe_ollama_ps", report)
    try:
        async with httpx.AsyncClient(
            base_url="http://fixture/", transport=httpx.MockTransport(backend)
        ) as client:
            with pytest.raises(control.ResidencyError, match="could not confirm"):
                await manager.set_desired("coder", client)
        assert not manager.lock.locked()
        assert manager.status(["coder"], True)["state"] == "error"
        for names, available in (
            ([], True),
            (["coder"], False),
            (["other"], True),
            (["coder", "other"], True),
        ):
            await probe.collect_snapshot(force=True)
            assert manager.transition == "error"
        names, available = ["coder:latest"], True
        async with manager.lock:
            await probe.collect_snapshot(force=True)
            assert manager.transition == "error"
        await probe.collect_snapshot(force=True)
        assert manager.status(names, available)["state"] == "ready"
        assert commands == ["POST"]
    finally:
        probe.reset_probe_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["initial", "eviction", "rejected", "transport", "malformed"])
async def test_other_failures_keep_the_error(phase):
    manager = control.ResidencyManager()
    calls = []

    def backend(request):
        calls.append(request.method)
        if phase == "initial":
            raise httpx.ReadTimeout("fixture")
        if len(calls) == 1:
            models = [{"name": "other"}] if phase == "eviction" else []
            return httpx.Response(200, json={"models": models})
        if phase == "eviction":
            raise TimeoutError
        if phase == "rejected":
            return httpx.Response(503)
        if phase == "transport":
            raise httpx.ReadError("fixture")
        return httpx.Response(200, json={"models": None})

    async with httpx.AsyncClient(
        base_url="http://fixture/", transport=httpx.MockTransport(backend)
    ) as client:
        with pytest.raises(control.ResidencyError):
            await manager.set_desired("coder", client)
    manager.confirm_interrupted_load(["coder:latest"])
    assert manager.transition == "error"
    assert not manager.lock.locked()
    assert calls.count("POST") == int(phase != "initial")
