"""API key domain ORM models.

Split out from ``db.py`` in v4.4.11. Owns:

- ``ApiKey`` — the main API key row (auth surface for /v1/* calls).
- ``ApiKeyAiReview`` — the v3.7.10 proactive rate-limiter verdicts.
"""

import json
import secrets

from sqlalchemy import JSON, Boolean, Column, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.sql import func
from sqlalchemy.types import TypeDecorator

from app.models.db_base import Base


def decode_legacy_tool_allowlist(value):
    """Earlier integration keys stored an extra JSON encoding around a list.

    Decode exactly one layer. Leave other input intact so malformed peer
    data cannot turn into an unrestricted policy or clear an existing rule.
    """
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (ValueError, RecursionError):
            return value
        if isinstance(decoded, list) and all(isinstance(item, str) for item in decoded):
            return decoded
    return value


class _ToolAllowlist(TypeDecorator):
    """Read old integration rows without rewriting them or changing the schema."""

    impl = JSON
    cache_ok = True

    def process_result_value(self, value, dialect):
        return decode_legacy_tool_allowlist(value)


class ApiKey(Base):
    __tablename__ = "api_keys"

    id = Column(String, primary_key=True, default=lambda: secrets.token_hex(8))
    name = Column(String, nullable=False)
    key_hash = Column(String, nullable=False, unique=True)
    key_prefix = Column(String, nullable=False)  # first 8 chars for display
    encrypted_key = Column(
        String, nullable=True
    )  # Fernet-encrypted full key; NULL for legacy pre-encryption keys
    key_type = Column(
        String, default="standard"
    )  # standard|claude-code|admin|admin-readonly-catalog
    enabled = Column(Boolean, default=True)
    total_requests = Column(Integer, default=0)
    total_tokens = Column(Integer, default=0)
    total_cost_usd = Column(Float, default=0.0)
    spending_cap_usd = Column(Float, nullable=True)  # lifetime hard cap; None = unlimited
    rate_limit_rpm = Column(Integer, nullable=True)  # None = unlimited (explicit override)
    # Named tier (free/starter/pro/enterprise/unlimited); None uses custom rate_limit_rpm.
    rate_limit_tier = Column(String, nullable=True)
    semantic_cache_enabled = Column(Boolean, default=False)  # Wave 1 #3 opt-in
    # Wave 1 #5 — tiered budget caps (None = unlimited at that tier)
    daily_soft_cap_usd = Column(Float, nullable=True)  # warning only; X-Budget-Warning header
    daily_hard_cap_usd = Column(Float, nullable=True)  # 402 Payment Required
    hourly_cap_usd = Column(Float, nullable=True)  # burst control; 429
    # v3.9.13 (#267 follow-up) — per-key caller_memory retention. Operator
    # sets days; background sweeper tombstones CallerMemory rows whose
    # ``updated_at < now - caller_memory_ttl_days * 86400``. Null = no TTL
    # (rows persist until purged via /v1/memory or admin endpoint).
    # Operator opt-in per key — different teams have different retention
    # needs (hub wants room-archival-driven cleanup; tax wants year-long
    # carryover; the client wants per-document cycle). Default behavior
    # unchanged for keys that don't set this.
    caller_memory_ttl_days = Column(Integer, nullable=True)
    # v4.4.20 — per-row admin-edit timestamp (Unix float). Mirrors the
    # v3.0.11 ``Provider.last_user_edit_at`` pattern: background
    # mutations (cost-bucket bumps, last_used_at writes, etc.) do NOT
    # touch this field; only operator-initiated edits via the PATCH
    # endpoint do. The cluster-sync apply handler uses it as the LWW
    # gate so a background bump on one node can't revert a real
    # operator edit on another. Null = legacy row created before
    # v4.4.20; falls through to the legacy "last sync wins" merge
    # path. Same retro-compat shape ``Provider`` had during its v3.0.11
    # rollout.
    last_user_edit_at = Column(Float, nullable=True)
    # Self-resetting bucket counters (reset when bucket_ts differs from current)
    day_bucket_ts = Column(DateTime, nullable=True)
    day_cost_usd = Column(Float, default=0.0)
    hour_bucket_ts = Column(DateTime, nullable=True)
    hour_cost_usd = Column(Float, default=0.0)
    last_used_at = Column(DateTime)
    created_at = Column(DateTime, server_default=func.now())
    # v3.0.20: tombstone for soft-delete. Same shape as Provider.deleted_at —
    # without this, hard-DELETE on one node was reversed by the next cluster
    # sync push from a peer that still had the row, indistinguishable from
    # a fresh insert. Soft-delete + sync-aware merge fixes the resurrection.
    # Garbage collection of old tombstones is handled by the daily prune sweep.
    deleted_at = Column(DateTime, nullable=True)
    # v3.3.0 LMRHv2 polling-rate overrides. Null on either column means
    # use defaults (4/min providers, 60/min quotes per design doc §4.1).
    # Operators can set these for high-volume orchestrator keys that
    # need tighter polling, or zero them out to disable v2 access for
    # a specific tenant without touching the global flag.
    lmrh_polling_rpm = Column(Integer, nullable=True)
    lmrh_quotes_rpm = Column(Integer, nullable=True)
    # v5.0.0 — compliance policy (decision 1, 13, 21, 30, 31).
    # blocked_companies: per-key list[str] of company IDs that must be blocked
    # for this key. Unioned with the system-wide setting at request time. The
    # router pre-filter drops any provider whose owner_company is in this set
    # AND any model whose family lineage resolves to a banned company; the UA
    # detector 451s requests whose client User-Agent is a product of a banned
    # company.
    blocked_companies = Column(JSON, nullable=True)
    # v5.2.0 / Batch V2 — vendor-neutrality fine-grained policy.
    # allowed_companies: positive-allowlist counterpart to blocked_companies.
    # NULL = no allowlist (legacy behavior, all companies permitted unless
    # they appear in blocked_companies). When set, ONLY companies in this
    # list pass the filter; everything else is dropped + audited.
    # blocked/allowed work in tandem: a company in both is blocked
    # (deny wins). The system-wide setting unions per the same rules.
    allowed_companies = Column(JSON, nullable=True)
    # blocked_models / allowed_models: per-model fine-grained gates.
    # Each is list[str] where entries can be exact model names OR fnmatch
    # glob patterns ("claude-*", "gpt-4-*-turbo"). Matched against the
    # provider's default_model. NULL on either = no filter on that side.
    # Per-model rules apply ON TOP of company rules — a company allowed
    # broadly can still have specific models blocked.
    blocked_models = Column(JSON, nullable=True)
    allowed_models = Column(JSON, nullable=True)
    # allowed_paths: list[str] of normalized request paths the key is allowed
    # to call. NULL = unrestricted (legacy behavior). When set, the
    # allowed_paths middleware 403s anything that doesn't exact-match. Used to
    # lock production CLI-scoped keys to /v1/chat/completions + /v1/models +
    # /health and nothing else. Exact match only — no substring/prefix; globs
    # deferred to v5.1.
    allowed_paths = Column(JSON, nullable=True)
    # debug_echo_enabled: gates the sandbox /api/debug/echo-client endpoint.
    # Production keys should leave this False; sandbox/validation keys turn it
    # on so the hub team can echo back the proxy's view of UA + identity
    # headers without going through a real LLM call.
    debug_echo_enabled = Column(Boolean, default=False)
    # v5.7.1 — system_prompt_mcp_augmentation: opt-in nudge added to
    # body["system"] on non-streaming /v1/messages requests so the model
    # actively reaches for proxy-injected tools (Excel/PDF/DOCX readers,
    # fetch, MCP aggregator tools) instead of saying "I can't read X".
    # Default False; operator flips per key. Mirrors the same shape as
    # the existing per-key compliance policy fields.
    system_prompt_mcp_augmentation = Column(Boolean, default=False)
    # v5.7.4 — MCP per-key policy fields.
    # mcp_tools_allow: JSON list of fnmatch globs (e.g. ["read_*", "fetch_*"]).
    #   NULL = all tools allowed; [] = NO tools allowed (effectively disables MCP).
    # mcp_tools_deny: JSON list of fnmatch globs. Takes precedence over allow.
    #   NULL or [] = no denies.
    # mcp_schema_token_budget: INT. If the total tool-schema tokens for a
    #   list_tools response would exceed this, return 400 with
    #   X-Token-Budget-Exceeded header. NULL = unlimited. Default-set at
    #   30_000 by the admin UI; operator can tune.
    mcp_tools_allow = Column(_ToolAllowlist, nullable=True)
    mcp_tools_deny = Column(JSON, nullable=True)
    mcp_schema_token_budget = Column(Integer, nullable=True)
    # v5.20.0 — refusal-detection controls (per-API-key opt-in).
    # refusal_detection_enabled: master switch. When True, response-tail
    #   runs refusal_detection.detect_refusal over the response text and
    #   emits X-Refusal-Detected header + activity_log event on hit.
    # refusal_prompt_hardening: when True, augments body["system"] with
    #   REFUSAL_HARDENING_INSTRUCTION — telling the model to reply
    #   "REFUSED: <reason>" instead of substituting the task with
    #   adjacent content. Makes refusals machine-detectable.
    # refusal_retry_enabled: reserved for v5.20.1. When True, a detected
    #   refusal triggers a retry via a different provider. NOT wired in
    #   v5.20.0 — column is present so admin UI can pre-set it before
    #   the retry path lands.
    # All default False so existing keys see no behavior change.
    refusal_detection_enabled = Column(Boolean, default=False)
    refusal_prompt_hardening = Column(Boolean, default=False)
    refusal_retry_enabled = Column(Boolean, default=False)
    # v5.22.28 — declared at last. Both columns already existed in the live
    # databases with no ORM mapping, so the features that read them saw
    # nothing: messages.py used getattr(key_record, ..., None), which always
    # returned the default.
    #
    # Vocabulary is validated at the API boundary (strict/default/lenient);
    # stored as TEXT so an unknown value degrades to "no default" rather than
    # failing a request.
    default_refuse_tolerance = Column(String, nullable=True)
    refusal_retry_streaming_heartbeat = Column(Boolean, default=False)
    # v5.20.1 — how many alternate-provider attempts the cascade will
    # try before returning the original refusal. Defaults to 3 when
    # NULL; caller can set to 0 to disable retries even when
    # refusal_retry_enabled=True (useful for measurement mode).
    refusal_retry_max_attempts = Column(Integer, nullable=True)
    # v5.20.2 — self-edit permissions. JSON list of field names the
    # caller's AI can update via POST /api/integration/self-update
    # using this key's own credentials. NULL = self-edit disabled (the
    # caller must go through admin UI for any change). Example:
    #   ["mcp_tools_allow", "refusal_detection_enabled",
    #    "system_prompt_mcp_augmentation"]
    # Fields NEVER self-editable (regardless of what's in this list):
    #   spending_cap_usd, blocked_companies, enabled, key_type,
    #   self_edit_permissions itself (no privilege escalation), any
    #   compliance_ column, any oauth_ column. Enforced server-side
    #   at the endpoint — see app/integration/self_update.py::ALLOWED_FIELDS.
    self_edit_permissions = Column(JSON, nullable=True)
    # v5.22.47 — Daybreak Blue (OpenAI Trusted Access for Cyber) authorization.
    # NULL = not authorized (default for every key); "blue" = this key may
    # invoke the `daybreak`/`daybreak-blue` alias, which sets
    # access_programs.cyber=daybreak_blue on the approved Codex provider.
    # Deliberately per-key and off by default: the OpenAI approval is scoped
    # to the vetted account holder, so Daybreak is never fanned out to
    # arbitrary callers. Red is hard-blocked in code regardless of this value.
    # See app/providers/daybreak.py.
    daybreak_tier = Column(String, nullable=True)
    # v5.22.56 — per-key metered-provider guard. True (default) = key may
    # route to any provider. False = the router drops every provider whose
    # effective cost_class is not "subscription", so when the key's
    # unmetered providers are down the request degrades to a 503 instead of
    # failing over to a pay-per-call provider and spending money.
    metered_allowed = Column(Boolean, nullable=False, default=True, server_default="1")


class ApiKeyAiReview(Base):
    """v3.7.10 — operator-requested proactive rate limiter. A background
    worker scans recent activity for each api_key every 5 min, computes
    a stats summary, sends it to an LLM for classification, and writes
    a row here. Operator reviews via admin endpoints (suggest-only by
    default; ``ai_rate_limiter_auto_apply=True`` flips to auto-action).

    Verdict enum:
      - ``normal``     — healthy traffic pattern; no action
      - ``watch``      — slightly elevated; record but don't act
      - ``throttle``   — recommend lowering ``rate_limit_rpm`` to floor
      - ``block``      — recommend disabling the key entirely

    Suggested-action enum:
      - ``none``           — verdict is normal/watch; just log
      - ``throttle_rpm``   — lower rate_limit_rpm to throttle_floor
      - ``disable``        — set enabled=False (requires operator unblock)

    When ``applied_at`` is set, the suggestion was applied (manually or
    auto). ``prior_rate_limit_rpm`` lets us revert to the operator-set
    value when the throttle is lifted.
    """

    __tablename__ = "api_key_ai_review"
    id = Column(Integer, primary_key=True, autoincrement=True)
    api_key_id = Column(String, ForeignKey("api_keys.id"), nullable=False, index=True)
    captured_at = Column(DateTime, server_default=func.now(), index=True)
    llm_model = Column(String, nullable=True)  # which model was called for classification
    llm_verdict = Column(String, nullable=False)
    llm_reasoning = Column(Text, nullable=True)
    suggested_action = Column(String, nullable=False, default="none")
    stats_summary = Column(JSON, nullable=True)  # dict of input stats — for diagnostics
    # Lifecycle: applied / dismissed / reverted
    applied_at = Column(DateTime, nullable=True)
    applied_action = Column(String, nullable=True)
    prior_rate_limit_rpm = Column(Integer, nullable=True)  # for revert
    reverted_at = Column(DateTime, nullable=True)
    dismissed_at = Column(DateTime, nullable=True)
    # v3.7.12 — when verdict == "block_ip", the LLM names the
    # specific IP it thinks should be blocked. Stored here so the
    # ``apply`` endpoint knows which IP to insert into
    # ``blocked_ips`` and ``revert`` knows which one to remove.
    suggested_block_ip = Column(String, nullable=True)
