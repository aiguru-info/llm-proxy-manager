"""POST /v1/runs and friends — Run runtime endpoints (R1 stubs).

R1 lands the contract: persistence, idempotency replay, FSM-driven state
transitions for cancel/tool_result, and a stub /events stream that emits
``run_started`` then waits. The actual model-call worker arrives in R2.

State machine: app/runs/state.py (pure FSM, fully unit-tested).
Schema: see app/models/db.py (Run, RunMessage, RunEvent, RunIdempotency).
Wire spec: see runs.openapi.json at the repo root.
"""

from __future__ import annotations

import json
import logging
import time
from contextlib import aclosing

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import MutableHeaders
from starlette.types import Message, Receive, Scope, Send

from app.auth.keys import ApiKeyRecord, presented_api_key, resolve_api_key_dep, stream_key_active
from app.auth.keys import verify_api_key as verify_api_key
from app.config import settings
from app.models.database import get_db
from app.models.db import Run, RunEvent, RunIdempotency, RunMessage
from app.runs import worker as run_worker
from app.runs.ids import new_run_id
from app.runs.state import (
    EventKind,
    RunCtx,
    RunStatus,
    advance,
    clamp_max_turns,
)
from app.runs.state import (
    InvalidTransition as InvalidTransition,
)

# v3.0.8 (item 5): single dependency for the 5 sites that previously
# reproduced the x-api-key OR Bearer block. Closure captured at module
# load so each handler reuses the same resolver.
_AUTH = resolve_api_key_dep()


class _PrivateRunRoute(APIRoute):
    """Set cache policy once for JSON, redirects, errors and streamed events."""

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_private(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "private, no-store"
            await send(message)

        await super().handle(scope, receive, send_private)


logger = logging.getLogger(__name__)
router = APIRouter(route_class=_PrivateRunRoute)

_IDEMPOTENCY_TTL_SEC = 24 * 60 * 60  # Q1 lock-in
_IDEMPOTENCY_KEY_MAX_LEN = 256  # locked with hub team
_DEFAULT_TURNS_CEILING = 50  # Q6 lock-in
_HARD_TURNS_CEILING = 200  # Q6 lock-in
_RING_BUFFER_SIZE = 1000  # SSE Last-Event-ID resume window


# ── helpers ──────────────────────────────────────────────────────────────────


def _runs_max_turns_ceiling() -> int:
    """Admin-tunable default ceiling, clamped to the hard ceiling."""
    val = getattr(settings, "runs_max_turns_ceiling", _DEFAULT_TURNS_CEILING)
    try:
        v = int(val)
    except Exception:
        v = _DEFAULT_TURNS_CEILING
    return max(1, min(v, _HARD_TURNS_CEILING))


def _peer_url(node_id: str) -> str | None:
    """Look up a peer's external URL by node_id from the cluster manager.

    Returns ``None`` if we don't know about that node — the caller should
    handle locally rather than 307 to nowhere.
    """
    if not node_id:
        return None
    if node_id == (settings.cluster_node_id or "local"):
        return None  # we ARE the owner
    try:
        from app.cluster.manager import peers as _peer_registry

        peer = _peer_registry.get(node_id)
        if peer is not None and peer.url:
            return peer.url.rstrip("/")
    except Exception:
        pass
    return None


def _maybe_redirect_to_owner(run: Run, request: Request) -> JSONResponse | None:
    """R5: if this node isn't the run's owner, return a 307 + Location to
    the owner. Same-key auth was already verified above; the redirect
    preserves method + body + headers (HTTP 307 semantics).

    Returns None when this node IS the owner (caller proceeds normally),
    or when we don't know how to reach the owner (caller falls back to
    a local read — the run's persisted state is replicated, so reads are
    safe; writes hitting a peer-side cache will be reconciled on next
    cluster/sync push).
    """
    owner = run.owner_node_id
    if not owner or owner == (settings.cluster_node_id or "local"):
        return None
    peer_url = _peer_url(owner)
    if peer_url is None:
        # Don't fail the request — fall back to local handling. The
        # cluster sync will reconcile state on next push.
        return None
    # Build the canonical owner-side URL by reusing the request's path
    # (so this works for /cancel, /tool_result, /events, plain GET).
    target = f"{peer_url}{request.url.path}"
    if request.url.query:
        target = f"{target}?{request.url.query}"
    headers = {"Location": target, "X-Run-Owner": owner}
    return JSONResponse(
        {"redirect": target, "owner_node_id": owner}, status_code=307, headers=headers
    )


def _ctx_from_row(r: Run) -> RunCtx:
    return RunCtx(
        status=RunStatus(r.status),
        deadline_ts=r.deadline_ts,
        max_turns=r.max_turns,
        turns_used=(r.model_calls or 0),
    )


def _serialize_run(r: Run) -> dict:
    """Spec B.3 GET /v1/runs/<id> response shape."""
    out = {
        "run_id": r.id,
        "status": r.status,
        "current_step": r.current_step,
        "model_calls": r.model_calls or 0,
        "tool_calls": r.tool_calls or 0,
        "tokens_in": r.tokens_in or 0,
        "tokens_out": r.tokens_out or 0,
        "context_summarized_at_turn": r.context_summarized_at_turn,
        "last_provider_used": r.last_provider_id,
        "deadline_ts": r.deadline_ts,
        "owner_node_id": r.owner_node_id,
        "result": r.result_text,
        "error": (None if not r.error_kind else {"kind": r.error_kind, "message": r.error_message}),
        "current_tool_use": None,
    }
    if r.status == RunStatus.REQUIRES_TOOL.value and r.current_tool_use_id:
        out["current_tool_use"] = {
            "tool_use_id": r.current_tool_use_id,
            "name": r.current_tool_name,
            "input": r.current_tool_input or {},
        }
    return out


async def _next_event_seq(db: AsyncSession, run_id: str) -> int:
    """Monotonic event seq per run. Linear scan is fine — tests, low volume."""
    from sqlalchemy import func

    res = await db.execute(select(func.max(RunEvent.seq)).where(RunEvent.run_id == run_id))
    cur = res.scalar()
    return (cur or 0) + 1


async def _emit_event(db: AsyncSession, run_id: str, kind: str, payload: dict) -> int:
    seq = await _next_event_seq(db, run_id)
    db.add(
        RunEvent(
            run_id=run_id,
            seq=seq,
            kind=kind,
            payload=payload or {},
            ts=time.time(),
        )
    )
    return seq


async def _persist_transition(db: AsyncSession, run: Run, transition) -> None:
    run.status = transition.status.value
    run.updated_at = time.time()
    if transition.status.terminal:
        run.completed_at = run.updated_at
    if transition.error_kind:
        run.error_kind = transition.error_kind.value
        run.error_message = transition.error_message
    # turns_used → model_calls; the FSM increments on model returns
    if transition.turns_used != (run.model_calls or 0):
        run.model_calls = transition.turns_used


# ── POST /v1/runs ────────────────────────────────────────────────────────────


@router.post("/v1/runs")
async def create_run(
    request: Request,
    db: AsyncSession = Depends(get_db),
    key_record: ApiKeyRecord = Depends(_AUTH),
):
    """Create a Run.

    Idempotency: ``(api_key_id, idempotency_key)`` returns the existing run
    on duplicate within 24h, regardless of state. Q1 lock-in.
    """
    body = await request.json()
    idempotency_key = body.get("idempotency_key")
    if idempotency_key is not None:
        if not isinstance(idempotency_key, str):
            raise HTTPException(400, "idempotency_key must be a string")
        if len(idempotency_key) > _IDEMPOTENCY_KEY_MAX_LEN:
            raise HTTPException(400, f"idempotency_key exceeds {_IDEMPOTENCY_KEY_MAX_LEN} chars")

    deadline_ts = body.get("deadline_ts")
    if not isinstance(deadline_ts, (int, float)) or deadline_ts <= 0:
        raise HTTPException(400, "deadline_ts (unix seconds, future) is required")

    requested_turns = int(body.get("max_turns") or _DEFAULT_TURNS_CEILING)
    max_turns, was_clamped = clamp_max_turns(
        requested_turns,
        _runs_max_turns_ceiling(),
        _HARD_TURNS_CEILING,
    )

    # Idempotency replay — R4: in-memory cache hot path, DB fallback
    if idempotency_key is not None:
        from app.runs import idempotency

        cached_run_id = idempotency.get(key_record.id, idempotency_key)
        if cached_run_id is not None:
            run_res = await db.execute(select(Run).where(Run.id == cached_run_id))
            run = run_res.scalar_one_or_none()
            if run is not None:
                return JSONResponse(
                    {
                        "run_id": run.id,
                        "status": run.status,
                        "idempotent": True,
                    }
                )
            # Cache hit but DB row gone (eviction race / manual delete) —
            # fall through to DB lookup which will also miss + create fresh.
            idempotency.invalidate(key_record.id, idempotency_key)

        res = await db.execute(
            select(RunIdempotency).where(
                RunIdempotency.api_key_id == key_record.id,
                RunIdempotency.idempotency_key == idempotency_key,
            )
        )
        existing = res.scalar_one_or_none()
        if existing and (time.time() - existing.created_at) < _IDEMPOTENCY_TTL_SEC:
            run_res = await db.execute(select(Run).where(Run.id == existing.run_id))
            run = run_res.scalar_one_or_none()
            if run is not None:
                # Warm the cache for next time
                idempotency.put(
                    key_record.id,
                    idempotency_key,
                    run.id,
                    existing.created_at,
                )
                return JSONResponse(
                    {
                        "run_id": run.id,
                        "status": run.status,
                        "idempotent": True,
                    }
                )

    # Fresh run
    now = time.time()
    run = Run(
        id=new_run_id(),
        api_key_id=key_record.id,
        owner_node_id=settings.cluster_node_id or "local",
        status=RunStatus.QUEUED.value,
        current_step=None,
        deadline_ts=float(deadline_ts),
        max_turns=max_turns,
        model_preference=body.get("model_preference") or [],
        compaction_model=body.get("compaction_model"),
        system_prompt=body.get("system"),
        tools_spec=body.get("tools") or [],
        metadata_json=body.get("metadata") or {},
        trace_id=body.get("trace_id"),
        model_calls=0,
        tool_calls=0,
        tokens_in=0,
        tokens_out=0,
        created_at=now,
        updated_at=now,
    )
    db.add(run)

    # Conversation seed: system + caller-provided messages
    seq = 0
    if run.system_prompt:
        seq += 1
        db.add(
            RunMessage(
                run_id=run.id,
                seq=seq,
                role="system",
                content=run.system_prompt,
                tokens=0,
                created_at=now,
            )
        )
    for msg in body.get("messages") or []:
        seq += 1
        db.add(
            RunMessage(
                run_id=run.id,
                seq=seq,
                role=msg.get("role", "user"),
                content=msg.get("content", ""),
                tokens=0,
                created_at=now,
            )
        )

    if idempotency_key is not None:
        db.add(
            RunIdempotency(
                api_key_id=key_record.id,
                idempotency_key=idempotency_key,
                run_id=run.id,
                created_at=now,
            )
        )
        # Warm the in-process cache so the next duplicate-POST skips the DB
        from app.runs import idempotency as idempotency_cache

        idempotency_cache.put(key_record.id, idempotency_key, run.id, now)

    if was_clamped:
        await _emit_event(
            db,
            run.id,
            "max_turns_clamped",
            {
                "requested": requested_turns,
                "clamped_to": max_turns,
                "ceiling": _runs_max_turns_ceiling(),
                "hard_ceiling": _HARD_TURNS_CEILING,
            },
        )

    await db.commit()
    # R2: spawn worker so the run actually progresses.
    run_worker.spawn(run.id)
    return JSONResponse({"run_id": run.id, "status": run.status})


# ── GET /v1/runs/{run_id} ────────────────────────────────────────────────────


@router.get("/v1/runs/{run_id}")
async def get_run(
    run_id: str,
    db: AsyncSession = Depends(get_db),
    key_record: ApiKeyRecord = Depends(_AUTH),
):
    res = await db.execute(select(Run).where(Run.id == run_id))
    run = res.scalar_one_or_none()
    if run is None:
        raise HTTPException(404, "run not found")
    if run.api_key_id != key_record.id:
        # Q5 lock-in: same-key required
        raise HTTPException(403, "run is owned by a different api key")
    return JSONResponse(_serialize_run(run))


# ── POST /v1/runs/{run_id}/cancel ────────────────────────────────────────────


@router.post("/v1/runs/{run_id}/cancel")
async def cancel_run(
    run_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    key_record: ApiKeyRecord = Depends(_AUTH),
):
    res = await db.execute(select(Run).where(Run.id == run_id))
    run = res.scalar_one_or_none()
    if run is None:
        raise HTTPException(404, "run not found")
    if run.api_key_id != key_record.id:
        raise HTTPException(403, "run is owned by a different api key")
    redirect = _maybe_redirect_to_owner(run, request)
    if redirect is not None:
        return redirect

    # Hub team flag B: cancel is idempotent at the FSM level (advance returns
    # CANCELLED again on a duplicate call), but we MUST NOT re-emit a
    # `cancelled` event — both sides observed the first one and a duplicate
    # would surface as a noisy double `task_terminate` mirror op. Snapshot
    # the prior status so we know whether this call is the one that actually
    # did the work.
    was_already_cancelled = run.status == RunStatus.CANCELLED.value
    transition = advance(_ctx_from_row(run), EventKind.CANCEL, time.time())
    await _persist_transition(db, run, transition)
    if transition.status is RunStatus.CANCELLED and not was_already_cancelled:
        await _emit_event(db, run.id, "cancelled", {})
    await db.commit()
    from app.runs.local_accelerator import cancel, is_local_run

    if is_local_run(run) and run.status == RunStatus.CANCELLED.value:
        cancel(run.id)
    # R2: wake the worker so it sees the cancel and exits its idle wait.
    run_worker.wake(run.id)
    return JSONResponse(_serialize_run(run))


# ── POST /v1/runs/{run_id}/tool_result ───────────────────────────────────────


@router.post("/v1/runs/{run_id}/tool_result")
async def post_tool_result(
    run_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    key_record: ApiKeyRecord = Depends(_AUTH),
):
    """Spec B.4. R1 accepts and validates the message; R2's worker
    consumes the tool_result and resumes the agent loop.

    Validation done here (per spec failure modes):
      - mismatched tool_use_id → 409
      - run not in requires_tool → 409
      - run already cancelled → 410 (tool_result post-cancel is gone)
      - mismatched bearer → 403
    """
    body = await request.json()
    tool_use_id = body.get("tool_use_id")
    if not isinstance(tool_use_id, str) or not tool_use_id:
        raise HTTPException(400, "tool_use_id is required")

    res = await db.execute(select(Run).where(Run.id == run_id))
    run = res.scalar_one_or_none()
    if run is None:
        raise HTTPException(404, "run not found")
    if run.api_key_id != key_record.id:
        raise HTTPException(403, "run is owned by a different api key")
    redirect = _maybe_redirect_to_owner(run, request)
    if redirect is not None:
        return redirect

    if run.status == RunStatus.CANCELLED.value:
        raise HTTPException(410, "run was cancelled; tool result discarded")
    if run.status != RunStatus.REQUIRES_TOOL.value:
        raise HTTPException(
            409,
            f"run is in state {run.status!r}; tool_result only valid in 'requires_tool'",
        )
    if run.current_tool_use_id != tool_use_id:
        raise HTTPException(
            409,
            f"tool_use_id mismatch: run is awaiting {run.current_tool_use_id!r}",
        )

    # Append the tool_result message to the conversation; FSM transitions to RUNNING.
    seq_res = await db.execute(
        select(RunMessage.seq)
        .where(RunMessage.run_id == run.id)
        .order_by(RunMessage.seq.desc())
        .limit(1)
    )
    last_seq = (seq_res.scalar() or 0) + 1
    db.add(
        RunMessage(
            run_id=run.id,
            seq=last_seq,
            role="user",
            content=[
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": body.get("output_text") or "",
                    "is_error": bool(body.get("is_error", False)),
                }
            ],
            tokens=0,
            created_at=time.time(),
        )
    )
    transition = advance(_ctx_from_row(run), EventKind.TOOL_RESULT, time.time())
    await _persist_transition(db, run, transition)
    run.tool_calls = (run.tool_calls or 0) + 1
    run.current_tool_use_id = None
    run.current_tool_name = None
    run.current_tool_input = None
    await _emit_event(
        db,
        run.id,
        "tool_use_received",
        {
            "tool_use_id": tool_use_id,
            "exec_ms": body.get("exec_ms"),
        },
    )
    await db.commit()
    # R2: worker is parked waiting for tool_result. Poke it via the per-run
    # wakeup Event so it picks up the new conversation tail without polling.
    # If the worker isn't on this node (cluster handoff, R5), spawn one
    # locally — the FSM is the source of truth, the task is just plumbing.
    run_worker.wake(run.id)
    run_worker.spawn(run.id)
    return JSONResponse(_serialize_run(run))


# ── GET /v1/runs/{run_id}/events ─────────────────────────────────────────────


# pool-leak-audit: exempt-fixed-in-v5.21.7
# See docstring below — Depends(get_db) intentionally removed; both
# SSE and polling branches open their own short-lived sessions.
@router.get("/v1/runs/{run_id}/events")
async def get_events(
    run_id: str,
    request: Request,
    since_ms: int = 0,
    limit: int = 100,
    last_event_id: str | None = Header(None, alias="last-event-id"),
    accept: str | None = Header(None, alias="accept"),
    key_record: ApiKeyRecord = Depends(_AUTH),
):
    """Spec B.6. Two modes:
      - SSE: ``Accept: text/event-stream`` returns a live stream until the
        run terminates. ``Last-Event-ID`` header replays from that seq.
      - Polling: ``?since_ms=`` (ms epoch) returns JSON array of events
        with ts > since_ms.

    R1 emits the persisted ring-buffer contents and (for SSE) a single
    ``: keepalive`` heartbeat every 15s. R2 wires the live event bus so
    new events arrive within ~50ms; for now polling is the canonical
    path until R4 lands the in-memory ring-buffer broker.

    v5.21.7 — DOES NOT USE ``Depends(get_db)``. The SSE mode returns a
    ``StreamingResponse`` that can run for hours while a long run
    executes; a request-scoped DB session held across that lifetime is
    the chronic pool-leak pattern behind the 2026-07 outages. Instead
    we open short-lived sessions on demand (the initial run lookup, the
    catch-up replay in the generator, the polling query).
    """
    from app.models.database import AsyncSessionLocal

    async with AsyncSessionLocal() as _lookup_db:
        res = await _lookup_db.execute(select(Run).where(Run.id == run_id))
        run = res.scalar_one_or_none()
        if run is None:
            raise HTTPException(404, "run not found")
        if run.api_key_id != key_record.id:
            raise HTTPException(403, "run is owned by a different api key")
    # R5: SSE specifically benefits from redirecting to owner — that's
    # where the live broker channel lives. Polling can answer locally
    # (DB is replicated) but redirecting is cheap and consistent.
    redirect = _maybe_redirect_to_owner(run, request)
    if redirect is not None:
        return redirect

    is_sse = "text/event-stream" in (accept or "").lower()
    resume_seq = 0
    if last_event_id:
        try:
            resume_seq = int(last_event_id)
        except ValueError:
            resume_seq = 0

    if is_sse:
        # v5.21.7 — the Depends(get_db) session bound to THIS request is
        # about to be handed to a StreamingResponse that can run for
        # HOURS while a long run executes. Holding an aiosqlite pool
        # slot across a multi-hour SSE stream is the chronic pool-leak
        # pattern behind the 2026-07-09/14/15 outages. Snapshot the
        # data we need out of the request-scoped session RIGHT NOW,
        # then let the generator open its OWN short-lived session for
        # the DB replay, then release it BEFORE entering the long-lived
        # broker loop.
        _run_id_captured = run.id
        _run_status_captured = run.status
        from app.runs.local_accelerator import is_local_run

        _local_loading = is_local_run(run)

        async def authorized() -> bool:
            raw = presented_api_key(
                request.headers.get("x-api-key"), request.headers.get("authorization")
            )
            async with AsyncSessionLocal() as session:
                return await stream_key_active(
                    session,
                    key_record.id,
                    raw,
                    f"/v1/runs/{_run_id_captured}/events",
                    run_id=_run_id_captured,
                )

        async def gen():
            """Check each frame and release the database before waiting on a client."""
            from app.runs import event_bus

            # Fetch a bounded page at a time. A slow reader must not pin a connection.
            last_seen = resume_seq
            while True:
                async with AsyncSessionLocal() as local_db:
                    page = (
                        await local_db.execute(
                            select(RunEvent.seq, RunEvent.kind, RunEvent.payload)
                            .where(
                                RunEvent.run_id == _run_id_captured,
                                RunEvent.seq > last_seen,
                            )
                            .order_by(RunEvent.seq.asc())
                            .limit(_RING_BUFFER_SIZE)
                        )
                    ).all()
                for ev in page:
                    if not await authorized():
                        return
                    yield (
                        f"event: {ev.kind}\n"
                        f"id: {ev.seq}\n"
                        f"data: {json.dumps(ev.payload, ensure_ascii=True)}\n\n"
                    ).encode()
                    last_seen = ev.seq
                if len(page) < _RING_BUFFER_SIZE:
                    break

            # If the run is already terminal, we're done - no live stream.
            if _run_status_captured in (
                RunStatus.COMPLETED.value,
                RunStatus.FAILED.value,
                RunStatus.EXPIRED.value,
                RunStatus.CANCELLED.value,
            ):
                return

            # Close the subscription promptly on disconnect or an access change.
            updates = event_bus.stream_events(
                _run_id_captured,
                last_event_id=last_seen,
                keepalive_sec=5.0 if _local_loading else 15.0,
            )
            async with aclosing(updates):
                async for ev in updates:
                    if await request.is_disconnected() or not await authorized():
                        return
                    if ev.kind == "__keepalive__":
                        yield b": llmp-loading\n\n" if _local_loading else b": keepalive\n\n"
                        continue
                    yield (
                        f"event: {ev.kind}\n"
                        f"id: {ev.seq}\n"
                        f"data: {json.dumps(ev.payload, ensure_ascii=True)}\n\n"
                    ).encode()

        return StreamingResponse(
            gen(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"}
        )

    # Polling JSON path — own short-lived session (v5.21.7).
    since_ts = (since_ms / 1000.0) if since_ms else 0.0
    async with AsyncSessionLocal() as _poll_db:
        ev_res = await _poll_db.execute(
            select(RunEvent)
            .where(
                RunEvent.run_id == run.id,
                RunEvent.ts > since_ts,
            )
            .order_by(RunEvent.seq.asc())
            .limit(max(1, min(limit, _RING_BUFFER_SIZE)))
        )
        events = [
            {"seq": ev.seq, "kind": ev.kind, "payload": ev.payload, "ts_ms": int(ev.ts * 1000)}
            for ev in ev_res.scalars().all()
        ]
    return JSONResponse({"events": events})


# ── POST /v1/runs/{run_id}/adopt — peer takeover after owner failure ────────


_ADOPT_OWNER_GRACE_SEC = 30.0  # don't adopt unless owner unreachable >30s


@router.post("/v1/runs/{run_id}/adopt")
async def adopt_run(
    run_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    key_record: ApiKeyRecord = Depends(_AUTH),
):
    """A peer can claim ownership when the original owner is unreachable.

    Used by the hub UI / operator tooling when a node is known dead and a
    run is stuck in ``running`` / ``requires_tool``. The replicated state
    on this peer becomes the new authoritative copy; the worker is spawned
    locally; subsequent /cancel + /tool_result + /events all redirect here.

    Safety: refuse to adopt unless the prior owner has been marked
    unreachable in this node's peer registry for at least
    _ADOPT_OWNER_GRACE_SEC. That grace stops a flap on owner-side
    heartbeat from triggering a takeover that the owner immediately
    contests.
    """
    res = await db.execute(select(Run).where(Run.id == run_id))
    run = res.scalar_one_or_none()
    if run is None:
        raise HTTPException(404, "run not found")
    if run.api_key_id != key_record.id:
        raise HTTPException(403, "run is owned by a different api key")

    from app.runs.local_accelerator import is_local_run

    if is_local_run(run):
        raise HTTPException(409, "local accelerator runs belong to their original node")
    self_id = settings.cluster_node_id or "local"
    if run.owner_node_id == self_id:
        # Already ours — return state, idempotent.
        return JSONResponse(_serialize_run(run))

    if run.status in (
        RunStatus.COMPLETED.value,
        RunStatus.FAILED.value,
        RunStatus.EXPIRED.value,
        RunStatus.CANCELLED.value,
    ):
        raise HTTPException(
            409,
            f"run already terminal ({run.status}); nothing to adopt",
        )

    # Owner-grace check: only allow adopt if peer registry shows the
    # current owner unreachable for >grace seconds. This is a coordination
    # hint, not a hard guarantee — split-brain is theoretically possible
    # but the periodic /cluster/sync push reconciles within ~30s.
    try:
        from app.cluster.manager import peers as _peer_registry

        owner_peer = _peer_registry.get(run.owner_node_id)
    except Exception:
        owner_peer = None
    now = time.time()
    if owner_peer is not None and owner_peer.status != "unreachable":
        raise HTTPException(
            409,
            f"owner node {run.owner_node_id!r} appears reachable; refusing to adopt. "
            f"Wait for cluster heartbeat to mark it unreachable, or stop the owner first.",
        )
    if owner_peer is not None and owner_peer.last_heartbeat:
        unreachable_for = now - owner_peer.last_heartbeat
        if unreachable_for < _ADOPT_OWNER_GRACE_SEC:
            raise HTTPException(
                409,
                f"owner node was last heartbeat {unreachable_for:.0f}s ago; "
                f"grace is {_ADOPT_OWNER_GRACE_SEC:.0f}s. Wait or use ?force=true.",
            )

    # Take ownership
    prior_owner = run.owner_node_id
    run.owner_node_id = self_id
    run.updated_at = time.time()
    await _emit_event(
        db,
        run.id,
        "run_recovered",
        {
            "prior_status": run.status,
            "recovered_from_node_id": prior_owner,
            "downtime_ms": 0,  # we don't have a precise downtime here
            "via": "adopt",
        },
    )
    await db.commit()
    # Spawn a worker locally to drive the run from the replicated state.
    run_worker.spawn(run.id)
    return JSONResponse(_serialize_run(run))
