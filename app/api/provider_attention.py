"""Admin "needs attention" provider view + guided retest/reset.

HTTP shape only; logic lives in ``app.routing.attention``. Per-node: the
breaker reset affects this node only (the peer re-probes on its own).
"""

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api._private_response import PrivateResponseRoute
from app.api.providers import _get_or_404
from app.auth.admin import AdminUser, require_admin
from app.models.database import get_db
from app.models.db import Provider
from app.routing.attention import grok_bridge_signed_in, node_attention, retest_and_reset

router = APIRouter(
    prefix="/api/provider-attention", tags=["providers"], route_class=PrivateResponseRoute
)


@router.get("")
async def list_attention(
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    providers = (await db.execute(select(Provider))).scalars().all()
    return {"items": await node_attention(db, list(providers)), "scope": "this-node"}


@router.post("/{provider_id}/retest")
async def retest(
    provider_id: str,
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    p = await _get_or_404(db, provider_id)
    return await retest_and_reset(p)


@router.post("/grok-bridge-signed-in")
async def grok_signed_in(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    providers = (await db.execute(select(Provider))).scalars().all()
    return await grok_bridge_signed_in(list(providers), cookie=request.headers.get("cookie", ""))
