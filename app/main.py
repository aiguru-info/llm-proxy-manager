"""
llm-proxy v2 — FastAPI application entry point.
"""

import json
import logging
import os
import time
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, HTTPException, Request
from fastapi import Request as _LmrhRequest
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from starlette.requests import ClientDisconnect as _ClientDisconnect

from app.__version__ import __version__
from app.api.admin_activity_purge import router as admin_activity_purge_router
from app.api.admin_ai_supervisor import router as admin_ai_supervisor_router
from app.api.admin_cluster_read import router as admin_cluster_read_router
from app.api.admin_compliance_epoch_purge import router as admin_compliance_epoch_purge_router

# v5.2.0 / Batch V1 — LLM-call emergency stop (separate from the
# v5.1.0 logging panic button; this one stops LLM dispatch, not log
# writes).
from app.api.admin_llm_emergency import router as admin_llm_emergency_router
from app.api.admin_logging import router as admin_logging_router
from app.api.admin_mcp_capability_suggestions import router as admin_mcp_capability_router
from app.api.admin_mcp_policy import router as admin_mcp_policy_router
from app.api.admin_mcp_summary import router as admin_mcp_summary_router
from app.api.admin_provider_oauth_accounts import router as admin_provider_oauth_accounts_router
from app.api.admin_requests_stream import router as admin_requests_stream_router
from app.api.ai_provider_supervisor import router as ai_provider_supervisor_router
from app.api.ai_rate_limiter import router as ai_rate_limiter_router
from app.api.airi import router as airi_router
from app.api.aliases import router as aliases_router
from app.api.anthropic_billing import router as anthropic_billing_router
from app.api.apikeys import router as apikeys_router
from app.api.audit import router as audit_router
from app.api.auth import router as auth_router
from app.api.auth_sso import router as auth_sso_router  # v5.22.9 — OIDC SSO
from app.api.blocked_ips import router as blocked_ips_router
from app.api.cluster import router as cluster_router
from app.api.codex_billing import router as codex_billing_router
from app.api.completions import router as completions_router

# v5.0.0 — compliance admin + user surfaces
from app.api.compliance import router as compliance_router

# v5.3.5 — cursor billing parity (Anthropic + Codex equivalent).
from app.api.cursor_billing import router as cursor_billing_router
from app.api.embeddings import router as embeddings_router
from app.api.integration import router as integration_router
from app.api.llm_models import router as llm_models_router
from app.api.lmrh import router as lmrh_router
from app.api.local_accelerators import router as local_accelerators_router
from app.api.memory_admin import router as memory_admin_router

# v3.9.12 — api-key-scoped memory CRUD (hub-team can purge memory on
# room archival without holding an admin session)
from app.api.memory_scoped import router as memory_scoped_router

# ── Routers ──────────────────────────────────────────────────────────────────
from app.api.messages import router as messages_router
from app.api.models import router as models_router
from app.api.monitoring import router as monitoring_router
from app.api.oauth_capture import router as oauth_capture_router
from app.api.provider_attention import router as provider_attention_router
from app.api.provider_capabilities import router as provider_capabilities_router

# v3.9.8 (P5 refactor) — providers.py split into 3 siblings to stay <1000 lines.
# Each owns its own APIRouter at the same /api/providers prefix; no path
# collisions because the endpoints don't overlap.
from app.api.provider_lifecycle import router as provider_lifecycle_router
from app.api.providers import router as providers_router
from app.api.providers_oauth import router as providers_oauth_router

# v4.4.14: 4th sibling for the read-side / stats endpoints
from app.api.providers_stats import router as providers_stats_router
from app.api.responses import router as responses_router
from app.api.runs import router as runs_router
from app.api.settings_api import router as settings_router
from app.api.tool_prober import router as tool_prober_router
from app.api.users import router as users_router
from app.auth.admin import ensure_default_admin
from app.cluster.manager import get_cluster_status as get_cluster_status
from app.cluster.manager import start_cluster
from app.config import settings
from app.models.database import AsyncSessionLocal, init_db
from app.models.db import Provider
from app.monitoring.notifications import alert_all_providers_down as alert_all_providers_down
from app.monitoring.notifications import alert_cluster_node_down
from app.monitoring.status import register_provider, start_monitor
from app.observability.infra_error_tap import install_infra_error_tap
from app.observability.openai_retry_tap import install_openai_retry_tap
from app.observability.otel import init_tracer
from app.observability.prometheus import (
    metrics_response,
    observe_circuit_breaker_state,
    set_service_info,
)
from app.routing.lmrh.parse import parse_hint as _lmrh_parse

logging.basicConfig(level=settings.log_level.upper())
logger = structlog.get_logger()


# v3.0.24 (#136): silence /health from uvicorn access logs. Docker healthcheck
# + cluster peer heartbeat hit /health every ~30s; logging each one buries the
# real signals. Apply as a filter on uvicorn.access (other status lines stay).
class _HealthAccessLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        # uvicorn access log format: '%(client_addr)s - "%(request_line)s" %(status_code)s'
        return " /health " not in msg and ' /health"' not in msg


logging.getLogger("uvicorn.access").addFilter(_HealthAccessLogFilter())

# v3.10.15 BUG-032 — tap ASGI + DB-pool error logs into a classified
# Prometheus counter (llm_proxy_infra_errors_total) so they are no
# longer invisible to observability.

install_infra_error_tap()
# v5.3.4 — tap openai-python's transparent-retry INFO line into a
# Prometheus counter + stop it from spamming stdout. Pre-tap, the
# openai-python http layer would absorb 14 retries during a 13-min
# burst (integration 2026-06-09 04:22-04:35 UTC) with no signal anywhere.

install_openai_retry_tap()

# v3.0.24 (#136): tone down litellm's INFO-level chatter (per-call
# "LiteLLM completion() model=..." lines). Errors / warnings still flow.
try:
    import litellm as _litellm

    _litellm.set_verbose = False
    logging.getLogger("LiteLLM").setLevel(logging.WARNING)
    # v3.0.30: silence the colored "Give Feedback / Get Help" print() spam
    # litellm emits on every exception. The official knob is
    # ``litellm.suppress_debug_info = True`` — guards both the colored
    # banner and the "If you need to debug this error" line. Both go
    # straight to stderr via print(), so the existing logger-level knob
    # didn't catch them. Discovered during the v3.0.30 log-mining audit:
    # 35 "Give Feedback" prints in 3h on the first gateway — exactly matching the 35
    # CB openings on the cohere-keepalive bug being fixed in this same
    # version. Belt-and-suspenders: even after the keepalive fix, real
    # upstream errors during normal traffic shouldn't decorate stderr.
    _litellm.suppress_debug_info = True
except Exception:
    pass


# v5.9.8 (#487) — suppress aiohttp "Unclosed client session" warnings.
# The asyncio resource warning fires when an aiohttp.ClientSession is
# GC'd without being closed — this happens inside litellm's provider
# clients when the CB on Grok-Web (and occasionally other providers)
# trips mid-call: the underlying aiohttp session loses its event-loop
# reference before __aexit__ runs. Not actionable from our side without
# patching litellm; the leaked session is one HTTPS connection-pool
# entry per CB trip, GC'd at the next sweep. The warning is pure log
# noise but it surfaces as ERROR (asyncio module default) which trips
# our own "ERROR" log-mining filters. Demote to DEBUG so the signal is
# preserved if anyone explicitly enables debug logging.
try:

    class _UnclosedSessionFilter(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            msg = str(record.getMessage())
            return not ("Unclosed client session" in msg or "Unclosed connector" in msg)

    logging.getLogger("asyncio").addFilter(_UnclosedSessionFilter())
except Exception:
    pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    # v5.22.15 — report cluster auth misconfiguration once, at boot, rather
    # than one failed sync at a time. An unset secret now disables cluster
    # auth entirely (fail closed), which is a state the operator must see.
    try:
        from app.cluster.auth import audit_cluster_auth_config

        for _problem in audit_cluster_auth_config():
            logger.error("cluster_auth.config %s", _problem)
    except Exception as _cluster_audit_exc:  # never block boot on the audit
        logger.warning("cluster_auth.config audit failed: %r", _cluster_audit_exc)

    # v5.22.43 — SECRET_KEY is the key-encryption key for stored API keys
    # (app/auth/key_encryption.py derives a Fernet key from it). Running on the
    # public placeholder means anyone with the DB file can decrypt every stored
    # key. Warn loudly at boot — not fatal, so a deploy that has not yet set the
    # env does not turn into an outage; rotation is an operator step.
    try:
        from app.config import settings as _settings

        if getattr(_settings, "secret_key", None) == "change-me-in-production":
            logger.error(
                "config.secret_key SECRET_KEY is the public placeholder "
                "'change-me-in-production'. Stored API keys are encrypted with a "
                "key derived from it, so this gives zero at-rest confidentiality. "
                "Set a random 32+ byte LLM_PROXY2_SECRET_KEY per node and rotate."
            )
    except Exception as _sk_exc:  # never block boot on the check
        logger.warning("config.secret_key audit failed: %r", _sk_exc)

    # Validate the optional shared-settings authority before database initialization.
    from app import shared_postgres_settings
    from app.models.database import engine

    shared_postgres_settings.initialize(engine.dialect.name)

    # DB init + default admin + runtime settings
    await init_db()
    # v5.21.6 — SIGUSR2 handler dumps the DB-pool trace to stdout logs.
    # Ships forensics access without needing admin login (which the
    # chronic pool-leak outage tends to break precisely when we most
    # need the trace). Send with: docker kill --signal=SIGUSR2 llm-proxy2
    try:
        from app.monitoring.pool_trace_signal import install_pool_trace_signal_handler

        install_pool_trace_signal_handler()
    except Exception as _sig_exc:
        logger.warning("pool_trace_signal install failed: %r", _sig_exc)
    async with AsyncSessionLocal() as db:
        await ensure_default_admin(db)
        from app import config_runtime

        await config_runtime.load(db)
        # v3.0.8: warn loud at boot for any SCHEMA/pydantic type drift —
        # the v3.0.1 bug class is now structurally impossible (load()
        # uses pydantic-canonical type for coercion) but mismatches
        # still indicate dev-side errors worth fixing.
        config_runtime.validate_schema_consistency()

        # v2.8.2: one-shot resolve any pre-existing priority ties so we
        # start each boot with a strict total order. Idempotent.
        from app.api.providers import normalize_priority_ties

        bumped = await normalize_priority_ties(db)
        if bumped:
            await db.commit()
            logger.info(f"normalized {bumped} priority tie(s) on startup")

        # v3.0.9: bump every provider's default_model from a known-
        # deprecated upstream id to its registered replacement.
        # Idempotent — running on every startup is safe. Single source
        # of truth: app/providers/deprecations.py::MODEL_DEPRECATIONS.
        try:
            from app.providers.deprecations import migrate_deprecated_default_models

            migrated = await migrate_deprecated_default_models(db)
            if migrated:
                logger.info(
                    "providers.deprecation_migration_summary count=%d details=%s",
                    len(migrated),
                    migrated,
                )
        except Exception as e:
            logger.warning(f"deprecation migration failed: {e}")

        # v3.0.12: collapse same-name duplicate providers — cluster-sync
        # legacy occasionally materialized two active rows with the same
        # name. Keeps the highest-priority (lowest priority value) row,
        # tombstones the rest. Idempotent.
        try:
            from app.providers.dedup import dedup_providers_by_name

            deduped = await dedup_providers_by_name(db)
            if deduped:
                logger.warning(
                    "providers.dedup_summary count=%d actions=%s",
                    len(deduped),
                    deduped,
                )
        except Exception as e:
            logger.warning(f"provider dedup migration failed: {e}")

        # Register all providers with status monitor + per-provider CB config
        result = await db.execute(select(Provider))
        providers = result.scalars().all()
        for p in providers:
            register_provider(p.id, p.provider_type, p.hold_down_sec, p.failure_threshold)
            observe_circuit_breaker_state(p.id, "closed")  # seed Prometheus gauge

    # Observability — Prometheus service info + OTEL tracer (graceful no-op when unset)
    set_service_info(version=__version__, node_id=settings.cluster_node_id or "")
    init_tracer(service_name="llm-proxy", version=__version__)

    # R2: recover any in-flight runs this node owned before restart. Spawns
    # a worker per recovered run; emits run_recovered events so the hub
    # timeline can render the boundary cleanly.
    try:
        from app.runs.worker import recover_orphans

        recovered = await recover_orphans()
        if recovered:
            logger.info(f"runs.recovered count={recovered}")
    except Exception as e:
        # Recovery failure must not block startup — log loud, keep going.
        logger.warning(f"runs recovery sweep failed: {e}")

    # Start background tasks
    start_monitor(notify_fn=_notify_provider_degraded)

    # v3.0.2: keep-alive probes — synthetic "Hi from <ProviderName>" call
    # against each enabled non-claude-oauth provider every interval, so the
    # activity log + provider_metrics + dashboards reflect liveness even
    # without organic traffic. Skips providers that received real traffic
    # in the last 2× interval.
    try:
        from app.monitoring.keepalive import start as start_keepalive

        start_keepalive()
    except Exception as e:
        logger.warning(f"keepalive probe loop failed to start: {e}")

    # v3.0.7: daily prune worker for activity_log + provider_metrics +
    # run_events. Default 30-day retention (admin-tunable). Boot-delayed
    # 1h so startup isn't slowed by a first-sweep race.
    try:
        from app.monitoring.prune import start as start_prune

        start_prune()
    except Exception as e:
        logger.warning(f"prune loop failed to start: {e}")

    # v5.21.7 — DB pool leak watcher. Auto-dumps async-session trace
    # when pool utilization crosses 50/75/90% thresholds. Catches the
    # leak signature BEFORE exhaustion (which is when the chronic
    # outage since 2026-07-09 has been surfacing). Companion to the
    # v5.21.6 SIGUSR2 handler — that one needs operator invocation,
    # this one fires autonomously.
    try:
        import asyncio as _leak_asyncio

        from app.monitoring.pool_leak_watcher import pool_leak_watcher_loop

        _leak_asyncio.create_task(pool_leak_watcher_loop())
    except Exception as e:
        logger.warning(f"pool_leak_watcher failed to start: {e}")

    # v5.0.1: daily compliance audit worker — computes the prior-day
    # integrity hash chain (decision 10) + purges compliance_events
    # older than the retention window (decision 7, default 7 years).
    # Boot-delayed 90 min so the prune sweep (1h delay) lands first.
    try:
        from app.monitoring.compliance_audit_worker import start as start_compliance_audit

        start_compliance_audit()
    except Exception as e:
        logger.warning(f"compliance audit worker failed to start: {e}")

    # v5.14.0 — register built-in response-shaping hooks (currently:
    # compliance_substitution_header_hook). Hub team's substitution-mirror
    # registers separately via the callbacks.* settings (loaded after this).
    try:
        from app.api._response_hook_runner import register_builtin_hooks

        register_builtin_hooks()
        # v5.20.4 — Model cost-map sync worker. Pulls the LiteLLM
        # upstream ``model_prices_and_context_window.json`` daily so
        # day-zero-released models get accurate pricing without a
        # ``litellm`` package upgrade. Runs immediately + then every
        # 24h. Failure-mode: log + retry next tick — the existing
        # litellm.cost_per_token path continues to work.
        try:
            from app.monitoring.model_cost_map_worker import start as _start_cost_map

            _start_cost_map()
        except Exception as exc:
            logger.warning("model_cost_map_worker.start_failed err=%r", exc)
    except Exception as e:
        logger.warning(f"failed to register built-in response hooks: {e}")

    # v5.10.0 Ship 2: caller_capability_score decay worker — 6h cadence,
    # 0.96 per tick (~24h half-life), GC rows below 5. Bounds the
    # back-pressure score table so it doesn't grow unbounded.
    try:
        from app.monitoring.caller_score_decay import start_decay_worker as start_caller_score_decay

        start_caller_score_decay()
    except Exception as e:
        logger.warning(f"caller score decay worker failed to start: {e}")

    # v5.0.4 (P3 partial): cursor-oauth JWT expiry monitor — decodes the
    # exp claim on each cursor-oauth provider's stored JWT, backfills
    # ``oauth_expires_at`` when NULL, and logs a warning when any
    # provider crosses the 14-day-remaining threshold. The full
    # refresh-flow obviating noVNC is gated on an empirical refresh_token
    # capture from the v4.4.37 probe; this monitor is the zero-speculation
    # piece we can ship now. 2h boot delay so the existing cursor billing
    # worker fires first.
    try:
        from app.monitoring.cursor_oauth_expiry_monitor import start as start_cursor_expiry

        start_cursor_expiry()
    except Exception as e:
        logger.warning(f"cursor-oauth expiry monitor failed to start: {e}")

    # v5.22.18 — the claude-oauth counterpart. Until now claude-oauth tokens
    # were refreshed ONLY by the lazy-on-401 path inside request dispatch,
    # which a 24h auth-failure breaker hold-down makes unreachable: no
    # requests -> no 401 -> no refresh -> the provider can never self-heal.
    # Observed 2026-09-10 with both Anthropic providers stuck on valid
    # refresh tokens. See the module docstring.
    try:
        from app.monitoring.claude_oauth_expiry_monitor import start as start_claude_expiry

        start_claude_expiry()
    except Exception as e:
        logger.warning(f"claude-oauth expiry monitor failed to start: {e}")

    # v3.0.62: per-provider usage-window tracking (rolling 5h session +
    # weekly reset). Operator opts in per provider via
    # ``providers.usage_tracking_enabled``. Updates ``provider_usage_windows``
    # cache every 60s; ``GET /api/providers/{id}/usage`` reads from cache.
    try:
        from app.monitoring.usage_tracker import start as start_usage_tracker

        start_usage_tracker()
    except Exception as e:
        logger.warning(f"usage tracker failed to start: {e}")

    # v3.0.65: usage-based auto-rotation (Phase 3). Reads cache populated
    # by usage_tracker; swaps priority among same-type tracking-enabled
    # providers when usage gap exceeds the configured threshold. 5-min
    # interval, 30-min cooldown per pair, logged as usage_rotation events.
    try:
        from app.monitoring.usage_rotator import start as start_usage_rotator

        start_usage_rotator()
    except Exception as e:
        logger.warning(f"usage rotator failed to start: {e}")
    start_cluster(
        db_factory=AsyncSessionLocal,
        notify_fn=alert_cluster_node_down,
    )

    # v3.3.0: LMRHv2 metrics-snapshot loop. Refreshes the in-memory
    # provider/model snapshot every 30s (when v2 is enabled). Cheap
    # to run unconditionally — endpoint gating happens at request time.
    try:
        from app.routing.lmrh import snapshot as _lmrh_snap

        _lmrh_snap.start()
    except Exception as e:
        logger.warning(f"lmrh snapshot loop failed to start: {e}")

    # v3.6.3 — warm the LAN-egress DNS cache so the first request
    # after startup doesn't pay sync DNS cost in the middleware hot
    # path. No-op if the rewrite map is empty.
    try:
        from app.observability.request_context import prewarm_lan_egress_dns

        prewarm_lan_egress_dns()
    except Exception as e:
        logger.warning(f"lan_egress_dns_prewarm failed: {e}")

    # v3.7.0 — Anthropic Console billing scraper. Runs every 4h on
    # claude-oauth providers that have cookies configured. No-op if
    # no provider has anthropic_session_cookies set, so safe to
    # always start.
    try:
        from app.monitoring import anthropic_billing_worker as _ab_worker

        _ab_worker.start()
    except Exception as e:
        logger.warning(f"anthropic_billing_worker failed to start: {e}")

    # v5.22.59 — usage-reset advisor. Idles unless
    # USAGE_RESET_ADVISOR_ENABLED=true; advisory email only, never redeems.
    try:
        from app.monitoring import usage_reset_advisor as _ura

        _ura.start()
    except Exception as e:
        logger.warning(f"usage_reset_advisor failed to start: {e}")

    # v3.7.27 (#245) — ChatGPT Plus / Codex Cloud billing scraper.
    # Same shape as the Anthropic one. No-op until the operator pastes
    # codex_session_cookies + codex_usage_endpoint_url on a codex-oauth
    # provider; safe to always start.
    try:
        from app.monitoring import codex_billing_worker as _cb_worker

        _cb_worker.start()
    except Exception as e:
        logger.warning(f"codex_billing_worker failed to start: {e}")

    # v4.4.41 — Cursor dashboard billing scraper. Same shape as the
    # Anthropic / Codex ones. Uses Provider.api_key (the stored
    # WorkosCursorSessionToken) directly as a Cookie header — no
    # separate credential plumbing needed unlike Anthropic/Codex.
    # No-op until at least one enabled cursor-oauth provider exists;
    # safe to always start.
    try:
        from app.monitoring import cursor_billing_worker as _cur_worker

        _cur_worker.start()
    except Exception as e:
        logger.warning(f"cursor_billing_worker failed to start: {e}")

    # v3.9.10 — Prometheus pool depth + scrape freshness sampler.
    # Always-safe to start (no-op when there are no scraped providers).
    try:
        from app.monitoring import observability_sampler as _obs_sampler

        _obs_sampler.start()
    except Exception as e:
        logger.warning(f"observability_sampler failed to start: {e}")

    # v3.9.13 — caller-memory TTL sweeper. No-op when
    # caller_memory_enabled=False or when no api_key has TTL set.
    try:
        from app.monitoring import caller_memory_ttl_sweeper as _ttl_sweeper

        _ttl_sweeper.start()
    except Exception as e:
        logger.warning(f"caller_memory_ttl_sweeper failed to start: {e}")

    # v3.7.31 (#252 phase 4) — AI provider supervisor. Default disabled
    # (ai_provider_supervisor_enabled=False); worker sleeps when
    # disabled so safe to always start. Opt-in via env/setting.
    try:
        from app.monitoring import ai_provider_supervisor as _ai_sup

        _ai_sup.start()
    except Exception as e:
        logger.warning(f"ai_provider_supervisor failed to start: {e}")

    # v5.7.15 — burst-trigger force-open. Fast DB-only sweep (every 60s
    # by default) that closes the 30-min gap between AI-supervisor LLM
    # classifications. Catches the case the 2026-06-17 integration incident
    # sat in: a degrading upstream throws empty-success bursts faster
    # than the LLM supervisor sweeps. Default ON.
    try:
        from app.monitoring import empty_success_burst_trigger as _esbt

        _esbt.start()
    except Exception as e:
        logger.warning(f"empty_success_burst_trigger failed to start: {e}")

    # v5.14.2 (#492) — cluster-sync 403-rate escalation trigger. Watches
    # the v5.14.2 in-process ``cluster_sync_metrics`` ring buffer and
    # emits an activity_log warning when ``recent_403_pct`` crosses the
    # configured threshold. Quiet at the known peer 50% baseline;
    # catches any regression above. Default ON.
    try:
        from app.monitoring import cluster_sync_403_monitor as _cs403m

        _cs403m.start()
    except Exception as e:
        logger.warning(f"cluster_sync_403_monitor failed to start: {e}")

    # v4.0 (AIRI) — deterministic scheduled-rule evaluator. The loop idles
    # unless airi_enabled AND the automation kill switch are both on; no LLM
    # ever runs in it.
    try:
        from app.airi import evaluator as _airi_eval

        _airi_eval.start()
    except Exception as e:
        logger.warning(f"airi evaluator failed to start: {e}")

    # v3.8.4 (#264) — tool capability prober. Default disabled
    # (ai_tool_prober_enabled=False); worker no-ops when disabled.
    try:
        from app.monitoring import tool_capability_prober as _ai_tool_p

        _ai_tool_p.start()
    except Exception as e:
        logger.warning(f"ai_tool_prober failed to start: {e}")

    # v3.7.10 — proactive AI rate limiter. Default disabled
    # (ai_rate_limiter_enabled=False); worker no-ops when disabled so
    # safe to always start. Opt-in per node per operator Q6.
    try:
        from app.monitoring import ai_rate_limiter as _ai_rl

        _ai_rl.start()
    except Exception as e:
        logger.warning(f"ai_rate_limiter failed to start: {e}")

    logger.info("llm-proxy v2 started port=%s cluster=%s", settings.port, settings.cluster_enabled)
    # v5.7.0 — MCP aggregation endpoint. The FastMCP session manager
    # MUST run inside the lifespan so the sub-app's task group is
    # initialized (SDK issue #1367 — without this the first request
    # raises "Task group is not initialized"). The session manager is
    # an async context manager that holds for the lifetime of the
    # FastAPI app.
    _mcp_session_mgr_ctx = None
    try:
        if _mcp_sub_app is not None:
            _mcp_session_mgr_ctx = _mcp_sub_app.state.mcp.session_manager.run()
            await _mcp_session_mgr_ctx.__aenter__()
            logger.info("mcp_aggregation.lifespan_entered endpoint=/mcp")
    except Exception as e:
        logger.warning("mcp_aggregation.lifespan_failed err=%s", e)
        _mcp_session_mgr_ctx = None
    yield
    logger.info("llm-proxy v2 shutting down")
    if _mcp_session_mgr_ctx is not None:
        try:
            await _mcp_session_mgr_ctx.__aexit__(None, None, None)
        except Exception as e:
            logger.warning("mcp_aggregation.shutdown_failed err=%s", e)


async def _notify_provider_degraded(severity: str, message: str, provider_id: str):
    from app.monitoring.notifications import send_alert

    await send_alert(severity, "Provider status degraded", message, provider_id=provider_id)


app = FastAPI(
    title="llm-proxy",
    version=__version__,
    description="Self-hosted LLM routing gateway — LMRH protocol + CoT-E augmentation",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

# v5.22.15 — CORS is configurable, and the one genuinely dangerous
# combination is refused rather than trusted to review.
#
# Wildcard origins are safe ONLY while credentials are off: with
# allow_credentials=False the browser sends no cookies, so an attacker's page
# gets a 401 from every authenticated endpoint. Turn credentials on while
# origins are "*" and that protection disappears — any site could then drive
# the admin API as the logged-in operator. Browsers reject that pairing too,
# but silently, which is a bad way to discover a security regression.
_cors_origins = [o.strip() for o in settings.cors_allow_origins.split(",") if o.strip()] or ["*"]
_cors_credentials = bool(settings.cors_allow_credentials)
if _cors_credentials and "*" in _cors_origins:
    logger.error(
        "cors.config refusing allow_credentials=True with wildcard origins — "
        "credentials disabled. Set CORS_ALLOW_ORIGINS to an explicit list."
    )
    _cors_credentials = False

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_cors_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[
        "LLM-Capability",
        "X-Provider",
        "X-Resolved-Provider",
        "X-Resolved-Model",
        "X-Token-Budget-Remaining",
        "X-Cache-Status",
        "X-Cache-Similarity",
        "X-Hedged-Winner",
        "X-Budget-Warning",
        "X-Budget-Daily-Remaining",
        "X-Budget-Hourly-Remaining",
        "X-Critique-Provider",
        "X-Cot-Samples",
        "X-Cot-Task-Branch",
        "X-Fallback-Chain",
        "X-Cascade",
        "X-Cascade-Reason",
        "X-Cascade-Grader",
        "X-Task-Auto-Detected",
        "X-Shadow-Queued",
        "X-Emulation-Level",
        # v3.5.10 BUG-006 fix — easy-to-detect cross-family substitution
        # disclosure. Browser callers can read these without parsing the
        # complex LLM-Capability structured-field-value.
        "X-Substituted-From",
        "X-Substituted-To",
        "LLM-Hint-Set",
        "X-Tool-Calls-Emitted",
        "X-Structured-Output-Attempts",
        "X-Structured-Output-Status",
        "X-Vision-Routed",
        "X-Context-Strategy-Applied",
        "X-Resolved-Provider",
        "X-Emulation-Level",
        "X-Unsupported-Feature",
        "X-PII-Masked",
        "X-Sort-Mode",
        "X-Auto-Routed",
        "X-Fallback-From",
        # v3.3.0 LMRHv2 — discovery + version negotiation
        "Link",
        "LMRH-Version",
        "LMRH-Hint-Echo",
        # v3.6.0 — model-identity edit endpoint concurrency + soft-warn
        "ETag",
        "X-Warning",
        # v3.6.1 — thin-content detector hint (defense-in-depth for callers
        # whose upstream content pipeline sometimes feeds the LLM junk)
        "X-Quality-Hint",
    ],
)


# v3.7.11 — IP block middleware. Registered FIRST in this file (which
# means it runs OUTERMOST in the ASGI stack — first to see the request,
# last to see the response). Returns 403 early for blocked source IPs
# without touching auth, routing, or any expensive code paths.
from app.middleware.ip_block import ip_block_middleware  # noqa: E402

app.middleware("http")(ip_block_middleware)

# v5.0.0 — allowed_paths middleware. Registered AFTER ip_block so banned
# IPs short-circuit first; runs before route resolution to deny disallowed
# paths with a single DB lookup + audit row.
from app.middleware.allowed_paths import allowed_paths_middleware  # noqa: E402

app.middleware("http")(allowed_paths_middleware)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    # v3.6.2 — capture client IP into a contextvar at request entry so
    # record_outcome() can pick it up when emitting llm_request events.
    # Behind nginx the raw socket peer is the nginx container; the real
    # caller IP is in X-Forwarded-For. See observability/request_context.py.
    from app.observability.request_context import (
        extract_client_ip_from_request,
        set_client_ip,
        set_internal_source,
    )

    set_client_ip(extract_client_ip_from_request(request))
    # v3.7.15 — BUG-017: tag internally-generated traffic (currently
    # only the AI rate limiter) so its activity rows can be excluded
    # from the next review cycle. Header is set by the internal caller,
    # never by external clients (cosmetic only — review logic still
    # filters defensively).
    set_internal_source(request.headers.get("x-internal-source"))
    start = time.monotonic()
    response = await call_next(request)
    ms = int((time.monotonic() - start) * 1000)
    # Skip logging for health checks and static files to reduce noise
    if request.url.path not in ("/health", "/favicon.ico"):
        logger.info(
            "request",
            method=request.method,
            path=request.url.path,
            status=response.status_code,
            ms=ms,
        )
    return response


# v3.3.0 LMRHv2 — Link header for discovery (RFC 8288). On every
# /v1/* response we point clients at the well-known config and the
# providers metrics endpoint so LMRH-aware callers find them without
# out-of-band docs. The Cache-Control / scope policies are enforced
# at the endpoints themselves; this is purely advertising.
@app.middleware("http")
async def lmrh_link_header(request: Request, call_next):
    response = await call_next(request)
    # Only on v1 inference paths — keep noise off /health, /metrics,
    # static, etc.
    path = request.url.path
    if path.startswith("/v1/") or path.startswith("/lmrh/"):
        if getattr(settings, "lmrh_v2_enabled", False):
            # v3.3.2: include a pointer to the public spec doc so callers
            # can read the protocol without finding our /docs by hand.
            response.headers["Link"] = (
                '</.well-known/lmrh-config>; rel="lmrh-config", '
                '</lmrh/providers>; rel="lmrh-providers", '
                '</lmrh/v2.md>; rel="lmrh-spec"; type="text/markdown"'
            )
            response.headers["LMRH-Version"] = "2.0"
        else:
            # v1.x clients only
            response.headers["LMRH-Version"] = "1.2"
    return response


# v3.7.22 (#253) — ClientDisconnect is raised by Starlette when a caller
# drops the connection mid-request (commonly seen on /cluster/sync when a
# peer dies during a heartbeat POST). Without a handler it bubbles up as
# an unhandled 500 with a full stack trace, polluting the error logs even
# though there's nothing actionable — the client is gone. Return 499
# (nginx convention for "client closed request") and log at debug only.


@app.exception_handler(_ClientDisconnect)
async def _handle_client_disconnect(request: Request, exc: _ClientDisconnect):
    logger.debug(
        "client_disconnect",
        path=request.url.path,
        method=request.method,
    )
    return JSONResponse(status_code=499, content={"detail": "client_disconnect"})


@app.exception_handler(json.JSONDecodeError)
async def _handle_json_decode_error(request: Request, exc: json.JSONDecodeError):
    # v3.10.10 BUG-025: a malformed / empty request body raised an uncaught
    # JSONDecodeError -> bare HTTP 500. The raw-body endpoints (/v1/messages,
    # /v1/chat/completions) call ``await request.json()`` directly with no
    # Pydantic model to validate against; this global handler turns every
    # such failure into a clean 400 for every raw-body endpoint at once.
    return JSONResponse(
        status_code=400,
        content={
            "error": {
                "type": "invalid_request_error",
                "message": f"Malformed JSON in request body: {exc}",
            }
        },
    )


# ── Core LLM endpoints (same paths as v1) ────────────────────────────────────
app.include_router(messages_router)
app.include_router(completions_router)
app.include_router(responses_router)
app.include_router(embeddings_router)
app.include_router(models_router)
# v5.9.0 — OpenAI-compatible audio and image endpoints.
from app.api.audio import router as audio_router  # noqa: E402
from app.api.images import router as images_router  # noqa: E402

app.include_router(audio_router)
app.include_router(images_router)

# ── Admin API ────────────────────────────────────────────────────────────────
app.include_router(auth_router)
app.include_router(auth_sso_router)  # v5.22.9 — /api/auth/sso/*
# v5.8.4 — providers_stats_router MUST come BEFORE providers_router. Both
# share the /api/providers prefix; providers_router has /{provider_id}
# (single-segment parameterized route) which would otherwise shadow the
# literal /rolling-stats and /rolling-stats-by-node routes here, silently
# 404ing the rolling-window columns on the Providers page.
app.include_router(providers_stats_router)  # v4.4.14 — read-side / stats
app.include_router(providers_router)
app.include_router(providers_oauth_router)  # OAuth flow endpoints (same prefix)
app.include_router(apikeys_router)
# v5.8.0 — AI integration protocol: /announce (public) + /api/integration/chat (passphrase-gated)
app.include_router(integration_router)
app.include_router(users_router)
app.include_router(cluster_router)
app.include_router(monitoring_router)
app.include_router(settings_router)
app.include_router(aliases_router)
app.include_router(audit_router)
app.include_router(admin_logging_router)  # v5.1.0 / C1 — compliance panic button
app.include_router(admin_activity_purge_router)  # v5.1.1 / C2 — time-range bulk purge
app.include_router(admin_llm_emergency_router)  # v5.2.0 / V1 — LLM emergency stop
app.include_router(admin_ai_supervisor_router)  # v5.4.0 — supervisor diagnostic (BUG-070)
app.include_router(admin_compliance_epoch_purge_router)  # v5.4.3 — pre-compliance data purge
app.include_router(admin_mcp_policy_router)  # v5.7.4 — per-key MCP allow/deny/budget
app.include_router(admin_mcp_summary_router)  # v5.7.5 — MCP dashboard aggregator
app.include_router(admin_mcp_capability_router)  # v5.7.6 — capability scout suggestions
app.include_router(admin_requests_stream_router)  # v5.11.0 — SSE live tail of activity_log
# v5.15.0 Phase 1 (#508) — per-account OAuth fan-out admin endpoints. CRUD on
# provider_oauth_accounts. Phase 1 doesn't change dispatch; the table + endpoints
# exist so operator can seed accounts + verify audit rows before the v5.15.1
# dispatch flip.

app.include_router(admin_provider_oauth_accounts_router)

# v5.7.0 — MCP aggregation endpoint mounted at /mcp. The FastMCP
# session_manager is started inside the lifespan (see above) so the
# sub-app's task group is alive when the first request arrives.
try:
    from app.mcp_server.server import build_mcp_app

    _mcp_sub_app = build_mcp_app()
    app.mount("/mcp", _mcp_sub_app)
    logger.info("mcp_aggregation.mounted path=/mcp")
except Exception as _e:
    logger.warning("mcp_aggregation.mount_failed err=%s", _e)
    _mcp_sub_app = None
app.include_router(oauth_capture_router)
app.include_router(runs_router)
app.include_router(lmrh_router)
app.include_router(llm_models_router)
app.include_router(anthropic_billing_router)
app.include_router(codex_billing_router)
app.include_router(cursor_billing_router)  # v5.3.5
app.include_router(admin_cluster_read_router)  # v4.3.5 HMAC-auth admin reads (hub)
app.include_router(ai_provider_supervisor_router)
app.include_router(airi_router)  # v4.0 — AIRI chat (feature-flagged)
app.include_router(tool_prober_router)
app.include_router(ai_rate_limiter_router)
app.include_router(blocked_ips_router)
app.include_router(memory_admin_router)
app.include_router(memory_scoped_router)
app.include_router(provider_lifecycle_router)
app.include_router(provider_attention_router)
app.include_router(provider_capabilities_router)
# providers_stats_router moved up to ensure it registers before providers_router (v5.8.4)
app.include_router(compliance_router)  # v5.0.0 — compliance admin + user endpoints
app.include_router(local_accelerators_router)  # v5.23 — read-only accelerator probe
# v3.3.0: LMRHv2 endpoints (feature-flagged via lmrh_v2_enabled).
# Same /lmrh/* prefix as v1; new paths don't collide with existing ones.
from app.api.lmrh_v2 import router as lmrh_v2_router  # noqa: E402

app.include_router(lmrh_v2_router)


# v3.0.25: LMRH unknown-dim warning middleware. When a client sends an
# LMRH header with a dim name that isn't in the built-in or registered
# set, response gets ``X-LMRH-Warnings: unknown-dim:NAME register-at:/lmrh/register``
# so the caller knows their hint was silently ignored. Backwards-compat
# preserved — existing clients aren't broken; new clients can fix or
# register the dim.


_REGISTRY_CACHE: dict = {"ts": 0.0, "names": frozenset()}
_REGISTRY_CACHE_TTL_SEC = 60.0


def invalidate_registry_cache() -> None:
    """v3.0.29: callable from app/api/lmrh.py register/delete handlers so a
    just-registered dim doesn't trigger an unknown-dim warning for the
    next 60s while the TTL cache catches up. Cheap — just resets the ts."""
    _REGISTRY_CACHE["ts"] = 0.0


async def _registry_names_cached() -> frozenset[str]:
    import asyncio as _aio
    import time as _t

    now = _t.time()
    if now - _REGISTRY_CACHE["ts"] < _REGISTRY_CACHE_TTL_SEC and _REGISTRY_CACHE["names"]:
        return _REGISTRY_CACHE["names"]
    try:
        from app.api.lmrh import known_dim_names

        # v3.0.61: 3s timeout on the DB refresh. If the pool is exhausted
        # or the DB is slow, fall back to the stale cache rather than
        # blocking the request. The unknown-dim warning header is best-
        # effort; serving the request is more important than a fresh
        # registry list.
        async def _fetch():
            async with AsyncSessionLocal() as db:
                return await known_dim_names(db)

        names = await _aio.wait_for(_fetch(), timeout=3.0)
        _REGISTRY_CACHE["names"] = frozenset(names)
        _REGISTRY_CACHE["ts"] = now
    except Exception:
        # Don't break request handling on registry-cache failure or timeout
        pass
    return _REGISTRY_CACHE["names"]


_LMRH_MIDDLEWARE_SKIP_PATHS = frozenset(
    {
        "/health",
        "/version",
        "/metrics",
        "/favicon.ico",
    }
)


@app.middleware("http")
async def _lmrh_warning_middleware(request: _LmrhRequest, call_next):
    # v3.0.61: skip liveness / observability paths entirely so they
    # remain answerable even if the LMRH registry-cache refresh stalls
    # on an exhausted DB pool. /health especially must never block —
    # nginx + monitoring rely on it to distinguish "proxy alive" from
    # "proxy down" during DB or upstream outages.
    if request.url.path in _LMRH_MIDDLEWARE_SKIP_PATHS:
        return await call_next(request)
    response = await call_next(request)
    # v3.0.26: the canonical LMRH header is "LLM-Hint" (no X- prefix), per
    # the spec and the FastAPI Header(alias="llm-hint") declarations on the
    # actual route handlers. Starlette normalizes header lookups to
    # lowercase, so "llm-hint" catches every case-variant. v3.0.25 was
    # checking "x-llm-hint" only and silently missed every real LMRH
    # request — integration client verification turned this up on 2026-05-01.
    hint_header = request.headers.get("llm-hint") or request.headers.get("x-llm-hint")
    if not hint_header:
        return response
    parsed = _lmrh_parse(hint_header)
    if parsed is None or not parsed.dimensions:
        return response
    known = await _registry_names_cached()
    unknowns = [d.key for d in parsed.dimensions if d.key not in known]
    if unknowns:
        warnings = ",".join(f"unknown-dim:{n}" for n in unknowns)
        response.headers["X-LMRH-Warnings"] = f"{warnings} register-at:/lmrh/register spec:/lmrh.md"
    return response


# ── Utility endpoints ────────────────────────────────────────────────────────
@app.get("/health")
async def health():
    return {"status": "ok", "version": __version__}


@app.get("/version")
async def version():
    return {"service": "llm-proxy", "version": __version__, "docs": "/docs"}


@app.get("/metrics", include_in_schema=False)
async def metrics(request: Request):
    # v5.0.14 — route conflict: ``/metrics`` is both the Prometheus
    # scrape endpoint AND a React-Router SPA route (``MetricsPage``).
    # Decide which to serve based on the caller's Accept header:
    #
    #   - Browsers typing the URL send
    #     ``Accept: text/html,application/xhtml+xml,...,*/*;q=0.8`` →
    #     serve ``index.html`` so React Router shows the dashboard.
    #   - Prometheus scrapers send
    #     ``Accept: text/plain;version=0.0.4,...`` (or just ``*/*``
    #     without ``text/html``) → return the metric text.
    #
    # The heuristic ("html mentioned more authoritatively than wildcard")
    # is the Accept-header pattern Browsers actually emit; Prometheus
    # scrapes never request ``text/html`` explicitly. Source-grep tests
    # in ``test_v5014_metrics_route_disambiguation.py`` pin the contract.
    accept = (request.headers.get("accept") or "").lower()
    if "text/html" in accept:
        index = os.path.join(_static_dir, "index.html")
        if os.path.isfile(index):
            return FileResponse(
                index,
                headers={"Cache-Control": "no-cache, must-revalidate"},
            )
    return await metrics_response()


# ── Static files (web dashboard) ─────────────────────────────────────────────
# Mount /assets directly so JS/CSS are served correctly.
# All other unknown paths return index.html for React Router (SPA catch-all).
_static_dir = os.path.join(os.path.dirname(__file__), "..", "frontend", "dist")
_assets_dir = os.path.join(_static_dir, "assets")
_static_root = os.path.realpath(_static_dir)


def _confined_static_file(rel_path: str) -> str | None:
    """Resolve ``rel_path`` under the static dir and return it only if it stays
    inside the tree and is a regular file. Defence against path traversal in the
    SPA asset-rescue branch below — a URL like ``/x/assets/../../../etc/passwd``
    normalises to an absolute path outside ``frontend/dist`` otherwise. Mirrors
    the confinement audit.py already uses for export downloads."""
    if "\x00" in rel_path:
        return None
    target = os.path.realpath(os.path.join(_static_root, rel_path))
    if target != _static_root and not target.startswith(_static_root + os.sep):
        return None
    return target if os.path.isfile(target) else None


if os.path.isdir(_assets_dir):
    app.mount("/assets", StaticFiles(directory=_assets_dir), name="assets")

if os.path.isdir(_static_dir):
    # Serve favicon and other root-level static files explicitly
    @app.get("/favicon.svg", include_in_schema=False)
    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        p = os.path.join(_static_dir, "favicon.svg")
        return FileResponse(p) if os.path.isfile(p) else JSONResponse({"detail": "Not Found"}, 404)

    # v3.0.23 (Q12): public no-auth route for the LMRH RFC draft so other
    # apps and humans can link to it as documentation. Cross-app integration
    # documentation can link to this URL.
    _docs_dir = os.path.join(os.path.dirname(__file__), "..", "docs")

    @app.get("/lmrh", include_in_schema=False)
    @app.get("/lmrh.md", include_in_schema=False)
    async def lmrh_doc():
        p = os.path.join(_docs_dir, "draft-blagbrough-lmrh-00.md")
        if not os.path.isfile(p):
            return JSONResponse({"detail": "LMRH draft not found in this build"}, 404)
        return FileResponse(p, media_type="text/markdown; charset=utf-8")

    # v3.3.2: serve the public LMRHv2 spec at /lmrh/v2.md so callers can
    # find it via the Link header on responses. Original LMRH 1.x spec
    # remains at /lmrh.md (unchanged).
    @app.get("/lmrh/v2", include_in_schema=False)
    @app.get("/lmrh/v2.md", include_in_schema=False)
    async def lmrh_v2_doc():
        p = os.path.join(_docs_dir, "lmrh-2.0-bidirectional.md")
        if not os.path.isfile(p):
            return JSONResponse({"detail": "LMRHv2 spec not found in this build"}, 404)
        return FileResponse(p, media_type="text/markdown; charset=utf-8")

    @app.get("/icons.svg", include_in_schema=False)
    async def icons_svg():
        p = os.path.join(_static_dir, "icons.svg")
        return FileResponse(p) if os.path.isfile(p) else JSONResponse({"detail": "Not Found"}, 404)

    # SPA catch-all: return index.html for all unmatched GET paths
    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa_catch_all(full_path: str):
        # v3.10.10 BUG-030: never serve the SPA HTML shell for API
        # namespaces. A wrong-method or unknown path under these prefixes
        # must return a JSON 404 — a 200 + HTML page silently breaks
        # non-browser API clients, which parse the HTML as a success body.
        # v5.7.1 hotfix — add ``mcp`` to the API-namespace allow-list so
        # the SPA catch-all doesn't serve index.html for requests to /mcp.
        # The /mcp mount returns its own 404/405/JSON responses, but FastAPI
        # resolves explicit routes BEFORE mounts; without this guard the
        # SPA catch-all swallowed every /mcp request as a 200-HTML response.
        # v5.9.4 — narrow the API-namespace denylist to paths with a
        # slash after the prefix. The pre-v5.9.4 check matched bare
        # `cluster` / `metrics` / `health` etc., which blocks legit
        # SPA routes — App.tsx ships `/cluster` and `/metrics` as
        # real SPA pages. Effect was a JSON 404 instead of the SPA
        # shell on hard-refresh + a "Page not found" from the
        # operator's browser. Sibling prefixes (`/v1`, `/api`,
        # `/mcp`) are never SPA routes; bare hits should keep
        # 404'ing as before. The slash check is the discriminator.
        head = full_path.split("/", 1)[0]
        if head in ("v1", "api", "mcp"):
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        if head in ("cluster", "lmrh", "metrics", "health", "version") and "/" in full_path:
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        # v5.21.10 — Redirect legacy /admin/login → /login before serving
        # the SPA. Reason: getBasePath() derives the URL prefix from
        # window.location.pathname by stripping known route segments;
        # /login inside /admin/login has valid segment boundaries at
        # both ends so the fallback picks /...admin as the base. Every
        # subsequent POST /api/auth/login then targets /...admin/api/...
        # which nginx routes back to the SPA catch-all → 405 Method Not
        # Allowed on the login form. Relative redirect (`../login`)
        # preserves whatever URL prefix the browser was on.
        if full_path == "admin/login" or full_path == "admin/login/":
            from fastapi.responses import RedirectResponse

            return RedirectResponse("../login", status_code=302)
        # v5.8.2 — deep-route asset rescue. The bundle (Vite ``base: './'``)
        # emits ``./assets/X`` so a single build serves multiple URL
        # prefixes (/llm-proxy/, /llm-proxy2/, /llm-proxy2-smoke/). The
        # downside: from a depth-2 URL like /admin/integration the
        # browser resolves ``./assets/X`` to /admin/assets/X, which
        # FastAPI's /assets mount doesn't match and the catch-all
        # would otherwise serve as the index.html (text/html), which
        # the browser then rejects ("Expected a JavaScript-or-Wasm
        # module"). Pre-5.8.2 this broke ALL deep admin routes on
        # hard-refresh (/admin/compliance, /admin/mcp, /admin/integration
        # — surfaced 2026-06-20 by an operator-paste of the new
        # integration page URL). Fix: detect ``<...>/assets/X`` (or
        # ``<...>/favicon.svg`` / ``icons.svg``) and serve the real
        # static file. Browser-side caches the corrected response and
        # subsequent navigations behave normally.
        import re as _re

        m = _re.match(r"^(?:.+/)?(assets/.+|favicon\.svg|icons\.svg)$", full_path)
        if m:
            # Confine to frontend/dist: the matched group is URL-derived and can
            # contain ``../`` (e.g. /x/assets/../../../etc/passwd), so never join
            # it to _static_dir unchecked — that was an unauthenticated arbitrary
            # file read reaching the on-disk SQLite credential store.
            asset_local = _confined_static_file(m.group(1))
            if asset_local:
                return FileResponse(asset_local)
        index = os.path.join(_static_dir, "index.html")
        if os.path.isfile(index):
            # v2.7.6 BUG-015: prevent browsers from caching the SPA shell so
            # they always pick up the latest fingerprinted asset bundle after
            # a deploy. Bundles themselves are content-hashed and immutable,
            # so they're safe to cache long.
            return FileResponse(
                index,
                headers={"Cache-Control": "no-cache, must-revalidate"},
            )
        raise HTTPException(404, "Not found")


@app.middleware("http")
async def shared_postgres_settings_admission(request: Request, call_next):
    """Refresh shared settings once before an HTTP request, never per stream chunk."""
    from app import shared_postgres_settings

    if not shared_postgres_settings.enabled():
        return await call_next(request)
    path = request.url.path
    if path in ("/health", "/version", "/metrics", "/favicon.ico") or path.startswith("/assets/"):
        return await call_next(request)
    try:
        await shared_postgres_settings.refresh()
    except Exception:
        logger.error("shared_postgres_settings.refresh_failed")
        return JSONResponse({"detail": "Shared settings unavailable"}, status_code=503)
    return await call_next(request)
