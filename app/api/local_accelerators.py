"""Read-only local accelerator snapshot (v5.23 slice 1).

``GET /api/local/accelerators`` — admin-gated, no routing impact.
When ``LOCAL_ACCEL_ENABLED`` is false the probe is a no-op and this
returns ``enabled: false`` with empty accelerators.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.auth.admin import AdminUser, require_admin
from app.resources.residency import ResidencyBusy, ResidencyError, residency, set_local_residency

router = APIRouter(prefix="/api/local", tags=["local-accelerator"])


@router.get("/accelerators")
async def list_accelerators(_: AdminUser = Depends(require_admin)) -> dict[str, Any]:
    from app.resources.probe import collect_snapshot, snapshot_as_api

    snap = await collect_snapshot()
    result = snapshot_as_api(snap)
    if snap.enabled:
        from app.resources.queue import waiting_room

        result["ollama"]["queue_depth"] = waiting_room.depth
        result["ollama"]["residency"] = residency.status(
            [model.name for model in snap.ollama_models], snap.ollama_ok
        )
    return result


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
