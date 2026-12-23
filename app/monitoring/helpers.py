"""Shared post-request outcome recorder.

Centralises the record_success/record_failure + estimate_cost + record_request
pattern that appears in every streaming and non-streaming handler.
"""

import json
import random
import re
import time
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.budget.tracker import record_cost
from app.config import settings
from app.models.db import Provider
from app.monitoring.activity import log_event
from app.monitoring.metrics import record_request
from app.monitoring.pricing import estimate_cost as estimate_cost
from app.monitoring.pricing import estimate_cost_split
from app.observability.prometheus import observe_cache_tokens, observe_request, observe_ttft
from app.routing.circuit_breaker import (
    classify_error,
    clear_auth_failure,
    is_auth_error,
    is_billing_error,
    record_auth_failure,
    record_failure,
    record_success,
)
from app.routing.hedging import record_ttft_sample

# v3.0.50: provider_types whose calls consume a flat-rate subscription
# quota rather than per-call billing. estimate_cost() returns the
# litellm-rate value for these calls (document client was reading
# $7/hr inflated from cross-family-substituted gpt-4o → codex-oauth
# routes that cost the operator $0 in real money). Surface the litellm
# rate as ``quota_usd`` for visibility but record ``cost_usd=0`` so
# spending-cap enforcement and per-key totals stay accurate.
SUBSCRIPTION_TIER_PROVIDER_TYPES = frozenset(
    {
        "ChatGPT-oauth-plan",  # operator's flat-rate ChatGPT Plus / Codex CLI
        "claude-oauth",  # Anthropic Pro Max OAuth
        "anthropic-oauth",  # legacy alias if ever introduced
        # v3.2.10: grok-web (operator's grok.com Lite/Premium subscription).
        # Cost-class is subscription — no per-call billing — so traffic to
        # grok-web should record cost=$0 to total_cost_usd and quota_usd
        # gets the rated estimate for visibility. Pre-v3.2.10 grok-web was
        # missing here, but it didn't matter because the dispatcher also
        # missed record_outcome entirely (separate v3.2.10 fix).
        "grok-web",
        # v4.4.31: cursor-oauth (operator's Cursor Pro/Business subscription).
        # Calls route through the Cursor-To-OpenAI sidecar at
        # ``llm-proxy2-cursor-bridge``; the upstream cost lives in Cursor's
        # flat-rate plan, so we record $0 against the api_key total and
        # surface the rated estimate as ``quota_usd``.
        "cursor-oauth",
    }
)


def is_subscription_provider(provider) -> bool:
    """True when the provider's EFFECTIVE cost_class is "subscription".

    Explicit ``cost_class`` wins; NULL derives from provider_type via
    SUBSCRIPTION_TIER_PROVIDER_TYPES. Mirrors routing/lmrh/snapshot.py.
    """
    cc = getattr(provider, "cost_class", None)
    if cc is not None:
        return cc == "subscription"
    return getattr(provider, "provider_type", None) in SUBSCRIPTION_TIER_PROVIDER_TYPES


# v2.8.4: redact known secret patterns in case they leak into logged bodies.
# Anyone providing an api_key in the request body, or a system prompt with a
# leaked token, gets it scrubbed before persisting.
_SECRET_PATTERNS = [
    # Anthropic
    (re.compile(r"sk-ant-(?:api|oat|ort)\d*-[\w-]+", re.I), "sk-ant-***REDACTED***"),
    # OpenAI family incl. sk-proj- / sk-svcacct- / OpenRouter sk-or-v1- — v5.22.43
    # broadened: the old `sk-[A-Za-z0-9]{20,}` broke on the first hyphen of
    # sk-proj-/sk-or-v1- and never matched them. Allow _ and - after sk-.
    (re.compile(r"sk-[A-Za-z0-9_-]{16,}", re.I), "sk-***REDACTED***"),
    # Google API key + Google OAuth access token
    (re.compile(r"AIza[A-Za-z0-9_-]{35}"), "AIza***REDACTED***"),
    (re.compile(r"ya29\.[A-Za-z0-9._-]+"), "ya29.***REDACTED***"),
    # AWS access key id
    (re.compile(r"AKIA[0-9A-Z]{16}"), "AKIA***REDACTED***"),
    # Groq / xAI / HuggingFace / GitHub / this proxy's own caller keys
    (re.compile(r"gsk_[A-Za-z0-9]{20,}"), "gsk_***REDACTED***"),
    (re.compile(r"xai-[A-Za-z0-9]{20,}"), "xai-***REDACTED***"),
    (re.compile(r"hf_[A-Za-z0-9]{20,}"), "hf_***REDACTED***"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), "gh_***REDACTED***"),
    (re.compile(r"llmp-[A-Za-z0-9_-]{20,}"), "llmp-***REDACTED***"),
    # Generic JWT (bearer tokens, id_tokens)
    (re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+"), "eyJ***REDACTED***"),
    # JSON "key": "value" for any sensitive-looking key (defence-in-depth; the
    # structural pass below is the primary defence for structured bodies)
    (
        re.compile(
            r'"(?i:authorization|api[_-]?key|access[_-]?token|refresh[_-]?token|'
            r'client[_-]?secret|password|secret|token|cookie)"\s*:\s*"[^"]*"'
        ),
        '"***REDACTED***": "***REDACTED***"',
    ),
    # Raw header form: redact the VALUE, not just the scheme word (the old
    # pattern left `Bearer <token>` intact).
    (re.compile(r"(?im)^(authorization|x-api-key)\s*:\s*.+$"), r"\1: ***REDACTED***"),
]

# Keys whose VALUE is a secret, matched structurally before serialization.
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(authorization|api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"client[_-]?secret|password|secret|token|cookie|credential|set-cookie)"
)


def _redact(text: str) -> str:
    for pat, repl in _SECRET_PATTERNS:
        text = pat.sub(repl, text)
    return text


def _redact_structure(obj: Any, _depth: int = 0) -> Any:
    """Walk a dict/list and null any value whose KEY names a secret. This is the
    primary defence for structured bodies: the lexical pass over json.dumps text
    could never redact ``{"Authorization": "Bearer ya29..."}`` because the key is
    quoted, so ``\\s*:\\s*`` never matched after the closing quote. Bounded depth
    so a pathological body cannot blow the stack."""
    if _depth > 25:
        return obj
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(k, str) and _SENSITIVE_KEY_RE.search(k):
                out[k] = "***REDACTED***"
            else:
                out[k] = _redact_structure(v, _depth + 1)
        return out
    if isinstance(obj, list):
        return [_redact_structure(v, _depth + 1) for v in obj]
    return obj


def _serialize_body(body: Any, max_chars: int) -> str | None:
    """Compact-JSON serialize + redact + truncate. Returns None on failure."""
    if body is None:
        return None
    try:
        if isinstance(body, (dict, list)):
            text = json.dumps(_redact_structure(body), ensure_ascii=False, default=str)
        else:
            text = str(body)
    except Exception:
        return None
    text = _redact(text)
    if len(text) > max_chars:
        text = text[: max_chars - 20] + "…[TRUNCATED]"
    return text


def _extract_preview(body: Any, max_chars: int = 240) -> str | None:
    """Redacting wrapper (v5.22.43). The preview path is default-on
    (``activity_log_capture_previews`` defaults True) and previously stored the
    extracted text verbatim — so a secret a caller pasted into a user message
    landed un-redacted in activity_log. Scrub the extracted text before storing."""
    raw = _extract_preview_raw(body, max_chars)
    return _redact(raw) if isinstance(raw, str) else raw


def _extract_preview_raw(body: Any, max_chars: int = 240) -> str | None:
    """v3.0.34: extract a short text preview from a request/response body
    BEFORE truncation. Frontend was falling through to raw JSON when the
    serialized body exceeded the truncation cap (50k default) — JSON.parse
    on a `…[TRUNCATED]` string throws. Storing the preview separately
    sidesteps that whole class of issue.

    For Anthropic-shape requests: last user message text (or tool_result
    summary). For Anthropic responses: content[].text. For OpenAI: choices
    [0].message.content. Falls back to a system-prompt snippet, then to the
    repr of a small body."""
    if body is None:
        return None
    try:
        d = body if isinstance(body, dict) else None
        if d is None:
            return str(body)[:max_chars]
        # Anthropic / OpenAI request: walk messages backward for last user content
        msgs = d.get("messages")
        if isinstance(msgs, list) and msgs:
            for m in reversed(msgs):
                if not isinstance(m, dict) or m.get("role") != "user":
                    continue
                c = m.get("content")
                if isinstance(c, str) and c.strip():
                    return c[:max_chars]
                if isinstance(c, list):
                    parts = []
                    for blk in c:
                        if not isinstance(blk, dict):
                            continue
                        t = blk.get("type")
                        if t == "text" and isinstance(blk.get("text"), str):
                            parts.append(blk["text"])
                        elif t == "tool_result":
                            tc = blk.get("content")
                            if isinstance(tc, str):
                                parts.append(f"[tool_result] {tc}")
                            elif isinstance(tc, list):
                                inner = " ".join(
                                    b.get("text", "")
                                    for b in tc
                                    if isinstance(b, dict) and b.get("type") == "text"
                                )
                                if inner:
                                    parts.append(f"[tool_result] {inner}")
                    txt = " ".join(p for p in parts if p).strip()
                    if txt:
                        return txt[:max_chars]
        # Anthropic-shape response: content[]
        cont = d.get("content")
        if isinstance(cont, list) and cont:
            txt = " ".join(
                b.get("text", "") for b in cont if isinstance(b, dict) and b.get("type") == "text"
            ).strip()
            if txt:
                return txt[:max_chars]
        # OpenAI-shape response: choices[0].message.content
        ch = d.get("choices")
        if isinstance(ch, list) and ch:
            mc = (ch[0] or {}).get("message", {}).get("content")
            if isinstance(mc, str) and mc.strip():
                return mc[:max_chars]
        # Last-ditch: system prompt snippet (request side).
        sysp = d.get("system")
        if isinstance(sysp, str) and sysp.strip():
            return f"[system] {sysp[: max_chars - 9]}"
        if isinstance(sysp, list):
            txt = " ".join(
                b.get("text", "") for b in sysp if isinstance(b, dict) and b.get("type") == "text"
            ).strip()
            if txt:
                return f"[system] {txt[: max_chars - 9]}"
    except Exception:
        return None
    return None


def _attach_client_ip(meta: dict) -> None:
    """v3.7.13 R5 — mutate ``meta`` to add ``client_ip`` and (when
    different) ``client_ip_inside`` from the per-request contextvar.

    Pre-R5 this 12-line try/except was inlined into BOTH branches of
    ``record_outcome`` (success + error), so every change to the IP
    capture model (v3.6.2 add, v3.6.3 LAN-egress rewrite split) had
    to land twice. One place now.

    Defensive: never raises. Failure to read the contextvar means the
    activity-log row lacks IP fields but the rest of the event still
    lands — better than a 500 on the log path.
    """
    try:
        from app.observability.request_context import (
            get_client_ip,
            get_client_ip_inside,
            get_internal_source,
        )

        client_ip = get_client_ip()
        client_ip_inside = get_client_ip_inside()
        if client_ip:
            meta["client_ip"] = client_ip
        # Only emit inside-ip when it differs from public — avoids
        # doubling storage on rows where the rewrite was a no-op.
        if client_ip_inside and client_ip_inside != client_ip:
            meta["client_ip_inside"] = client_ip_inside
        # v3.7.15 — BUG-017: tag internally-generated traffic (e.g.
        # the AI rate limiter calling its own proxy) so review sweeps
        # can exclude it and avoid amplifying their own previous calls.
        internal_source = get_internal_source()
        if internal_source:
            meta["internal_source"] = internal_source
    except Exception:
        pass


def _build_event_meta_base(
    *,
    model: str,
    provider_name: str | None,
    api_key_prefix: str | None,
    key_record_id: str,
    is_subscription: bool,
    is_probe: bool,
    requested_model: str | None,
    had_lmrh_hint: bool,
    lmrh_hint_raw: str | None,
    lmrh_warnings: list[str] | None,
    # v5.0.0 — compliance enrichment (decision 9): when a substitution
    # fired, stamp the activity_log row so audit grep can find it without
    # JOINing compliance_events. Not a new column — lives in event_meta.
    compliance_substituted: bool = False,
    blocked_company: str | None = None,
    served_company: str | None = None,
) -> dict:
    """v3.7.13 R5 — build the branch-agnostic activity-log meta dict.

    Both the success and error branches of ``record_outcome`` need
    the same identifying fields (provider_name, api_key_prefix +
    api_key_id, served_model with prefix stripped, cost_class,
    client_ip pair) plus the same set of optional caller-hint fields
    (requested_model, had_lmrh_hint, lmrh_hint, lmrh_warnings, probe).

    Branches add their own fields on top of the base dict returned
    here. Anything that's structurally identical between success and
    failure events lives in this helper.
    """
    # v3.0.41: served_model is the BARE slug (litellm prefix stripped)
    # so client-side substitution-detection compares apples to apples.
    served_normalized = model.split("/", 1)[1] if "/" in model else model
    meta: dict = {
        "model": model,  # legacy — litellm-prefixed
        "served_model": served_normalized,  # v3.0.41: bare slug for fair compare
        "provider_name": provider_name,
        "api_key_prefix": api_key_prefix,  # v3.2.12: caller attribution
        "api_key_id": key_record_id,  # v3.6.2: full id for cross-table joins
        "cost_class": "subscription" if is_subscription else "per_call",
        # v3.9.16 (P3b) — which node served this request. Without this,
        # provider_metrics is cluster-aggregate-only (LWW-replicated)
        # and operators can't tell whether the load is balanced across
        # multiple gateways. Stored in event_meta (not a column) so
        # we don't need a schema migration; per-node rollups query via
        # `json_extract(event_meta, '$.node_id')`.
        "node_id": getattr(settings, "cluster_node_id", None) or "unknown",
    }
    _attach_client_ip(meta)
    # v4.4.23 — record verifiable per-event presence of the caller-memory
    # gating headers. The Prometheus counter (F-OBS-003, v4.4.15) gives
    # only in-process running totals; this puts the bool on each
    # activity_log row so historical events can be re-sampled. Two-key
    # convention: ``had_x_conversation_id`` (matches ``had_lmrh_hint``
    # naming above) + ``had_x_memory_tag``. Stamp only when True so
    # the schema stays lean — absent key implies False.
    try:
        from app.observability.request_context import (
            get_had_x_conversation_id,
            get_had_x_memory_tag,
        )

        if get_had_x_conversation_id():
            meta["had_x_conversation_id"] = True
        if get_had_x_memory_tag():
            meta["had_x_memory_tag"] = True
    except Exception:
        pass
    if requested_model:
        meta["requested_model"] = requested_model
    if had_lmrh_hint:
        meta["had_lmrh_hint"] = True
    if lmrh_hint_raw:
        meta["lmrh_hint"] = lmrh_hint_raw[:500]
    if lmrh_warnings:
        meta["lmrh_warnings"] = list(lmrh_warnings)
    if is_probe:
        meta["probe"] = True
    if compliance_substituted or blocked_company or served_company:
        meta["compliance"] = {
            "substituted": bool(compliance_substituted),
            "blocked_company": blocked_company,
            "served_company": served_company,
        }
    return meta


async def _emit_outcome_event(
    db: AsyncSession,
    *,
    is_probe: bool,
    severity: str,
    msg: str,
    meta: dict,
    provider_id: str,
    key_record_id: str,
) -> None:
    """v3.7.13 R5 — wrap the ``log_event`` call shared by both branches.

    Encapsulates the v3.3.4 event_type split (keepalive_probe vs
    llm_request) so the same gate doesn't have to live in two places.
    """
    await log_event(
        db,
        event_type="keepalive_probe" if is_probe else "llm_request",
        message=msg,
        severity=severity,
        provider_id=provider_id,
        api_key_id=key_record_id,
        metadata=meta,
    )


def _extract_tool_call_stats(response_body: Any) -> tuple[int, bool]:
    """v3.8.3 (#263) — count tool_use/tool_calls blocks in the response
    and verify each has a name + dict input (validated=True).

    Handles both response shapes the proxy emits:
    - Anthropic (`/v1/messages`): ``content`` list with
      ``{"type": "tool_use", "name": ..., "input": {...}}`` blocks.
    - OpenAI (`/v1/chat/completions`): ``choices[0].message.tool_calls``
      list with ``function.name`` + ``function.arguments`` (JSON string).

    Returns (count, validated). When response_body has no recognizable
    tool-call structure, returns (0, True) — no calls is trivially
    valid. ``validated=False`` means at least one call had a missing
    name or unparseable args.
    """
    if not isinstance(response_body, dict):
        return 0, True
    # Anthropic shape
    content = response_body.get("content")
    if isinstance(content, list):
        anth_calls = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]
        if anth_calls:
            count = len(anth_calls)
            valid = all(
                isinstance(b.get("name"), str)
                and bool(b.get("name"))
                and isinstance(b.get("input"), dict)
                for b in anth_calls
            )
            return count, valid
    # OpenAI shape
    choices = response_body.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        msg = first.get("message") if isinstance(first, dict) else None
        tcs = (msg or {}).get("tool_calls") if isinstance(msg, dict) else None
        if isinstance(tcs, list) and tcs:
            count = len(tcs)
            valid = True
            for tc in tcs:
                fn = tc.get("function") if isinstance(tc, dict) else None
                if not isinstance(fn, dict):
                    valid = False
                    continue
                if not isinstance(fn.get("name"), str) or not fn.get("name"):
                    valid = False
                    continue
                # arguments is a JSON string in OpenAI shape; must parse
                args = fn.get("arguments")
                if isinstance(args, str):
                    import json as _json

                    try:
                        parsed = _json.loads(args) if args else {}
                        if not isinstance(parsed, dict):
                            valid = False
                    except (ValueError, TypeError):
                        valid = False
                elif args is not None and not isinstance(args, dict):
                    valid = False
            return count, valid
    return 0, True


def _maybe_sample_4xx_body(metadata: dict, request_body: Any, error_class: str | None) -> dict:
    """v3.9.2 (#268) — probabilistic full request_body capture on
    bad_request rejections from upstream.

    Independent of ``activity_log_capture_bodies`` (which is OFF by
    default since the 2026-05-06 pool-exhaustion incident). This path
    only fires on ``error_class == "bad_request"`` so the hub team can
    debug payload-shape rejections (the #269 class of bug) without
    paying full-time storage cost.

    When sampled, writes ``request_body`` (capped at
    ``activity_log_max_body_chars``) and ``body_sampled=True`` to
    ``event_meta``. ``response_body`` is intentionally NOT captured —
    the upstream error text already lives in ``meta["error"]`` (truncated
    to 2000 chars), and the response is what triggered this code path,
    not the thing under investigation.
    """
    if error_class != "bad_request":
        return metadata
    rate = float(getattr(settings, "activity_log_body_sample_rate_4xx", 0.0) or 0.0)
    if rate <= 0.0:
        return metadata
    if rate < 1.0 and random.random() >= rate:
        return metadata
    if request_body is None:
        return metadata
    if "request_body" in metadata:
        # Already captured by activity_log_capture_bodies=True; just tag it.
        metadata["body_sampled"] = True
        return metadata
    cap = max(1000, int(getattr(settings, "activity_log_max_body_chars", 4000) or 4000))
    req = _serialize_body(request_body, cap)
    if req is None:
        return metadata
    metadata["request_body"] = req
    metadata["body_sampled"] = True
    return metadata


# v3.10.1 — activity-log severity taxonomy. Until now every failed
# request logged ``severity="warning"``, so a provider failing 100% of
# its requests and a routine rate-limit 429 were indistinguishable to
# alerting and to the AI provider supervisor's stats. (The v3.10.0
# translation bug ran ~3 weeks unalerted partly because of this.)
# Severity now reflects whether the failure is operator-actionable:
# ``rate_limit`` / ``timeout`` / ``network`` are expected transient
# noise → "warning"; everything else — auth, billing, bad_request,
# upstream_5xx, and unclassified ``unknown`` — is actionable → "error".
_WARNING_ERROR_CLASSES = frozenset({"rate_limit", "timeout", "network"})


def severity_for_error_class(error_class: str | None) -> str:
    """Map an ``error_class`` (see circuit_breaker.classify_error) to an
    activity-log severity. Expected/transient failure modes are
    ``warning``; operator-actionable ones are ``error``."""
    if error_class in _WARNING_ERROR_CLASSES:
        return "warning"
    return "error"


def _attach_bodies(metadata: dict, request_body: Any, response_body: Any) -> dict:
    """Attach captured request/response bodies + previews to metadata when enabled.

    v3.0.94: previews and full bodies are independently controlled now.
    The 2026-05-06 incident root-caused the pool exhaustion to full-body
    capture (50K-char-each rows blew up activity_log to 1 GB). Previews
    are short (240 chars each) — bounded cost — but operators still
    want to see the message-in / response-out text in the activity log.

    - ``activity_log_capture_previews`` (default True): extract a 240-
      char preview of the user message + the response text. Lightweight,
      ~500 bytes per row max. Powers the inline Activity Log display
      and the expanded "Metadata" section.
    - ``activity_log_capture_bodies`` (default False since v3.0.91):
      capture the full serialized request + response (capped to
      ``activity_log_max_body_chars``, default 4000). Heavyweight; only
      enable when actively wire-debugging. Was the cause of the
      2026-05-06 incident when set to 50000.
    """
    capture_previews = getattr(settings, "activity_log_capture_previews", True)
    capture_bodies = getattr(settings, "activity_log_capture_bodies", False)
    if not (capture_previews or capture_bodies):
        return metadata
    if capture_previews:
        # v3.0.34: extract previews FROM THE LIVE OBJECTS (pre-serialization),
        # so truncation can't break the preview's JSON parse. Frontend prefers
        # these when present and falls back to parsing the body otherwise.
        req_preview = _extract_preview(request_body)
        resp_preview = _extract_preview(response_body)
        if req_preview:
            metadata["request_preview"] = req_preview
        if resp_preview:
            metadata["response_preview"] = resp_preview
    if capture_bodies:
        cap = max(1000, int(getattr(settings, "activity_log_max_body_chars", 4000) or 4000))
        req = _serialize_body(request_body, cap)
        resp = _serialize_body(response_body, cap)
        if req is not None:
            metadata["request_body"] = req
        if resp is not None:
            metadata["response_body"] = resp
    return metadata


async def record_outcome(
    db: AsyncSession,
    provider_id: str,
    model: str,
    *,
    success: bool,
    in_tok: int = 0,
    out_tok: int = 0,
    t0: float = 0.0,
    key_record_id: str,
    error_str: str = "",
    ttft_ms: float = 0.0,
    endpoint: str = "messages",
    cache_creation: int = 0,
    cache_read: int = 0,
    request_body: Any = None,
    response_body: Any = None,
    provider_name: str | None = None,
    # v3.0.35: new self-serve diagnostic fields per ChatClient 2026-05-01 ask.
    # All optional + backwards-compat — older callers stay working.
    requested_model: str | None = None,
    had_lmrh_hint: bool = False,
    lmrh_warnings: list[str] | None = None,
    # v3.0.55: capture the raw LLM-Hint header value so post-hoc cost /
    # routing diagnostics don't have to guess at what the caller sent.
    # 2026-05-04 burn diagnosis hit a wall on this — the client's hint was
    # silently rerouting them off claude-oauth onto Vertex (economy-tier
    # mismatch) and we couldn't see the hint to confirm.
    lmrh_hint_raw: str | None = None,
    # v3.8.3 (#263): tool-call telemetry. Caller-side annotated:
    # "native"   — request had tools=[] and went through litellm native
    #              tool-protocol bridging (the response.tool_calls path).
    # "emulated" — request had tools=[] but the model lacked native
    #              support; proxy injected the tool prompt + parsed
    #              <tool_call> markers from the model response.
    # None       — request had no tools=[]. Field is omitted from meta
    #              so non-tool requests stay lean.
    # The success path computes tool_calls_emitted (count) + validated
    # (all calls have name + dict input) from response_body when this
    # is non-None.
    tool_call_format: str | None = None,
    # v5.0.0 — compliance enrichment (decision 9). When a substitution
    # fired for this request, propagate to the activity_log row's
    # event_meta.compliance dict so audit grep can find it without
    # JOINing compliance_events.
    compliance_substituted: bool = False,
    blocked_company: str | None = None,
    served_company: str | None = None,
) -> None:
    # v3.0.50: classify provider as subscription vs per-call so the client's
    # cost ticker (and api_keys.total_cost_usd) doesn't inflate from
    # cross-family substitutions that route to codex-oauth at $0 real cost.
    # v3.0.57: prefer the explicit Provider.cost_class column when set;
    # fall back to provider_type-based derivation for backward compat.
    try:
        provider_obj = await db.get(Provider, provider_id)
        provider_type = getattr(provider_obj, "provider_type", None) if provider_obj else None
        explicit_cost_class = getattr(provider_obj, "cost_class", None) if provider_obj else None
    except Exception:
        provider_type = None
        explicit_cost_class = None
    # v3.2.12: denormalize the caller's key prefix into event_meta so the
    # activity log is self-contained for grep + dashboard filtering.
    # Pre-v3.2.12 readers had to JOIN api_keys on api_key_id to know which
    # caller did the request. The proactive-monitoring sweep on 2026-05-09
    # mis-attributed traffic because of this gap. Probes use the magic
    # key_record_id "probe-keepalive" which has no row in api_keys; surface
    # that as a literal "probe-keepalive" prefix so probe events stay
    # filterable without a special case at every readsite.
    api_key_prefix: str | None = None
    if key_record_id == "probe-keepalive":
        api_key_prefix = "probe-keepalive"
    else:
        try:
            from app.models.db import ApiKey

            key_obj = await db.get(ApiKey, key_record_id)
            api_key_prefix = getattr(key_obj, "key_prefix", None) if key_obj else None
        except Exception:
            api_key_prefix = None
    if explicit_cost_class in ("subscription", "per_call"):
        is_subscription = explicit_cost_class == "subscription"
    else:
        is_subscription = provider_type in SUBSCRIPTION_TIER_PROVIDER_TYPES
    is_probe = key_record_id == "probe-keepalive"
    if success:
        latency_ms = (time.monotonic() - t0) * 1000
        # v3.4.0: get the per-direction split. Subscription providers
        # still record real cost as zero (their flat-rate quota covers
        # it) but we keep the rated split for quota_usd reporting.
        rated_in, rated_out = estimate_cost_split(model, in_tok, out_tok)
        rated_cost = rated_in + rated_out
        cost = 0.0 if is_subscription else rated_cost
        cost_in = 0.0 if is_subscription else rated_in
        cost_out = 0.0 if is_subscription else rated_out
        quota_usd = rated_cost if is_subscription else 0.0
        await record_success(provider_id)
        if not is_probe:
            from app.monitoring.keepalive import clear_usage_reset

            clear_usage_reset(provider_id)
        # v3.3.3: pass is_probe so synthetic outcomes don't pollute
        # provider_metrics aggregates that LMRHv2 reports back to
        # callers. Activity log + circuit breaker still record probes.
        # v3.4.0: pass cost_split so per-direction columns get the
        # accurate breakdown rather than the token-proportional
        # heuristic the v3.3.x fallback applies.
        await record_request(
            db,
            provider_id,
            True,
            in_tok,
            out_tok,
            latency_ms,
            cost,
            key_record_id,
            ttft_ms,
            is_probe=is_probe,
            cost_split=(cost_in, cost_out),
        )
        await record_cost(db, key_record_id, cost)
        observe_request(
            provider=provider_id,
            model=model,
            endpoint=endpoint,
            success=True,
            duration_sec=latency_ms / 1000.0,
            in_tokens=in_tok,
            out_tokens=out_tok,
            cost_usd=cost,
        )
        if ttft_ms > 0:
            observe_ttft(provider_id, model, ttft_ms / 1000.0)
            record_ttft_sample(provider_id, ttft_ms)
        if cache_creation or cache_read:
            observe_cache_tokens(provider_id, model, cache_creation, cache_read)
        # v2.7.8 BUG-002: a successful call clears any prior auth_failed flag —
        # whatever revoked the key is fixed (admin re-keyed, OAuth refreshed, etc.)
        clear_auth_failure(provider_id)
        # v2.8.5: human-friendly message — use provider_name when given.
        # Reads e.g. "Example-A · claude-sonnet-4-6" instead of just "claude-oauth".
        msg_prefix = "[probe] " if is_probe else ""
        msg = f"{msg_prefix}{provider_name} · {model}" if provider_name else f"{msg_prefix}{model}"
        # v3.7.13 R5 — branch-agnostic meta fields (provider/key
        # attribution, served_model, cost_class, client_ip pair,
        # optional caller-hint fields) come from a helper now.
        meta = _build_event_meta_base(
            model=model,
            provider_name=provider_name,
            api_key_prefix=api_key_prefix,
            key_record_id=key_record_id,
            is_subscription=is_subscription,
            is_probe=is_probe,
            requested_model=requested_model,
            had_lmrh_hint=had_lmrh_hint,
            lmrh_hint_raw=lmrh_hint_raw,
            lmrh_warnings=lmrh_warnings,
            compliance_substituted=compliance_substituted,
            blocked_company=blocked_company,
            served_company=served_company,
        )
        # Branch-specific: per-request volume + cost + latency
        meta["in_tok"] = in_tok
        meta["out_tok"] = out_tok
        meta["cost_usd"] = round(cost, 6)
        meta["latency_ms"] = round(latency_ms, 1)
        if is_subscription:
            # litellm-rate equivalent of the consumed subscription quota.
            # Useful for "what would this have cost on per-call billing"
            # reporting; not added to spending caps.
            meta["quota_usd"] = round(quota_usd, 6)
        # v3.0.71 — echo Anthropic prompt-cache token counts so cache
        # effectiveness is visible in the activity log (not just the
        # Prometheus histogram). Only emit when non-zero (most events
        # have zero — keeps event rows lean for non-cacheable workloads).
        if cache_creation:
            meta["cache_creation_input_tokens"] = int(cache_creation)
        if cache_read:
            meta["cache_read_input_tokens"] = int(cache_read)
        # v3.8.3 (#263) — tool-call telemetry. Only stamped when the
        # caller annotated the request as a tool-call (native or
        # emulated). count + validated derived from response_body so
        # we can audit per-(provider, model) success without a separate
        # probe.
        if tool_call_format is not None:
            tc_count, tc_valid = _extract_tool_call_stats(response_body)
            meta["tool_call_format"] = tool_call_format
            meta["tool_calls_emitted"] = tc_count
            meta["tool_call_validated"] = tc_valid
        meta = _attach_bodies(meta, request_body, response_body)
        await _emit_outcome_event(
            db,
            is_probe=is_probe,
            severity="info",
            msg=msg,
            meta=meta,
            provider_id=provider_id,
            key_record_id=key_record_id,
        )
    else:
        # v2.7.8 BUG-002: classify the error. Auth errors are PERMANENT
        # (admin must re-key) — record them in a separate map and open the
        # breaker for 24h so we stop re-trying the broken provider.
        # v5.3.9 — caller-side errors (the bot sent a malformed body
        # that the upstream correctly rejected — orphan tool_call_id,
        # string-expected, etc.) don't increment the CB. The upstream
        # isn't broken; the caller is. Audit row still written below
        # so the rate is visible, but the provider's CB stays healthy.
        from app.routing.circuit_breaker import is_caller_side_error

        _caller_side = is_caller_side_error(error_str)
        if is_auth_error(error_str):
            # v5.8.3 — keepalive-probe 401s no longer trip the persistent
            # auth-failure breaker on their own. Probes fire every ~60s,
            # so a transient cluster-wide refresh race (see
            # claude_oauth_flow:_refresh_locks) could send 1380 errors/24h
            # to record_auth_failure → auto_skip_until=+24h, even though
            # actual user requests would have failed over cleanly.
            # Real user traffic still trips the breaker; probes only
            # increment the regular failure counter so an outage stays
            # visible without misclassifying as "needs re-auth".
            if is_probe:
                await record_failure(provider_id, billing_error=False)
            else:
                await record_auth_failure(provider_id, error_str)
        elif _caller_side:
            # Skip CB increment — log via the activity row only.
            pass
        else:
            await record_failure(provider_id, billing_error=is_billing_error(error_str))
        # v3.3.3: same is_probe gate on the failure path so probe-only
        # rate-limit warnings don't drag down user-visible success_rate.
        await record_request(
            db,
            provider_id,
            False,
            0,
            0,
            0,
            0,
            key_record_id,
            is_probe=is_probe,
        )
        observe_request(
            provider=provider_id,
            model=model,
            endpoint=endpoint,
            success=False,
            duration_sec=0.0,
            in_tokens=0,
            out_tokens=0,
            cost_usd=0.0,
        )
        msg_prefix = "[probe] " if is_probe else ""
        msg = (
            f"{msg_prefix}{provider_name} · {model} — error"
            if provider_name
            else f"{msg_prefix}{model} — error"
        )
        # v3.7.13 R5 — same branch-agnostic meta as the success path.
        meta = _build_event_meta_base(
            model=model,
            provider_name=provider_name,
            api_key_prefix=api_key_prefix,
            key_record_id=key_record_id,
            is_subscription=is_subscription,
            is_probe=is_probe,
            requested_model=requested_model,
            had_lmrh_hint=had_lmrh_hint,
            lmrh_hint_raw=lmrh_hint_raw,
            lmrh_warnings=lmrh_warnings,
            compliance_substituted=compliance_substituted,
            blocked_company=blocked_company,
            served_company=served_company,
        )
        # Branch-specific: error blob + classified taxonomy
        # v3.0.75 — coarse error-class taxonomy for activity-log
        # filtering: auth / billing / rate_limit / timeout / network /
        # upstream_5xx / bad_request / unknown. Lets ops answer "are
        # timeout errors spiking?" without grepping the error blob.
        # v5.22.43 — upstream auth-error strings sometimes echo the request /
        # the offending credential; redact before persisting to event_meta.
        meta["error"] = _redact(error_str)[:2000] if error_str else None
        meta["error_class"] = classify_error(error_str or "")
        meta = _attach_bodies(meta, request_body, response_body)
        meta = _maybe_sample_4xx_body(meta, request_body, meta["error_class"])
        # v3.10.1 — severity derived from the error class (see
        # severity_for_error_class). Operator-actionable failures emit
        # ``error``; expected transient ones (rate-limit, timeout,
        # network) stay ``warning``.
        await _emit_outcome_event(
            db,
            is_probe=is_probe,
            severity=severity_for_error_class(meta["error_class"]),
            msg=msg,
            meta=meta,
            provider_id=provider_id,
            key_record_id=key_record_id,
        )
