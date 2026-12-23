"""Concurrent readers may share a fresh observation until residency changes."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from app.resources import probe

pytestmark = pytest.mark.asyncio


@pytest.fixture
def backend(monkeypatch):
    monkeypatch.setattr(probe.settings, "local_accel_enabled", True)
    monkeypatch.setattr(probe.settings, "local_accel_probe_cache_sec", 30.0)
    monkeypatch.setattr(probe.settings, "local_accel_swap_alert_pages_sec", 0)
    monkeypatch.setattr(probe, "_probe_gpus", Mock(return_value=([], [])))
    monkeypatch.setattr(probe, "_probe_ram", Mock(return_value=(4096, 2048, 0, 0, [])))
    monkeypatch.setattr(probe, "_publish_metrics", Mock())
    api = AsyncMock(return_value=([], [], True))
    monkeypatch.setattr(probe, "_probe_ollama_ps", api)
    probe.reset_probe_cache()
    try:
        yield api
    finally:
        probe.reset_probe_cache()


async def test_simultaneous_readers_share_host_work_and_publish_once(backend):
    results = await asyncio.gather(*(probe.collect_snapshot() for _ in range(16)))
    assert all(snap is results[0] for snap in results)
    assert await probe.collect_snapshot() is results[0]
    assert results[0].ollama_ok
    probe._probe_gpus.assert_called_once()
    probe._probe_ram.assert_called_once()
    backend.assert_awaited_once()
    probe._publish_metrics.assert_called_once()


@pytest.mark.parametrize("cancel_index", [0, 1])
async def test_one_cancelled_reader_leaves_the_other_running(backend, cancel_index):
    entered, resume = asyncio.Event(), asyncio.Event()

    async def read(url):
        entered.set()
        await resume.wait()
        return [], [], True

    backend.side_effect = read
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        readers = [group.create_task(probe.collect_snapshot()) for _ in range(2)]
        await entered.wait()
        readers[cancel_index].cancel()
        with pytest.raises(asyncio.CancelledError):
            await readers[cancel_index]
        resume.set()
    assert readers[1 - cancel_index].result().ollama_ok
    backend.assert_awaited_once()
    probe._probe_gpus.assert_called_once()


async def test_last_reader_cancels_abandoned_work(backend):
    entered, stopped = asyncio.Event(), asyncio.Event()

    async def read(url):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    backend.side_effect = read
    async with asyncio.timeout(5):
        task = asyncio.create_task(probe.collect_snapshot())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await stopped.wait()
        probe._publish_metrics.assert_not_called()
        backend.side_effect = None
        assert (await probe.collect_snapshot()).ollama_ok


@pytest.mark.parametrize("change", ["reset", "force", "expired"])
async def test_late_observation_does_not_replace_its_successor(backend, monkeypatch, change):
    entered, resume = asyncio.Event(), asyncio.Event()

    async def read(url):
        if not entered.is_set():
            entered.set()
            await resume.wait()
            return [probe.OllamaResident("stale")], [], True
        return [], [], True

    backend.side_effect = read
    clock = Mock(wraps=probe.time)
    clock.monotonic.return_value = 10.0
    monkeypatch.setattr(probe, "time", clock)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        first = group.create_task(probe.collect_snapshot())
        await entered.wait()
        if change == "reset":
            probe.reset_probe_cache()
        elif change == "expired":
            clock.monotonic.return_value += 30
        latest = await probe.collect_snapshot(force=change == "force")
        resume.set()
    assert backend.await_count == 2
    assert latest.ollama_ok and not latest.ollama_models
    assert await probe.collect_snapshot() is latest
    if change == "reset":
        assert not first.result().ollama_ok
        assert not first.result().ollama_models
        assert "residency_changed" in first.result().degraded
    else:
        assert first.result() is latest
    probe._publish_metrics.assert_called_once()


async def test_error_reaches_all_readers_and_the_next_attempt_retries(backend):
    backend.side_effect = RuntimeError("synthetic read failure")
    results = await asyncio.gather(
        probe.collect_snapshot(), probe.collect_snapshot(), return_exceptions=True
    )
    assert all(isinstance(result, RuntimeError) for result in results)
    backend.assert_awaited_once()
    probe._publish_metrics.assert_not_called()
    backend.side_effect = None
    assert (await probe.collect_snapshot()).ollama_ok
    assert backend.await_count == 2
