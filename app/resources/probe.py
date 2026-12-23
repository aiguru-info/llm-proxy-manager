"""Read-only local accelerator telemetry.

Collects VRAM (NVML, nvidia-smi or a selected Linux AMD card), host RAM, and Ollama ``GET /api/ps``.
Every source is fail-soft: a missing binary, a refused connection, or an
import error degrades the snapshot and is recorded on ``degraded`` — the
caller never sees an exception.

Cached for ``LOCAL_ACCEL_PROBE_CACHE_SEC`` (default 2s) so a dashboard
poll does not shell out on every request. Concurrent readers on the same
event loop share a pending observation within this window unless forced.

Gated by ``LOCAL_ACCEL_ENABLED``. When false this is a complete no-op
(G6 in the 5.23 spec): no subprocess, no HTTP, no Prometheus writes.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from itertools import count
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.config import settings
from app.providers.local_transport import direct_local_url
from app.resources import paging

logger = logging.getLogger(__name__)

# Snapshot cache. Tests reset via ``reset_probe_cache()``.
# Start order distinguishes overlapping probes even on a coarse system clock.
_probe_order = count()
_CACHE: tuple[int, float, HostSnapshot] | None = None
_cache_generation = 0
_LOGGED_MISSING: set[str] = set()
_swap_meter = paging.SwapMeter()


@dataclass
class GpuSnapshot:
    accelerator_id: str
    name: str
    vram_total_mb: int | None = None
    vram_used_mb: int | None = None
    vram_free_mb: int | None = None
    source: str = "none"  # nvml | nvidia-smi | amdgpu | configured | none


@dataclass
class OllamaResident:
    name: str
    size_mb: int | None = None
    size_vram_mb: int | None = None


@dataclass
class HostSnapshot:
    enabled: bool
    ts: float
    gpus: list[GpuSnapshot] = field(default_factory=list)
    ram_total_mb: int | None = None
    ram_available_mb: int | None = None
    swap_total_mb: int | None = None
    swap_used_mb: int | None = None
    swap_rate_known: bool = False
    ollama_ok: bool = False
    ollama_models: list[OllamaResident] = field(default_factory=list)
    degraded: list[str] = field(default_factory=list)
    swap_rate_pages_sec: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class _PendingProbe:
    started: float
    task: asyncio.Task[HostSnapshot]
    readers: int = 0


_pending: _PendingProbe | None = None


def reset_probe_cache() -> None:
    """Discard cached and outstanding observations across a residency change."""
    global _CACHE, _cache_generation, _pending
    _cache_generation += 1
    _CACHE = None
    _pending = None


def _cache_ttl_sec() -> float:
    return float(getattr(settings, "local_accel_probe_cache_sec", 2.0) or 2.0)


def _ollama_url() -> str:
    return str(
        getattr(settings, "local_accel_ollama_url", "http://127.0.0.1:11434")
        or "http://127.0.0.1:11434"
    )


def _configured_vram_total_mb() -> int:
    return int(getattr(settings, "local_accel_vram_total_mb", 0) or 0)


def _log_missing_once(key: str, msg: str) -> None:
    if key in _LOGGED_MISSING:
        return
    _LOGGED_MISSING.add(key)
    logger.info(msg)


def _bytes_to_mb(n: int | float | None) -> int | None:
    if type(n) not in (int, float) or not 0 <= n < 2**64:
        return None
    return int(n) // (1024 * 1024)


# ── VRAM ─────────────────────────────────────────────────────────────────────


def _valid_vram(total: int | None, used: int | None, free: int | None) -> bool:
    if total is None or used is None or free is None:
        return False
    # Drivers can reserve memory outside the reported used and free pools.
    return 0 < total < 2**44 and used >= 0 and free >= 0 and used + free <= total


def _probe_nvml() -> list[GpuSnapshot]:
    try:
        import pynvml  # type: ignore
    except Exception:
        return []
    try:
        pynvml.nvmlInit()
    except Exception:
        return []
    out: list[GpuSnapshot] = []
    try:
        count = int(pynvml.nvmlDeviceGetCount())
        for i in range(count):
            handle = pynvml.nvmlDeviceGetHandleByIndex(i)
            raw_name = pynvml.nvmlDeviceGetName(handle)
            name = (
                raw_name.decode("utf-8", "replace")
                if isinstance(raw_name, bytes)
                else str(raw_name)
            )
            mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
            total = _bytes_to_mb(mem.total)
            used = _bytes_to_mb(mem.used)
            free = _bytes_to_mb(mem.free)
            if not _valid_vram(total, used, free):
                return []
            out.append(
                GpuSnapshot(
                    accelerator_id=f"local-gpu-{i}",
                    name=name,
                    vram_total_mb=total,
                    vram_used_mb=used,
                    vram_free_mb=free,
                    source="nvml",
                )
            )
    except Exception:
        return []
    finally:
        try:
            pynvml.nvmlShutdown()
        except Exception:
            pass
    return out


def _nvidia_smi_path() -> str | None:
    found = shutil.which("nvidia-smi")
    if found:
        return found
    if sys.platform == "win32":
        for candidate in (
            Path(r"C:\Windows\System32\nvidia-smi.exe"),
            Path(r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe"),
        ):
            if candidate.is_file():
                return str(candidate)
    return None


def _probe_nvidia_smi() -> list[GpuSnapshot]:
    exe = _nvidia_smi_path()
    if not exe:
        return []
    try:
        proc = subprocess.run(
            [
                exe,
                "--query-gpu=name,memory.total,memory.used,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except Exception:
        return []
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return []
    out: list[GpuSnapshot] = []
    for i, line in enumerate(proc.stdout.strip().splitlines()):
        parts = [p.strip() for p in line.split(",")]
        # Skipping a bad row could make a multi-GPU host appear exclusive.
        if len(parts) != 4 or not parts[0]:
            return []
        try:
            total, used, free = map(int, parts[1:])
        except ValueError:
            return []
        if not _valid_vram(total, used, free):
            return []
        out.append(
            GpuSnapshot(
                accelerator_id=f"local-gpu-{i}",
                name=parts[0],
                vram_total_mb=total,
                vram_used_mb=used,
                vram_free_mb=free,
                source="nvidia-smi",
            )
        )
    return out


_DRM_ROOT = Path("/sys/class/drm")


def _probe_amd_card(card: int) -> GpuSnapshot | None:
    """Use the selected Linux card only for a colocated Ollama server."""
    if sys.platform != "linux":
        return None
    try:
        endpoint = urlsplit(_ollama_url())
        if endpoint.scheme not in {"http", "https"} or endpoint.hostname not in {
            "127.0.0.1",
            "::1",
            "localhost",
        }:
            return None
        device = _DRM_ROOT / f"card{card}" / "device"
        if (device / "vendor").read_text(encoding="ascii").strip() != "0x1002":
            return None
        total = int((device / "mem_info_vram_total").read_text(encoding="ascii"))
        used = int((device / "mem_info_vram_used").read_text(encoding="ascii"))
    except (OSError, ValueError):
        return None
    if not 0 < total < 2**64 or not 0 <= used <= total:
        return None
    return GpuSnapshot(
        accelerator_id="local-gpu-0",
        name=f"AMD card{card}",
        vram_total_mb=_bytes_to_mb(total),
        vram_used_mb=_bytes_to_mb(used),
        # Subtract before rounding so admission never gains a fractional MiB.
        vram_free_mb=_bytes_to_mb(total - used),
        source="amdgpu",
    )


def _probe_gpus() -> tuple[list[GpuSnapshot], list[str]]:
    if settings.local_accel_amd_card is not None:
        gpu = _probe_amd_card(settings.local_accel_amd_card)
        # Selecting another device or falling back to a configured total
        # could admit a cold load against the wrong pool of memory.
        return ([gpu], []) if gpu else ([], ["vram_unavailable"])
    degraded: list[str] = []
    gpus = _probe_nvml()
    if gpus:
        return gpus, degraded
    gpus = _probe_nvidia_smi()
    if gpus:
        return gpus, degraded
    configured = _configured_vram_total_mb()
    if configured > 0:
        _log_missing_once("nvml", "NVML/nvidia-smi unavailable; using LOCAL_ACCEL_VRAM_TOTAL_MB")
        return [
            GpuSnapshot(
                accelerator_id="local-gpu-0",
                name="configured",
                vram_total_mb=configured,
                vram_used_mb=None,
                vram_free_mb=None,
                source="configured",
            )
        ], ["vram_source=configured"]
    _log_missing_once("nvml", "NVML and nvidia-smi unavailable; VRAM fields omitted")
    return [], ["vram_unavailable"]


# ── RAM / swap ───────────────────────────────────────────────────────────────


def _memory_reading(
    total: int,
    available: int,
    swap_total: int | None = None,
    swap_used: int | None = None,
) -> tuple[int, int, int | None, int | None] | None:
    """Validate counters in bytes before rounding each one to MiB."""
    total_mb = _bytes_to_mb(total)
    available_mb = _bytes_to_mb(available)
    if not total_mb or available_mb is None or available > total:
        return None

    swap_mb = _bytes_to_mb(swap_total)
    used_mb = None
    if swap_mb is not None and swap_total is not None and swap_used is not None:
        candidate = _bytes_to_mb(swap_used)
        if candidate is not None and swap_used <= swap_total:
            used_mb = candidate
    return total_mb, available_mb, swap_mb, used_mb


def _ram_via_psutil() -> tuple[int, int, int | None, int | None] | None:
    try:
        import psutil  # type: ignore

        vm = psutil.virtual_memory()
        total, available = vm.total, vm.available
    except Exception:
        return None
    try:
        sm = psutil.swap_memory()
        return _memory_reading(total, available, sm.total, sm.used)
    except Exception:
        # Unavailable page file statistics should not discard a RAM reading.
        return _memory_reading(total, available)


def _ram_via_proc_meminfo() -> tuple[int, int, int | None, int | None] | None:
    try:
        raw = Path("/proc/meminfo").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    counters: dict[str, int] = {}
    for line in raw.splitlines():
        key, _, rest = line.partition(":")
        if key not in {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}:
            continue
        parts = rest.split()
        if len(parts) != 2 or parts[1] != "kB":
            continue
        try:
            value = int(parts[0]) * 1024
        except ValueError:
            continue
        if 0 <= value < 2**64:
            counters[key] = value
    if "MemTotal" not in counters or "MemAvailable" not in counters:
        return None
    total, free = counters.get("SwapTotal"), counters.get("SwapFree")
    used = total - free if total is not None and free is not None else None
    return _memory_reading(counters["MemTotal"], counters["MemAvailable"], total, used)


def _ram_via_windows() -> tuple[int, int, int | None, int | None] | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", wintypes.DWORD),
                ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_uint64),
                ("ullAvailPhys", ctypes.c_uint64),
                ("ullTotalPageFile", ctypes.c_uint64),
                ("ullAvailPageFile", ctypes.c_uint64),
                ("ullTotalVirtual", ctypes.c_uint64),
                ("ullAvailVirtual", ctypes.c_uint64),
                ("ullAvailExtendedVirtual", ctypes.c_uint64),
            ]

        stat = MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return None
        # The PageFile fields describe commit limits. GlobalMemoryStatusEx
        # cannot establish the number of bytes currently in the page file.
        return _memory_reading(stat.ullTotalPhys, stat.ullAvailPhys)
    except Exception:
        return None


def _probe_ram() -> tuple[int | None, int | None, int | None, int | None, list[str]]:
    degraded: list[str] = []
    probes = [_ram_via_psutil]
    if sys.platform == "win32":
        probes.append(_ram_via_windows)
    elif sys.platform.startswith("linux"):
        probes.append(_ram_via_proc_meminfo)
    for fn in probes:
        got = fn()
        if got:
            return (*got, degraded)
    _log_missing_once("ram", "RAM probe unavailable (no psutil / platform fallback)")
    return None, None, None, None, ["ram_unavailable"]


# ── Ollama residency ─────────────────────────────────────────────────────────


async def _probe_ollama_ps(base_url: str) -> tuple[list[OllamaResident], list[str], bool]:
    if not direct_local_url(base_url):
        return [], ["ollama_proxy_not_excluded"], False
    url = base_url.rstrip("/") + "/api/ps"
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()
    except Exception:
        return [], ["ollama_unreachable"], False
    models: list[OllamaResident] = []
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        return [], ["ollama_invalid_snapshot"], False
    for m in data["models"]:
        # Dropping a malformed row could make a shared backend look exclusive.
        if not isinstance(m, dict):
            return [], ["ollama_invalid_snapshot"], False
        name = m.get("name", m.get("model"))
        if not isinstance(name, str) or not name.strip():
            return [], ["ollama_invalid_snapshot"], False
        size = m.get("size")
        size_vram = m.get("size_vram")
        models.append(
            OllamaResident(
                name=name,
                size_mb=_bytes_to_mb(size) if isinstance(size, (int, float)) else None,
                size_vram_mb=_bytes_to_mb(size_vram)
                if isinstance(size_vram, (int, float))
                else None,
            )
        )
    return models, [], True


# ── Public API ───────────────────────────────────────────────────────────────


def _disabled_snapshot() -> HostSnapshot:
    return HostSnapshot(enabled=False, ts=time.time())


async def collect_snapshot(*, force: bool = False) -> HostSnapshot:
    """Return a cached (or freshly collected) host snapshot.

    When ``LOCAL_ACCEL_ENABLED`` is false, returns an empty disabled
    snapshot and does not read GPU telemetry or contact Ollama.
    """
    global _pending
    if not bool(getattr(settings, "local_accel_enabled", False)):
        return _disabled_snapshot()

    generation = _cache_generation
    started = time.monotonic()
    sample_swap = sys.platform == "linux" and settings.local_accel_swap_alert_pages_sec > 0
    ttl = _cache_ttl_sec()
    if sample_swap:
        ttl = min(ttl, paging.MAX_SAMPLE_GAP_SEC / 2)
    if not force and _CACHE is not None:
        _, cached_at, snap = _CACHE
        if started - cached_at < ttl:
            return snap

    if force or ttl <= 0:
        return await _read_snapshot(generation, next(_probe_order), started, sample_swap)

    # Reserve the start order before scheduling, so a forced read can overtake us.
    pending = _pending
    if (
        pending is None
        or pending.task.done()
        or pending.task.get_loop() is not asyncio.get_running_loop()
        or started - pending.started >= ttl
    ):
        read = _read_snapshot(generation, next(_probe_order), started, sample_swap)
        pending = _PendingProbe(started, asyncio.create_task(read))
        _pending = pending

    pending.readers += 1
    try:
        return await asyncio.shield(pending.task)
    finally:
        pending.readers -= 1
        if not pending.readers:
            if _pending is pending:
                _pending = None
            if not pending.task.done():
                pending.task.cancel()
                await asyncio.gather(pending.task, return_exceptions=True)


async def _read_snapshot(
    generation: int, order: int, started: float, sample_swap: bool
) -> HostSnapshot:
    global _CACHE
    now = time.time()
    gpus, gpu_deg = await asyncio.to_thread(_probe_gpus)
    ram_total, ram_avail, swap_total, swap_used, ram_deg = await asyncio.to_thread(_probe_ram)
    models, ollama_deg, ollama_ok = await _probe_ollama_ps(_ollama_url())
    swap_sample = await asyncio.to_thread(paging.read_swap_sample) if sample_swap else None

    snap = HostSnapshot(
        enabled=True,
        ts=now,
        gpus=gpus,
        ram_total_mb=ram_total,
        ram_available_mb=ram_avail,
        swap_total_mb=swap_total,
        swap_used_mb=swap_used,
        ollama_ok=ollama_ok,
        ollama_models=models,
        degraded=gpu_deg + ram_deg + ollama_deg,
    )
    if generation != _cache_generation:
        # A residency transition overlapped this probe. Its model list is obsolete.
        snap.ollama_models = []
        snap.ollama_ok = False
        snap.degraded.append("residency_changed")
        return snap
    if _CACHE is not None and order < _CACHE[0]:
        # A newer probe already completed. Do not restore its predecessor's readings.
        return _CACHE[2]
    snap.swap_rate_pages_sec = _swap_meter.observe(swap_sample)
    snap.swap_rate_known = snap.swap_rate_pages_sec is not None
    if snap.ollama_ok:
        from app.resources.residency import residency

        residency.confirm_interrupted_load([model.name for model in snap.ollama_models])
    _CACHE = (order, started, snap)
    _publish_metrics(snap)
    return snap


def _publish_metrics(snap: HostSnapshot) -> None:
    try:
        from app.observability.prometheus import observe_local_accelerator

        observe_local_accelerator(snap)
    except Exception:
        pass


def observed_accelerator(snapshot: HostSnapshot, model: str) -> str:
    """A local endpoint alone cannot substantiate a specific GPU hint."""
    from app.resources.residency import model_tag, residency

    if (
        not snapshot.enabled
        or not snapshot.ollama_ok
        or len(snapshot.gpus) != 1
        or len(snapshot.ollama_models) != 1
        or residency.lock.locked()
        or residency.transition == "error"
    ):
        return "local"
    try:
        endpoint = urlsplit(settings.local_accel_ollama_url)
        if endpoint.scheme not in {"http", "https"} or endpoint.hostname not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            return "local"
    except ValueError:
        return "local"
    gpu = snapshot.gpus[0]
    row = snapshot.ollama_models[0]
    if (
        gpu.source not in {"nvml", "nvidia-smi", "amdgpu"}
        or (gpu.vram_total_mb or 0) <= 0
        or model_tag(row.name) != model_tag(model)
        or not 0 < (row.size_vram_mb or 0) <= gpu.vram_total_mb
    ):
        return "local"
    return gpu.accelerator_id


def _display_origin() -> str | None:
    """Limit administrator telemetry to the backend origin."""
    try:
        url = urlsplit(_ollama_url())
        if url.scheme not in {"http", "https"} or not url.hostname:
            return None
        host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
        port = f":{url.port}" if url.port is not None else ""
        return f"{url.scheme}://{host}{port}"
    except ValueError:
        return None


def snapshot_as_api(snap: HostSnapshot) -> dict[str, Any]:
    """Shape returned by ``GET /api/local/accelerators``."""
    models = [
        {"name": m.name, "size_mb": m.size_mb, "size_vram_mb": m.size_vram_mb}
        for m in snap.ollama_models
    ]
    placement = (
        observed_accelerator(snap, snap.ollama_models[0].name) if snap.ollama_models else None
    )
    accelerators = []
    for gpu in snap.gpus:
        accelerators.append(
            {
                "id": gpu.accelerator_id,
                "name": gpu.name,
                "state": "unobserved" if gpu.source in {"none", "configured"} else "observed",
                "vram_total_mb": gpu.vram_total_mb,
                "vram_used_mb": gpu.vram_used_mb,
                "vram_free_mb": gpu.vram_free_mb,
                "source": gpu.source,
                "resident_models": models if gpu.accelerator_id == placement else [],
            }
        )
    if snap.enabled and not accelerators:
        accelerators.append(
            {
                "id": "local-gpu-0",
                "name": "unknown",
                "state": "unobserved",
                "vram_total_mb": None,
                "vram_used_mb": None,
                "vram_free_mb": None,
                "source": "none",
                "resident_models": [],
            }
        )
    return {
        "enabled": snap.enabled,
        "ts": snap.ts,
        "accelerators": accelerators,
        "host": {
            "ram_total_mb": snap.ram_total_mb,
            "ram_available_mb": snap.ram_available_mb,
            "swap_total_mb": snap.swap_total_mb,
            "swap_used_mb": snap.swap_used_mb,
            "swap_rate_known": snap.swap_rate_known,
            "swap_rate_pages_sec": snap.swap_rate_pages_sec,
        },
        "ollama": {
            "ok": snap.ollama_ok,
            "url": _display_origin() if snap.enabled else None,
            "models": models,
        },
        "degraded": list(snap.degraded),
        "note": (
            "Read-only telemetry. Resource admission and MCP signalling are configured separately."
        ),
    }
