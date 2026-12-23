"""Run creation claims and the per-process replay cache.

Within one gateway database, the creation transaction owns the claim
until it commits the Run and seed messages. Only committed Runs enter
the cache. Keep the original creation time on replay. Separate databases
cannot arbitrate simultaneous requests across nodes.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from threading import Lock

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.db import Run, RunIdempotency

TTL_SEC = 24 * 60 * 60
DEFAULT_MAX_SIZE = 10_000


class _IdempotencyCache:
    """Thread-safe LRU with TTL per entry.

    Key: ``(api_key_id, idempotency_key)`` tuple. Value: ``(run_id,
    created_at)``. Threading lock because FastAPI runs handlers on
    asyncio's default executor for sync code paths and we want to be
    safe regardless of how the cache is touched.
    """

    __slots__ = ("_data", "_lock", "_max_size")

    def __init__(self, max_size: int = DEFAULT_MAX_SIZE) -> None:
        self._data: OrderedDict[tuple[str, str], tuple[str, float]] = OrderedDict()
        self._lock = Lock()
        self._max_size = max_size

    def get(self, api_key_id: str, idempotency_key: str) -> str | None:
        """Return the cached run_id if present + within TTL; else None."""
        k = (api_key_id, idempotency_key)
        with self._lock:
            entry = self._data.get(k)
            if entry is None:
                return None
            run_id, created_at = entry
            if (time.time() - created_at) >= TTL_SEC:
                self._data.pop(k, None)
                return None
            # Mark as recently-used (LRU bump)
            self._data.move_to_end(k)
            return run_id

    def put(self, api_key_id: str, idempotency_key: str, run_id: str, created_at: float) -> None:
        k = (api_key_id, idempotency_key)
        with self._lock:
            self._data[k] = (run_id, created_at)
            self._data.move_to_end(k)
            while len(self._data) > self._max_size:
                self._data.popitem(last=False)  # evict LRU

    def invalidate(self, api_key_id: str, idempotency_key: str) -> None:
        with self._lock:
            self._data.pop((api_key_id, idempotency_key), None)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)


_GLOBAL_CACHE = _IdempotencyCache()


def get(api_key_id: str, idempotency_key: str) -> str | None:
    return _GLOBAL_CACHE.get(api_key_id, idempotency_key)


def put(api_key_id: str, idempotency_key: str, run_id: str, created_at: float) -> None:
    _GLOBAL_CACHE.put(api_key_id, idempotency_key, run_id, created_at)


def invalidate(api_key_id: str, idempotency_key: str) -> None:
    _GLOBAL_CACHE.invalidate(api_key_id, idempotency_key)


def clear() -> None:
    """Test-only — wipe the cache between cases."""
    _GLOBAL_CACHE.clear()


def size() -> int:
    return len(_GLOBAL_CACHE)


async def claim_or_replay(
    db: AsyncSession, key_id: str, request_id: str, run_id: str, now: float
) -> Run | None:
    """Return the saved Run, or claim its slot in the caller's creation transaction."""
    cached = get(key_id, request_id)
    if cached is not None:
        run = await db.scalar(select(Run).where(Run.id == cached, Run.api_key_id == key_id))
        if run is not None:
            return run
        invalidate(key_id, request_id)

    link = RunIdempotency
    lookup = (
        select(link.run_id, link.created_at, Run)
        .outerjoin(Run, (Run.id == link.run_id) & (Run.api_key_id == key_id))
        .where(link.api_key_id == key_id, link.idempotency_key == request_id)
    )
    previous = (await db.execute(lookup)).one_or_none()
    if previous is not None:
        prior_id, created_at, run = previous
        if run is not None and now - created_at < TTL_SEC:
            put(key_id, request_id, prior_id, created_at)
            return run

    claim = insert(link).values(
        api_key_id=key_id, idempotency_key=request_id, run_id=run_id, created_at=now
    )
    columns = [link.api_key_id, link.idempotency_key]
    if previous is None:
        claim = claim.on_conflict_do_nothing(index_elements=columns)
    else:
        # Replace an expired or orphaned link only if it is still the one we read.
        claim = claim.on_conflict_do_update(
            index_elements=columns,
            set_={"run_id": run_id, "created_at": now},
            where=(link.run_id == prior_id) & (link.created_at == created_at),
        )
    if (await db.execute(claim)).rowcount == 1:
        return None

    # Another transaction committed first. Read its result and release the writer.
    winner_id, claimed_at, winner = (await db.execute(lookup)).one()
    if winner is None:
        raise RuntimeError("Run claim has no matching owner")
    await db.commit()
    put(key_id, request_id, winner_id, claimed_at)
    return winner
