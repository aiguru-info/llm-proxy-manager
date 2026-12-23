"""Physical RAM and swap are different observations on each host."""

import ctypes
import sys
from types import SimpleNamespace

import pytest

from app.resources import probe

MIB = 1024**2


def test_physical_ram_survives_independent_swap_error(monkeypatch):
    def missing():
        raise OSError("synthetic failure")

    fake = SimpleNamespace(
        virtual_memory=lambda: SimpleNamespace(total=16384 * MIB, available=8000 * MIB),
        swap_memory=missing,
    )
    monkeypatch.setitem(sys.modules, "psutil", fake)
    assert probe._ram_via_psutil() == (16384, 8000, None, None)
    assert probe._probe_ram() == (16384, 8000, None, None, [])


@pytest.mark.parametrize(
    "total, available",
    [(0, 0), (4, 10), (-1, 100), (10, -1), (True, False)],
)
def test_bad_physical_counters_fall_back_as_a_pair(monkeypatch, total, available):
    fake = SimpleNamespace(
        virtual_memory=lambda: SimpleNamespace(total=total, available=available),
        swap_memory=lambda: SimpleNamespace(total=1, used=1),
    )
    monkeypatch.setitem(sys.modules, "psutil", fake)
    assert probe._ram_via_psutil() is None


@pytest.mark.parametrize("invalid", [True, False])
def test_swap_usage_stays_independent_of_total_ram(monkeypatch, invalid):
    fake = SimpleNamespace(
        virtual_memory=lambda: SimpleNamespace(total=16384 * MIB, available=0),
        swap_memory=lambda: SimpleNamespace(total=4000 * MIB, used=(5000 if invalid else 0) * MIB),
    )
    monkeypatch.setitem(sys.modules, "psutil", fake)
    assert probe._ram_via_psutil() == (16384, 0, 4000, None if invalid else 0)


def test_windows_commit_is_not_swap(monkeypatch):
    def status(pointer):
        row = pointer._obj
        assert row.dwLength == ctypes.sizeof(row)
        row.ullTotalPhys = 16384 * MIB
        row.ullAvailPhys = 4096 * MIB
        row.ullTotalPageFile = 24576 * MIB
        row.ullAvailPageFile = 8192 * MIB
        return 1

    kernel = SimpleNamespace(GlobalMemoryStatusEx=status)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    monkeypatch.setattr(probe, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(probe, "_ram_via_psutil", lambda: None)
    monkeypatch.setattr(probe, "_ram_via_proc_meminfo", lambda: pytest.fail("Linux read"))
    assert probe._probe_ram() == (16384, 4096, None, None, [])
    kernel.GlobalMemoryStatusEx = lambda pointer: 0
    assert probe._probe_ram() == (None, None, None, None, ["ram_unavailable"])


@pytest.mark.skipif(sys.platform != "win32", reason="Native GlobalMemoryStatusEx")
def test_native_windows_memory_api():
    reading = probe._ram_via_windows()
    assert reading is not None
    total, available, swap, used = reading
    assert 0 <= available <= total and total > 0
    assert swap is None and used is None


@pytest.mark.parametrize(
    "swap, expected",
    [
        ("SwapTotal:\nSwapFree: 1024 kB", (None, None)),
        ("SwapTotal: 4096 kB\nSwapFree: 2048 kB", (4, 2)),
        ("SwapTotal: 4096 kB\nSwapFree: 8192 kB", (4, None)),
        ("SwapTotal: 0 kB\nSwapFree: 0 kB", (0, 0)),
        ("SwapTotal: 4096 kB\nSwapFree: invalid", (4, None)),
        ("SwapTotal: -20 kB\nSwapFree: 5 kB", (None, None)),
        ("SwapTotal: 4096 kB\nSwapFree: -500 kB", (4, None)),
    ],
)
def test_linux_partial_swap_data(monkeypatch, tmp_path, swap, expected):
    source = tmp_path / "meminfo"
    source.write_text(f"MemTotal: 8192 kB\nMemAvailable: 4096 kB\n{swap}\n")
    monkeypatch.setattr(probe, "Path", lambda _: source)
    assert probe._ram_via_proc_meminfo() == (8, 4, *expected)


@pytest.mark.parametrize(
    "physical",
    [
        "MemTotal:\nMemAvailable: 0 kB",
        "MemTotal: 4096 kB\nMemAvailable: 8192 kB",
        "MemTotal: 4096 kB\nMemAvailable: -10 kB",
        "MemTotal: 4096 kB\nMemAvailable: 4048 bytes",
    ],
)
def test_linux_unreliable_physical_reading_is_unavailable(monkeypatch, tmp_path, physical):
    source = tmp_path / "meminfo"
    source.write_text(physical)
    monkeypatch.setattr(probe, "Path", lambda _: source)
    assert probe._ram_via_proc_meminfo() is None
