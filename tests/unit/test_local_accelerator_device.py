"""Device hints need evidence independent of ordinary local model residency."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.resources import admission, routing
from app.resources.errors import ResourceUnavailable
from app.resources.probe import GpuSnapshot, HostSnapshot, OllamaResident
from app.routing.lmrh import parse_hint, score_candidate
from app.routing.lmrh.types import CapabilityProfile


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setattr(settings, "local_accel_enabled", True)
    monkeypatch.setattr(settings, "local_accel_admission_enabled", False)
    monkeypatch.setattr(settings, "local_accel_manage_residency", False)
    monkeypatch.setattr(settings, "local_accel_ollama_url", "http://127.0.0.1:11434")
    return SimpleNamespace(provider_type="ollama", base_url=settings.local_accel_ollama_url)


def snapshot():
    gpu = GpuSnapshot("local-gpu-0", "example", 8192, 1024, 7168, "nvml")
    model = OllamaResident("example:latest", 4096, 1024)
    return HostSnapshot(True, 0, gpus=[gpu], ollama_ok=True, ollama_models=[model])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["absent", "configured", "cpu", "unknown", "multiple", "cold", "other-host", "measured"],
)
async def test_device_evidence(monkeypatch, local, case):
    snap = snapshot()
    if case == "absent":
        snap.gpus.clear()
    elif case == "configured":
        snap.gpus[0].source = "configured"
    elif case == "cpu":
        snap.ollama_models[0].size_vram_mb = 0
    elif case == "unknown":
        snap.ollama_models[0].size_vram_mb = None
    elif case == "multiple":
        snap.gpus.append(GpuSnapshot("local-gpu-1", "other"))
    elif case == "cold":
        snap.ollama_models.clear()
    elif case == "other-host":
        local.base_url = "http://inference.invalid:11434"
        monkeypatch.setattr(settings, "local_accel_ollama_url", local.base_url)
    monkeypatch.setattr(routing, "collect_snapshot", AsyncMock(return_value=snap))
    profile = CapabilityProfile("p", "ollama", "example")
    device = parse_hint("accelerator=local-gpu-0;require")
    await routing.describe_accelerators([profile], {"p": local}, None, quote=True, hint=device)
    assert profile.accelerator == ("local-gpu-0" if case == "measured" else "local")
    assert profile.residency == ("cold" if case == "cold" else "warm")
    assert (score_candidate(profile, device)[0] > 0) == (case == "measured")
    assert score_candidate(profile, parse_hint("accelerator=local;require"))[0] > 0


@pytest.mark.asyncio
async def test_device_rechecked_even_without_admission(monkeypatch, local):
    snap = snapshot()
    observed = AsyncMock(return_value=snap)
    monkeypatch.setattr(admission, "collect_snapshot", observed)
    hint = parse_hint("accelerator=local-gpu-0;require")
    await admission.admit_route(local, "ollama/example", hint, "key")
    observed.assert_awaited_once_with(force=True)
    snap.gpus.clear()
    with pytest.raises(ResourceUnavailable):
        await admission.admit_route(local, "ollama/example", hint, "key")
