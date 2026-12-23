"""Resource admission for requests to the configured local Ollama backend."""

from __future__ import annotations

import hashlib
import time
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from app.config import settings
from app.observability import local_admission
from app.providers.local_batch import is_local_batch
from app.providers.ollama_endpoint import ollama_endpoint
from app.resources.batch_capacity import admit_batch
from app.resources.errors import ResourceUnavailable, resource_unavailable
from app.resources.hysteresis import swap_policy
from app.resources.probe import (
    HostSnapshot,
    collect_snapshot,
    observed_accelerator,
    reset_probe_cache,
)
from app.resources.queue import waiting_room
from app.resources.residency import model_tag, residency


@dataclass(frozen=True)
class Admit:
    """Serve now. No headers, no wait."""


Decision = Admit | ResourceUnavailable


@dataclass
class AdmissionRequest:
    model: str
    accelerator_id: str = "local-gpu-0"
    requires_warm: bool = False
    estimated_ram_mb: int | None = None
    estimated_vram_mb: int | None = None


def admission_enabled() -> bool:
    return settings.local_accel_enabled and settings.local_accel_admission_enabled


def supports_queued_model(provider, model: str) -> bool:
    """The queued worker sends no credentials and only runs the configured default."""
    return (
        not provider.api_key
        and bool(provider.default_model)
        and model_tag(provider.default_model) == model_tag(model)
    )


def _queued_provider(provider, model: str, candidates):
    """Use only a ranked default for the same backend and owner."""
    if supports_queued_model(provider, model):
        return provider
    if provider.api_key:
        return None
    endpoint = ollama_endpoint(provider)
    for other in candidates:
        if (
            other.provider_type == "ollama"
            and other.enabled
            and not other.deleted_at
            and other.owned_by_key_id == provider.owned_by_key_id
            and supports_queued_model(other, model)
            and ollama_endpoint(other) == endpoint
        ):
            return other
    return None


def evaluate(req: AdmissionRequest, snap: HostSnapshot | None = None) -> Decision:
    if not admission_enabled():
        return Admit()
    names = [m.name for m in snap.ollama_models] if snap else []
    warm = any(model_tag(name) == model_tag(req.model) for name in names)

    def refuse(code: str, reason: str) -> ResourceUnavailable:
        return resource_unavailable(
            code, reason, requested_model=req.model, resident_model=names[0] if names else None
        )

    ram_need = 0 if warm else req.estimated_ram_mb
    if snap is None or snap.ram_available_mb is None or ram_need is None:
        return refuse("ram_watermark", "Available RAM or the cold model RAM estimate is unknown.")
    if snap.ram_available_mb < ram_need + settings.local_accel_ram_reserve_mb:
        return refuse("ram_watermark", "Insufficient available RAM after the host reserve.")
    limit = settings.local_accel_swap_alert_pages_sec
    if (
        limit > 0
        and snap.swap_rate_known
        and snap.swap_rate_pages_sec is not None
        and snap.swap_rate_pages_sec > limit
    ):
        return refuse("host_swapping", "Host paging activity is above the configured limit.")
    if (
        not snap.ollama_ok
        or len(names) > 1
        or residency.lock.locked()
        or residency.transition == "error"
    ):
        return refuse("model_loading", "Exclusive backend residency is unavailable.")
    if req.requires_warm and not warm:
        return refuse("residency_not_warm", "The requested model is not resident.")
    if not warm:
        gpu = next((g for g in snap.gpus if g.accelerator_id == req.accelerator_id), None)
        if (
            gpu is None
            or gpu.vram_free_mb is None
            or req.estimated_vram_mb is None
            or gpu.vram_free_mb < req.estimated_vram_mb + settings.local_accel_vram_headroom_mb
        ):
            return refuse("vram_exhausted", "Insufficient known free VRAM for the cold load.")
    return Admit()


@dataclass
class RequestSlot:
    key_id: str | None = None
    active: bool = True
    prefers_async: bool = False
    conversation: bytes | None = None
    model: str | None = None
    cold_load: bool = False
    affinity: tuple[str, bytes] | None = None
    count_decision: bool = False

    def remember_answer(self) -> None:
        if self.model is not None and self.affinity is not None:
            swap_policy.remember(self.model, self.affinity, time.monotonic())


_slot: ContextVar[RequestSlot | None] = ContextVar("accelerator_request_slot", default=None)
_in_flight: Counter[str] = Counter()
_models_in_flight: Counter[str] = Counter()


def _record_decision(decision: str, reason: str) -> None:
    # Only the outer HTTP request owns a decision. Repeated routing, worker
    # admission checks and an already accepted Run cannot add another one.
    slot = _slot.get()
    if slot is not None and slot.active and slot.count_decision:
        slot.count_decision = False
        local_admission.observe(decision, reason)


def record_queued() -> None:
    _record_decision("queued", "wait")


def record_refusal(exc: ResourceUnavailable) -> None:
    """Fill in the live queue depth even when decision counters are off."""
    if not exc.batch_capacity:
        exc.queue_depth = waiting_room.depth
        _record_decision("reject", exc.code)


def local_requests_in_flight() -> int:
    return _in_flight.total()


@contextmanager
def request_slot(conversation: bytes | None = None, *, prefers_async: bool = False):
    slot = RequestSlot(
        prefers_async=prefers_async,
        conversation=hashlib.sha256(conversation).digest() if conversation else None,
    )
    token = _slot.set(slot)
    try:
        yield slot
    finally:
        slot.active = False
        if slot.key_id is not None:
            _in_flight[slot.key_id] -= 1
            if not _in_flight[slot.key_id]:
                del _in_flight[slot.key_id]
        if slot.model is not None:
            _models_in_flight[slot.model] -= 1
            if not _models_in_flight[slot.model]:
                del _models_in_flight[slot.model]
            if settings.local_accel_hysteresis_enabled:
                swap_policy.completed(slot.model, time.monotonic())
        if slot.cold_load:
            reset_probe_cache()
        _slot.reset(token)


class AcceleratorRequestScope:
    """Keep a selected local request's slot through the last streamed response byte."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not (
            settings.local_accel_enabled
            and (settings.local_accel_admission_enabled or settings.local_accel_manage_residency)
        ):
            return await self.app(scope, receive, send)
        from starlette._utils import get_route_path

        if get_route_path(scope) not in {"/v1/messages", "/v1/chat/completions", "/v1/responses"}:
            return await self.app(scope, receive, send)
        conversation = dict(scope.get("headers", ())).get(b"x-conversation-id")
        prefers_async = dict(scope.get("headers", ())).get(b"x-llmp-async") == b"allow"
        with request_slot(conversation, prefers_async=prefers_async) as slot:
            slot.count_decision = local_admission.enabled()
            if not settings.local_accel_hysteresis_enabled:
                return await self.app(scope, receive, send)
            successful = False

            async def track_reply(message):
                nonlocal successful
                await send(message)
                if message["type"] == "http.response.start":
                    successful = message["status"] == 200
                elif (
                    successful
                    and message["type"] == "http.response.body"
                    and not message.get("more_body", False)
                ):
                    slot.remember_answer()

            return await self.app(scope, receive, track_reply)


async def admit_route(
    provider, litellm_model: str, hint, api_key_id: str | None, *, queue_candidates=()
) -> None:
    if is_local_batch(provider):
        admit_batch(provider)
        return
    if not settings.local_accel_enabled or provider.provider_type != "ollama":
        return
    if ollama_endpoint(provider) != settings.local_accel_ollama_url.rstrip("/"):
        return
    model = litellm_model.removeprefix("ollama/")
    dim = hint.get("residency") if hint else None
    requires_warm = bool(dim and dim.required and dim.value == "warm")
    device = hint.get("accelerator") if hint else None
    named = bool(device and device.required and device.value.startswith("local-gpu-"))
    fresh = await collect_snapshot(force=True) if requires_warm or named else None
    if named and (fresh is None or observed_accelerator(fresh, model) != device.value):
        raise resource_unavailable("accelerator_busy", "Requested GPU placement is unconfirmed.")
    if requires_warm and not admission_enabled():
        snap = fresh
        if (
            not snap.ollama_ok
            or len(snap.ollama_models) != 1
            or model_tag(snap.ollama_models[0].name) != model_tag(model)
            or residency.lock.locked()
            or residency.transition == "error"
        ):
            raise resource_unavailable("residency_not_warm", "The requested model is not resident.")
    if not (settings.local_accel_admission_enabled or settings.local_accel_manage_residency):
        return
    slot = _slot.get()
    if slot is None or not slot.active:
        raise resource_unavailable(
            "accelerator_busy", "Local inference requires an active request slot."
        )
    key_id = api_key_id or "anonymous"
    if not admission_enabled():
        # Manual eviction needs accurate occupancy even without optional memory limits.
        if residency.lock.locked() or residency.transition == "error":
            raise resource_unavailable(
                "model_loading", "Exclusive backend residency is unavailable."
            )
        _reserve(slot, key_id, model)
        return
    sizes = settings.local_accel_model_memory.get(
        model_tag(model)
    ) or settings.local_accel_model_memory.get(model)
    req = AdmissionRequest(
        model=model,
        requires_warm=requires_warm,
        estimated_ram_mb=sizes.ram_mb if sizes else None,
        estimated_vram_mb=sizes.vram_mb if sizes else None,
    )
    snap = fresh if fresh is not None else await collect_snapshot()
    decision = evaluate(req, snap)
    if not slot.active:
        raise resource_unavailable("accelerator_busy", "Local inference request ended.")
    if slot.key_id is not None:
        if isinstance(decision, ResourceUnavailable):
            raise decision
        _reserve(slot, key_id, model)
        return
    if (
        not isinstance(decision, ResourceUnavailable)
        and _in_flight.total() >= settings.local_accel_max_in_flight
    ):
        decision = (
            resource_unavailable("queue_full", "Caller already occupies local capacity.")
            if _in_flight[key_id]
            else resource_unavailable("accelerator_busy", "Local accelerator is at capacity.")
        )
    # A long cold load must pass the switch policy before becoming a queued Run.
    # Preserve existing capacity refusals when a slot or the backend is busy.
    key = None
    if settings.local_accel_hysteresis_enabled and isinstance(decision, Admit):
        now = time.monotonic()
        key = (key_id, slot.conversation or b"") if api_key_id else None
        resident = snap.ollama_models[0].name if snap.ollama_models else None
        swap_policy.observe(resident, now)
        effort = hint.get("effort") if hint else None
        allow_cold = bool(
            dim and dim.value == "cold-ok" and effort and effort.required and effort.value == "high"
        )
        delay = swap_policy.delay(model, key, now, allow_cold=allow_cold)
        if delay:
            raise resource_unavailable(
                "thrash_guard", "Local model switch deferred.", retry_after_sec=delay
            )

    if slot.prefers_async and settings.local_accel_async_enabled and not req.requires_warm:
        eta_ms = sizes.cold_load_ms if sizes else None
        cold = all(model_tag(row.name) != model_tag(model) for row in snap.ollama_models)
        long_load = (
            cold and eta_ms is not None and eta_ms > settings.local_accel_sync_wait_max_sec * 1000
        )
        if long_load and not isinstance(decision, ResourceUnavailable):
            decision = resource_unavailable(
                "model_loading",
                "Requested model requires a cold load.",
                retry_after_sec=(eta_ms + 999) // 1000,
            )
        if isinstance(decision, ResourceUnavailable) and decision.code in {
            "model_loading",
            "accelerator_busy",
            "queue_full",
        }:
            decision.requested_model = model
            queued = _queued_provider(provider, model, queue_candidates)
            if queued is not None:
                decision.provider_id = queued.id
                decision.endpoint = ollama_endpoint(queued)
    if isinstance(decision, ResourceUnavailable):
        raise decision

    _reserve(slot, key_id, model)
    slot.affinity = key
    if not any(model_tag(row.name) == slot.model for row in snap.ollama_models):
        slot.cold_load = True
        reset_probe_cache()


def _reserve(slot: RequestSlot, key_id: str, model: str) -> None:
    tag = model_tag(model)
    if any(other != tag for other in _models_in_flight):
        raise resource_unavailable("accelerator_busy", "Another model is serving local inference.")
    if slot.model is None:
        slot.key_id = key_id
        slot.model = tag
        _in_flight[key_id] += 1
        _models_in_flight[tag] += 1
        _record_decision("admit", "direct")
