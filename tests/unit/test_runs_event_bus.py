"""R4 event-broker tests + idempotency cache."""

from __future__ import annotations

import asyncio
import time

import pytest


@pytest.fixture(autouse=True)
def _reset_broker_and_cache():
    """Clear module-level state between tests so they don't bleed."""
    from app.runs import event_bus, idempotency

    event_bus._CHANNELS.clear()
    idempotency.clear()
    yield
    event_bus._CHANNELS.clear()
    idempotency.clear()


# ── Broker basics ──────────────────────────────────────────────────────────


def test_publish_to_unsubscribed_channel_lands_in_ring():
    from app.runs import event_bus

    event_bus.publish("run_a", seq=1, kind="run_started", payload={}, ts=1.0)
    ch = event_bus.get("run_a")
    assert ch is not None
    assert len(ch._ring) == 1
    assert ch._ring[0].kind == "run_started"


def test_replay_since_filters_by_seq():
    from app.runs import event_bus

    for i in range(5):
        event_bus.publish(
            "run_a", seq=i + 1, kind="model_call_start", payload={"i": i}, ts=float(i)
        )
    ch = event_bus.get("run_a")
    replay = ch.replay_since(2)
    assert [e.seq for e in replay] == [3, 4, 5]


def test_ring_evicts_oldest_when_full():
    from app.runs import event_bus

    for i in range(event_bus.RING_SIZE + 50):
        event_bus.publish("run_a", seq=i + 1, kind="x", payload={}, ts=0.0)
    ch = event_bus.get("run_a")
    assert len(ch._ring) == event_bus.RING_SIZE
    # Oldest 50 evicted; first remaining seq should be 51
    assert ch._ring[0].seq == 51
    assert ch._ring[-1].seq == event_bus.RING_SIZE + 50


@pytest.mark.parametrize("kind", ["completed", "failed", "expired", "cancelled"])
def test_terminal_without_listeners_drops_channel(kind):
    from app.runs import event_bus

    for index in range(100):
        rid = str(index)
        event_bus.publish(rid, seq=1, kind="run_started", payload={}, ts=1)
        event_bus.publish(rid, seq=2, kind=kind, payload={"result_text": "ok"}, ts=2)
    assert not event_bus._CHANNELS


@pytest.mark.asyncio
async def test_release_only_after_last_listener_leaves():
    from app.runs import event_bus

    async with event_bus.listen("active") as (channel, first):
        async with event_bus.listen("active") as (_, second):
            event_bus.publish("active", seq=1, kind="completed", payload={}, ts=1)
            assert channel.closed and event_bus.get("active") is channel
            assert second.get_nowait().kind == "completed"
            assert second.get_nowait() is None
        assert event_bus.get("active") is channel
        assert first.get_nowait().kind == "completed"
        assert first.get_nowait() is None
    assert event_bus.get("active") is None


@pytest.mark.asyncio
async def test_abandoned_replay_releases_empty_channel():
    from app.runs import event_bus

    with pytest.raises(asyncio.CancelledError):
        async with event_bus.listen("empty"):
            raise asyncio.CancelledError
    assert event_bus.get("empty") is None


@pytest.mark.asyncio
async def test_subscribe_receives_live_events():
    from app.runs import event_bus

    ch = event_bus.get_or_create("run_a")
    q = await ch.subscribe()
    event_bus.publish("run_a", seq=1, kind="run_started", payload={}, ts=1.0)
    ev = await asyncio.wait_for(q.get(), timeout=1.0)
    assert ev.kind == "run_started"
    ch.unsubscribe(q)


@pytest.mark.asyncio
async def test_stream_events_replays_then_streams_live():
    from app.runs import event_bus

    # Pre-populate ring
    event_bus.publish("run_a", seq=1, kind="run_started", payload={}, ts=1.0)
    event_bus.publish("run_a", seq=2, kind="model_call_start", payload={}, ts=2.0)

    received: list = []

    async def consume():
        async for ev in event_bus.stream_events("run_a", last_event_id=0, keepalive_sec=0.5):
            if ev.kind == "__keepalive__":
                continue
            received.append((ev.seq, ev.kind))
            if ev.kind == "completed":
                return

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.05)
    event_bus.publish("run_a", seq=3, kind="completed", payload={"result_text": "ok"}, ts=3.0)
    await asyncio.wait_for(task, timeout=2.0)

    # Replay (1, 2) + live (3)
    assert received == [(1, "run_started"), (2, "model_call_start"), (3, "completed")]


@pytest.mark.asyncio
async def test_stream_events_resume_skips_already_seen():
    """Last-Event-ID resume: if client passes seq=5, replay starts at 6."""
    from app.runs import event_bus

    for i in range(10):
        event_bus.publish("run_a", seq=i + 1, kind="x", payload={"i": i}, ts=float(i))
    # The first listener still holds the ring while the second resumes.
    async with event_bus.listen("run_a"):
        event_bus.publish("run_a", seq=11, kind="completed", payload={}, ts=11)
        stream = event_bus.stream_events("run_a", last_event_id=5, keepalive_sec=0.5)
        received = [ev.seq async for ev in stream]
    assert event_bus.get("run_a") is None
    assert received == [6, 7, 8, 9, 10, 11]


@pytest.mark.asyncio
async def test_stream_events_keepalive_when_idle():
    """When no events flow, the stream emits a __keepalive__ sentinel
    after keepalive_sec. SSE handler turns that into `: keepalive\\n\\n`."""
    from app.runs import event_bus

    event_bus.publish("run_a", seq=1, kind="run_started", payload={}, ts=1.0)

    received = []

    async def consume():
        async for ev in event_bus.stream_events("run_a", last_event_id=0, keepalive_sec=0.1):
            received.append(ev.kind)
            if len(received) >= 4:
                return

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.5)
    # Force the stream to close so the test doesn't hang
    event_bus.publish("run_a", seq=2, kind="cancelled", payload={}, ts=0.0)
    await asyncio.wait_for(task, timeout=2.0)

    # Should have run_started + at least one keepalive sentinel
    assert "run_started" in received
    assert received.count("__keepalive__") >= 1


# ── Idempotency cache ──────────────────────────────────────────────────────


def test_idempotency_cache_get_miss():
    from app.runs import idempotency

    assert idempotency.get("k1", "id1") is None


def test_idempotency_cache_put_then_get():
    from app.runs import idempotency

    idempotency.put("k1", "id1", "run_abc", time.time())
    assert idempotency.get("k1", "id1") == "run_abc"


def test_idempotency_cache_per_api_key_isolation():
    """Same idempotency_key under DIFFERENT api_keys must NOT collide
    (Q1: per-API-key collision domain)."""
    from app.runs import idempotency

    now = time.time()
    idempotency.put("key-A", "shared-id", "run_a", now)
    idempotency.put("key-B", "shared-id", "run_b", now)
    assert idempotency.get("key-A", "shared-id") == "run_a"
    assert idempotency.get("key-B", "shared-id") == "run_b"


def test_idempotency_cache_ttl_expiry():
    from app.runs import idempotency

    # Created 25h ago — past 24h TTL
    idempotency.put("k1", "id1", "run_old", time.time() - (25 * 3600))
    assert idempotency.get("k1", "id1") is None


def test_idempotency_cache_invalidate():
    from app.runs import idempotency

    idempotency.put("k1", "id1", "run_x", time.time())
    assert idempotency.get("k1", "id1") == "run_x"
    idempotency.invalidate("k1", "id1")
    assert idempotency.get("k1", "id1") is None


def test_idempotency_cache_lru_eviction():
    """When max_size hits, least-recently-used keys evict first."""
    from app.runs.idempotency import _IdempotencyCache

    c = _IdempotencyCache(max_size=3)
    now = time.time()
    c.put("k", "a", "run_a", now)
    c.put("k", "b", "run_b", now)
    c.put("k", "c", "run_c", now)
    # Access 'a' — LRU bumps it to the back
    assert c.get("k", "a") == "run_a"
    # Insert 'd' — should evict 'b' (the oldest unaccessed)
    c.put("k", "d", "run_d", now)
    assert c.get("k", "a") == "run_a"
    assert c.get("k", "b") is None
    assert c.get("k", "c") == "run_c"
    assert c.get("k", "d") == "run_d"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["completed", "failed", "expired", "cancelled"])
async def test_finish_during_replay_preserves_live_tail(kind):
    from app.runs import event_bus

    for seq in (1, 2, 3):
        event_bus.publish("example", seq=seq, kind="progress", payload={}, ts=seq)
    stream = event_bus.stream_events("example", last_event_id=1, keepalive_sec=0.01)
    assert (await anext(stream)).seq == 2
    event_bus.publish("example", seq=4, kind="progress", payload={}, ts=4)
    event_bus.publish("example", seq=5, kind=kind, payload={}, ts=5)
    async with asyncio.timeout(1):
        seen = [(ev.seq, ev.kind) async for ev in stream]
    assert seen == [(3, "progress"), (4, "progress"), (5, kind)]
    assert event_bus.get("example") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("overflow", [False, True])
async def test_full_listener_exits_and_can_resume(monkeypatch, overflow):
    from app.runs import event_bus

    monkeypatch.setattr(event_bus, "RING_SIZE", 2)
    event_bus.publish("example", seq=1, kind="progress", payload={}, ts=1)
    stream = event_bus.stream_events("example", keepalive_sec=0.01)
    assert (await anext(stream)).seq == 1
    # Four slots. Either the terminal event or its sentinel cannot fit.
    last = 6 if overflow else 5
    for seq in range(2, last + 1):
        kind = "completed" if seq == last else "progress"
        event_bus.publish("example", seq=seq, kind=kind, payload={}, ts=seq)
    async with asyncio.timeout(1):
        seen = [ev.seq async for ev in stream]
    assert seen == [2, 3, 4, 5]
    # Reconnect through the authenticated history endpoint after this point.
    assert event_bus.get("example") is None


@pytest.mark.asyncio
async def test_disconnect_during_replay_releases_subscription():
    from app.runs import event_bus

    event_bus.publish("example", seq=1, kind="progress", payload={}, ts=1)
    stream = event_bus.stream_events("example")
    assert (await anext(stream)).seq == 1
    channel = event_bus.get("example")
    assert len(channel._subscribers) == 1
    await stream.aclose()
    assert not channel._subscribers


@pytest.mark.asyncio
async def test_overflow_of_open_run_does_not_leave_an_idle_reader(monkeypatch):
    from app.runs import event_bus

    monkeypatch.setattr(event_bus, "RING_SIZE", 2)
    event_bus.publish("example", seq=1, kind="progress", payload={}, ts=1)
    stream = event_bus.stream_events("example", keepalive_sec=0.01)
    assert (await anext(stream)).seq == 1
    for seq in range(2, 7):
        event_bus.publish("example", seq=seq, kind="progress", payload={}, ts=seq)
    async with asyncio.timeout(1):
        assert [ev.seq async for ev in stream] == [2, 3, 4, 5]
    channel = event_bus.get("example")
    assert not channel.closed and not channel._subscribers
