"""Translate explicit asynchronous text requests into node-local pollable Runs."""

import math

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette._utils import get_route_path

from app.config import settings
from app.resources.queue import waiting_room
from app.resources.queued_dispatch import Pin, local_origin
from app.runs.local_accelerator import enqueue, replay


async def replay_if_requested(db, request, key):
    header = request.headers.get("idempotency-key")
    if (
        request.headers.get("x-llmp-async") == "allow"
        and header
        and settings.local_accel_async_enabled
    ):
        if len(header) > 256:
            raise HTTPException(400, "Idempotency-Key exceeds 256 characters")
        if key.allowed_paths is None:
            rid = await replay(db, key.id, get_route_path(request.scope), header)
            if rid:
                return accepted(request, rid)
    return None


async def queue_or_refuse(exc, db, request, key, body, messages, hint):
    if (
        not settings.local_accel_async_enabled
        or settings.local_accel_max_in_flight != 1
        or not exc.provider_id
        or not exc.endpoint
        or not local_origin(exc.endpoint)
        or request.headers.get("x-llmp-async") != "allow"
        or key.key_type != "standard"
        or key.allowed_paths is not None
        or body.get("model") != exc.requested_model
        or body.get("stream")
        # Messages writes an empty list when no tools survive the key policy.
        or body.get("tools", []) != []
        or set(body)
        - {"model", "messages", "max_tokens", "max_completion_tokens", "stream", "system", "tools"}
        or any(
            k.startswith(
                ("x-cot-", "x-memory-", "x-hedge", "x-webhook", "x-context-", "x-conversation-")
            )
            for k in request.headers
        )
        or not messages
        or any(
            not isinstance(m, dict)
            or set(m) != {"role", "content"}
            or m["role"] not in {"user", "assistant", "system"}
            or not isinstance(m["content"], str)
            for m in messages
        )
    ):
        raise exc
    if body.get("system"):
        if not isinstance(body["system"], str):
            raise exc
        messages = [{"role": "system", "content": body["system"]}, *messages]
    if sum(len(m["content"].encode()) for m in messages) > 1024 * 1024:
        raise exc
    path = get_route_path(request.scope)
    max_tokens = body.get("max_tokens", body.get("max_completion_tokens"))
    if max_tokens is not None and (type(max_tokens) is not int or max_tokens < 1):
        raise exc
    if path == "/v1/messages" and max_tokens is None:
        max_tokens = 1024
    timeout = settings.local_accel_queue_max_wait_sec
    if raw_timeout := request.headers.get("x-llmp-timeout-sec"):
        try:
            requested = float(raw_timeout)
        except ValueError:
            requested = 0.0
        if not math.isfinite(requested) or requested <= 0:
            raise HTTPException(400, "X-LLMP-Timeout-Sec must be positive and finite")
        timeout = min(timeout, requested)
    if await request.is_disconnected():
        raise exc
    pin = Pin(
        settings.cluster_node_id or "local",
        key.id,
        exc.provider_id,
        exc.endpoint,
        exc.requested_model,
        path,
        request.headers.get("user-agent", ""),
    )
    rid = await enqueue(
        db,
        pin,
        messages,
        max_tokens,
        hint,
        idempotency_key=request.headers.get("idempotency-key"),
        timeout=timeout,
        eta=exc.retry_after_sec,
    )
    return accepted(request, rid)


def accepted(request, rid):
    root = request.scope.get("root_path", "").rstrip("/")
    if not root and request.headers.get("x-forwarded-prefix", "").rstrip("/") == "/llm-proxy":
        root = "/llm-proxy"
    poll = f"{root}/v1/runs/{rid}/events"
    return JSONResponse(
        {"run_id": rid, "poll": poll, "result": f"{root}/v1/runs/{rid}"},
        status_code=202,
        headers={
            "Cache-Control": "private, no-store",
            "Location": poll,
            "Retry-After": "5",
            "X-LLMP-Accelerator": "local-gpu-0",
            "X-LLMP-Queue-Depth": str(waiting_room.depth),
        },
    )
