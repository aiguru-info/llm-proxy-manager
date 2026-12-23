"""API key authentication."""

import hashlib
import logging
import secrets
import sqlite3
from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import func

# Rate-limit machinery lives in a sibling module (extracted 2026-04-23). These
# re-exports preserve the previous public surface so existing tests (which
# reach into _rpm_windows etc.) keep working unchanged.
from app.auth import rate_limit_state as _rl_state
from app.auth.rate_limit_state import (
    _burst_counters as _burst_counters,
)
from app.auth.rate_limit_state import (
    _check_burst as _check_burst,
)
from app.auth.rate_limit_state import (
    _check_rate_limit,
    _check_rpd,
)
from app.auth.rate_limit_state import (
    _rpd_buckets as _rpd_buckets,
)
from app.auth.rate_limit_state import (
    _rpm_windows as _rpm_windows,
)
from app.auth.rate_limit_state import (
    begin_in_flight as begin_in_flight,
)
from app.auth.rate_limit_state import (
    end_in_flight as end_in_flight,
)
from app.auth.rate_limit_tiers import get_tier
from app.budget.tracker import BudgetStatus, check_budget_pre_request
from app.cluster.sync import get_peer_total_cost
from app.config import settings
from app.models.db import ApiKey, Run


def active_node_count() -> int:
    """Re-export for backwards compat with tests that monkeypatch
    `app.auth.keys.active_node_count`. Forwards into rate_limit_state
    so the override is seen by _check_rate_limit / _check_rpd."""
    return _rl_state.active_node_count()


logger = logging.getLogger(__name__)


@dataclass
class ApiKeyRecord:
    id: str
    name: str
    key_type: str  # standard|claude-code
    semantic_cache_enabled: bool = False
    budget_status: BudgetStatus | None = None
    rate_limit_tier: str | None = None
    # v5.0.0 — compliance policy fields. Populated from the ApiKey row in
    # verify_api_key so downstream middleware + handlers (allowed_paths,
    # debug-echo, compliance disclosure) read from one place.
    blocked_companies: list[str] | None = None
    allowed_paths: list[str] | None = None
    debug_echo_enabled: bool = False
    # v5.22.28 — carried into the request path so messages.py's
    # getattr(key_record, "default_refuse_tolerance", None) finally sees a
    # value. Until now the ORM had no column, so that lookup always returned
    # None and the injection branch was unreachable.
    default_refuse_tolerance: str | None = None
    refusal_retry_enabled: bool = False
    refusal_retry_streaming_heartbeat: bool = False
    # v5.22.43 — per-key MCP tool policy. The ORM has had these columns and the
    # admin UI has set them since v5.0, but they were never carried onto the
    # record, so every enforcement site read ``getattr(..., None)`` → allow-all.
    # That silently voided the operator's allow/deny lists AND the documented
    # ``mcp_tools_allow=[]`` "disable MCP entirely" opt-out. Populated here so
    # both enforcement paths (mcp_server + proxy_tools injection) see the policy.
    mcp_tools_allow: list[str] | None = None
    mcp_tools_deny: list[str] | None = None
    mcp_schema_token_budget: int | None = None


def _hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()


async def stream_key_active(
    db: AsyncSession, key_id: str, raw_key: str | None, path: str, *, run_id: str | None = None
) -> bool:
    """Recheck the credential, path and optional run owner without charging a request."""
    if not raw_key:
        return False
    query = select(ApiKey.key_hash, ApiKey.allowed_paths).where(
        ApiKey.id == key_id,
        ApiKey.enabled.is_(True),
        ApiKey.deleted_at.is_(None),
    )
    if run_id is not None:
        query = query.join(Run, Run.api_key_id == ApiKey.id).where(Run.id == run_id)
    row = (await db.execute(query)).one_or_none()
    return (
        row is not None
        and secrets.compare_digest(row.key_hash, _hash_key(raw_key))
        and (row.allowed_paths is None or path in row.allowed_paths)
    )


class KeyIssuanceUnavailable(Exception):
    """The gateway does not have a private setting for saved API keys."""


def issue_api_key() -> tuple[str, str]:
    """Check runtime configuration before generating a key for a caller."""
    if not settings.key_issuance_configured:
        raise KeyIssuanceUnavailable
    return generate_api_key()


def generate_api_key() -> tuple[str, str]:
    """Generate a raw key and its digest. Use issue_api_key for new credentials."""
    raw = "llmp-" + secrets.token_urlsafe(32)
    return raw, _hash_key(raw)


async def check_key_budget(db: AsyncSession, key: ApiKey) -> BudgetStatus:
    # v3.0.0-r5+ (hub-team smoke bug #2): treat NEGATIVE caps as unlimited.
    # ``spending_cap_usd=-1`` is the conventional sentinel for "no cap"; we
    # were comparing arithmetically and rejecting the first request with
    # "cap of $-1.0 reached" 429. v3.0.1: preserve zero as a hard block —
    # ``spending_cap_usd=0`` means $0 budget which the existing test
    # contract treats as immediately blocked.
    if key.spending_cap_usd is not None and key.spending_cap_usd >= 0:
        global_cost = (key.total_cost_usd or 0.0) + get_peer_total_cost(key.id)
        if global_cost >= key.spending_cap_usd:
            raise HTTPException(429, f"API key spending cap of ${key.spending_cap_usd:.4f} reached")

    # Wave 1 #5 — tiered budget caps (hourly burst + daily soft/hard)
    return await check_budget_pre_request(db, key)


async def verify_api_key(db: AsyncSession, raw_key: str | None) -> ApiKeyRecord:
    try:
        return await _verify_api_key(db, raw_key)
    except OperationalError as exc:
        # Extended SQLite result codes retain the primary code in the low byte.
        code = getattr(exc.orig, "sqlite_errorcode", 0)
        if not isinstance(exc.orig, sqlite3.OperationalError) or code & 0xFF not in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        ):
            raise
        # Never dispatch without the budget and request-count transaction.
        # An internal retry would also charge in-memory rate limits twice.
        await db.rollback()
        raise HTTPException(
            503,
            "API key verification temporarily unavailable",
            headers={"Retry-After": "1"},
        ) from None


async def _verify_api_key(db: AsyncSession, raw_key: str | None) -> ApiKeyRecord:
    if not raw_key:
        raise HTTPException(401, "Missing API key")
    key_hash = _hash_key(raw_key)
    # v3.10.10: also exclude soft-deleted keys. ``delete_key`` sets both
    # ``enabled=False`` and ``deleted_at``; filtering ``deleted_at IS NULL``
    # is defence-in-depth so a key left ``enabled`` but tombstoned (e.g. a
    # row resurrected by a cluster-sync merge) still cannot authenticate.
    result = await db.execute(
        select(ApiKey).where(
            ApiKey.key_hash == key_hash,
            ApiKey.enabled.is_(True),
            ApiKey.deleted_at.is_(None),
        )
    )
    key = result.scalar_one_or_none()
    if not key:
        raise HTTPException(401, "Invalid or disabled API key")

    budget_status = await check_key_budget(db, key)

    # Both RPM limits share one sliding window. Apply the tighter limit once.
    tier = get_tier(getattr(key, "rate_limit_tier", None))
    if tier and tier.burst is not None:
        _rl_state.reserve_burst(key.id, tier.burst)

    rpm = key.rate_limit_rpm
    if tier and tier.rpm is not None:
        rpm = tier.rpm if rpm is None else min(tier.rpm, rpm)
    if rpm is not None:
        _check_rate_limit(key.id, rpm)

    if tier and tier.rpd is not None:
        _check_rpd(key.id, tier.rpd)

    # Commit the request counter and any budget resets before dispatch.
    await db.execute(
        update(ApiKey)
        .where(ApiKey.id == key.id)
        .values(total_requests=ApiKey.total_requests + 1, last_used_at=func.now())
        .execution_options(proxy_write_operation="key_usage")
    )
    await db.commit()

    # v5.0.0 — compliance policy columns may be persisted as JSON arrays
    # or text; coerce to a List[str] / None at this boundary so callers
    # don't need to re-parse.
    def _coerce_str_list(raw):
        if raw is None:
            return None
        if isinstance(raw, list):
            return [str(x) for x in raw if x]
        if isinstance(raw, str):
            import json as _json

            try:
                v = _json.loads(raw)
                return [str(x) for x in v if x] if isinstance(v, list) else None
            except Exception:
                return None
        return None

    return ApiKeyRecord(
        id=key.id,
        name=key.name,
        key_type=key.key_type,
        semantic_cache_enabled=bool(key.semantic_cache_enabled),
        budget_status=budget_status,
        rate_limit_tier=getattr(key, "rate_limit_tier", None),
        blocked_companies=_coerce_str_list(getattr(key, "blocked_companies", None)),
        allowed_paths=_coerce_str_list(getattr(key, "allowed_paths", None)),
        debug_echo_enabled=bool(getattr(key, "debug_echo_enabled", False)),
        default_refuse_tolerance=getattr(key, "default_refuse_tolerance", None),
        refusal_retry_enabled=bool(getattr(key, "refusal_retry_enabled", False)),
        refusal_retry_streaming_heartbeat=bool(
            getattr(key, "refusal_retry_streaming_heartbeat", False),
        ),
        # _coerce_str_list preserves the None-vs-[] distinction the policy
        # relies on: None → allow-all, [] → deny-all.
        mcp_tools_allow=_coerce_str_list(getattr(key, "mcp_tools_allow", None)),
        mcp_tools_deny=_coerce_str_list(getattr(key, "mcp_tools_deny", None)),
        mcp_schema_token_budget=getattr(key, "mcp_schema_token_budget", None),
    )


# ── v3.0.8 (item 5): single Depends() for x-api-key OR Bearer auth ─────────


def presented_api_key(x_api_key: str | None, authorization: str | None) -> str | None:
    """Resolve the same caller identity for route policy and endpoint authentication."""
    bearer = None
    if authorization and authorization.lower().startswith("bearer "):
        bearer = authorization[7:].strip() or None
    if x_api_key and bearer and x_api_key != bearer:
        raise HTTPException(400, "Conflicting API key headers")
    return x_api_key or bearer


async def get_api_key_record(
    x_api_key: str | None = None,
    authorization: str | None = None,
    db: AsyncSession | None = None,
) -> ApiKeyRecord:
    """FastAPI dependency that accepts an api key from either the
    ``x-api-key`` header or an ``Authorization: Bearer`` header, then
    delegates to ``verify_api_key`` for hash-check + budget + rate
    limits. Replaces the 5+ duplicated extraction blocks in
    ``app/api/runs.py``.

    Use as:
        from fastapi import Depends, Header
        from app.auth.keys import resolve_api_key_dep

        @router.post("/some-path")
        async def handler(key: ApiKeyRecord = Depends(resolve_api_key_dep), ...):
            ...
    """
    raw_key = presented_api_key(x_api_key, authorization)
    if not raw_key:
        raise HTTPException(401, "Missing API key")
    return await verify_api_key(db, raw_key)


def resolve_api_key_dep():
    """Dependency factory — returns a closure FastAPI will resolve via
    its dependency-injection (Header for the two header names, Depends
    for the db session). Wrapping in a factory keeps the import-time
    surface light (no FastAPI types pulled in until first use)."""
    from fastapi import Depends, Header

    from app.models.database import get_db

    async def _resolver(
        x_api_key: str | None = Header(None, alias="x-api-key"),
        authorization: str | None = Header(None, alias="authorization"),
        db: AsyncSession = Depends(get_db),
    ) -> ApiKeyRecord:
        return await get_api_key_record(
            x_api_key=x_api_key,
            authorization=authorization,
            db=db,
        )

    return _resolver
