"""Opt-in shared-PostgreSQL settings read-through for HTTP requests.

This module deliberately does not change SQLite or the existing peer mode.
"""

from __future__ import annotations

import asyncio
import copy
import json
import math
import os
import time
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from app import config_runtime
from app.config import settings
from app.models.db import SystemSetting

_FLAG = "LLM_PROXY_SHARED_POSTGRES_SETTINGS"
_ADVISORY_LOCK = 0x4C4C4D50524F5859
_POLICY_KEYS = ("compliance_system_blocked_companies", "compliance_custom_companies")
_baseline: dict[str, Any] | None = None
_lock: asyncio.Lock | None = None


def enabled() -> bool:
    value = os.environ.get(_FLAG, "").strip().lower()
    if value not in ("", "0", "false", "1", "true"):
        raise RuntimeError("invalid shared PostgreSQL settings flag")
    return value in ("1", "true")


def initialize(dialect: str) -> None:
    """Check authority mode and capture immutable per-process env defaults."""
    global _baseline, _lock
    if not enabled():
        return
    if dialect != "postgresql" or settings.cluster_enabled:
        raise RuntimeError("shared PostgreSQL settings require PostgreSQL and cluster sync off")
    _baseline = {
        key: copy.deepcopy(getattr(settings, key))
        for key in config_runtime.SCHEMA
        if hasattr(settings, key)
    }
    _lock = asyncio.Lock()


def _validated(raw: str, key: str) -> Any:
    if not isinstance(raw, str):
        raise TypeError("invalid stored settings value")
    typ = config_runtime.canonical_type(key, config_runtime.SCHEMA[key])
    if typ == "bool" and raw.lower() not in ("1", "0", "true", "false", "yes", "no"):
        raise ValueError("invalid stored boolean")
    value = config_runtime._coerce(raw, typ)
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("nonfinite stored value")
    if key in _POLICY_KEYS and value not in (None, ""):
        decoded = json.loads(value)
        if not isinstance(decoded, list):
            raise ValueError("invalid system policy list")
        if key == "compliance_system_blocked_companies" and not all(
            isinstance(item, str) for item in decoded
        ):
            raise ValueError("invalid blocked company list")
        if key == "compliance_custom_companies" and not all(
            isinstance(item, dict) and isinstance(item.get("id"), str) for item in decoded
        ):
            raise ValueError("invalid custom company list")
    return value


def _snapshot(rows: list[SystemSetting]) -> dict[str, Any]:
    if _baseline is None:
        raise RuntimeError("shared settings mode not initialized")
    values = copy.deepcopy(_baseline)
    for row in rows:
        if row.key in values:
            values[row.key] = _validated(row.value, row.key)
    # Validate environment defaults as well as stored rows; otherwise a bad
    # default could silently disable a policy when its override is absent.
    for key in ("compliance_enabled", "compliance_ua_block_enabled", *_POLICY_KEYS):
        if key in values:
            value = values[key]
            _validated("" if value is None else str(value), key)
    for key in (
        "compliance_system_allowed_companies",
        "compliance_system_blocked_models",
        "compliance_system_allowed_models",
    ):
        raw = getattr(settings, key, "") or ""
        if raw:
            decoded = json.loads(raw)
            if not isinstance(decoded, list) or not all(isinstance(item, str) for item in decoded):
                raise ValueError("invalid environment policy list")
    return values


def _apply(snapshot: dict[str, Any]) -> None:
    config_runtime.apply(snapshot)
    # Conservative invalidation prevents a node retaining an old system policy.
    from app.compliance import invalidate_blocklist_cache

    invalidate_blocklist_cache(None)


def _ready_lock() -> asyncio.Lock:
    if _lock is None or _baseline is None:
        raise RuntimeError("shared settings mode not initialized")
    return _lock


async def refresh() -> None:
    """Read one committed settings snapshot and apply it before request admission."""
    from app.models.database import AsyncSessionLocal

    async with _ready_lock():
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(SystemSetting))
            snapshot = _snapshot(result.scalars().all())
        _apply(snapshot)


async def save(db, updates: dict[str, Any], reason: Any, actor: str | None) -> None:
    """Serialize writers; commit settings and policy audit in one transaction."""
    normalized: dict[str, tuple[str, str]] = {}
    for key, value in updates.items():
        raw = "" if value is None else str(value)
        _validated(raw, key)
        normalized[key] = (
            raw,
            config_runtime.canonical_type(key, config_runtime.SCHEMA[key]),
        )
    async with _ready_lock():
        try:
            await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _ADVISORY_LOCK})
            result = await db.execute(select(SystemSetting))
            before = _snapshot(result.scalars().all())
            changes = {}
            for key in _POLICY_KEYS:
                if key in normalized:
                    after = _validated(normalized[key][0], key)
                    if str(before.get(key) or "") != str(after or ""):
                        changes[key] = (before.get(key), after)
            if changes and not (reason and str(reason).strip()):
                from fastapi import HTTPException

                raise HTTPException(422, "reason required for compliance system policy edits")
            stamp = time.time()
            for key, (raw, typ) in normalized.items():
                statement = insert(SystemSetting).values(
                    key=key, value=raw, value_type=typ, updated_at=stamp
                )
                await db.execute(
                    statement.on_conflict_do_update(
                        index_elements=[SystemSetting.key],
                        set_={"value": raw, "value_type": typ, "updated_at": stamp},
                    )
                )
            if changes:
                from app.compliance import emit_policy_change

                for key, (prior, after) in changes.items():
                    await emit_policy_change(
                        db,
                        scope="system",
                        target_id=None,
                        before={key: prior},
                        after={key: after},
                        reason=str(reason),
                        changed_by_user_id=actor,
                        applied_to_peers=[],
                        pending_peers=[],
                        commit=False,
                    )
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
        # Commit succeeded: update local process from the same locked pre-write snapshot.
        for key, (raw, _) in normalized.items():
            if key in before:
                before[key] = _validated(raw, key)
        _apply(before)
