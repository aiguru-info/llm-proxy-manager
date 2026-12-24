"""User management endpoints."""

import logging
import secrets
import time
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import false, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api._private_response import PrivateResponseRoute
from app.auth.admin import AdminUser, hash_password, require_admin
from app.cluster.manager import push_user_edits
from app.models.database import get_db
from app.models.db import User
from app.models.db_user import PasswordResetToken
from app.utils.timefmt import utc_iso

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/users", tags=["users"], route_class=PrivateResponseRoute)


async def _invalidate_reset_tokens(db: AsyncSession, user_id: str) -> None:
    """Spend every live self-service reset token for a user.

    Called whenever the password changes by another route, so a link that
    was emailed earlier cannot be redeemed afterwards.
    """
    now = time.time()
    rows = await db.execute(
        select(PasswordResetToken).where(
            PasswordResetToken.user_id == user_id,
            PasswordResetToken.used_at.is_(None),
        )
    )
    for tok in rows.scalars().all():
        tok.used_at = now


class UserCreate(BaseModel):
    # BUG-042 fix: reject empty username + short password at the boundary.
    # UserUpdate (PATCH) intentionally treats falsy password as "no change"
    # (see update_user below — `if body.password:`); creation has no such
    # semantic — a brand-new account must have a real credential.
    username: str = Field(..., min_length=1)
    password: str = Field(..., min_length=8)
    role: str = "user"
    email: str | None = None


class UserUpdate(BaseModel):
    password: str | None = None
    role: str | None = None
    email: str | None = None


class BulkDeleteBody(BaseModel):
    # v5.0.22 — bulk delete endpoint. UI is the primary caller (Select
    # All + Delete N selected). Server applies the same last-admin
    # guard + soft-delete semantics as single delete; partial success
    # is supported (some ids may 404 or be the last admin).
    ids: list[str] = Field(..., min_length=1, max_length=500)


@router.get("")
async def list_users(
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    # v5.0.22 — filter tombstoned rows (BUG-070). Pre-fix the API
    # returned soft-deleted users; UI showed them as still alive.
    result = await db.execute(
        select(User).where(User.deleted_at.is_(None)).order_by(User.created_at)
    )
    return [_serialize(u) for u in result.scalars().all()]


@router.post("")
async def create_user(
    body: UserCreate,
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    # v5.0.22 — if a tombstoned user with the same username exists,
    # restore it (clears deleted_at, updates password/role) rather
    # than colliding on the unique constraint.
    result = await db.execute(select(User).where(User.username == body.username))
    existing = result.scalar_one_or_none()
    if existing is not None:
        if existing.deleted_at is None:
            raise HTTPException(409, "Username already exists")
        existing.deleted_at = None
        existing.password_hash = hash_password(body.password)
        existing.role = body.role
        if body.email is not None:
            existing.email = body.email
        existing.last_user_edit_at = time.time()
        await db.commit()
        await db.refresh(existing)
        return {**_serialize(existing), **await push_user_edits([existing])}

    user = User(
        id=secrets.token_hex(8),
        username=body.username,
        password_hash=hash_password(body.password),
        role=body.role,
        email=body.email,
        last_user_edit_at=time.time(),
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return _serialize(user)


async def _lock_live_admins(db: AsyncSession) -> int:
    """Serialize admin removals against the same database until commit."""
    if db.get_bind().dialect.name == "sqlite":
        # SQLite has no row locks. A write statement starts its writer
        # transaction even when the predicate matches no rows.
        await db.execute(update(User).where(false()).values(role=User.role))
    query = select(User.id).where(User.role == "admin", User.deleted_at.is_(None))
    rows = await db.scalars(query.order_by(User.id).with_for_update())
    return len(rows.all())


@router.patch("/{user_id}")
async def update_user(
    user_id: str,
    body: UserUpdate,
    db: AsyncSession = Depends(get_db),
    admin: AdminUser = Depends(require_admin),
):
    demoting = bool(body.role and body.role != "admin")
    live_admins = await _lock_live_admins(db) if demoting else None
    user = await _get_or_404(db, user_id)
    if demoting and user.role == "admin" and live_admins <= 1:
        raise HTTPException(400, "Cannot demote the last admin user")
    changed = False
    if body.password:
        changed = True
        user.password_hash = hash_password(body.password)
        # A password change voids any reset link already in someone's inbox.
        await _invalidate_reset_tokens(db, user.id)
    if body.role and body.role != user.role:
        user.role = body.role
        changed = True
    if body.email is not None and (body.email or None) != user.email:
        user.email = body.email or None
        changed = True
    if changed:
        user.last_user_edit_at = time.time()
    await db.commit()
    pending = await push_user_edits([user]) if changed else {}
    return {**_serialize(user), **pending}


class AdminResetBody(BaseModel):
    """v5.22.7 option A — admin-initiated reset.

    ``password`` optional: omit it and the server generates a strong temporary
    one and returns it ONCE in the response, for the admin to hand over.
    """

    password: str | None = Field(None, min_length=8)


@router.post("/{user_id}/reset-password")
async def admin_reset_password(
    user_id: str,
    body: AdminResetBody | None = None,
    db: AsyncSession = Depends(get_db),
    admin: AdminUser = Depends(require_admin),
):
    """v5.22.7 — reset another user's password without needing their old one.

    This is the path that works when email is unconfigured or the account has
    no address. The generated password is returned exactly once and is never
    logged; only the fact of the reset is audited.
    """
    user = await _get_or_404(db, user_id)
    generated = None
    if body is not None and body.password:
        new_password = body.password
    else:
        # url-safe, ~128 bits; avoids look-alike characters being a problem
        generated = secrets.token_urlsafe(15)
        new_password = generated

    user.password_hash = hash_password(new_password)
    user.last_user_edit_at = time.time()

    # Any outstanding self-service reset links for this user are now void.
    await _invalidate_reset_tokens(db, user.id)
    await db.commit()

    logger.info(
        "users.admin_password_reset target=%s by=%s generated=%s",
        user.id,
        getattr(admin, "username", "?"),
        generated is not None,
    )
    out = {"ok": True, "user_id": user.id, "username": user.username}
    out.update(await push_user_edits([user]))
    if generated:
        out["temporary_password"] = generated
    return out


@router.delete("/{user_id}")
async def delete_user(
    user_id: str,
    db: AsyncSession = Depends(get_db),
    admin: AdminUser = Depends(require_admin),
):
    admin_count = await _lock_live_admins(db)
    user = await _get_or_404(db, user_id)
    if user.role == "admin" and admin_count <= 1:
        raise HTTPException(400, "Cannot delete the last admin user")

    # v5.0.22 — SOFT delete (BUG-070). Pre-fix this was a hard
    # db.delete() and cluster sync's insert-if-missing merge brought
    # the row back from peers that hadn't seen the delete yet. Now
    # we set deleted_at + bump last_user_edit_at; cluster sync
    # propagates the tombstone via LWW.
    user.deleted_at = datetime.utcnow()
    user.last_user_edit_at = time.time()
    await db.commit()
    return {"ok": True, **await push_user_edits([user])}


@router.post("/bulk_delete")
async def bulk_delete_users(
    body: BulkDeleteBody,
    db: AsyncSession = Depends(get_db),
    admin: AdminUser = Depends(require_admin),
):
    """v5.0.22 — soft-delete many users in one round-trip.

    Returns ``{"deleted": [...ids], "errors": [{"id": …, "reason": …}]}``.
    Partial success is normal: an id that doesn't exist gets a
    not_found error; an id that would leave zero live admins gets a
    last_admin error. Self-delete is rejected per row.
    """
    # Count current live admins ONCE; decrement as we tombstone admins
    # so we never drop below 1.
    live_admins = await _lock_live_admins(db)

    deleted, errors = [], []
    tombstones = []
    now_dt = datetime.utcnow()
    now_ts = time.time()
    for uid in body.ids:
        u = (
            await db.execute(select(User).where(User.id == uid, User.deleted_at.is_(None)))
        ).scalar_one_or_none()
        if u is None:
            errors.append({"id": uid, "reason": "not_found"})
            continue
        if u.username == admin.username:
            errors.append({"id": uid, "reason": "cannot_delete_self"})
            continue
        if u.role == "admin" and live_admins <= 1:
            errors.append({"id": uid, "reason": "last_admin"})
            continue
        u.deleted_at = now_dt
        u.last_user_edit_at = now_ts
        if u.role == "admin":
            live_admins -= 1
        tombstones.append(u)
        deleted.append(uid)
    await db.commit()
    return {"deleted": deleted, "errors": errors, **await push_user_edits(tombstones)}


async def _get_or_404(db: AsyncSession, user_id: str) -> User:
    # v5.0.22 — refuse to look up tombstoned rows. PATCH / DELETE on
    # an already-deleted user should 404, not silently mutate a
    # soft-deleted row.
    result = await db.execute(select(User).where(User.id == user_id, User.deleted_at.is_(None)))
    u = result.scalar_one_or_none()
    if not u:
        raise HTTPException(404, "User not found")
    return u


def _serialize(u: User) -> dict:
    return {
        "id": u.id,
        "username": u.username,
        "role": u.role,
        "email": u.email,
        "created_at": utc_iso(u.created_at),
    }
