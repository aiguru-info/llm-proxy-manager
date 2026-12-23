"""Read-only local accelerator snapshot (v5.23 slice 1).

``GET /api/local/accelerators`` — admin-gated, no routing impact.
When ``LOCAL_ACCEL_ENABLED`` is false the probe is a no-op and this
returns ``enabled: false`` with empty accelerators.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST
from pydantic import BaseModel, Field

from app.auth.admin import AdminUser, require_admin
from app.resources.residency import ResidencyBusy, ResidencyError, residency, set_local_residency

router = APIRouter(prefix="/api/local", tags=["local-accelerator"])


@router.get("/accelerators")
async def list_accelerators(
    response: Response, _: AdminUser = Depends(require_admin)
) -> dict[str, Any]:
    from app.resources.probe import collect_snapshot, snapshot_as_api

    snap = await collect_snapshot()
    response.headers["Cache-Control"] = "private, no-store"
    result = snapshot_as_api(snap)
    if snap.enabled:
        from app.resources.queue import waiting_room

        result["ollama"]["queue_depth"] = waiting_room.depth
        result["ollama"]["residency"] = residency.status(
            [model.name for model in snap.ollama_models], snap.ollama_ok
        )
    return result


@router.get("/accelerators/metrics", response_class=Response)
async def admission_metrics(_: AdminUser = Depends(require_admin)) -> Response:
    """Process-local diagnostics for a current administrator."""
    from app.observability import local_admission
    from app.resources.queue import waiting_room

    headers = {"Cache-Control": "private, no-store"}
    if not (local_admission.enabled() or local_admission.timings_enabled()):
        raise HTTPException(404, "Not Found", headers=headers)
    return Response(
        content=local_admission.render(waiting_room.depth),
        media_type=CONTENT_TYPE_LATEST,
        headers=headers,
    )


class DesiredResidency(BaseModel):
    model: str | None = Field(..., min_length=1, max_length=255, pattern=r"^\S+$")


@router.put("/accelerators/residency")
async def update_residency(body: DesiredResidency, _: AdminUser = Depends(require_admin)) -> dict:
    try:
        return await set_local_residency(body.model)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ResidencyBusy as exc:
        raise HTTPException(409, str(exc)) from exc
    except ResidencyError as exc:
        raise HTTPException(503, str(exc)) from exc
