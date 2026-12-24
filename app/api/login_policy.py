"""Administrator controls and signed peer receipts for local password sign-in."""

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api._private_response import PrivateResponseRoute
from app.auth import login_throttle
from app.auth.admin import AdminUser, require_admin, verify_password
from app.auth.email_policy import AdminAccessChanged, PolicyConflict, change_policy
from app.cluster.auth import verify_cluster_request
from app.cluster.login_policy import Delivery, Revision, acknowledge, journal, policy_status
from app.config import settings
from app.models.database import get_db
from app.models.db_user import User
from app.observability.request_context import extract_client_ip_from_request

router = APIRouter(tags=["login policy"], route_class=PrivateResponseRoute)
_PATH = "/api/auth/local-email-policy"
_DENIED = "Confirm your local password and check your account email."


class PolicyUpdate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    required: bool
    expected_revision: Revision | None
    current_password: SecretStr


@router.get(_PATH)
async def status(
    _: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    return await policy_status(db, publish=False)


@router.get(_PATH + "/history")
async def history(
    before: str | None = None,
    _: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    rows = await journal(db)
    start = 0
    if before:
        for index, row in enumerate(rows):
            if row["revision"] == before:
                start = index + 1
                break
        else:
            raise HTTPException(400, "Unknown policy revision")
    end = start + 50
    return {
        "changes": rows[start:end],
        "next_before": rows[end - 1]["revision"] if end < len(rows) else None,
    }


@router.put(_PATH)
async def update(
    request: Request,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    # Never echo submitted credentials in framework validation errors.
    try:
        body = PolicyUpdate.model_validate_json(await request.body())
    except ValidationError:
        raise HTTPException(422, "Invalid login policy request") from None
    ip = extract_client_ip_from_request(request) or "unknown"
    wait = login_throttle.seconds_remaining(ip)
    if wait:
        raise HTTPException(429, "Try again later.", headers={"Retry-After": str(wait)})
    password_hash = await db.scalar(
        select(User.password_hash).where(
            User.id == admin.user_id, User.role == "admin", User.deleted_at.is_(None)
        )
    )
    await db.rollback()
    if not password_hash or not await asyncio.to_thread(
        verify_password, body.current_password.get_secret_value(), password_hash
    ):
        login_throttle.record_failure(ip)
        raise HTTPException(403, _DENIED)
    login_throttle.record_success(ip)
    try:
        await change_policy(
            db,
            admin.user_id,
            password_hash,
            body.expected_revision,
            body.required,
            settings.cluster_node_id or "standalone",
        )
    except AdminAccessChanged:
        raise HTTPException(403, _DENIED) from None
    except PolicyConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except SQLAlchemyError:
        await db.rollback()
        raise HTTPException(503, "Could not save login policy.") from None
    return await policy_status(db, publish=True)


@router.post("/cluster/login-policy")
async def peer_receipt(request: Request, db: AsyncSession = Depends(get_db)):
    raw = await request.body()
    if not settings.cluster_enabled or not verify_cluster_request(
        raw, request.headers.get("X-Cluster-Sig", "")
    ):
        raise HTTPException(403, "Cluster authorization required")
    try:
        receipt = await acknowledge(db, Delivery.model_validate_json(raw))
    except (ValueError, SQLAlchemyError):
        await db.rollback()
        raise HTTPException(503, "Login policy unconfirmed") from None
    return {"receipt": receipt}
