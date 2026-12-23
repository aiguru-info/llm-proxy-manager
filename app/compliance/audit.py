"""Audit trail writers + integrity hash (v5.0.0).

Three functions:

- ``emit_event`` — writes one ``ComplianceEvent`` row. Called from every
  compliance enforcement path (substitution, 451, 503, cache filter,
  memory filter, path-not-allowed, grandfathered-in-flight).
- ``emit_policy_change`` — writes one ``CompliancePolicyChange`` row.
  Called from settings_api.py + apikeys.py when an admin edits compliance
  policy. Stages the record in the same transaction as the policy edit.
- ``compute_daily_integrity_hash`` — writes one ``ComplianceAuditChain``
  row for a closed day. The hash chains forward (sha256 of prior day's
  hash + sorted event content). Run by the daily worker.

ULID generation: we use ``secrets.token_hex`` to keep this dependency-
light; the ULID-shape audit_id is for human readability + sort, not for
cryptographic ordering.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import String, cast, func, select

from app.config import settings
from app.models.db import (
    ComplianceAuditChain,
    ComplianceEvent,
    CompliancePolicyChange,
)


def generate_audit_id() -> str:
    """ULID-shape audit ID: ``comp_<10-char-time><6-char-rand>``.
    Not strictly ULID but sort-friendly + globally unique enough for
    audit purposes.
    """
    ts = int(datetime.utcnow().timestamp() * 1000)
    return f"comp_{ts:013x}{secrets.token_hex(6)}"


def generate_policy_change_id() -> str:
    """ULID-shape policy change ID: ``ppc_<14-char>``."""
    ts = int(datetime.utcnow().timestamp() * 1000)
    return f"ppc_{ts:013x}{secrets.token_hex(6)}"


async def emit_event(
    db,
    *,
    audit_id: str,
    api_key_id: str,
    event_type: str,
    reason_code: str,
    http_status: int,
    requested_model: str | None = None,
    served_model: str | None = None,
    served_provider_id: str | None = None,
    blocked_company: str | None = None,
    client_user_agent: str | None = None,
    matched_pattern: str | None = None,
    client_identity: dict[str, Any] | None = None,
    policy_active_since: datetime | None = None,
    commit: bool = False,
) -> ComplianceEvent:
    """Write one compliance_events row.

    Truncates ``client_user_agent`` to 200 chars (audit limit). Does NOT
    commit by default — the calling dispatch path commits its own
    transaction. Set ``commit=True`` for error paths that need an
    immediate flush (e.g. 451/503 raise before the request handler
    would commit).

    ``matched_pattern`` is the salient string for the event type:

      - ``client_product_refusal``  → UA pattern (e.g. ``claude-cli/``)
      - ``path_not_allowed`` (v5.0.13+)  → normalized rejected path
      - ``model_substitution``      → typically ``None`` (the
        requested/served model columns carry the diagnostic)

    Reading a single ``compliance_events`` row should let an operator
    reconstruct what got blocked without grepping the access log.
    """
    row = ComplianceEvent(
        audit_id=audit_id,
        api_key_id=api_key_id,
        event_type=event_type,
        requested_at=datetime.utcnow(),
        requested_model=requested_model,
        served_model=served_model,
        served_provider_id=served_provider_id,
        blocked_company=blocked_company,
        reason_code=reason_code,
        client_user_agent=(client_user_agent or "")[:200] if client_user_agent else None,
        http_status=http_status,
        matched_pattern=matched_pattern,
        client_identity=json.dumps(client_identity) if client_identity else None,
        policy_active_since=policy_active_since,
    )
    db.add(row)
    if commit:
        await db.commit()
    else:
        await db.flush()
    return row


def policy_history_order():
    """Order equal instants by insertion, regardless of their SQLite representation."""
    # Whole-second defaults omit .000000, while peer imports include it.
    # Keep nonzero fractions intact, including sub-millisecond differences.
    stamp = func.replace(cast(CompliancePolicyChange.changed_at, String), ".000000", "")
    return stamp.desc(), CompliancePolicyChange.id.desc()


_SYSTEM_POLICY_FIELDS = {"compliance_system_blocked_companies", "compliance_custom_companies"}
_KEY_POLICY_FIELDS = {
    "allowed_companies",
    "allowed_models",
    "allowed_paths",
    "blocked_companies",
    "blocked_models",
    "mcp_tools_allow",
    "mcp_tools_deny",
    "mcp_schema_token_budget",
}


async def last_key_policy_at(db, key_id: str) -> datetime | None:
    """Find the latest relevant change, including a policy being cleared.

    System scope also covers maintenance. Key scope includes unapplied
    suggestions. Check top-level policy fields and skip unknown records.
    Read in batches so a long history does not have to fit in memory.
    """
    change = CompliancePolicyChange
    rows = await db.stream(
        select(change.changed_at, change.scope, change.after_state)
        .where(
            (change.scope == "system")
            | (change.scope.in_(("per_key", "api_key")) & (change.target_id == key_id))
        )
        .order_by(*policy_history_order())
        .execution_options(yield_per=32)
    )
    try:
        async for changed_at, scope, state in rows:
            try:
                fields = json.loads(state)
            except (ValueError, TypeError, RecursionError):
                continue
            relevant = _SYSTEM_POLICY_FIELDS if scope == "system" else _KEY_POLICY_FIELDS
            if isinstance(fields, dict) and not relevant.isdisjoint(fields):
                return changed_at
        return None
    finally:
        await rows.close()


async def emit_policy_change(
    db,
    *,
    scope: str,
    target_id: str | None,
    before: dict[str, Any],
    after: dict[str, Any],
    reason: str,
    changed_by_user_id: str | None,
) -> str:
    """Stage the audit row. The caller commits it together with the edit.

    The normal sync runs after the local commit. At this point we have
    no evidence that a receiver has applied any of the changed fields.
    """
    pcid = generate_policy_change_id()
    row = CompliancePolicyChange(
        policy_change_id=pcid,
        changed_at=datetime.now(UTC).replace(tzinfo=None),
        changed_by_user_id=changed_by_user_id,
        scope=scope,
        target_id=target_id,
        before_state=json.dumps(before, default=str),
        after_state=json.dumps(after, default=str),
        reason=reason,
        applied_to_peers="[]",
        pending_peers=None,
        cluster_sync_status="unverified" if settings.cluster_enabled else "local_only",
    )
    db.add(row)
    await db.flush()
    return pcid


async def compute_daily_integrity_hash(db, day: date) -> str:
    """Compute + persist the integrity hash for one closed day.

    Idempotent — if a row for the day already exists, returns its hash.
    Run by the daily worker after midnight UTC for the prior day.

    Chain construction (decision 10):
      content_per_event = f"{id}|{audit_id}|{api_key_id}|{event_type}|{http_status}"
      chain_input = prior_day_chain_hash + "".join(sorted content_per_event by id)
      chain_hash = sha256(chain_input).hexdigest()
    """
    day_iso = day.isoformat()
    existing = await db.execute(
        select(ComplianceAuditChain).where(ComplianceAuditChain.day == day_iso)
    )
    existing_row = existing.scalar_one_or_none()
    if existing_row:
        return existing_row.chain_hash

    prior_day = day - timedelta(days=1)
    prior = await db.execute(
        select(ComplianceAuditChain).where(ComplianceAuditChain.day == prior_day.isoformat())
    )
    prior_row = prior.scalar_one_or_none()
    prior_hash = prior_row.chain_hash if prior_row else ""

    day_start = datetime.combine(day, datetime.min.time())
    day_end = day_start + timedelta(days=1)
    events = await db.execute(
        select(ComplianceEvent)
        .where(
            ComplianceEvent.created_at >= day_start,
            ComplianceEvent.created_at < day_end,
        )
        .order_by(ComplianceEvent.id)
    )
    rows = events.scalars().all()
    content = "".join(
        f"{r.id}|{r.audit_id}|{r.api_key_id}|{r.event_type}|{r.http_status}" for r in rows
    )
    chain_hash = hashlib.sha256((prior_hash + content).encode("utf-8")).hexdigest()

    chain_row = ComplianceAuditChain(
        day=day_iso,
        row_count=len(rows),
        prior_day_chain_hash=prior_hash or None,
        chain_hash=chain_hash,
        computed_at=datetime.utcnow(),
    )
    db.add(chain_row)
    await db.commit()
    return chain_hash


async def purge_expired_events(db, retention_days: int) -> int:
    """Delete compliance_events older than ``retention_days`` (decision 7,
    default 2555 = 7 years). Returns number of rows deleted.

    Daily-worker call. Policy changes + chain rows are retained
    indefinitely (tiny tables; the audit story benefits from the full
    history).
    """
    if retention_days <= 0:
        return 0
    cutoff = datetime.utcnow() - timedelta(days=retention_days)
    from sqlalchemy import delete

    result = await db.execute(delete(ComplianceEvent).where(ComplianceEvent.created_at < cutoff))
    await db.commit()
    return result.rowcount or 0


__all__ = [
    "generate_audit_id",
    "generate_policy_change_id",
    "emit_event",
    "emit_policy_change",
    "policy_history_order",
    "last_key_policy_at",
    "compute_daily_integrity_hash",
    "purge_expired_events",
]
