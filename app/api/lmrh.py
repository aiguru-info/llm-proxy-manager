"""
LMRH self-extension protocol endpoints (v3.0.25).

Public spec: served at GET /lmrh.md (already shipped v3.0.23).

This module implements the runtime extension protocol the spec describes:

  POST /lmrh/register       — auth-required, collision-resolved registration
                              of a new LMRH dim. Returns the canonical name
                              the proxy will accept (with a -2/-3 suffix if
                              the requested name was taken).

  POST /lmrh/propose         — auth-required, free-form proposal for an
                              operator-reviewed dim addition (not auto-
                              accepted; queued for review).

  GET  /lmrh/registry        — public, lists all registered dims.

  GET  /lmrh/registry/{name} — public, details for one dim.

  GET  /lmrh/proposals       — admin-only, lists pending proposals.

Cluster sync replicates the ``lmrh_dims`` and ``lmrh_proposals`` tables
between peer nodes (see app/cluster/sync.py and manager.py — same
last-write-wins-by-registered_at semantics as other state).

Warning header behavior (implemented in middleware, not here): when a
client sends an unrecognized LMRH dim, the response carries
``X-LMRH-Warnings: unknown-dim:NAME register-at:/lmrh/register``.
Backwards-compatible: old clients are not broken; new clients see the
hint and can register the dim or fix their code.
"""

from __future__ import annotations

import logging
import re
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.admin import AdminUser, require_admin
from app.auth.keys import resolve_api_key_dep
from app.models.database import get_db
from app.models.db import LmrhDim, LmrhProposal
from app.routing.lmrh import registration
from app.routing.lmrh.types import BUILTIN_DIMENSIONS

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/lmrh", tags=["lmrh"])

_AUTH = resolve_api_key_dep()

# RFC 8941–ish identifier shape for LMRH dim names — lowercase, digits,
# hyphens. Length-bounded so we don't store a megabyte of garbage.
_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")


def _norm(name: str) -> str:
    return name.strip().lower()


def _builtin_dim_names() -> set[str]:
    """Built-in dims defined in code (app/routing/lmrh/score.py case branches).
    These cannot be re-registered or shadowed by user dims.

    v3.0.69: ``cache`` added per LMRH 1.2 §E2 (cache-mode dim spec at
    docs/lmrh-1.2-cache-mode-dim.md). Was being silently flagged as
    unknown-dim despite the proxy already acting on it via _cache_inject's
    substring-check opt-out.

    v3.0.70: ``fallback-chain`` added as a synonym of ``provider-hint``.
    document-client ships ``fallback-chain=anthropic;require`` on
    every call (1153 events / 2h observed); pre-v3.0.70 the dim was
    unknown so the ``;require`` hard constraint was silently dropped
    (and the caller got an ``unknown-dim:fallback-chain`` warning header
    on every response). Same routing semantics as provider-hint — see
    app/routing/lmrh/score.py case "provider-hint" | "fallback-chain".
    """
    return set(BUILTIN_DIMENSIONS)


# ── Pydantic shapes ─────────────────────────────────────────────────────────


class RegisterRequest(BaseModel):
    name: str = Field(..., description="Proposed dim name; lowercase, [a-z0-9_-]")
    semantics: str = Field(..., description="One-paragraph plain-English meaning")
    value_type: str | None = Field(
        None,
        description='"string", "int", "float", or "enum:a,b,c"',
    )
    kind: str = Field("advisory", description='"hard" | "soft" | "advisory"')
    examples: list[str] = Field(default_factory=list)
    owner_app: str | None = Field(
        None,
        description="Free-form identifier for traceability (e.g. 'document-client')",
    )


class RegisterResponse(BaseModel):
    accepted: bool
    canonical_name: str
    requested_name: str
    suffix_applied: bool
    note: str | None = None


class ProposalRequest(BaseModel):
    name: str
    rationale: str
    owner_app: str | None = None


# ── Endpoints ───────────────────────────────────────────────────────────────


@router.post("/register", response_model=RegisterResponse)
async def register_dim(
    body: RegisterRequest,
    db: AsyncSession = Depends(get_db),
    key_record=Depends(_AUTH),
):
    """Register a new LMRH dim with collision-resolution.

    Built-ins are reserved. A retry returns this application's original
    canonical name. A new registration gets the first free name in the
    bounded sequence, starting with the requested spelling.
    """
    requested = _norm(body.name)
    if not _NAME_RE.match(requested):
        raise HTTPException(
            400,
            "Invalid dim name. Must match ^[a-z][a-z0-9_-]{1,63}$ "
            "(lowercase, start with a letter, hyphens/underscores allowed).",
        )
    builtins = _builtin_dim_names()
    if requested in builtins:
        # Built-in; cannot be re-registered. Return the canonical built-in name
        # so the caller knows it already exists.
        return RegisterResponse(
            accepted=False,
            canonical_name=requested,
            requested_name=requested,
            suffix_applied=False,
            note="This dim is built into the proxy and is already canonical.",
        )

    try:
        canonical, created = await registration.register(
            db,
            requested,
            owner_key_id=key_record.id,
            owner_app=body.owner_app,
            semantics=body.semantics,
            value_type=body.value_type,
            kind=body.kind,
            examples=body.examples,
        )
    except registration.RegistryFull as exc:
        raise HTTPException(409, "No free suffix. Pick a different base name.") from exc
    suffix_applied = canonical != requested
    note = None
    if not created:
        note = "Already registered to you (idempotent)."
    elif suffix_applied:
        note = f"Name taken. Use {canonical!r} going forward."
    if created:
        logger.warning("lmrh.dim_registered suffix_applied=%s", suffix_applied)
    return RegisterResponse(
        accepted=True,
        canonical_name=canonical,
        requested_name=requested,
        suffix_applied=suffix_applied,
        note=note,
    )


@router.post("/propose")
async def propose_dim(
    body: ProposalRequest,
    db: AsyncSession = Depends(get_db),
    key_record=Depends(_AUTH),
):
    """Submit a free-form proposal for operator review. Use this when the
    new dim should become an OFFICIAL part of the LMRH spec (vs auto-
    registered via /register, which is for app-specific extensions).
    """
    p = LmrhProposal(
        proposed_name=_norm(body.name),
        rationale=body.rationale,
        proposer_app=body.owner_app,
        proposer_key_id=key_record.id,
        proposed_at=time.time(),
        status="pending",
    )
    db.add(p)
    await db.commit()
    await db.refresh(p)
    logger.warning(
        "lmrh.proposal_queued id=%d name=%r app=%r key=%s",
        p.id,
        p.proposed_name,
        body.owner_app,
        key_record.id,
    )
    return {"id": p.id, "status": "pending", "proposed_name": p.proposed_name}


@router.get("/registry")
async def list_registry(db: AsyncSession = Depends(get_db)):
    """Public discovery endpoint. Lists ALL dims (built-in + registered)
    so clients can self-document without hitting the spec markdown."""
    rows = (
        (
            await db.execute(
                select(LmrhDim)
                .where(LmrhDim.deleted_at.is_(None))
                .order_by(LmrhDim.registered_at.asc())
            )
        )
        .scalars()
        .all()
    )
    builtins = [
        {"name": n, "kind": "builtin", "semantics": "Defined by the LMRH 1.0 spec — see /lmrh.md."}
        for n in BUILTIN_DIMENSIONS
    ]
    registered = [
        {
            "name": d.name,
            "kind": d.kind,
            "owner_app": d.owner_app,
            "value_type": d.value_type,
            "semantics": d.semantics,
            "examples": d.examples or [],
            "registered_at": d.registered_at,
        }
        for d in rows
        if d.name not in BUILTIN_DIMENSIONS
    ]
    return {
        "version": "lmrh/1.1",
        "builtins": builtins,
        "registered": registered,
        "register_endpoint": "/lmrh/register",
        "propose_endpoint": "/lmrh/propose",
        "spec_url": "/lmrh.md",
    }


@router.get("/registry/{name}")
async def get_dim(name: str, db: AsyncSession = Depends(get_db)):
    """Public lookup of a single dim's details (built-in or registered)."""
    nm = _norm(name)
    if nm in _builtin_dim_names():
        return {
            "name": nm,
            "kind": "builtin",
            "semantics": "See /lmrh.md for full normative semantics.",
        }
    d = (
        await db.execute(select(LmrhDim).where(LmrhDim.name == nm, LmrhDim.deleted_at.is_(None)))
    ).scalar_one_or_none()
    if d is None:
        raise HTTPException(404, f"Dim {nm!r} not registered.")
    return {
        "name": d.name,
        "kind": d.kind,
        "owner_app": d.owner_app,
        "value_type": d.value_type,
        "semantics": d.semantics,
        "examples": d.examples or [],
        "registered_at": d.registered_at,
        "registered_by_node": d.registered_by_node,
    }


@router.get("/proposals")
async def list_proposals(
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    """Admin-only review queue."""
    rows = (
        (
            await db.execute(
                select(LmrhProposal)
                .where(LmrhProposal.deleted_at.is_(None))
                .order_by(LmrhProposal.proposed_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": p.id,
            "name": p.proposed_name,
            "rationale": p.rationale,
            "owner_app": p.proposer_app,
            "status": p.status,
            "review_note": p.review_note,
            "proposed_at": p.proposed_at,
        }
        for p in rows
    ]


@router.delete("/registry/{name}")
async def delete_dim(
    name: str,
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    """v3.0.29: admin-only soft-delete of a registered dim. Sets ``deleted_at``
    so the tombstone replicates across cluster peers (insert-if-missing
    merge would otherwise resurrect the row from a peer that still had it).
    Built-in dims cannot be deleted."""
    nm = _norm(name)
    # A custom registration can predate promotion of its name to a built-in.
    # An administrator can retire that old row without removing the built-in.
    if not await registration.retire(db, nm):
        if nm in BUILTIN_DIMENSIONS:
            raise HTTPException(400, f"Cannot delete built-in dim {nm!r}.")
        raise HTTPException(404, f"Dim {nm!r} not registered.")
    logger.warning("lmrh.dim_deleted")
    return {"deleted": nm}


@router.delete("/proposals/{proposal_id}")
async def delete_proposal(
    proposal_id: int,
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    """v3.0.29: admin-only soft-delete of a proposal. Tombstone replicates
    across cluster peers."""
    p = (
        await db.execute(select(LmrhProposal).where(LmrhProposal.id == proposal_id))
    ).scalar_one_or_none()
    if p is None or p.deleted_at is not None:
        raise HTTPException(404, f"Proposal {proposal_id!r} not found.")
    p.deleted_at = time.time()
    await db.commit()
    logger.warning("lmrh.proposal_deleted id=%d name=%r", proposal_id, p.proposed_name)
    return {"deleted": proposal_id}


# ── Internal helpers ────────────────────────────────────────────────────────


async def known_dim_names(db: AsyncSession) -> set[str]:
    """Returns the union of built-in and registered dim names. Used by
    the unknown-dim warning middleware. Excludes tombstoned rows so a
    deleted dim resurfaces in X-LMRH-Warnings (signals the caller it's
    no longer canonical)."""
    rows = (
        (await db.execute(select(LmrhDim.name).where(LmrhDim.deleted_at.is_(None)))).scalars().all()
    )
    return _builtin_dim_names() | set(rows)
