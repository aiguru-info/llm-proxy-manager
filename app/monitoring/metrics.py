"""
Time-series metrics collection.
Buckets provider usage into 5-minute windows for history graphs.
Also tracks per-API-key cumulative stats.
"""

import logging
from datetime import datetime, timedelta
from functools import cache

from sqlalchemy import bindparam, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.budget.tracker import budget_increments
from app.models.db import ApiKey, ProviderMetric
from app.routing.circuit_breaker import get_all_states
from app.utils.timefmt import utc_iso

logger = logging.getLogger(__name__)

BUCKET_MINUTES = 5


def _bucket(dt: datetime | None = None) -> datetime:
    dt = dt or datetime.utcnow()
    return dt.replace(
        second=0, microsecond=0, minute=(dt.minute // BUCKET_MINUTES) * BUCKET_MINUTES
    )


def _next_average(average, count, sample):
    """Build a SQL expression using the row as it was before this update."""
    n = func.coalesce(count, 0)
    return (func.coalesce(average, 0.0) * n + sample) / (n + 1)


@cache
def _metric_update(fields: tuple[str, ...], has_ttft: bool):
    """Build each statement once. Only numeric samples and lookup values vary."""
    oldest = (
        select(ProviderMetric.id)
        .where(
            ProviderMetric.provider_id == bindparam("provider"),
            ProviderMetric.bucket_ts == bindparam("interval"),
        )
        .order_by(ProviderMetric.id)
        .limit(1)
        .scalar_subquery()
    )
    changed = {}
    for name in fields:
        column = getattr(ProviderMetric, name)
        changed[name] = func.coalesce(column, 0) + bindparam("add_" + name, type_=column.type)
    changed["avg_latency_ms"] = _next_average(
        ProviderMetric.avg_latency_ms, ProviderMetric.requests, bindparam("latency")
    )
    if has_ttft:
        changed["avg_ttft_ms"] = _next_average(
            ProviderMetric.avg_ttft_ms, ProviderMetric.ttft_requests, bindparam("ttft")
        )
    return (
        update(ProviderMetric)
        .where(ProviderMetric.id == oldest)
        .values(**changed, circuit_state=bindparam("state"))
        .returning(ProviderMetric)
        .execution_options(populate_existing=True, synchronize_session=False)
    )


async def record_request(
    db: AsyncSession,
    provider_id: str,
    success: bool,
    input_tokens: int,
    output_tokens: int,
    latency_ms: float,
    cost_usd: float,
    api_key_id: str | None = None,
    ttft_ms: float = 0.0,
    is_probe: bool = False,
    # v3.4.0: per-direction cost split. When passed as a tuple, the
    # bucket records input/output cost + tokens separately so LMRHv2
    # can report cost_per_1m_input_usd vs cost_per_1m_output_usd as
    # independent rates. None means "fall back to splitting cost_usd
    # 50/50" — preserves back-compat for callers that haven't been
    # updated to pass the split. record_outcome (the only first-class
    # caller) always passes the real split.
    cost_split: tuple[float, float] | None = None,
):
    # v3.3.3: synthetic keep-alive probes do not contribute to the
    # provider_metrics aggregates. Probe outcomes still hit activity_log
    # (via record_outcome's log_event call) and circuit_breaker
    # (via record_success/record_failure) — only the
    # requests/successes/failures counters and avg_latency rolling mean
    # skip probes. Reason: LMRHv2 callers query success_rate from these
    # buckets to decide where to route traffic; a 5-min synthetic
    # probe failing while user requests are succeeding shouldn't tank
    # the apparent success_rate. The 2026-05-09 audit found 11 of 13
    # warnings/day on grok-web were rate-limited probes — surfacing
    # them as a 93% success rate misled the LMRH metric vs the actual
    # ~100% user-traffic rate.
    if is_probe:
        return
    bucket = _bucket()
    cb_states = get_all_states()
    circuit_state = cb_states.get(provider_id, {}).get("state", "closed")

    # v3.4.0: derive per-direction cost split. When the caller passed
    # a real split (record_outcome does), use it. Else fall back to
    # the v3.3.x heuristic — split combined cost by token-share so
    # legacy callers still produce non-zero per-direction values for
    # readers that depend on them.
    if cost_split is not None:
        in_cost, out_cost = cost_split
    else:
        total_tok = max(input_tokens + output_tokens, 1)
        in_cost = cost_usd * (input_tokens / total_tok)
        out_cost = cost_usd * (output_tokens / total_tok)

    # SQLite serializes the update before checking for a matching row. If no
    # row exists, this transaction still owns the writer until the insert commits.
    # Older versions could insert duplicates. Keep adding to the oldest only.
    has_ttft = success and ttft_ms > 0
    increments = {
        "requests": 1,
        "successes": int(success),
        "failures": int(not success),
        "total_tokens": input_tokens + output_tokens,
        "total_cost_usd": cost_usd,
        "input_cost_usd": in_cost,
        "output_cost_usd": out_cost,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "ttft_requests": int(has_ttft),
    }
    args = {"add_" + name: value for name, value in increments.items()}
    args.update(provider=provider_id, interval=bucket, state=circuit_state, latency=latency_ms)
    if has_ttft:
        args["ttft"] = ttft_ms
    result = await db.execute(_metric_update(tuple(increments), has_ttft), args)
    if result.scalars().first() is None:
        db.add(
            ProviderMetric(
                provider_id=provider_id,
                bucket_ts=bucket,
                avg_latency_ms=latency_ms,
                avg_ttft_ms=ttft_ms if has_ttft else 0.0,
                circuit_state=circuit_state,
                **increments,
            )
        )

    # Persist lifetime and interval totals together. Activity logging is optional.
    if api_key_id and success:
        await db.execute(
            update(ApiKey)
            .where(ApiKey.id == api_key_id)
            .values(
                total_tokens=func.coalesce(ApiKey.total_tokens, 0) + input_tokens + output_tokens,
                total_cost_usd=func.coalesce(ApiKey.total_cost_usd, 0.0) + cost_usd,
                **budget_increments(cost_usd),
            )
        )

    await db.commit()


async def get_provider_history(
    db: AsyncSession,
    provider_id: str,
    hours: int = 24,
) -> list[dict]:
    since = datetime.utcnow() - timedelta(hours=hours)
    result = await db.execute(
        select(ProviderMetric)
        .where(
            ProviderMetric.provider_id == provider_id,
            ProviderMetric.bucket_ts >= since,
        )
        .order_by(ProviderMetric.bucket_ts)
    )
    rows = result.scalars().all()
    return [
        {
            "ts": utc_iso(r.bucket_ts),
            "requests": r.requests,
            "successes": r.successes,
            "failures": r.failures,
            "total_tokens": r.total_tokens,
            "total_cost_usd": r.total_cost_usd,
            "avg_latency_ms": r.avg_latency_ms,
            "avg_ttft_ms": r.avg_ttft_ms,
            "circuit_state": r.circuit_state,
        }
        for r in rows
    ]


async def get_provider_rolling_windows(db: AsyncSession) -> list[dict]:
    """v3.0.39: per-provider request volume + success rate across four
    rolling windows (1h, 24h, 7d, 30d) in a single query.

    Operator ask 2026-05-01: provider list should show
    'total requests last 1h/24h/7d/30d' + '% successful' for each window.

    The provider_metrics table has 5-minute buckets; we sum requests +
    successes per provider, conditionally on each window cutoff in a
    single SQL pass. Cheap because the same indexed scan covers all four
    sums.
    """
    from sqlalchemy import case

    from app.models.db import Provider

    now = datetime.utcnow()
    cutoff_1h = now - timedelta(hours=1)
    cutoff_24h = now - timedelta(hours=24)
    cutoff_7d = now - timedelta(days=7)
    cutoff_30d = now - timedelta(days=30)

    def _sum_in(field, cutoff):
        return func.sum(case((ProviderMetric.bucket_ts >= cutoff, field), else_=0))

    result = await db.execute(
        select(
            ProviderMetric.provider_id,
            _sum_in(ProviderMetric.requests, cutoff_1h).label("req_1h"),
            _sum_in(ProviderMetric.successes, cutoff_1h).label("succ_1h"),
            _sum_in(ProviderMetric.requests, cutoff_24h).label("req_24h"),
            _sum_in(ProviderMetric.successes, cutoff_24h).label("succ_24h"),
            _sum_in(ProviderMetric.requests, cutoff_7d).label("req_7d"),
            _sum_in(ProviderMetric.successes, cutoff_7d).label("succ_7d"),
            _sum_in(ProviderMetric.requests, cutoff_30d).label("req_30d"),
            _sum_in(ProviderMetric.successes, cutoff_30d).label("succ_30d"),
        )
        .where(ProviderMetric.bucket_ts >= cutoff_30d)  # outermost filter for index efficiency
        .group_by(ProviderMetric.provider_id)
    )
    rows = result.all()
    name_result = await db.execute(select(Provider.id, Provider.name))
    name_map = {pid: pname for pid, pname in name_result.all()}

    def _pct(succ, req):
        return round((succ or 0) / max(req or 1, 1) * 100, 1) if req else None

    return [
        {
            "provider_id": r.provider_id,
            "provider_name": name_map.get(r.provider_id, r.provider_id),
            "windows": {
                "1h": {
                    "requests": int(r.req_1h or 0),
                    "successes": int(r.succ_1h or 0),
                    "success_pct": _pct(r.succ_1h, r.req_1h),
                },
                "24h": {
                    "requests": int(r.req_24h or 0),
                    "successes": int(r.succ_24h or 0),
                    "success_pct": _pct(r.succ_24h, r.req_24h),
                },
                "7d": {
                    "requests": int(r.req_7d or 0),
                    "successes": int(r.succ_7d or 0),
                    "success_pct": _pct(r.succ_7d, r.req_7d),
                },
                "30d": {
                    "requests": int(r.req_30d or 0),
                    "successes": int(r.succ_30d or 0),
                    "success_pct": _pct(r.succ_30d, r.req_30d),
                },
            },
        }
        for r in rows
    ]


def _weighted_stats(average, samples):
    """Combine bucket means using only requests with recorded measurements."""
    count = func.sum(samples).filter(average.is_not(None), samples > 0)
    weighted = func.sum(average * samples).filter(samples > 0)
    return weighted / func.nullif(count, 0), count


async def get_all_provider_summary(db: AsyncSession, hours: int = 24) -> list[dict]:
    """Aggregate per-provider stats over the last N hours and join the live
    provider name. v2.9.0 fixes a missing-column AttributeError that crashed
    the endpoint (avg_ttft_ms was referenced but not selected) and returns
    the human-readable name so the UI doesn't show bare provider IDs."""
    from app.models.db import Provider

    latency, count = _weighted_stats(ProviderMetric.avg_latency_ms, ProviderMetric.requests)
    ttft, _ = _weighted_stats(ProviderMetric.avg_ttft_ms, ProviderMetric.ttft_requests)
    since = datetime.utcnow() - timedelta(hours=hours)
    result = await db.execute(
        select(
            ProviderMetric.provider_id,
            func.sum(ProviderMetric.requests).label("requests"),
            func.sum(ProviderMetric.successes).label("successes"),
            func.sum(ProviderMetric.failures).label("failures"),
            func.sum(ProviderMetric.total_tokens).label("total_tokens"),
            func.sum(ProviderMetric.total_cost_usd).label("total_cost_usd"),
            latency.label("avg_latency_ms"),
            count.label("latency_samples"),
            ttft.label("avg_ttft_ms"),
        )
        .where(ProviderMetric.bucket_ts >= since)
        .group_by(ProviderMetric.provider_id)
    )
    rows = result.all()
    cb_states = get_all_states()
    name_result = await db.execute(select(Provider.id, Provider.name))
    name_map = {pid: pname for pid, pname in name_result.all()}
    return [
        {
            "provider_id": r.provider_id,
            "provider_name": name_map.get(r.provider_id, r.provider_id),
            "requests": r.requests or 0,
            "successes": r.successes or 0,
            "failures": r.failures or 0,
            "success_rate": round((r.successes or 0) / max(r.requests or 1, 1) * 100, 1),
            "total_tokens": r.total_tokens or 0,
            "total_cost_usd": r.total_cost_usd or 0.0,
            "avg_latency_ms": round(r.avg_latency_ms or 0, 1),
            "latency_samples": r.latency_samples or 0,
            "avg_ttft_ms": round(r.avg_ttft_ms or 0, 1),
            "circuit_state": cb_states.get(r.provider_id, {}).get("state", "closed"),
        }
        for r in rows
    ]


async def prune_old_metrics(db: AsyncSession, keep_days: int = 90):
    cutoff = datetime.utcnow() - timedelta(days=keep_days)
    result = await db.execute(select(ProviderMetric).where(ProviderMetric.bucket_ts < cutoff))
    old = result.scalars().all()
    for row in old:
        await db.delete(row)
    await db.commit()
    return len(old)
