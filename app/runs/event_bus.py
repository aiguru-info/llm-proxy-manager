"""Run event delivery within one process.

Live subscriptions have bounded queues. Direct subscribers can also
replay the active channel's ring. HTTP clients resume from committed
events, so a terminal channel can leave the registry when its last
listener detaches.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass

logger = logging.getLogger(__name__)


RING_SIZE = 1000
TERMINAL_KINDS = {"completed", "failed", "expired", "cancelled"}


@dataclass(frozen=True)
class Event:
    seq: int
    kind: str
    payload: dict
    ts: float


class _RunChannel:
    """Per-run pub/sub with a bounded replay buffer.

    Not thread-safe — assumes single-threaded asyncio access (FastAPI's
    default).
    """

    __slots__ = ("run_id", "_ring", "_subscribers", "_closed")

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        # deque(maxlen) gives O(1) append + automatic eviction
        self._ring: deque[Event] = deque(maxlen=RING_SIZE)
        self._subscribers: set[asyncio.Queue[Event | None]] = set()
        self._closed = False

    def publish(self, event: Event) -> None:
        """Append to ring + fan out to live subscribers. Lossy on a slow
        subscriber (queue full). HTTP clients resume from saved history."""
        if self._closed:
            return
        self._ring.append(event)
        dead: list[asyncio.Queue] = []
        for q in self._subscribers:
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            self._subscribers.discard(q)
        if event.kind in TERMINAL_KINDS:
            self._closed = True
            # Wake every subscriber with a sentinel; SSE generator returns.
            for q in list(self._subscribers):
                try:
                    q.put_nowait(None)
                except asyncio.QueueFull:
                    pass
            drop(self.run_id)

    def replay_since(self, last_seq: int) -> list[Event]:
        """Return ring events with ``seq > last_seq``. O(n) but n ≤ 1000."""
        return [e for e in self._ring if e.seq > last_seq]

    async def subscribe(self) -> asyncio.Queue:
        """Add a subscriber and return its queue. Caller must call
        ``unsubscribe`` on disconnect."""
        q: asyncio.Queue = asyncio.Queue(maxsize=2 * RING_SIZE)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)
        drop(self.run_id)

    def drained(self, q: asyncio.Queue) -> bool:
        """A closed or evicted subscription cannot receive another event."""
        return q.empty() and (self._closed or q not in self._subscribers)

    @property
    def closed(self) -> bool:
        return self._closed


# ── Module-level registry ───────────────────────────────────────────────────


_CHANNELS: dict[str, _RunChannel] = {}


def get_or_create(run_id: str) -> _RunChannel:
    """Find or start a channel for this Run."""
    ch = _CHANNELS.get(run_id)
    if ch is None:
        ch = _RunChannel(run_id)
        _CHANNELS[run_id] = ch
    return ch


def get(run_id: str) -> _RunChannel | None:
    """Return the existing channel without creating one."""
    return _CHANNELS.get(run_id)


def publish(run_id: str, *, seq: int, kind: str, payload: dict, ts: float) -> None:
    """Public publish API used by the worker. Always safe — creates the
    channel lazily even if no subscribers exist yet."""
    get_or_create(run_id).publish(Event(seq=seq, kind=kind, payload=payload, ts=ts))


def publish_saved(run_id: str, *, seq: int, kind: str, payload: dict, ts: float) -> None:
    """Only attached channels need a copy. A later reader uses the database."""
    if run_id in _CHANNELS:
        publish(run_id, seq=seq, kind=kind, payload=payload, ts=ts)


def drop(run_id: str) -> None:
    """Release finished Runs and empty channels created only for a reader."""
    ch = _CHANNELS.get(run_id)
    if ch is not None and not ch._subscribers and (ch.closed or not ch._ring):
        _CHANNELS.pop(run_id, None)


@asynccontextmanager
async def listen(run_id: str) -> AsyncIterator[tuple[_RunChannel, asyncio.Queue]]:
    """Start receiving before the caller reads history. Also clean up on early exit."""
    ch = get_or_create(run_id)
    q = await ch.subscribe()
    try:
        yield ch, q
    finally:
        ch.unsubscribe(q)


# ── SSE consumer helper ─────────────────────────────────────────────────────


async def stream_events(
    run_id: str,
    *,
    last_event_id: int = 0,
    keepalive_sec: float = 15.0,
    listener: tuple[_RunChannel, asyncio.Queue] | None = None,
) -> AsyncIterator[Event]:
    """Yield events for an SSE consumer.

    Subscribe before yielding replay entries. Drain events that arrived
    during replay, then finish on closure or eviction so the caller can
    resume from its last delivered ID.

    Keepalive: when idle for ``keepalive_sec``, yield a sentinel ``Event``
    with kind=``__keepalive__`` so the SSE handler can emit a
    ``: keepalive\\n\\n`` line. Consumer filters those out of the wire
    output as needed.
    """
    context = listen(run_id) if listener is None else nullcontext(listener)
    async with context as (ch, q):
        # HTTP callers subscribed before reading the database. Their queue
        # already has the tail. Direct subscribers replay the active ring.
        if listener is None:
            for ev in ch.replay_since(last_event_id):
                yield ev
                last_event_id = ev.seq

        # A full queue can prevent the final sentinel from fitting.
        while not ch.drained(q):
            try:
                ev = await asyncio.wait_for(q.get(), timeout=keepalive_sec)
            except TimeoutError:
                yield Event(seq=last_event_id, kind="__keepalive__", payload={}, ts=0.0)
                continue
            if ev is None:
                # Terminal sentinel
                return
            if ev.seq <= last_event_id:
                continue
            yield ev
            last_event_id = ev.seq
