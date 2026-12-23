"""Exercise Linux AMD telemetry using a synthetic DRM tree, including on Windows."""

import pytest

from app.config import settings
from app.resources import admission, probe
from app.resources.probe import HostSnapshot


@pytest.fixture
def card(tmp_path, monkeypatch):
    monkeypatch.setattr(probe, "_DRM_ROOT", tmp_path)
    monkeypatch.setattr(probe.sys, "platform", "linux")
    monkeypatch.setattr(settings, "local_accel_enabled", True)
    monkeypatch.setattr(settings, "local_accel_amd_card", 1)
    monkeypatch.setattr(settings, "local_accel_ollama_url", "http://127.0.0.1:11434")
    monkeypatch.setattr(settings, "local_accel_vram_total_mb", 16384)
    monkeypatch.setattr(probe, "_probe_nvml", lambda: pytest.fail("wrong GPU"))
    monkeypatch.setattr(probe, "_probe_nvidia_smi", lambda: pytest.fail("wrong GPU"))
    root = tmp_path / "card1" / "device"
    root.mkdir(parents=True)
    (root / "vendor").write_text("0x1002\n")
    (root / "mem_info_vram_total").write_text(str(8192 * 1024**2))
    (root / "mem_info_vram_used").write_text(str(1024 * 1024**2 + 1))
    return root


def test_selected_card_and_admission_boundary(card, monkeypatch):
    gpus, degraded = probe._probe_gpus()
    assert not degraded
    (gpu,) = gpus
    assert gpu.source == "amdgpu" and gpu.accelerator_id == "local-gpu-0"
    assert (gpu.vram_total_mb, gpu.vram_used_mb, gpu.vram_free_mb) == (8192, 1024, 7167)
    monkeypatch.setattr(settings, "local_accel_admission_enabled", True)
    monkeypatch.setattr(settings, "local_accel_vram_headroom_mb", 512)
    monkeypatch.setattr(settings, "local_accel_ram_reserve_mb", 1024)
    snap = HostSnapshot(enabled=True, ts=1, ram_available_mb=8192, gpus=gpus, ollama_ok=True)
    req = admission.AdmissionRequest("test", estimated_ram_mb=1024, estimated_vram_mb=6655)
    assert isinstance(admission.evaluate(req, snap), admission.Admit)
    req.estimated_vram_mb += 1
    assert admission.evaluate(req, snap).code == "vram_exhausted"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("vendor", "0x1234"),
        ("mem_info_vram_used", "unknown"),
        ("mem_info_vram_total", "0"),
        ("mem_info_vram_total", str(2**64)),
        ("mem_info_vram_used", "-1"),
        ("mem_info_vram_used", str(8193 * 1024**2)),
        ("mem_info_vram_total", None),
    ],
)
def test_invalid_or_missing_counter_keeps_capacity_unknown(card, field, value):
    path = card / field
    if value is None:
        path.unlink()
    else:
        path.write_text(value)
    assert probe._probe_gpus() == ([], ["vram_unavailable"])


@pytest.mark.parametrize("url", ["http://192.0.2.1:11434", "http://localhost.example", "http://["])
def test_remote_backend_cannot_borrow_local_vram(card, monkeypatch, url):
    monkeypatch.setattr(settings, "local_accel_ollama_url", url)
    assert probe._probe_gpus() == ([], ["vram_unavailable"])


def test_non_linux_card_is_unavailable(card, monkeypatch):
    monkeypatch.setattr(probe.sys, "platform", "win32")
    assert probe._probe_gpus() == ([], ["vram_unavailable"])


@pytest.mark.asyncio
async def test_disabled_probe_never_reads_card(monkeypatch):
    monkeypatch.setattr(settings, "local_accel_enabled", False)
    monkeypatch.setattr(settings, "local_accel_amd_card", 0)
    monkeypatch.setattr(probe, "_probe_amd_card", lambda *_: pytest.fail("unexpected DRM read"))
    assert not (await probe.collect_snapshot(force=True)).enabled
