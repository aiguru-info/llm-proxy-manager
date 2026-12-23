"""Keep accelerator placement and memory readings aligned with the latest observation."""

import asyncio
import math

import pytest
from prometheus_client import CollectorRegistry, Gauge

from app.config import settings
from app.observability import prometheus as metrics
from app.resources import probe, routing
from app.resources.probe import GpuSnapshot, HostSnapshot, OllamaResident


def card(index=0, *, source="nvml"):
    return GpuSnapshot(f"local-gpu-{index}", "fixture", 8192, 4096, 4096, source)


def snapshot(cards, offload=3500):
    return HostSnapshot(
        enabled=True,
        ts=1,
        gpus=cards,
        ram_available_mb=10000,
        ollama_ok=True,
        ollama_models=[OllamaResident("example", 4500, offload)],
    )


@pytest.fixture
def gauges(monkeypatch):
    registry = CollectorRegistry()
    vram = Gauge("vram", "GPU memory", ["accelerator"], registry=registry)
    ram = Gauge("ram", "Available RAM", registry=registry)
    monkeypatch.setattr(metrics, "LOCAL_VRAM_USED_BYTES", vram)
    monkeypatch.setattr(metrics, "LOCAL_RAM_AVAILABLE_BYTES", ram)
    return registry


@pytest.mark.parametrize(
    "cards, offload, placed",
    [
        ([card()], 3500, True),
        ([card(source="amdgpu")], 3500, True),
        ([card()], 0, False),
        ([card()], None, False),
        ([card()], 9000, False),
        ([card(0), card(1)], 3500, False),
        ([], 3500, False),
        ([card(source="configured")], 3500, False),
    ],
)
def test_device_view_agrees_with_routing(monkeypatch, cards, offload, placed):
    monkeypatch.setattr(settings, "local_accel_ollama_url", "http://127.0.0.1:11434")
    snap = snapshot(cards, offload)
    body = probe.snapshot_as_api(snap)
    assert body["ollama"]["models"][0]["name"] == "example"
    expected = ["local-gpu-0"] if placed else []
    assigned = [row["id"] for row in body["accelerators"] if row["resident_models"]]
    assert assigned == expected
    assert routing.observed_accelerator(snap, "example") == ("local-gpu-0" if placed else "local")


def test_remote_backend_has_no_local_card_assignment(monkeypatch):
    monkeypatch.setattr(settings, "local_accel_ollama_url", "http://192.0.2.8:11434")
    body = probe.snapshot_as_api(snapshot([card()]))
    assert body["ollama"]["models"]
    assert not body["accelerators"][0]["resident_models"]


def test_next_probe_drops_missing_devices_and_distinguishes_zero(gauges):
    metrics.observe_local_accelerator(snapshot([card(0), card(1)]))
    first = {"accelerator": "local-gpu-0"}
    second = {"accelerator": "local-gpu-1"}
    assert gauges.get_sample_value("vram", second) == 4096 * 1024**2
    assert gauges.get_sample_value("ram") == 10000 * 1024**2
    idle = card()
    idle.vram_used_mb = 0
    metrics.observe_local_accelerator(HostSnapshot(True, 2, gpus=[idle], ram_available_mb=0))
    assert gauges.get_sample_value("vram", first) == 0
    assert gauges.get_sample_value("vram", second) is None
    assert gauges.get_sample_value("ram") == 0
    metrics.observe_local_accelerator(HostSnapshot(True, 3))
    assert gauges.get_sample_value("vram", first) is None
    assert math.isnan(gauges.get_sample_value("ram"))


def test_disabled_probe_does_not_write_metrics(gauges):
    metrics.observe_local_accelerator(snapshot([card()]))
    metrics.observe_local_accelerator(HostSnapshot(False, 2))
    assert gauges.get_sample_value("ram") == 10000 * 1024**2


@pytest.mark.asyncio
async def test_older_probe_cannot_restore_stale_residency_or_memory(monkeypatch, gauges):
    entered, resume = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(settings, "local_accel_enabled", True)
    monkeypatch.setattr(settings, "local_accel_probe_cache_sec", 60.0)
    boards = iter([([card()], []), ([], ["vram_unavailable"])])
    monkeypatch.setattr(probe, "_probe_gpus", lambda: next(boards))
    monkeypatch.setattr(probe, "_probe_ram", lambda: (12000, 9000, None, None, []))

    async def backend(_url):
        if not entered.is_set():
            entered.set()
            await resume.wait()
            return [OllamaResident("outdated", 4000, 3500)], [], True
        return [], ["unavailable"], False

    monkeypatch.setattr(probe, "_probe_ollama_ps", backend)
    probe.reset_probe_cache()
    try:
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            older = group.create_task(probe.collect_snapshot(force=True))
            await entered.wait()
            newer = await probe.collect_snapshot(force=True)
            resume.set()
        assert not newer.ollama_ok
        assert older.result() is newer
        assert await probe.collect_snapshot() is newer
        assert gauges.get_sample_value("vram", {"accelerator": "local-gpu-0"}) is None
    finally:
        probe.reset_probe_cache()


@pytest.mark.parametrize(
    "endpoint, origin",
    [
        ("http://127.0.0.1:11434", "http://127.0.0.1:11434"),
        ("https://sample@[::1]:443/path?option=example#part", "https://[::1]:443"),
        ("http://localhost:bad", None),
        ("http://[", None),
    ],
)
def test_endpoint_display_includes_only_origin(monkeypatch, endpoint, origin):
    monkeypatch.setattr(settings, "local_accel_ollama_url", endpoint)
    assert probe.snapshot_as_api(snapshot([]))["ollama"]["url"] == origin


def test_multiple_models_stay_visible_only_at_backend_level(monkeypatch):
    monkeypatch.setattr(settings, "local_accel_ollama_url", "http://127.0.0.1:11434")
    snap = snapshot([card()])
    snap.ollama_models.append(OllamaResident("other", 4096, 1024))
    body = probe.snapshot_as_api(snap)
    assert len(body["ollama"]["models"]) == 2
    assert body["accelerators"][0]["resident_models"] == []


@pytest.mark.asyncio
async def test_placement_is_unknown_during_a_model_change(monkeypatch):
    from app.resources.residency import residency

    monkeypatch.setattr(settings, "local_accel_ollama_url", "http://127.0.0.1:11434")
    async with residency.lock:
        snap = snapshot([card()])
        assert routing.observed_accelerator(snap, "example") == "local"
        assert probe.snapshot_as_api(snap)["accelerators"][0]["resident_models"] == []
