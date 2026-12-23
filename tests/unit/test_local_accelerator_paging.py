"""Optional Linux swap pressure uses recent observations, independent of RAM usage."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.api import local_accelerators
from app.auth.admin import require_admin
from app.config import Settings, settings
from app.resources import admission, paging, probe
from app.resources.admission import AdmissionRequest, Admit
from app.resources.probe import GpuSnapshot, HostSnapshot, OllamaResident


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(settings, "local_accel_enabled", True)
    monkeypatch.setattr(settings, "local_accel_admission_enabled", True)
    monkeypatch.setattr(settings, "local_accel_swap_alert_pages_sec", 2000)
    return HostSnapshot(
        True,
        1,
        gpus=[GpuSnapshot("local-gpu-0", "fixture", vram_free_mb=5000)],
        ram_available_mb=15000,
        swap_total_mb=10000,
        swap_used_mb=9000,
        ollama_ok=True,
    )


def test_paging_threshold_is_opt_in(monkeypatch):
    monkeypatch.delenv("LOCAL_ACCEL_SWAP_ALERT_PAGES_SEC", raising=False)
    assert Settings().local_accel_swap_alert_pages_sec == 0
    monkeypatch.setenv("LOCAL_ACCEL_SWAP_ALERT_PAGES_SEC", "2000")
    assert Settings().local_accel_swap_alert_pages_sec == 2000
    with pytest.raises(ValueError):
        Settings(LOCAL_ACCEL_SWAP_ALERT_PAGES_SEC=-1)


@pytest.mark.parametrize("warm", [False, True])
def test_known_pressure_refuses_only_above_threshold(enabled, monkeypatch, warm):
    req = AdmissionRequest("sample", estimated_ram_mb=100, estimated_vram_mb=100)
    if warm:
        enabled.ollama_models = [OllamaResident("sample")]
    for rate in (None, 0.0, 1999.5, 2000.0):
        enabled.swap_rate_pages_sec = rate
        enabled.swap_rate_known = rate is not None
        assert isinstance(admission.evaluate(req, enabled), Admit)
    enabled.swap_rate_pages_sec = 2000.5
    refusal = admission.evaluate(req, enabled)
    assert refusal.code == "host_swapping" and refusal.status == 503
    assert refusal.headers()["Retry-After"] == "60"
    assert refusal.body()["llmp"]["retry_after_sec"] == 60
    assert "2000.5" not in str(refusal.body())
    enabled.ram_available_mb = 0
    assert admission.evaluate(req, enabled).code == "ram_watermark"
    enabled.ram_available_mb = 15000
    enabled.swap_rate_known = False
    assert isinstance(admission.evaluate(req, enabled), Admit)
    enabled.swap_rate_known = True
    monkeypatch.setattr(settings, "local_accel_swap_alert_pages_sec", 0)
    assert isinstance(admission.evaluate(req, enabled), Admit)
    monkeypatch.setattr(settings, "local_accel_swap_alert_pages_sec", 2000)
    monkeypatch.setattr(settings, "local_accel_admission_enabled", False)
    assert isinstance(admission.evaluate(req, enabled), Admit)


async def test_only_admin_snapshot_reports_rate_without_caching(enabled, monkeypatch):
    app = FastAPI()
    app.include_router(local_accelerators.router)
    enabled.swap_rate_known = True
    enabled.swap_rate_pages_sec = 2017.5
    monkeypatch.setattr(probe, "collect_snapshot", AsyncMock(return_value=enabled))
    endpoint = "/api/local/accelerators"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://proxy.invalid"
    ) as client:
        assert (await client.get(endpoint)).status_code == 401
        app.dependency_overrides[require_admin] = lambda: object()
        response = await client.get(endpoint)
        assert response.status_code == 200
        assert response.headers.get("cache-control") == "private, no-store"
        assert response.json()["host"]["swap_rate_pages_sec"] == 2017.5
        app.dependency_overrides.clear()
        assert (await client.get(endpoint)).status_code == 401


@pytest.mark.parametrize(
    "contents, expected",
    [
        ("pgpgin 6000\npswpout 3\npswpin 7\n", (7, 3)),
        ("pswpin 0\npswpout 0\n", (0, 0)),
        ("pswpin 90\n", None),
        ("pswpin -2\npswpout 8\n", None),
        ("pswpin unavailable\npswpout 7\n", None),
        (f"pswpin {2**64}\npswpout 7\n", None),
    ],
)
def test_linux_counters_only(monkeypatch, tmp_path, contents, expected):
    source = tmp_path / "vmstat"
    monkeypatch.setattr(paging, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(paging, "_VMSTAT", source)
    assert paging.read_swap_sample() is None
    source.write_text(contents, encoding="ascii")
    sample = paging.read_swap_sample()
    assert ((sample.pages_in, sample.pages_out) if sample else None) == expected


def test_swap_rate_uses_deltas_and_discards_unknown_intervals():
    sample = paging.SwapSample
    meter = paging.SwapMeter()
    assert meter.observe(sample(1, 45000, 80000)) is None
    assert meter.observe(sample(1.01, 49000, 80000)) is None
    # A large lifetime total can have zero activity. Count both directions.
    assert meter.observe(sample(3, 49000, 81000)) == 2500
    assert meter.observe(sample(3.1, 49000, 81000)) == 2500
    assert meter.observe(sample(2, 0, 0)) == 2500
    assert meter.observe(sample(5, 49000, 81000)) == 0
    assert meter.observe(sample(6, 0, 90000)) is None
    assert meter.observe(sample(7, 2, 90001)) == 3
    assert meter.observe(sample(8, 50000, 0)) is None
    assert meter.observe(sample(9, 50500, 0)) == 500
    assert meter.observe(None) is None
    assert meter.observe(sample(11, 51000, 11)) is None
    assert meter.observe(sample(45, 151000, 15)) is None
    assert meter.observe(sample(47, 151001, 15)) == 0.5


@pytest.fixture
def readings(enabled, monkeypatch):
    probe.reset_probe_cache()
    monkeypatch.setattr(probe, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(probe, "_swap_meter", paging.SwapMeter())
    monkeypatch.setattr(probe, "_probe_gpus", lambda: ([], []))
    monkeypatch.setattr(probe, "_probe_ram", lambda: (16000, 12000, 8192, 100, []))
    monkeypatch.setattr(probe, "_probe_ollama_ps", AsyncMock(return_value=([], [], True)))
    monkeypatch.setattr(probe, "_publish_metrics", lambda snapshot: None)
    yield
    probe.reset_probe_cache()


@pytest.mark.parametrize("case", ["off", "threshold", "win32", "darwin"])
async def test_no_sampling_on_disabled_or_unsupported_hosts(readings, monkeypatch, case):
    if case == "off":
        monkeypatch.setattr(settings, "local_accel_enabled", False)
    elif case == "threshold":
        monkeypatch.setattr(settings, "local_accel_swap_alert_pages_sec", 0)
    else:
        monkeypatch.setattr(probe, "sys", SimpleNamespace(platform=case))
    monkeypatch.setattr(paging, "read_swap_sample", lambda: pytest.fail("unnecessary sample"))
    result = await probe.collect_snapshot(force=True)
    assert not result.swap_rate_known and result.swap_rate_pages_sec is None


async def test_only_fresh_non_cached_probes_contribute(readings, monkeypatch):
    samples = iter([paging.SwapSample(5, 0, 0), paging.SwapSample(7, 5000, 0), None])
    monkeypatch.setattr(paging, "read_swap_sample", lambda: next(samples))
    first = await probe.collect_snapshot(force=True)
    assert not first.swap_rate_known
    assert await probe.collect_snapshot() is first
    next_snapshot = await probe.collect_snapshot(force=True)
    assert next_snapshot.swap_rate_known and next_snapshot.swap_rate_pages_sec == 2500
    assert probe.snapshot_as_api(next_snapshot)["host"]["swap_rate_pages_sec"] == 2500
    missing = await probe.collect_snapshot(force=True)
    assert not missing.swap_rate_known and missing.swap_rate_pages_sec is None


async def test_superseded_observation_cannot_clear_pressure(readings, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    samples = iter(
        [
            paging.SwapSample(1, 0, 0),
            paging.SwapSample(3, 6000, 0),
            paging.SwapSample(5, 6000, 0),
            paging.SwapSample(6, 6000, 1000),
        ]
    )
    monkeypatch.setattr(paging, "read_swap_sample", lambda: next(samples))
    await probe.collect_snapshot(force=True)

    async def overlap(url):
        if not started.is_set():
            started.set()
            await release.wait()
        return [], [], True

    monkeypatch.setattr(probe, "_probe_ollama_ps", overlap)
    first = asyncio.create_task(probe.collect_snapshot(force=True))
    try:
        await asyncio.wait_for(started.wait(), 3)
        newest = await probe.collect_snapshot(force=True)
    finally:
        release.set()
        previous = await first
    assert previous is newest
    assert newest.swap_rate_pages_sec == 3000
    # The discarded reading at t=5 must not replace the t=3 baseline.
    result = await probe.collect_snapshot(force=True)
    assert result.swap_rate_pages_sec == pytest.approx(1000 / 3)
