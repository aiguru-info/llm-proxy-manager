"""Resource admission for requests to the configured local Ollama backend."""

from __future__ import annotations

from collections import Counter
from contextvars import ContextVar
from dataclasses import dataclass

from app.config import settings
from app.resources.errors import ResourceUnavailable, resource_unavailable
from app.resources.probe import HostSnapshot, collect_snapshot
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


_slot: ContextVar[RequestSlot | None] = ContextVar("accelerator_request_slot", default=None)
_in_flight: Counter[str] = Counter()


def local_requests_in_flight() -> int:
    return _in_flight.total()


class AcceleratorRequestScope:
    """Keep a selected local request's slot through the last streamed response byte."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not admission_enabled():
            return await self.app(scope, receive, send)
        from starlette._utils import get_route_path

        if get_route_path(scope) not in {"/v1/messages", "/v1/chat/completions", "/v1/responses"}:
            return await self.app(scope, receive, send)
        slot = RequestSlot()
        token = _slot.set(slot)
        try:
            return await self.app(scope, receive, send)
        finally:
            slot.active = False
            if slot.key_id is not None:
                _in_flight[slot.key_id] -= 1
                if not _in_flight[slot.key_id]:
                    del _in_flight[slot.key_id]
            _slot.reset(token)


async def admit_route(provider, litellm_model: str, hint, api_key_id: str | None) -> None:
    slot = _slot.get()
    if slot is None or not slot.active or provider.provider_type != "ollama":
        return
    if (provider.base_url or "").rstrip("/") != settings.local_accel_ollama_url.rstrip("/"):
        return
    model = litellm_model.removeprefix("ollama/")
    sizes = settings.local_accel_model_memory.get(
        model_tag(model)
    ) or settings.local_accel_model_memory.get(model)
    dim = hint.get("residency") if hint else None
    req = AdmissionRequest(
        model=model,
        requires_warm=bool(dim and dim.required and dim.value == "warm"),
        estimated_ram_mb=sizes.ram_mb if sizes else None,
        estimated_vram_mb=sizes.vram_mb if sizes else None,
    )
    decision = evaluate(req, await collect_snapshot())
    if isinstance(decision, ResourceUnavailable):
        raise decision
    if slot.key_id is not None or not slot.active:
        return
    key_id = api_key_id or "anonymous"
    if _in_flight.total() >= settings.local_accel_max_in_flight:
        if _in_flight[key_id]:
            raise resource_unavailable("queue_full", "Caller already occupies local capacity.")
        raise resource_unavailable("accelerator_busy", "Local accelerator is at capacity.")
    slot.key_id = key_id
    _in_flight[key_id] += 1
