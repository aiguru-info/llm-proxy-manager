import asyncio

import httpx
import pytest

from app.config import settings
from app.resources.residency import ResidencyError, ResidencyManager, set_local_residency


@pytest.mark.asyncio
async def test_disabled_control_does_not_contact_backend(monkeypatch):
    monkeypatch.setattr(settings, "local_accel_enabled", True)
    monkeypatch.setattr(settings, "local_accel_manage_residency", False)
    with pytest.raises(PermissionError):
        await set_local_residency("coder")


@pytest.mark.asyncio
async def test_exclusive_switch_and_retry():
    import json

    manager = ResidencyManager()
    resident = ["small:latest"]
    commands = []
    arrived = asyncio.Event()
    resume = asyncio.Event()

    async def backend(request):
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": name} for name in resident]})
        body = json.loads(request.content)
        commands.append(body)
        if body.get("keep_alive") == 0:
            resident.clear()
        else:
            arrived.set()
            await resume.wait()
            resident.append(body["model"] + ":latest")
        return httpx.Response(200, json={"done": True})

    async with httpx.AsyncClient(
        base_url="http://fixture/", transport=httpx.MockTransport(backend)
    ) as client:
        task = asyncio.create_task(manager.set_desired("large", client))
        await asyncio.wait_for(arrived.wait(), 2)
        assert manager.status([], True)["state"] == "loading"
        with pytest.raises(ResidencyError, match="in progress"):
            await manager.set_desired("small", client)
        resume.set()
        assert await task == {
            "state": "ready",
            "desired_model": "large",
            "observed_models": ["large:latest"],
        }
        assert (await manager.set_desired("large", client))["state"] == "ready"
        assert len(commands) == 2
        assert (await manager.set_desired(None, client))["state"] == "empty"
    assert [(row["model"], row.get("keep_alive")) for row in commands] == [
        ("small:latest", 0),
        ("large", None),
        ("large:latest", 0),
    ]


@pytest.mark.asyncio
async def test_failed_eviction_never_starts_load():
    commands = []

    def backend(request):
        if request.method == "GET":
            return httpx.Response(200, json={"models": [{"name": "small"}]})
        commands.append(request.content)
        return httpx.Response(503)

    manager = ResidencyManager()
    async with httpx.AsyncClient(
        base_url="http://fixture/", transport=httpx.MockTransport(backend)
    ) as client:
        with pytest.raises(ResidencyError):
            await manager.set_desired("large", client)
        assert len(commands) == 1
        assert manager.status(["small"], True)["state"] == "error"
        manager.confirm_interrupted_load(["large"])
        assert manager.transition == "error"
        assert not manager.lock.locked()


def test_admin_route_validates_desired_and_honors_disabled_control(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.local_accelerators import router
    from app.auth.admin import require_admin

    api = FastAPI()
    api.include_router(router)
    api.dependency_overrides[require_admin] = lambda: object()
    client = TestClient(api)
    monkeypatch.setattr(settings, "local_accel_manage_residency", False)
    url = "/api/local/accelerators/residency"
    assert client.put(url, json={}).status_code == 422
    assert client.put(url, json={"model": ""}).status_code == 422
    assert client.put(url, json={"model": None}).status_code == 403
