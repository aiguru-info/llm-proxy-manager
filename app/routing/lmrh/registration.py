"""Allocate and retire LMRH dimension names in the gateway worker."""

from __future__ import annotations

import math
import time

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.config import settings
from app.models import db_lmrh
from app.models.db import LmrhDim
from app.routing.lmrh.types import BUILTIN_DIMENSIONS


class RegistryFull(Exception):
    """The requested name and all 98 aliases are taken."""


def _candidates(base: str) -> list[str]:
    names = [base]
    for number in range(2, 100):
        suffix = f"-{number}"
        name = base[: 64 - len(suffix)] + suffix
        if name not in BUILTIN_DIMENSIONS:
            names.append(name)
    return names


def _after(previous: float | None) -> float:
    now = time.time()
    if previous is not None and previous >= now:
        return math.nextafter(previous, math.inf)
    return now


async def register(
    db: AsyncSession,
    requested: str,
    *,
    owner_key_id: str,
    owner_app: str | None,
    semantics: str,
    value_type: str | None,
    kind: str,
    examples: list[str],
) -> tuple[str, bool]:
    """Return (canonical name, created) for a normalized, non-built-in name."""
    names = _candidates(requested)
    # Older gateways could append a suffix beyond the input length limit.
    # Honor those existing registrations without allocating new long names.
    legacy = []
    if len(requested) > 61:
        legacy = [name for name in (f"{requested}-{i}" for i in range(2, 100)) if len(name) > 64]
    async with db_lmrh.dimension_lock:
        result = await db.scalars(
            select(LmrhDim)
            .where(LmrhDim.name.in_(names + legacy))
            .options(
                load_only(
                    LmrhDim.name,
                    LmrhDim.owner_key_id,
                    LmrhDim.owner_app,
                    LmrhDim.requested_name,
                    LmrhDim.deleted_at,
                )
            )
            .execution_options(populate_existing=True)
        )
        rows = {row.name: row for row in result}
        # Check the whole namespace before taking a newly released lower slot.
        for name in names + legacy:
            row = rows.get(name)
            if (
                row is not None
                and row.deleted_at is None
                and row.owner_key_id == owner_key_id
                and (row.owner_app or "") == (owner_app or "")
                and (name == requested or row.requested_name == requested)
            ):
                return name, False

        for name in names:
            row = rows.get(name)
            if row is None or row.deleted_at is not None:
                break
        else:
            raise RegistryFull

        if row is None:
            row = LmrhDim(name=name)
            db.add(row)
        row.renewed_after = row.deleted_at
        row.registered_at = _after(row.deleted_at)
        row.deleted_at = None
        row.requested_name = requested
        row.owner_key_id = owner_key_id
        row.owner_app = owner_app
        row.semantics = semantics
        row.value_type = value_type
        row.kind = kind if kind in ("hard", "soft", "advisory") else "advisory"
        row.examples = examples
        row.registered_by_node = settings.cluster_node_id
        await db.commit()
        db_lmrh.dimensions_changed()
        return name, True


async def retire(db: AsyncSession, name: str) -> bool:
    """Retain the removal marker until a registration explicitly observes it."""
    async with db_lmrh.dimension_lock:
        row = await db.get(LmrhDim, name, populate_existing=True)
        if row is None or row.deleted_at is not None:
            return False
        row.deleted_at = _after(row.registered_at)
        await db.commit()
        db_lmrh.dimensions_changed()
        return True
