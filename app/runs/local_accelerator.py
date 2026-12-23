"""Pollable, node-local Runs for short-lived accelerator queues.

The request and its authorization pin live only in this process. A restart
expires the Run instead of replaying inference or handing private work to a peer.
"""

from __future__ import annotations

import asyncio
import hashlib
import time

import httpx
from sqlalchemy import select, update

from app.config import settings
from app.models.database import AsyncSessionLocal
from app.models.db import ApiKey, Run, RunIdempotency
from app.resources.admission import record_queued, request_slot
from app.resources.errors import ResourceUnavailable
from app.resources.queue import waiting_room
from app.resources.queued_dispatch import DispatchDenied, Pin, authorize, infer
from app.resources.residency import model_tag, residency
from app.runs.idempotency import TTL_SEC
from app.runs.ids import new_run_id

LOCAL_STEP = "local_accelerator"
_tasks: dict[str, asyncio.Task] = {}


def is_local_run(run):
    return run.current_step == LOCAL_STEP


async def _finish(run_id, status, *, result=None, error=None):
    from app.runs.worker import _commit_events, _stage_event

    now = time.time()
    values = dict(status=status, updated_at=now, completed_at=now, error_kind=error)
    if error == "queue_timeout":
        # The dispatch reservation may have committed before its acknowledgement
        # timed out. An expired wait never entered inference.
        values["model_calls"] = 0
    if result is not None:
        values.update(result_text=result[0], tokens_in=result[1], tokens_out=result[2])
    async with AsyncSessionLocal() as db:
        changed = await db.execute(
            update(Run)
            .where(Run.id == run_id, Run.status == "queued", Run.current_step == LOCAL_STEP)
            .values(**values)
            .returning(Run.api_key_id)
        )
        key_id = changed.scalar_one_or_none()
        if key_id is None:
            return
        if result is not None:
            await db.execute(
                update(ApiKey)
                .where(ApiKey.id == key_id)
                .values(total_tokens=ApiKey.total_tokens + result[1] + result[2])
            )
        event = await _stage_event(db, run_id, status, {"reason": error} if error else {})
        await _commit_events(db, event)


async def _prepare_model(pin):
    # The opted-in worker has one exclusive inference slot while observing
    # or changing residency, so another request cannot race the eviction.
    async with httpx.AsyncClient(base_url=pin.base + "/", timeout=240, trust_env=False) as client:
        models = await residency._models(client)
        if [model_tag(m) for m in models] == [model_tag(pin.model)]:
            return
        if not settings.local_accel_manage_residency:
            raise DispatchDenied
        await residency.set_desired(pin.model, client)


async def _drive(run_id, pin, messages, max_tokens, hint, ticket, deadline):
    try:
        with request_slot() as slot:
            async with waiting_room.turn(ticket, deadline):
                while True:
                    try:
                        async with AsyncSessionLocal() as db:
                            await authorize(db, pin, hint, messages, max_tokens)
                        break
                    except ResourceUnavailable as exc:
                        if exc.code not in {"model_loading", "accelerator_busy", "queue_full"}:
                            raise
                        await asyncio.sleep(0.5)
                waiting_room.check_deadline(deadline)
                await _prepare_model(pin)
                async with AsyncSessionLocal() as db:
                    # Reload all policy after any cold-load wait immediately before dispatch.
                    await authorize(db, pin, hint, messages, max_tokens)
                    waiting_room.check_deadline(deadline)
                    changed = await db.execute(
                        update(Run)
                        .where(Run.id == run_id, Run.status == "queued", Run.model_calls == 0)
                        .values(model_calls=1, updated_at=time.time())
                    )
                    await db.commit()
                    if changed.rowcount != 1:
                        return
            async with asyncio.timeout(240):
                result = await infer(pin, messages, max_tokens)
            slot.remember_answer()
        await _finish(run_id, "completed", result=result)
    except asyncio.CancelledError:
        raise
    except ResourceUnavailable as exc:
        await _finish(
            run_id, "expired" if exc.code == "queue_timeout" else "failed", error=exc.code
        )
    except Exception:
        # External errors may contain request data. Persist only a stable reason.
        await _finish(run_id, "failed", error="local_dispatch_denied")


def cancel(run_id):
    task = _tasks.get(run_id)
    if task:
        task.cancel()


async def recover(db, owner):
    ids = (
        await db.scalars(
            select(Run.id).where(
                Run.owner_node_id == owner, Run.current_step == LOCAL_STEP, Run.status == "queued"
            )
        )
    ).all()
    for rid in ids:
        if rid not in _tasks:
            await _finish(rid, "expired", error="worker_restarted")


def _idem_id(node, path, key):
    return "local:" + hashlib.sha256((node + "\0" + path + "\0" + key).encode()).hexdigest()


async def replay(db, key_id, path, idempotency_key):
    node = settings.cluster_node_id or "local"
    row = await db.get(
        RunIdempotency, ("accelerator/" + key_id, _idem_id(node, path, idempotency_key))
    )
    if row and row.created_at > time.time() - TTL_SEC:
        run = await db.get(Run, row.run_id)
        if run and is_local_run(run) and run.api_key_id == key_id and run.owner_node_id == node:
            return run.id
        raise DispatchDenied
    return None


async def enqueue(db, pin: Pin, messages, max_tokens, hint, *, idempotency_key, timeout, eta):
    from app.runs.worker import _commit_events, _stage_event

    node = settings.cluster_node_id or "local"
    idem = _idem_id(node, pin.path, idempotency_key) if idempotency_key else None
    deadline = asyncio.get_running_loop().time() + timeout
    now = time.time()
    async with waiting_room.creating(deadline):
        if idem:
            existing = await replay(db, pin.key_id, pin.path, idempotency_key)
            if existing:
                return existing
            row = await db.get(RunIdempotency, ("accelerator/" + pin.key_id, idem))
            if row:
                await db.delete(row)
                await db.flush()
        waiting_room.check_deadline(deadline)
        ticket = waiting_room.reserve(settings.local_accel_queue_max)
        try:
            run_id = new_run_id()
            db.add(
                Run(
                    id=run_id,
                    api_key_id=pin.key_id,
                    owner_node_id=node,
                    status="queued",
                    current_step=LOCAL_STEP,
                    deadline_ts=now + timeout,
                    max_turns=1,
                    created_at=now,
                    updated_at=now,
                    last_provider_id=pin.provider_id,
                    model_calls=0,
                )
            )
            if idem:
                db.add(
                    RunIdempotency(
                        api_key_id="accelerator/" + pin.key_id,
                        idempotency_key=idem,
                        run_id=run_id,
                        created_at=now,
                    )
                )
            event = await _stage_event(
                db, run_id, "model_loading", {"progress_pct": None, "eta_sec": eta}
            )
            await _commit_events(db, event)
            ticket.mark_queued()
            task = asyncio.create_task(
                _drive(run_id, pin, messages, max_tokens, hint, ticket, deadline)
            )
            _tasks[run_id] = task

            def done(_):
                _tasks.pop(run_id, None)
                waiting_room.release(ticket)

            task.add_done_callback(done)
            record_queued()
            return run_id
        except BaseException:
            waiting_room.release(ticket)
            raise
