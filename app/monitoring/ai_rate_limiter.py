"""v3.7.10 — proactive AI rate limiter.

Operator request 2026-05-10 (Q5 of LMRHv2 design discussion):
> we need an ai built into the proxy that itself reviews this and
> proactively makes suggestions - so default to a loose rate limit
> but then that AI should analyze rates and the traffic it is using
> and if there's red flags; proactively slow that api key's usage
> or it's source ip.

An optional worker reads recent request measurements for each active
key. It sends aggregate counts and temporary source labels to the
configured reviewer. The address map is local to one model call.
Only a valid label from that call can identify a suggested IP block.

Defaults to **opt-in per node** (``ai_rate_limiter_enabled=False``)
and **suggest-only** (``ai_rate_limiter_auto_apply=False``). Operator
flips one node at a time to validate, then per-node enables auto-apply.

A block review owns only the action it actually applied. Automatic
reviews respect existing blocks and removals. An administrator can
explicitly apply a recommendation after a removal.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address

from app.utils.block_reviews import review_context
from app.utils.internal_messages import post_internal_messages

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_SEC = 300
WARMUP_DELAY_SEC = 90
DEFAULT_WINDOW_MIN = 30
_TASK: asyncio.Task | None = None


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    idx = max(0, min(len(s) - 1, int(len(s) * pct)))
    return s[idx]


def compute_stats(events: list[dict]) -> dict:
    """Compute local statistics. Only build_prompt selects what leaves the gateway."""
    out: dict = {
        "total_requests": len(events),
        "error_count": 0,
        "unique_ips": 0,
        "unique_models": 0,
        "req_rate_per_min": 0.0,
        "error_rate_pct": 0.0,
        "p50_input_tokens": None,
        "p95_input_tokens": None,
        "p50_output_tokens": None,
        "p95_output_tokens": None,
        "p50_latency_ms": None,
        "p95_latency_ms": None,
        "cost_class_dist": {},
        "prompt_size_variance_pct": None,
        "top_source_ips": {},  # v3.7.12 — {ip: count} top 5
    }
    if not events:
        return out
    ips: set = set()
    ip_counts: dict = {}  # v3.7.12 — for top_source_ips
    models: set = set()
    in_toks: list[float] = []
    out_toks: list[float] = []
    lats: list[float] = []
    cc_counts: dict = {}
    errors = 0
    for e in events:
        md = e.get("metadata", {}) or {}
        sev = e.get("severity") or ""
        if sev in ("error", "warning", "critical"):
            errors += 1
        ip = md.get("client_ip")
        if _valid_ip(ip):
            ips.add(ip)
            ip_counts[ip] = ip_counts.get(ip, 0) + 1
        m = md.get("model")
        if isinstance(m, str) and m:
            models.add(m)
        in_toks.append(_measurement(md.get("in_tok")) or 0)
        out_toks.append(_measurement(md.get("out_tok")) or 0)
        if (lat := _measurement(md.get("latency_ms"))) is not None:
            lats.append(lat)
        cc = md.get("cost_class")
        if cc not in ("subscription", "per_call"):
            cc = "unknown"
        cc_counts[cc] = cc_counts.get(cc, 0) + 1
    out["error_count"] = errors
    out["unique_ips"] = len(ips)
    out["unique_models"] = len(models)
    # v3.7.12 — top-5 source IPs by request count, sorted desc
    out["top_source_ips"] = dict(sorted(ip_counts.items(), key=lambda kv: kv[1], reverse=True)[:5])
    # Time-window for rate calc: span between first and last event
    try:
        timestamps = sorted([e.get("timestamp", "") for e in events if e.get("timestamp")])
        if len(timestamps) >= 2:
            t0 = datetime.fromisoformat(timestamps[0].replace("Z", "+00:00"))
            t1 = datetime.fromisoformat(timestamps[-1].replace("Z", "+00:00"))
            span_min = max((t1 - t0).total_seconds() / 60.0, 1.0)
            out["req_rate_per_min"] = round(len(events) / span_min, 2)
    except Exception:
        pass
    out["error_rate_pct"] = round(100 * errors / max(len(events), 1), 1)
    out["p50_input_tokens"] = _percentile(in_toks, 0.50)
    out["p95_input_tokens"] = _percentile(in_toks, 0.95)
    out["p50_output_tokens"] = _percentile(out_toks, 0.50)
    out["p95_output_tokens"] = _percentile(out_toks, 0.95)
    out["p50_latency_ms"] = _percentile(lats, 0.50)
    out["p95_latency_ms"] = _percentile(lats, 0.95)
    out["cost_class_dist"] = cc_counts
    # Prompt-size variance: coefficient of variation (std/mean × 100)
    # for input tokens. Sudden shifts often signal a misconfigured caller.
    if in_toks and len(in_toks) >= 5:
        mean = sum(in_toks) / len(in_toks)
        if mean > 0:
            var = sum((x - mean) ** 2 for x in in_toks) / len(in_toks)
            std = var**0.5
            out["prompt_size_variance_pct"] = round(100 * std / mean, 1)
    return out


def _valid_ip(value) -> bool:
    if not isinstance(value, str) or "%" in value:
        return False
    try:
        ip_address(value)
    except ValueError:
        return False
    return True


def _measurement(value) -> float | None:
    """Ignore non-numeric and out-of-range historical measurements."""
    if type(value) in (int, float) and 0 <= value <= 2**53:
        return float(value)
    return None


def build_prompt(stats: dict) -> tuple[str, dict[str, str]]:
    """Allow only counts and single-review source labels into model input."""
    counts = {}
    for field in ("total_requests", "error_count", "unique_ips", "unique_models"):
        value = stats.get(field)
        counts[field] = value if type(value) is int and 0 <= value <= 2000 else 0

    nonce = secrets.token_hex(8)
    sources = {}
    requests = {}
    for ip, count in (stats.get("top_source_ips") or {}).items():
        if not _valid_ip(ip) or type(count) is not int or not 0 < count <= 2000:
            continue
        label = f"source {len(sources) + 1}-{nonce}"
        sources[label] = ip
        requests[label] = count
        if len(sources) == 5:
            break
    summary = json.dumps({**counts, "sources": requests}, separators=(",", ":"))
    prompt = (
        "Assess request counts for one key. Use watch when evidence is uncertain. "
        "A high count alone does not establish abuse. "
        "Reply with a JSON object containing verdict and brief reasoning. "
        "Choose normal, watch, throttle, block or block_ip. "
        "For block_ip include a source field matching exactly one source label. "
        "Reserve block for clear key-wide abuse.\n" + summary
    )
    return prompt, sources


def _resolve_review(reply: dict, sources: dict[str, str]) -> dict:
    """Reject guessed addresses and labels from another request."""
    verdict = reply.get("verdict")
    if verdict not in ("normal", "watch", "throttle", "block", "block_ip"):
        verdict = "watch"
    ip = None
    if verdict == "block_ip":
        label = reply.get("source")
        if isinstance(label, str) and "ip" not in reply:
            ip = sources.get(label)
        if not ip:
            verdict = "watch"
    reason = reply.get("reasoning")
    if isinstance(reason, str):
        for label in sources:
            reason = reason.replace(label, label.split("-")[0])
    return {
        "verdict": verdict,
        "reasoning": reason[:2000] if isinstance(reason, str) else "",
        "ip": ip,
    }


def parse_llm_response(text: str) -> dict | None:
    """Extract the JSON verdict from the LLM response, tolerating
    markdown wrappers and chatty preambles."""
    if not text:
        return None
    # Try direct parse first
    try:
        d = json.loads(text)
        if isinstance(d, dict) and "verdict" in d:
            return d
    except Exception:
        pass
    # Try to find a JSON block via regex
    m = re.search(r"\{[^{}]*\"verdict\"[^{}]*\}", text)
    if m:
        try:
            d = json.loads(m.group(0))
            if isinstance(d, dict) and "verdict" in d:
                return d
        except Exception:
            pass
    return None


def _verdict_to_action(verdict: str) -> str:
    if verdict == "throttle":
        return "throttle_rpm"
    if verdict == "block":
        return "disable"
    if verdict == "block_ip":
        return "block_ip"
    return "none"


async def classify_with_llm(stats: dict) -> dict | None:
    """Call the proxy's own /v1/messages to classify. Returns dict with
    ``verdict`` + ``reasoning`` or None on failure."""
    try:
        from app.config import settings
    except Exception:
        return None
    api_key = getattr(settings, "ai_rate_limiter_internal_api_key", None)
    model = getattr(settings, "ai_rate_limiter_model", "claude-haiku-4-5-20251001")
    if not api_key:
        logger.info(
            "ai_rate_limiter.no_internal_api_key — set AI_RATE_LIMITER_INTERNAL_API_KEY "
            "to enable LLM classification"
        )
        return None
    prompt, sources = build_prompt(stats)
    try:
        resp = await post_internal_messages(
            timeout=30.0,
            json={
                "model": model,
                "max_tokens": 250,
                "messages": [{"role": "user", "content": prompt}],
            },
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
                # v3.7.15 — BUG-017: tag this request so its
                # activity-log row gets ``meta.internal_source =
                # "ai_rate_limiter"`` and the next review cycle
                # filters it out (no recursive amplification).
                "X-Internal-Source": "ai_rate_limiter",
            },
        )
        if resp.status_code != 200:
            logger.warning("ai_rate_limiter.llm_http_error status=%d", resp.status_code)
            return None
        body = resp.json()
        # Anthropic shape: content[0].text
        content = body.get("content") or []
        if not content:
            return None
        text = content[0].get("text", "") if isinstance(content[0], dict) else ""
        parsed = parse_llm_response(text)
        return _resolve_review(parsed, sources) if parsed else None
    except Exception as exc:
        logger.warning("ai_rate_limiter.llm_call_failed error_type=%s", type(exc).__name__)
        return None


async def _recent_stats(db, key_id: str, window_min: int) -> dict | None:
    """Select only the request measurements used here, never preview text."""
    from sqlalchemy import select

    from app.models.db import ActivityLog

    end = datetime.now(UTC)
    fields = ("client_ip", "model", "cost_class", "in_tok", "out_tok", "latency_ms")
    meta = ActivityLog.event_meta
    result = await db.execute(
        select(
            ActivityLog.created_at,
            ActivityLog.severity,
            *(meta[name].as_string().label(name) for name in fields),
        )
        .where(
            ActivityLog.api_key_id == key_id,
            ActivityLog.event_type == "llm_request",
            ActivityLog.created_at.between(end - timedelta(minutes=window_min), end),
            meta["internal_source"].as_string().is_(None),
        )
        .order_by(ActivityLog.created_at.desc(), ActivityLog.id.desc())
        .limit(2000)
    )
    events = [
        {
            "timestamp": row.created_at.isoformat(),
            "severity": row.severity,
            "metadata": {name: row[name] for name in fields},
        }
        for row in result.mappings()
    ]
    return compute_stats(events) if events else None


async def review_one_key(db, api_key, window_min: int = DEFAULT_WINDOW_MIN) -> dict | None:
    """Review one active key, then recheck eligibility after the model call."""
    from app.config import settings
    from app.models.db import ApiKey, ApiKeyAiReview

    if not api_key.enabled or api_key.deleted_at is not None:
        return None
    key_id = api_key.id
    stats = await _recent_stats(db, key_id, window_min)
    if not stats:
        return None
    # Return the read connection to the pool before waiting on the model.
    await db.commit()
    classification = await classify_with_llm(stats)
    if not classification:
        return None
    api_key = await db.get(ApiKey, key_id, populate_existing=True)
    if not api_key or not api_key.enabled or api_key.deleted_at is not None:
        return None
    verdict = classification["verdict"]
    suggested_block_ip = classification.get("ip") if verdict == "block_ip" else None
    if verdict == "block_ip" and suggested_block_ip not in stats["top_source_ips"]:
        verdict, suggested_block_ip = "watch", None
    # No label map or unrelated addresses belong in the review history.
    stats.pop("top_source_ips")
    suggested = _verdict_to_action(verdict)
    review = ApiKeyAiReview(
        api_key_id=api_key.id,
        llm_model=settings.ai_rate_limiter_model,
        captured_at=datetime.now(UTC),
        llm_verdict=verdict,
        llm_reasoning=classification.get("reasoning", "")[:2000],
        suggested_action=suggested,
        stats_summary=stats,
        suggested_block_ip=suggested_block_ip,
    )
    db.add(review)
    await db.flush()  # populate review.id
    applied = False
    if settings.ai_rate_limiter_auto_apply and suggested != "none":
        floor = int(settings.ai_rate_limiter_throttle_floor_rpm)
        applied = await _apply_suggestion(db, api_key, review, floor)
    await _commit_review(db, block_changed=applied and suggested == "block_ip")
    return {
        "review_id": review.id,
        "api_key_id": api_key.id,
        "api_key_name": api_key.name,
        "verdict": verdict,
        "suggested_action": suggested,
        "auto_applied": applied,
        "reasoning": classification.get("reasoning", "")[:200],
        "stats_total_requests": stats.get("total_requests"),
        "stats_error_rate_pct": stats.get("error_rate_pct"),
    }


def _utc_stamp(stamp: datetime) -> datetime:
    return stamp.astimezone(UTC).replace(tzinfo=None) if stamp.tzinfo else stamp


def operator_changes_block(block, reason: str | None) -> bool:
    """An explicit operator block takes precedence over a review, even without a reason."""
    return bool(
        block.deleted_at is not None
        or (reason and reason != block.reason)
        or (block.added_by or "").startswith("ai-rate-limiter (")
    )


def _review_owner(review) -> str:
    """Use the peer identity of the review, never its node-local integer ID."""
    identity = f"{review.api_key_id}:{_utc_stamp(review.captured_at).isoformat()}"
    reference = hashlib.sha256(identity.encode()).hexdigest()[:20]
    return f"ai-rate-limiter (action {reference})"


async def _commit_review(db, *, block_changed: bool) -> None:
    await db.commit()
    if block_changed:
        from app.middleware.ip_block import _clear_cache_for_tests

        _clear_cache_for_tests()


async def _apply_review_block(db, review, stamp: datetime, *, manual: bool) -> bool:
    """An existing live block belongs to its current owner. Claim only an available IP."""
    from sqlalchemy.dialects.sqlite import insert

    from app.models.db import BlockedIp

    if not review.suggested_block_ip or not review.captured_at:
        return False
    actor = _review_owner(review)
    ip = review.suggested_block_ip
    # Attempt the insert first. SQLite holds the write lock until commit,
    # so an administrator's retry sees the same removal it replaces.
    stmt = (
        insert(BlockedIp)
        .values(
            ip=ip,
            added_at=stamp,
            added_by=actor,
            reason="AI rate limiter",
            review_context=review_context(actor),
        )
        .on_conflict_do_nothing(index_elements=[BlockedIp.ip])
    )
    if (await db.execute(stmt)).rowcount == 1:
        return True
    if not manual:
        return False
    previous = await db.get(BlockedIp, ip, populate_existing=True)
    if not previous or not previous.deleted_at or _utc_stamp(previous.deleted_at) >= stamp:
        return False
    previous.review_context = review_context(actor, previous)
    previous.added_at = stamp
    previous.added_by = actor
    previous.reason = "AI rate limiter"
    previous.deleted_at = None
    return True


async def _revert_review_block(db, review) -> bool:
    """Remove only the original decision, leaving a removal for the other peer."""
    from sqlalchemy import update

    from app.models.db import BlockedIp

    if not review.suggested_block_ip or not review.captured_at or not review.applied_at:
        return False
    applied = _utc_stamp(review.applied_at)
    result = await db.execute(
        update(BlockedIp)
        .where(
            BlockedIp.ip == review.suggested_block_ip,
            BlockedIp.deleted_at.is_(None),
            BlockedIp.added_by == _review_owner(review),
            BlockedIp.review_context.is_not(None),
            BlockedIp.added_at == applied,
        )
        .values(deleted_at=max(applied, _utc_stamp(datetime.now(UTC))))
    )
    return result.rowcount == 1


async def _apply_suggestion(db, api_key, review, floor_rpm: int, *, manual=False) -> bool:
    """Record only a successful action. The caller commits before invalidating caches."""
    prior = api_key.rate_limit_rpm
    stamp = _utc_stamp(datetime.now(UTC))
    if review.suggested_action == "throttle_rpm":
        api_key.rate_limit_rpm = floor_rpm
    elif review.suggested_action == "disable":
        api_key.enabled = False
    elif review.suggested_action == "block_ip":
        if not await _apply_review_block(db, review, stamp, manual=manual):
            return False
    else:
        return False
    review.applied_at = stamp
    review.applied_action = review.suggested_action
    review.prior_rate_limit_rpm = prior
    return True


async def _scan_all_once() -> int:
    """Isolate each review so one failed commit cannot affect the next key."""
    from sqlalchemy import select

    from app.config import settings
    from app.models.database import AsyncSessionLocal
    from app.models.db import ApiKey

    reviewed = 0
    async with AsyncSessionLocal() as db:
        rs = await db.execute(
            select(ApiKey.id).where(ApiKey.enabled.is_(True), ApiKey.deleted_at.is_(None))
        )
        keys = rs.scalars().all()
    for key_id in keys:
        try:
            async with AsyncSessionLocal() as db:
                key = await db.get(ApiKey, key_id)
                if key is None:
                    continue
                window = int(settings.ai_rate_limiter_window_min)
                result = await review_one_key(db, key, window_min=window)
                if result:
                    reviewed += 1
                    logger.info("ai_rate_limiter.reviewed verdict=%s", result["verdict"])
        except Exception as exc:
            logger.warning("ai_rate_limiter.review_failed error_type=%s", type(exc).__name__)
    return reviewed


async def _scan_loop() -> None:
    from app.monitoring.worker_heartbeat import WorkerHeartbeat, register_expected_interval

    hb = WorkerHeartbeat(name="ai_rate_limiter")
    await asyncio.sleep(WARMUP_DELAY_SEC)
    while True:
        try:
            from app.config import settings

            if not getattr(settings, "ai_rate_limiter_enabled", False):
                await hb.tick(status="disabled", note="ai_rate_limiter_enabled=false")
                await asyncio.sleep(60)
                continue
            interval = int(getattr(settings, "ai_rate_limiter_interval_sec", DEFAULT_INTERVAL_SEC))
            register_expected_interval("ai_rate_limiter", interval)
            n = await _scan_all_once()
            if n:
                logger.info("ai_rate_limiter.swept reviewed=%d", n)
            await hb.tick(status="ok", note=f"reviewed={n}")
        except Exception as exc:
            logger.warning("ai_rate_limiter.sweep_failed error_type=%s", type(exc).__name__)
            await hb.tick(status="error", note=type(exc).__name__)
            interval = DEFAULT_INTERVAL_SEC
        await asyncio.sleep(interval)


def start() -> None:
    """Spawn the periodic AI rate-limiter loop. Idempotent. Worker
    silently no-ops when ``ai_rate_limiter_enabled=False`` so it's
    safe to always start from the FastAPI lifespan hook."""
    global _TASK
    if _TASK is not None and not _TASK.done():
        return
    _TASK = asyncio.create_task(_scan_loop(), name="ai-rate-limiter-loop")
    logger.info("ai_rate_limiter.started — opt-in via AI_RATE_LIMITER_ENABLED=true")
