"""Provider CRUD, test, model scan, and capability management."""

import secrets
import time
from datetime import UTC
from typing import Optional as Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi import Body as Body
from sqlalchemy import delete as delete
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api._private_response import PrivateResponseRoute
from app.api._provider_schemas import ProviderCreate as ProviderCreate
from app.api._provider_schemas import ProviderUpdate as ProviderUpdate
from app.auth.admin import AdminUser, require_admin
from app.models.database import get_db
from app.models.db import ModelCapability as ModelCapability
from app.models.db import Provider
from app.monitoring.status import register_provider
from app.providers.local_batch import is_local_batch
from app.providers.scanner import scan_provider_models as scan_provider_models
from app.providers.scanner import test_provider as test_provider
from app.routing.capability_inference import infer_capability_profile as infer_capability_profile
from app.utils.timefmt import utc_iso

router = APIRouter(prefix="/api/providers", tags=["providers"], route_class=PrivateResponseRoute)


def _stamp_user_edit(p: Provider) -> None:
    """v3.0.11: mark this row as having been touched by a real admin edit.
    Cluster sync prefers this timestamp over ``updated_at`` for LWW so that
    OAuth auto-refresh, deprecation auto-bump, or priority tie-breaks on
    a peer node can't revert a rename/config edit made on this node."""
    p.last_user_edit_at = time.time()


_TYPES_REQUIRING_API_KEY = {
    "anthropic",
    "openai",
    "google",
    "vertex",
    "grok",
    "cohere",
    "mistral",
    "groq",
    "together",
    "fireworks",
    # v3.0.66: Azure OpenAI requires both api_key + base_url (the
    # resource endpoint). base_url is enforced by the form; api_key
    # via this set.
    "azure",
    # v3.1.3: OpenRouter — bearer token (sk-or-v1-…). base_url is
    # implicit (litellm uses https://openrouter.ai/api/v1 internally).
    "openrouter",
}


async def normalize_priority_ties(db: AsyncSession) -> int:
    from app.api._provider_priority import normalize_priority_ties as normalize

    return await normalize(db, provider_model=Provider, logger_name=__name__)


async def _bump_priority_conflicts(
    db: AsyncSession, target_priority: int, *, exclude_id: str | None = None
) -> int:
    from app.api._provider_priority import bump_priority_conflicts

    return await bump_priority_conflicts(
        db, target_priority, exclude_id=exclude_id, provider_model=Provider, select_fn=select
    )


@router.post("")
async def create_provider(
    body: ProviderCreate,
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    data = body.model_dump()
    blob = data.pop("oauth_credentials_blob", None)

    # v3.8.0 (#251) — backward-compat alias for the codex-oauth → ChatGPT-oauth-plan
    # rename. Callers that POST the old name still work; we normalize to the
    # new name before storing. Drop this shim in a future major version once
    # all known callers have updated.
    if body.provider_type == "codex-oauth":
        body.provider_type = "ChatGPT-oauth-plan"
        data["provider_type"] = "ChatGPT-oauth-plan"

    # v2.7.6 BUG-019: reject providers that require auth but have no key.
    # Without this, the provider is enabled but every routed request 502s.
    if body.provider_type in _TYPES_REQUIRING_API_KEY and not (data.get("api_key") or "").strip():
        raise HTTPException(
            400,
            f"{body.provider_type} providers require an api_key — paste a key in the form.",
        )

    # v3.0.12: prevent duplicate-name providers (cluster-sync history made
    # this easy to do by accident). Boot-time dedup migration cleans up
    # legacy dups; this guard prevents new ones.
    from app.providers.dedup import name_is_taken

    if await name_is_taken(db, body.name):
        raise HTTPException(
            409,
            f"A provider named {body.name!r} already exists. "
            "Pick a unique name (or rename / delete the existing one first).",
        )

    if body.provider_type == "claude-oauth":
        if not blob:
            raise HTTPException(
                400,
                "claude-oauth providers require 'oauth_credentials_blob' — paste your "
                "`~/.claude/credentials.json` contents or a bare 'sk-ant-oat...' token.",
            )
        from app.providers.claude_oauth import CredentialParseError, parse_credentials

        try:
            creds = parse_credentials(blob)
        except CredentialParseError as e:
            raise HTTPException(400, f"Credential parse failed: {e}")
        data["api_key"] = creds.access_token
        data["oauth_refresh_token"] = creds.refresh_token
        data["oauth_expires_at"] = creds.expires_at
        if not data.get("default_model"):
            # v5.2.2 / Batch V3 — defer to the central PROVIDER_DEFAULT_MODELS
            # lookup so vendor-neutrality fixups happen in one place. The
            # hardcoded "claude-sonnet-4-6" here predates v5.2 and was
            # asymmetric vs codex-oauth (which never hardcoded an
            # OpenAI model in the equivalent position).
            from app.routing.litellm_binding import PROVIDER_DEFAULT_MODELS

            data["default_model"] = PROVIDER_DEFAULT_MODELS.get(
                "claude-oauth",
                "claude-sonnet-4-6",
            )
    elif body.provider_type == "ChatGPT-oauth-plan":
        # v3.0.15: OpenAI Codex CLI / ChatGPT subscription OAuth.
        if not blob:
            raise HTTPException(
                400,
                "codex-oauth providers require 'oauth_credentials_blob' — paste your "
                "`~/.codex/auth.json` contents or a bare access_token JWT.",
            )
        from app.providers.codex_oauth import (
            CredentialParseError as _CodexParseErr,
        )
        from app.providers.codex_oauth import (
            parse_credentials as _parse_codex,
        )

        try:
            creds = _parse_codex(blob)
        except _CodexParseErr as e:
            raise HTTPException(400, f"Credential parse failed: {e}")
        data["api_key"] = creds.access_token
        data["oauth_refresh_token"] = creds.refresh_token
        data["oauth_expires_at"] = creds.expires_at
        # Stash workspace + plan-tier in extra_config so the dispatcher can
        # stamp ChatGPT-Account-ID without re-decoding the JWT every call.
        cfg = dict(data.get("extra_config") or {})
        if creds.chatgpt_account_id:
            cfg["chatgpt_account_id"] = creds.chatgpt_account_id
        if creds.chatgpt_plan_type:
            cfg["chatgpt_plan_type"] = creds.chatgpt_plan_type
        data["extra_config"] = cfg
        if not data.get("default_model"):
            data["default_model"] = "gpt-5.5"
    elif body.provider_type == "cursor-oauth":
        # v4.4.31 — Cursor subscription. The polished onboarding path
        # is the dedicated /cursor-oauth/authorize → /exchange endpoints
        # (shared providers_oauth machinery); this branch handles the
        # paste-credentials fallback, used when an operator already has
        # the ``user_<id>::<JWT>`` cookie in hand from elsewhere.
        if not blob:
            raise HTTPException(
                400,
                "cursor-oauth providers require 'oauth_credentials_blob' — paste "
                "a 'user_<id>::<JWT>' Cursor cookie or a JSON blob containing "
                "'access_token'. To generate a fresh one via the deep-link flow, "
                "use the Generate Auth URL button in the admin UI.",
            )
        from app.providers.cursor_oauth import (
            CredentialParseError as _CursorParseErr,
        )
        from app.providers.cursor_oauth import (
            parse_credentials as _parse_cursor,
        )

        try:
            creds = _parse_cursor(blob)
        except _CursorParseErr as e:
            raise HTTPException(400, f"Credential parse failed: {e}")
        data["api_key"] = creds.access_token
        # Cursor doesn't issue refresh tokens through the sidecar flow;
        # leave the column NULL so the refresh worker skips this Provider
        # cleanly instead of trying and erroring on every cycle.
        data["oauth_refresh_token"] = None
        data["oauth_expires_at"] = None
        if not data.get("default_model"):
            data["default_model"] = "claude-3-7-sonnet"
        # Pin base_url to the sidecar (same default as the deep-link
        # exchange path in providers_oauth._do_exchange_create).
        if not data.get("base_url"):
            import os as _os

            data["base_url"] = (
                _os.environ.get(
                    "CURSOR_BRIDGE_URL",
                    "http://llm-proxy2-cursor-bridge:3010",
                ).rstrip("/")
                + "/v1"
            )
    elif body.provider_type == "grok-web":
        # v3.2.0: grok.com web-subscription provider. Two valid auth paths
        # captured in extra_config:
        #
        #   Bridge mode (v3.2.1+): bridge_url is set → the Playwright sidecar
        #     holds the live cookies. We only require conversation_id here;
        #     cookie_header is irrelevant (bridge captures it from its own
        #     logged-in browser session).
        #
        #   Manual mode (legacy): operator pastes cookie_header + conversation_id
        #     directly. Cookies live on this Provider row and we do HTTP replay
        #     from the dispatcher.
        cfg = data.get("extra_config") or {}
        is_bridge = bool((cfg.get("bridge_url") or "").strip())
        if is_bridge:
            if not (cfg.get("conversation_id") or "").strip():
                raise HTTPException(
                    400,
                    "grok-web bridge mode requires extra_config.conversation_id "
                    "(an existing grok.com conversation UUID — the bit after "
                    "grok.com/c/ in your browser's URL bar).",
                )
        else:
            missing = [
                k for k in ("cookie_header", "conversation_id") if not (cfg.get(k) or "").strip()
            ]
            if missing:
                raise HTTPException(
                    400,
                    f"grok-web providers require extra_config fields {missing}. "
                    "Easiest path: switch to Bridge mode in the form (one-time "
                    "browser login, no cookie pasting). Or: in a logged-in "
                    "browser at grok.com, copy a fetch as cURL — paste the cookie "
                    "header into 'cookie_header' and the UUID from the URL "
                    "(grok.com/c/<this-uuid>) into 'conversation_id'.",
                )
        if not data.get("default_model"):
            data["default_model"] = "grok-3"
    elif blob:
        raise HTTPException(
            400,
            f"oauth_credentials_blob is only valid when provider_type is 'claude-oauth' "
            f"or 'ChatGPT-oauth-plan' (got {body.provider_type!r})",
        )

    # v5.23.0 — cold-load timeout lift + Ollama default model (routing/aliases).
    from app.routing.aliases import apply_local_create_defaults

    apply_local_create_defaults(data, data.get("provider_type") or body.provider_type)

    # v2.8.2: bump any existing provider already at this priority +1 (chained)
    # BEFORE inserting so the new row gets the requested slot cleanly.
    if not is_local_batch(body):
        await _bump_priority_conflicts(db, data["priority"])

    provider = Provider(id=secrets.token_hex(8), **data)
    # v5.0.0 — auto-derive owner_company from provider_type for compliance
    # filtering. Operator-supplied owner_company on the request body wins
    # (passed in via ProviderCreate); otherwise compute from provider_type.
    # Existing rows are handled by the startup backfill in database.py.
    if not getattr(provider, "owner_company", None):
        from app.compliance.company_map import provider_type_to_company

        provider.owner_company = provider_type_to_company(provider.provider_type)
    _stamp_user_edit(provider)
    db.add(provider)
    await db.commit()
    await db.refresh(provider)
    register_provider(
        provider.id, provider.provider_type, provider.hold_down_sec, provider.failure_threshold
    )
    # New provider — clear any stale auth-failure flag carried by id collision (defensive)
    from app.routing.circuit_breaker import clear_auth_failure as _clear_af

    _clear_af(provider.id)
    # v5.15.3 (#508) — seed a matching provider_oauth_accounts row for
    # newly-created OAuth-flavored providers so the v5.15.1 dispatch picker
    # sees at least one account on first use. Without this hook the boot-
    # time seeder (which runs once at init_db) never catches providers
    # created AFTER boot — meaning new OAuth providers would silently fall
    # back to legacy Provider.api_key until an operator manually POSTs to
    # /api/admin/providers/{id}/oauth-accounts. Found while Playwright-
    # scouting v5.15.2: a smoke-instance test provider had 0 accounts
    # right after create.
    if provider.provider_type in ("cursor-oauth", "ChatGPT-oauth-plan", "claude-oauth"):
        try:
            from app.providers.oauth_account_seeder import seed_missing_accounts

            await seed_missing_accounts(db)
        except Exception as _e:
            # Non-fatal — dispatch falls back to Provider.api_key.
            import logging as _lg

            _lg.getLogger(__name__).warning(
                "v5.15.3 seeder-on-create failed for provider=%s err=%s",
                provider.id,
                _e,
            )
    return _serialize(provider)


# ── OAuth flow endpoints relocated to providers_oauth.py ────────────────────
# claude-oauth + codex-oauth authorize / exchange / rotate live in
# ``app/api/providers_oauth.py``. ~250 lines of near-duplicate code (the
# two flows differed only in vendor — same PKCE pattern, same exchange
# shape, same Provider-row mutations) became a 6-endpoint shell over a
# parameterized ``OAuthProviderSpec``. Adding a third OAuth provider type
# (Vertex, Azure-AD, Bedrock) is now ~30 lines instead of a 200-line
# copy-paste. Routes still live under ``/api/providers/...`` — registered
# alongside this router in ``app/main.py``.


@router.get("/{provider_id}")
async def get_provider(
    provider_id: str,
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    p = await _get_or_404(db, provider_id)
    return _serialize(p)


@router.get("/{provider_id}/rate-limit")
async def get_rate_limit_state(
    provider_id: str,
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    """v3.0.16: subscription-quota window state for OAuth-based providers.

    Codex returns x-codex-* headers on every response with how much of the
    primary (5h) and secondary (weekly) quotas have been used and when each
    resets. We track these in-memory per provider. Admin UI uses this for
    the "X% used, resets in Y" display + ops dashboards.

    Returns ``{"observed": false}`` if no Codex response has been seen on
    this node yet (cold cache / never-used provider).
    """
    p = await _get_or_404(db, provider_id)
    if p.provider_type != "ChatGPT-oauth-plan":
        raise HTTPException(
            400,
            f"Provider {p.name!r} is type {p.provider_type!r}; rate-limit "
            "state is only tracked for codex-oauth.",
        )
    from app.providers.codex_ratelimit import get_state

    state = get_state(provider_id)
    if state is None:
        return {"provider_id": provider_id, "observed": False}
    import time as _t

    now = _t.time()
    return {
        "provider_id": provider_id,
        "observed": True,
        "plan_type": state.plan_type,
        "active_limit": state.active_limit,
        "primary": {
            "used_percent": state.primary_used_percent,
            "window_minutes": state.primary_window_minutes,
            "reset_at": state.primary_reset_at,
            "reset_in_sec": (state.primary_reset_at - now) if state.primary_reset_at else None,
        },
        "secondary": {
            "used_percent": state.secondary_used_percent,
            "window_minutes": state.secondary_window_minutes,
            "reset_at": state.secondary_reset_at,
            "reset_in_sec": (state.secondary_reset_at - now) if state.secondary_reset_at else None,
        },
        "last_observed_at": state.last_observed_at,
        "last_observed_age_sec": now - state.last_observed_at,
    }


@router.put("/{provider_id}")
async def update_provider(
    provider_id: str,
    body: ProviderUpdate,
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    p = await _get_or_404(db, provider_id, for_update=True)
    if is_local_batch(p) and not is_local_batch(body):
        raise HTTPException(422, "Updates to a local batch provider must retain local_batch=true")
    # Row-relative type gate (v5.22.44): refuse only a CHANGE into a closed type.
    from app.api._provider_type_policy import validate_provider_type_change

    try:
        validate_provider_type_change(p.provider_type, body.provider_type)
    except ValueError as e:
        raise HTTPException(422, str(e))
    data = body.model_dump()
    # The dashboard omits this field. Only an explicit null requests sharing.
    if "owned_by_key_id" not in body.model_fields_set:
        data.pop("owned_by_key_id", None)
    blob = data.pop("oauth_credentials_blob", None)

    # v2.7.0: re-paste credentials to refresh an existing claude-oauth provider
    if blob and p.provider_type == "claude-oauth":
        from app.providers.claude_oauth import CredentialParseError, parse_credentials

        try:
            creds = parse_credentials(blob)
        except CredentialParseError as e:
            raise HTTPException(400, f"Credential parse failed: {e}")
        data["api_key"] = creds.access_token
        data["oauth_refresh_token"] = creds.refresh_token
        data["oauth_expires_at"] = creds.expires_at
    elif blob:
        raise HTTPException(
            400,
            f"oauth_credentials_blob is only valid for claude-oauth providers "
            f"(this one is {p.provider_type!r})",
        )

    # For OAuth-based providers without a re-paste, keep the existing api_key +
    # oauth_* fields. If admin sent api_key="" on the update, ignore — they
    # didn't mean to wipe it (the OAuth UI hides the api_key field entirely,
    # so an empty value here is just the form default, not an admin choice).
    # v3.0.15: extended from claude-oauth to also cover codex-oauth.
    # v3.0.16 (#129): also merge extra_config instead of replacing. The
    # rotate endpoint stashes chatgpt_account_id / chatgpt_plan_type into
    # extra_config; the edit form takes its snapshot of extra_config at
    # modal-open, BEFORE rotate runs. If we let the PUT overwrite, the
    # rotate's freshly-stashed keys get clobbered by the stale snapshot.
    # Solution: layer the incoming form values OVER the current row's
    # extra_config so OAuth-stashed keys survive while admin-added keys
    # still win.
    if p.provider_type in ("claude-oauth", "ChatGPT-oauth-plan") and not blob:
        data.pop("api_key", None)
        incoming_extra = data.pop("extra_config", None)
        if incoming_extra is not None:
            merged = dict(p.extra_config or {})
            merged.update(incoming_extra)
            data["extra_config"] = merged

    # v3.1.6: NEVER silently clear an api_key on PUT for ANY provider type.
    # Earlier guard above covered claude-oauth/codex-oauth only — but the
    # frontend ProviderForm sends api_key as a masked-display value (or
    # blank when redisplaying an existing provider), so editing priority
    # on an OpenRouter / openai / anthropic / etc. provider via the UI
    # silently dropped the key. Operator hit this twice on OpenRouter
    # in one day. If admin really wants to clear an api_key they should
    # delete + recreate the provider.
    #
    # Heuristics for "this isn't a real new key":
    #   - field omitted (None)
    #   - empty string
    #   - a masked-display sentinel (contains "…", "..." or matches the
    #     UI's redacted pattern: starts with the prefix + "..." or "***")
    if "api_key" in data:
        incoming = data.get("api_key")
        if (
            incoming is None
            or incoming == ""
            or (
                isinstance(incoming, str)
                and (
                    "…" in incoming
                    or "***" in incoming
                    or
                    # v5.22.15 — 4, matching _mask_key. A 4-char prefix also
                    # matches the older 8-char masks, so this keeps accepting
                    # anything the UI previously round-tripped.
                    (
                        p.api_key
                        and incoming.startswith(p.api_key[:4])
                        and ("..." in incoming or "…" in incoming)
                    )
                )
            )
        ):
            data.pop("api_key", None)

    # v2.7.8 BUG-002: if admin pasted a new api_key OR blob, clear the
    # auth-failure flag so the provider gets a fresh chance.
    new_key_provided = (
        ("api_key" in data and data["api_key"])  # non-empty api_key on the update
        or blob  # claude-oauth re-paste
    )

    # v2.8.2: if priority changed, bump any other provider already at the new
    # priority +1 (chain-reaction) so this update takes the slot it asked for.
    new_priority = data.get("priority")
    if not is_local_batch(body) and new_priority is not None and new_priority != p.priority:
        await _bump_priority_conflicts(db, new_priority, exclude_id=p.id)

    # v3.0.12: reject renames that would collide with another active row.
    new_name = data.get("name")
    if new_name and new_name != p.name:
        from app.providers.dedup import name_is_taken

        if await name_is_taken(db, new_name, exclude_id=p.id):
            raise HTTPException(
                409,
                f"Another provider already uses the name {new_name!r}.",
            )

    # v5.23.0 — same cold-load timeout lift as create_provider.
    from app.routing.aliases import apply_local_update_defaults

    apply_local_update_defaults(data, data.get("provider_type") or p.provider_type, p.timeout_sec)

    for field, value in data.items():
        setattr(p, field, value)
    # v5.0.0 — re-derive owner_company if provider_type changed and the
    # admin didn't supply an explicit owner_company override. Operator can
    # still pin owner_company to a non-default value via the PUT body
    # (e.g. a self-hosted Llama deployment they want classified as
    # ``internal`` rather than ``meta``).
    if "owner_company" not in data or data.get("owner_company") is None:
        from app.compliance.company_map import provider_type_to_company

        derived = provider_type_to_company(p.provider_type)
        if derived:
            p.owner_company = derived
    _stamp_user_edit(p)
    await db.commit()
    await db.refresh(p)
    register_provider(p.id, p.provider_type, p.hold_down_sec, p.failure_threshold)
    if new_key_provided:
        from app.routing.circuit_breaker import clear_auth_failure as _clear_af
        from app.routing.circuit_breaker import force_close

        _clear_af(p.id)
        await force_close(p.id)
    return _serialize(p)


@router.delete("/{provider_id}")
async def delete_provider(
    provider_id: str,
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    """v2.8.2: soft-delete via tombstone.

    Hard DELETE used to be reversed by cluster sync — peers still had the
    row and apply_sync re-inserted it. Now we set deleted_at = now() and
    flip enabled=False; sync compares updated_at on the tombstone too, so
    the delete propagates to peers. v3.0.13: tombstones older than
    ``provider_tombstone_retention_days`` are hard-deleted by the daily
    prune worker (default 7 days).
    """
    from datetime import datetime

    p = await _get_or_404(db, provider_id, for_update=True)
    p.deleted_at = datetime.now(UTC)
    p.enabled = False
    # Bump updated_at so cluster sync recognizes this as the freshest write
    p.updated_at = datetime.now(UTC)
    _stamp_user_edit(p)
    await db.commit()
    # v3.5.9 BUG-012 fix — clear in-memory circuit-breaker state for the
    # deleted provider. Pre-fix the CB ``_local_states`` dict held the
    # entry indefinitely, so /health reported ghost CBs (open/half-open
    # states) for providers that no longer existed. Most visible via
    # the integration tests' pytest-mock leftovers — see docs/bug-log.md
    # BUG-003 + BUG-012 for context.
    from app.routing.circuit_breaker import (
        _auth_failed as _cb_auth_failed,
    )
    from app.routing.circuit_breaker import (
        _local_states as _cb_states,
    )

    _cb_states.pop(provider_id, None)
    _cb_auth_failed.pop(provider_id, None)
    return {"ok": True}


@router.post("/_purge-test-tombstones")
async def purge_test_tombstones(
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    """v3.5.11 BUG-003 fix — hard-delete tombstoned providers whose name
    matches a test pattern AND whose ``deleted_at`` is older than 60s
    (cluster sync convergence buffer).

    Mirrors ``/api/keys/_purge-test-tombstones`` (which exists for
    api_keys). Without a parallel for providers, every integration
    test run that creates ``pytest-mock`` rows leaves them
    soft-deleted for the full 7-day tombstone retention window,
    bloating cluster_sync payloads and confusing operators reading
    the providers table directly.

    Used by integration test ``pytest_sessionfinish`` hook. Safe in
    production: only affects providers named ``pytest-%`` /
    ``test-playwright-%`` / ``debug-%``. Admin-gated.
    """
    from datetime import datetime, timedelta

    from sqlalchemy import delete, or_

    cutoff = datetime.now(UTC) - timedelta(seconds=60)
    patterns = ("pytest-%", "test-playwright-%", "debug-%")
    rs = await db.execute(
        delete(Provider)
        .where(Provider.deleted_at.is_not(None))
        .where(Provider.deleted_at < cutoff)
        .where(or_(*[Provider.name.like(p) for p in patterns]))
    )
    purged = rs.rowcount
    await db.commit()
    # Also clean any orphan CB / auth-failed state for the deleted
    # ids — soft-delete already triggered the cleanup, but if those
    # rows were soft-deleted before v3.5.9 the CB state may still
    # be there. This pass is idempotent.
    from app.routing.circuit_breaker import (
        _auth_failed as _cb_auth_failed,
    )
    from app.routing.circuit_breaker import (
        _local_states as _cb_states,
    )

    # Take a snapshot of current CB ids; remove any that aren't still
    # present in providers table.
    if _cb_states or _cb_auth_failed:
        live_ids = {
            row[0]
            for row in (
                await db.execute(select(Provider.id).where(Provider.deleted_at.is_(None)))
            ).all()
        }
        for ghost in [pid for pid in list(_cb_states) if pid not in live_ids]:
            _cb_states.pop(ghost, None)
        for ghost in [pid for pid in list(_cb_auth_failed) if pid not in live_ids]:
            _cb_auth_failed.pop(ghost, None)
    return {"ok": True, "purged": purged}


async def _get_or_404(db: AsyncSession, provider_id: str, *, for_update: bool = False) -> Provider:
    query = select(Provider).where(Provider.id == provider_id, Provider.deleted_at.is_(None))
    if for_update:
        # Read the current row after earlier edits or removals have committed.
        # SQLite ignores FOR UPDATE, so reserve its writer before the read.
        if db.get_bind().dialect.name == "sqlite":
            from app.models._user_edit_stamp import reserve_provider_writer

            await reserve_provider_writer(db)
        query = query.with_for_update().execution_options(populate_existing=True)
    result = await db.execute(query)
    p = result.scalar_one_or_none()
    if not p:
        raise HTTPException(404, "Provider not found")
    return p


def _mask_key(raw: str | None) -> str | None:
    """Render a stored key for display without leaking usable material."""
    if not raw:
        return None
    # A short key would be entirely revealed by a 4-char prefix, so show
    # only its length. Real vendor keys are far longer than this bound.
    if len(raw) < 12:
        return f"…({len(raw)} chars)"
    return f"{raw[:4]}…({len(raw)} chars)"


def _serialize(p: Provider) -> dict:
    # v2.7.8 BUG-002: surface a "needs re-auth" flag the UI can render as a
    # red badge. Reads from the in-process auth-failure map maintained by
    # circuit_breaker.record_auth_failure. None when the provider is healthy.
    from app.routing.circuit_breaker import get_auth_failure

    auth_fail = get_auth_failure(p.id)
    return {
        "id": p.id,
        "name": p.name,
        "provider_type": p.provider_type,
        # v5.22.15 — 4 chars, not 8. The UI only needs enough to tell two
        # configured keys apart; 8 characters of a vendor key is a real head
        # start for anyone who gets a look at an admin response. The length
        # hint does that job without giving up key material.
        "api_key": _mask_key(p.api_key),
        "base_url": p.base_url,
        "default_model": p.default_model,
        "priority": p.priority,
        "enabled": p.enabled,
        "timeout_sec": p.timeout_sec,
        "exclude_from_tool_requests": p.exclude_from_tool_requests,
        "memory_disabled": bool(getattr(p, "memory_disabled", False)),
        "hold_down_sec": p.hold_down_sec,
        "failure_threshold": p.failure_threshold,
        "daily_budget_usd": p.daily_budget_usd,
        "extra_config": p.extra_config,
        # v3.0.45: provider tenant scoping. Null = shared (default behavior);
        # set to an api_keys.id to restrict routing to that key only.
        "owned_by_key_id": p.owned_by_key_id,
        "created_at": utc_iso(p.created_at),
        # v2.7.0: expose expiry so the UI can show "Token expires in Nh"
        # for claude-oauth providers. Never expose refresh_token.
        "oauth_expires_at": p.oauth_expires_at,
        "has_oauth_refresh_token": bool(p.oauth_refresh_token),
        # v5.15.0/.2 — per-provider account-pick strategy override for
        # the #508 OAuth fan-out. null = inherit app-wide default.
        "oauth_account_strategy": getattr(p, "oauth_account_strategy", None),
        # v2.7.8: auth-failure state. Frontend renders a red "Needs re-auth"
        # badge when this is non-null; admin clears via re-key save or
        # POST /api/providers/{id}/clear-auth-failure.
        "auth_failed": auth_fail,
        # v3.0.64: usage-based rotation config (Phase 2). UI uses these
        # to render the per-provider usage section in the edit form.
        "usage_tracking_enabled": bool(p.usage_tracking_enabled),
        "usage_session_window_sec": p.usage_session_window_sec,
        "usage_weekly_reset_dow": p.usage_weekly_reset_dow,
        "usage_weekly_reset_hour": p.usage_weekly_reset_hour,
        "usage_session_limit_tokens": p.usage_session_limit_tokens,
        "usage_weekly_limit_tokens": p.usage_weekly_limit_tokens,
        "usage_rotation_threshold_pct": p.usage_rotation_threshold_pct,
        # v3.7.0/v3.7.1 — external billing scrape + auto-rotation
        # diagnostic surface. Operator UI / admin endpoints show
        # whether the provider is currently in an auto-skip window
        # and why. Cookies themselves are NEVER surfaced.
        "anthropic_org_uuid": p.anthropic_org_uuid,
        "has_anthropic_session_cookies": bool(p.anthropic_session_cookies),
        "anthropic_session_captured_at": p.anthropic_session_captured_at,
        # v3.7.27 (#245) — Codex / ChatGPT Plus billing scrape state.
        # Same shape as the Anthropic fields above. The cookies blob
        # itself is NEVER surfaced; only the endpoint URL the operator
        # captured + the captured-at timestamp.
        "codex_usage_endpoint_url": getattr(p, "codex_usage_endpoint_url", None),
        "has_codex_session_cookies": bool(getattr(p, "codex_session_cookies", None)),
        "codex_session_captured_at": getattr(p, "codex_session_captured_at", None),
        # v3.7.28 (#252 phase 1) — manual override state. When the UI
        # banner detects ``manual_override_active`` on any provider it
        # surfaces the top-of-page warning. The supervisor (Phase 4)
        # reads ``manual_override_until`` directly from the row.
        "manual_override_active": getattr(p, "manual_override_until", None) is not None,
        "manual_override_until": utc_iso(p.manual_override_until)
        if getattr(p, "manual_override_until", None)
        else None,
        "manual_override_set_by": getattr(p, "manual_override_set_by", None),
        "manual_override_set_at": utc_iso(p.manual_override_set_at)
        if getattr(p, "manual_override_set_at", None)
        else None,
        "manual_override_reason": getattr(p, "manual_override_reason", None),
        "auto_skip_until": utc_iso(p.auto_skip_until) if p.auto_skip_until else None,
        "auto_skip_reason": p.auto_skip_reason,
    }
