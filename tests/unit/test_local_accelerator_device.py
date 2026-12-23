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


@pytest.mark.parametrize(
    "bad",
    [
        "other, N/A, N/A, N/A",
        "other, 6144",
        "other, 8192, 0, 8192, unknown",
        "other, 0, 0, 0",
        "other, 8192, -1, 5000",
        "other, 8192, 4096, 9216",
        "other, 8192, 4096, 7000",
        "other, inf, 0, 8192",
        "other, 8192, 0, 1e100",
    ],
)
def test_incomplete_device_list_never_becomes_a_single_gpu(monkeypatch, bad):
    from app.resources import probe

    monkeypatch.setattr(probe, "_nvidia_smi_path", lambda: "fixture")
    row = "first, 8192, 1024, 7168"
    output = SimpleNamespace(returncode=0, stdout="")
    monkeypatch.setattr(probe.subprocess, "run", lambda *a, **kw: output)
    for output.stdout in (bad, row + "\n" + bad, bad + "\n" + row):
        assert probe._probe_nvidia_smi() == []


def test_valid_inventory_preserves_device_order_and_reserved_memory(monkeypatch):
    from app.resources import probe

    monkeypatch.setattr(probe, "_nvidia_smi_path", lambda: "fixture")
    output = SimpleNamespace(returncode=0, stdout="a, 8192, 512, 7424\nb, 4096, 0, 4096\n")
    monkeypatch.setattr(probe.subprocess, "run", lambda *a, **kw: output)
    a, b = probe._probe_nvidia_smi()
    assert (a.accelerator_id, a.vram_free_mb) == ("local-gpu-0", 7424)
    assert (b.accelerator_id, b.vram_free_mb) == ("local-gpu-1", 4096)


@pytest.mark.parametrize("value", [float("inf"), float("nan"), -1, True, 2**64])
def test_invalid_byte_count_is_unknown(value):
    from app.resources import probe

    assert probe._bytes_to_mb(value) is None


@pytest.mark.asyncio
async def test_impossible_model_allocation_is_not_placement(monkeypatch, local):
    snap = snapshot()
    snap.ollama_models[0].size_vram_mb = 8193
    assert routing.observed_accelerator(snap, "example") == "local"
    monkeypatch.setattr(admission, "collect_snapshot", AsyncMock(return_value=snap))
    hint = parse_hint("accelerator=local-gpu-0;require")
    with pytest.raises(ResourceUnavailable):
        await admission.admit_route(local, "ollama/example", hint, "key")


def test_nvml_refuses_inconsistent_second_card(monkeypatch):
    import sys

    from app.resources import probe

    mib = 1024**2
    first = SimpleNamespace(total=8192 * mib, used=1024 * mib, free=7168 * mib)
    second = SimpleNamespace(total=4096 * mib, used=256 * mib, free=4096 * mib)
    fake = SimpleNamespace(
        nvmlInit=lambda: None,
        nvmlShutdown=lambda: None,
        nvmlDeviceGetCount=lambda: 2,
        nvmlDeviceGetHandleByIndex=lambda i: i,
        nvmlDeviceGetName=lambda i: f"fixture{i}",
        nvmlDeviceGetMemoryInfo=lambda i: (first, second)[i],
    )
    monkeypatch.setitem(sys.modules, "pynvml", fake)
    assert probe._probe_nvml() == []
    second.free = 3800 * mib
    assert len(probe._probe_nvml()) == 2
