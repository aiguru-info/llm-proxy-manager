"""
Model capability scanner.
Queries each provider's model list API and auto-infers capability profiles.
"""

import logging
import random as _random

import httpx
import litellm
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.db import ModelCapability, Provider
from app.providers.local_transport import local_transport_ready, probe_completion
from app.providers.ollama_endpoint import ollama_endpoint
from app.routing.capability_inference import infer_capability_profile

logger = logging.getLogger(__name__)


async def scan_provider_models(db: AsyncSession, provider: Provider) -> list[dict]:
    """
    Fetch model list from provider, infer capability profiles, upsert to DB.
    Returns list of discovered model dicts.
    """
    models = await _fetch_model_list(provider)
    if not models:
        logger.warning(f"No models discovered for provider {provider.id}")
        return []

    # Delete existing inferred profiles (keep manual ones)
    await db.execute(
        delete(ModelCapability).where(
            ModelCapability.provider_id == provider.id,
            ModelCapability.source == "inferred",
        )
    )

    # v3.4.1: provider modules can declare aliases per canonical model.
    # When set, scanner persists them on the capability row and the
    # router matches model_id OR (X IN aliases). grok_web is the
    # current consumer (eliminates the bare-vs-prefixed double-row
    # workaround); other providers remain alias-less unless their
    # module ships a SUPPORTED_MODEL_ALIASES dict.
    aliases_map: dict[str, list[str]] = {}
    try:
        if provider.provider_type == "grok-web":
            from app.providers.grok_web import SUPPORTED_MODEL_ALIASES

            aliases_map = dict(SUPPORTED_MODEL_ALIASES)
    except ImportError:
        aliases_map = {}

    upserted = []
    for model_id in models:
        profile = infer_capability_profile(
            provider.id, provider.provider_type, model_id, provider.priority
        )
        cap = ModelCapability(
            provider_id=provider.id,
            model_id=model_id,
            tasks=profile.tasks,
            latency=profile.latency,
            cost_tier=profile.cost_tier,
            safety=profile.safety,
            context_length=profile.context_length,
            regions=profile.regions,
            modalities=profile.modalities,
            native_reasoning=profile.native_reasoning,
            source="inferred",
            aliases=aliases_map.get(model_id, []),
        )
        db.add(cap)
        upserted.append(
            {
                "model_id": model_id,
                "tasks": profile.tasks,
                "cost_tier": profile.cost_tier,
                "native_reasoning": profile.native_reasoning,
                "aliases": aliases_map.get(model_id, []),
            }
        )

    await db.commit()
    logger.info(f"Scanned {len(upserted)} models for provider {provider.id}")
    return upserted


async def _fetch_model_list(provider: Provider) -> list[str]:
    """Fetch model IDs from provider API."""
    if not local_transport_ready(provider):
        logger.warning("Local model discovery needs a direct connection. Check NO_PROXY.")
        return []
    try:
        match provider.provider_type:
            case "anthropic":
                return await _fetch_anthropic_models(provider)
            case "claude-oauth":
                return await _fetch_claude_oauth_models(provider)
            case "ChatGPT-oauth-plan":
                return await _fetch_codex_oauth_models(provider)
            case "cohere":
                return await _fetch_cohere_models(provider)
            case "openai" | "compatible" | "grok" | "openrouter":
                return await _fetch_openai_models(provider)
            case "cursor-oauth":
                return await _fetch_cursor_oauth_models(provider)
            case "google":
                return await _fetch_google_models(provider)
            case "ollama":
                return await _fetch_ollama_models(provider)
            case "vertex":
                return _vertex_default_models()
            case "grok-web":
                # v3.2.0: grok.com web subscription. No public model-list
                # API; the web UI hardcodes a fixed set tied to modeId.
                # Lite plan exposes grok-3 (fast) and grok-4 (expert);
                # Premium adds grok-4-super. Return the conservative two
                # so all subscriptions get a usable scan result.
                from app.providers.grok_web import SUPPORTED_MODELS

                return list(SUPPORTED_MODELS)
            case _:
                return []
    except Exception as e:
        logger.warning(f"Model scan failed for {provider.id}: {e}")
        return []


async def _fetch_anthropic_models(provider: Provider) -> list[str]:
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            "https://api.anthropic.com/v1/models",
            headers={"x-api-key": provider.api_key, "anthropic-version": "2023-06-01"},
        )
        resp.raise_for_status()
        data = resp.json()
        return [m["id"] for m in data.get("data", [])]


async def _fetch_claude_oauth_models(provider: Provider) -> list[str]:
    """Claude Pro Max tokens can't use x-api-key; Bearer + CC beta flags only.

    v2.7.6: on 401, attempt one refresh-and-retry via refresh_and_persist.
    Caller (scan_provider_models) provides a DB session that we use to
    persist the rotated tokens. Falls back gracefully if the refresh fails."""
    from app.models.database import AsyncSessionLocal
    from app.providers.claude_oauth import PLATFORM_BASE_URL, build_headers
    from app.providers.claude_oauth_flow import OAuthFlowError, refresh_and_persist

    current_token = provider.api_key or ""
    refreshed = False
    while True:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            resp = await client.get(
                f"{PLATFORM_BASE_URL}/v1/models",
                headers=build_headers(current_token),
            )
        if resp.status_code == 401 and not refreshed and provider.oauth_refresh_token:
            try:
                async with AsyncSessionLocal() as db:
                    from sqlalchemy import select

                    p = (
                        await db.execute(select(Provider).where(Provider.id == provider.id))
                    ).scalar_one()
                    result = await refresh_and_persist(p, db)
                    current_token = result.access_token
                    refreshed = True
                    continue
            except OAuthFlowError:
                pass
        resp.raise_for_status()
        data = resp.json()
        return [m["id"] for m in data.get("data", [])]


async def _fetch_codex_oauth_models(provider: Provider) -> list[str]:
    """Codex CLI / ChatGPT subscription model list.

    Hits ``chatgpt.com/backend-api/codex/models?client_version=...`` with
    the OAuth bearer + ``ChatGPT-Account-ID`` workspace header. The list
    is per-account-tier — Plus, Pro, Team and Enterprise see different
    slugs. ``client_version`` is required as a query parameter; the
    backend rejects requests without it.

    Mirrors the auto-refresh-on-401 retry from claude-oauth.
    """
    from app.models.database import AsyncSessionLocal
    from app.providers.codex_oauth import (
        CODEX_CLIENT_VERSION,
        CODEX_MODELS_URL,
        build_headers,
    )
    from app.providers.codex_oauth_flow import OAuthFlowError, refresh_and_persist

    cfg = provider.extra_config or {}
    account_id = cfg.get("chatgpt_account_id") if isinstance(cfg, dict) else None
    current_token = provider.api_key or ""
    refreshed = False
    while True:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                f"{CODEX_MODELS_URL}?client_version={CODEX_CLIENT_VERSION}",
                # /models is plain JSON, NOT SSE — override the default Accept
                # that build_headers sets for the streaming /responses path.
                headers=build_headers(
                    current_token,
                    chatgpt_account_id=account_id,
                    extra={"Accept": "application/json"},
                ),
            )
        if resp.status_code == 401 and not refreshed and provider.oauth_refresh_token:
            try:
                async with AsyncSessionLocal() as db:
                    from sqlalchemy import select

                    p = (
                        await db.execute(select(Provider).where(Provider.id == provider.id))
                    ).scalar_one()
                    result = await refresh_and_persist(p, db)
                    current_token = result.access_token
                    refreshed = True
                    continue
            except OAuthFlowError:
                pass
        resp.raise_for_status()
        data = resp.json()
        return [m["slug"] for m in data.get("models", []) if m.get("slug")]


async def _fetch_cohere_models(provider: Provider) -> list[str]:
    """Cohere model list. Their /v1/models endpoint returns chat + embed +
    rerank models with an ``endpoints`` array indicating which surfaces
    each supports. We return all model ids; downstream routing filters
    by /v1/embeddings vs /v1/chat/completions surface based on
    model_capabilities.
    """
    base = provider.base_url or "https://api.cohere.com"
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            f"{base.rstrip('/')}/v1/models",
            headers={"Authorization": f"Bearer {provider.api_key}"},
        )
        resp.raise_for_status()
        data = resp.json()
        # Cohere shape: {"models": [{"name": "embed-english-v3.0", "endpoints": [...]}]}
        return [m["name"] for m in data.get("models", []) if m.get("name")]


async def _fetch_openai_models(provider: Provider) -> list[str]:
    base = provider.base_url or "https://api.openai.com"
    if provider.provider_type == "grok":
        base = "https://api.x.ai"
    elif provider.provider_type == "openrouter":
        # v3.1.3: OpenRouter's catalog at https://openrouter.ai/api/v1/models —
        # OpenAI-shape response. Operator doesn't need to set base_url
        # (litellm dispatches via the openrouter/ prefix), but the scanner
        # still needs a URL to hit for catalog discovery.
        base = "https://openrouter.ai/api"
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            f"{base.rstrip('/')}/v1/models",
            headers={"Authorization": f"Bearer {provider.api_key}"},
        )
        resp.raise_for_status()
        data = resp.json()
        return [m["id"] for m in data.get("data", [])]


async def _fetch_cursor_oauth_models(provider: Provider) -> list[str]:
    """v4.4.36: cursor-oauth's catalog comes from the cursor-bridge
    sidecar's ``/v1/models`` endpoint (the sidecar proxies through to
    Cursor's IDE backend with the operator's WorkOS token). Distinct
    from ``_fetch_openai_models`` because the stored base_url already
    ends in ``/v1`` (for litellm's api_base) — appending ``/v1/models``
    naively would produce ``/v1/v1/models`` and 404. We normalize the
    base before appending."""
    base = (provider.base_url or "http://llm-proxy2-cursor-bridge:3010/v1").rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            f"{base}/v1/models",
            headers={"Authorization": f"Bearer {provider.api_key}"},
        )
        resp.raise_for_status()
        data = resp.json()
        # Cursor's catalog has 130+ entries with tier suffixes
        # (-low/-medium/-high/-max, -fast, -thinking). Surface them all;
        # operators pick the variant they want via the Provider's
        # default_model or per-request via the chat completions ``model``.
        return [m["id"] for m in data.get("data", []) if isinstance(m.get("id"), str)]


async def _fetch_google_models(provider: Provider) -> list[str]:
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            f"https://generativelanguage.googleapis.com/v1beta/models?key={provider.api_key}"
        )
        resp.raise_for_status()
        data = resp.json()
        return [
            m["name"].replace("models/", "")
            for m in data.get("models", [])
            if "generateContent" in m.get("supportedGenerationMethods", [])
        ]


async def _fetch_ollama_models(provider: Provider) -> list[str]:
    base = (
        ollama_endpoint(provider)
        if settings.local_accel_enabled
        else provider.base_url or "http://localhost:11434"
    )
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(f"{base.rstrip('/')}/api/tags")
        resp.raise_for_status()
        data = resp.json()
        return [m["name"] for m in data.get("models", [])]


def _vertex_default_models() -> list[str]:
    return [
        "gemini-2.5-flash-002",
        "gemini-2.5-pro-002",
        "gemini-1.5-pro-002",
        "gemini-1.5-flash-002",
    ]


async def test_provider(provider: Provider) -> dict:
    """Send a minimal test request to verify provider is reachable."""
    if not local_transport_ready(provider):
        return {
            "success": False,
            "error": "Local model requests require a direct connection. Check NO_PROXY.",
            "billing_error": False,
            "hint": "local_proxy_not_excluded",
        }

    from app.routing.circuit_breaker import is_billing_error, record_failure, record_success
    from app.routing.router import build_litellm_kwargs, build_litellm_model

    # v2.7.2: claude-oauth bypasses litellm entirely — OAuth tokens need
    # Bearer auth + specific beta flags + the CC system-prompt marker that
    # litellm doesn't know about. Use the same direct httpx path
    # /v1/messages uses in production.
    if provider.provider_type == "claude-oauth":
        return await _test_claude_oauth(provider)
    if provider.provider_type == "ChatGPT-oauth-plan":
        return await _test_codex_oauth(provider)
    if provider.provider_type == "grok-web":
        return await _test_grok_web(provider)

    model = build_litellm_model(provider)
    kwargs = build_litellm_kwargs(provider)

    # Pre-flight: catch the common "no API key configured" case before we hit
    # litellm and get a 600-char Python traceback back. Anthropic/OpenAI/Grok
    # store the key on the provider row; ollama and compatible can be keyless.
    if (
        provider.provider_type
        in (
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
            "azure",
            "openrouter",
            "nvidia_nim",
        )
        and not provider.api_key
    ):
        return {
            "success": False,
            "error": (
                f"No API key configured for this {provider.provider_type} provider. "
                "Open the Edit modal and paste a key."
            ),
            "model": model,
            "billing_error": False,
            "hint": "missing_api_key",
        }

    # v3.0.32: shared helper. See resolve_chat_model_for_provider docstring
    # for the v3.0.27/30/31 bug history that motivated extracting this.
    from app.models.database import AsyncSessionLocal
    from app.routing.router import resolve_chat_model_for_provider

    async with AsyncSessionLocal() as _resolve_db:
        chat_model, skip_reason = await resolve_chat_model_for_provider(_resolve_db, provider)
    if skip_reason is not None:
        return {
            "success": True,
            "response": (
                f"Skipped — provider's default model "
                f"{provider.default_model!r} is embeddings-only and "
                "no chat models are scanned. Use POST /v1/embeddings "
                "to test the embeddings surface, or scan models first."
            ),
            "model": provider.default_model,
            "embedding_only": True,
        }
    if chat_model and chat_model != (provider.default_model or ""):
        model = build_litellm_model(provider, model_override=chat_model)

    try:
        result = await probe_completion(
            litellm.acompletion,
            provider,
            model=model,
            messages=[{"role": "user", "content": "Reply with: OK"}],
            max_tokens=5,
            stream=False,
            **kwargs,
        )
        text = result.choices[0].message.content or ""
        await record_success(provider.id)
        return {"success": True, "response": text, "model": model}
    except Exception as e:
        err_str = str(e)
        billing = is_billing_error(err_str)
        # Trim litellm's traceback to the first informative line for UI display
        short_err = err_str.split("\nTraceback", 1)[0].strip()
        if len(short_err) > 500:
            short_err = short_err[:500] + "…"
        await record_failure(provider.id, billing_error=billing)
        return {
            "success": False,
            "error": short_err,
            "error_detail": err_str,  # full trace still available to power-users
            "model": model,
            "billing_error": billing,
        }


async def _test_claude_oauth(provider: Provider) -> dict:
    """Smoke-test a claude-oauth provider against platform.claude.com directly.

    Mirrors what ``_complete_claude_oauth`` does in the real messages path —
    Bearer auth, CC beta flags, and the required system-prompt marker.
    """
    import httpx

    from app.api._messages_streaming import _inject_claude_code_system
    from app.providers.claude_oauth import PLATFORM_BASE_URL, build_headers
    from app.routing.circuit_breaker import is_billing_error, record_failure, record_success

    # v5.2.2 / Batch V3 — central default lookup; vendor-neutral fallback
    # asymmetry was caught during the v5.2 audit.
    from app.routing.litellm_binding import PROVIDER_DEFAULT_MODELS

    model = provider.default_model or PROVIDER_DEFAULT_MODELS.get(
        getattr(provider, "provider_type", "claude-oauth"),
        "claude-sonnet-4-6",
    )

    if not provider.api_key:
        return {
            "success": False,
            "error": "No OAuth access_token stored. Re-run the authorize flow.",
            "model": model,
            "billing_error": False,
            "hint": "missing_api_key",
        }

    body = _inject_claude_code_system(
        {
            "model": model,
            "max_tokens": 8,
            "messages": [{"role": "user", "content": "Reply with: OK"}],
        }
    )
    url = f"{PLATFORM_BASE_URL}/v1/messages?beta=true"

    # v5.0.21 — read per-provider 1M-context opt-out. Set on Max
    # accounts that haven't bought Anthropic Usage credits; without
    # this, even tiny probes return 429 "Usage credits are required
    # for long context requests."
    # v5.0.21 hotfix: identity-check rather than bool() — bool("false")
    # is True, which would silently invert operator intent.
    disable_long_context = (getattr(provider, "extra_config", None) or {}).get(
        "disable_long_context"
    ) is True

    # v2.7.6: refresh-and-retry once on 401 so admins see the real status
    from app.models.database import AsyncSessionLocal
    from app.providers.claude_oauth_flow import OAuthFlowError, refresh_and_persist

    current_token = provider.api_key
    refreshed = False
    try:
        while True:
            headers = {
                **build_headers(
                    current_token, model=model, disable_long_context=disable_long_context
                ),
                "Content-Type": "application/json",
            }
            async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as c:
                r = await c.post(url, json=body, headers=headers)
            if r.status_code == 401 and not refreshed and provider.oauth_refresh_token:
                try:
                    async with AsyncSessionLocal() as db:
                        from sqlalchemy import select

                        p = (
                            await db.execute(select(Provider).where(Provider.id == provider.id))
                        ).scalar_one()
                        result = await refresh_and_persist(p, db)
                        current_token = result.access_token
                        refreshed = True
                        continue
                except OAuthFlowError:
                    pass  # fall through to normal error path
            if r.status_code >= 400:
                err = f"{r.status_code}: {r.text[:400]}"
                billing = is_billing_error(err)
                await record_failure(provider.id, billing_error=billing)
                return {
                    "success": False,
                    "error": err,
                    "error_detail": err,
                    "model": model,
                    "billing_error": billing,
                }
            data = r.json()
            text = "".join(
                b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"
            )
            await record_success(provider.id)
            return {"success": True, "response": text, "model": model}
    except httpx.HTTPError as e:
        err_str = str(e)
        await record_failure(provider.id, billing_error=False)
        return {
            "success": False,
            "error": err_str,
            "error_detail": err_str,
            "model": model,
            "billing_error": False,
        }


async def _test_codex_oauth(provider: Provider) -> dict:
    """Smoke-test a codex-oauth provider against
    ``chatgpt.com/backend-api/codex/responses`` directly.

    The Codex backend requires ``stream: true`` (rejects non-stream calls
    with a 400), so we open a streaming POST and consume just enough
    events to confirm a clean ``response.completed`` arrives. Refreshes
    once on 401 via the rotated tokens, mirroring the claude-oauth path.
    """
    import json as _json

    import httpx

    from app.models.database import AsyncSessionLocal
    from app.providers.codex_oauth import (
        CODEX_RESPONSES_URL,
        build_headers,
    )
    from app.providers.codex_oauth_flow import OAuthFlowError, refresh_and_persist
    from app.routing.circuit_breaker import (
        is_billing_error,
        record_failure,
        record_success,
    )

    model = provider.default_model or "gpt-5.5"
    if not provider.api_key:
        return {
            "success": False,
            "error": "No OAuth access_token stored. Re-run the authorize flow.",
            "model": model,
            "billing_error": False,
            "hint": "missing_api_key",
        }

    cfg = provider.extra_config or {}
    account_id = cfg.get("chatgpt_account_id") if isinstance(cfg, dict) else None

    body = {
        "model": model,
        "instructions": "Reply briefly.",
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Reply with: OK"}],
            }
        ],
        "stream": True,
        "store": False,
    }

    current_token = provider.api_key
    refreshed = False
    try:
        while True:
            headers = build_headers(current_token, chatgpt_account_id=account_id)
            async with httpx.AsyncClient(timeout=30.0) as c:
                async with c.stream("POST", CODEX_RESPONSES_URL, headers=headers, json=body) as r:
                    if r.status_code == 401 and not refreshed and provider.oauth_refresh_token:
                        try:
                            async with AsyncSessionLocal() as db:
                                p = (
                                    await db.execute(
                                        select(Provider).where(Provider.id == provider.id)
                                    )
                                ).scalar_one()
                                result = await refresh_and_persist(p, db)
                                current_token = result.access_token
                                refreshed = True
                                continue
                        except OAuthFlowError:
                            pass
                    if r.status_code >= 400:
                        err_body = (await r.aread()).decode(errors="replace")
                        err = f"{r.status_code}: {err_body[:400]}"
                        billing = is_billing_error(err)
                        await record_failure(provider.id, billing_error=billing)
                        return {
                            "success": False,
                            "error": err,
                            "error_detail": err,
                            "model": model,
                            "billing_error": billing,
                        }
                    text_parts: list[str] = []
                    async for line in r.aiter_lines():
                        if not line or line.startswith("event:") or not line.startswith("data:"):
                            continue
                        try:
                            evt = _json.loads(line[5:].strip())
                        except ValueError:
                            continue
                        if evt.get("type") == "response.output_text.delta":
                            d = evt.get("delta")
                            if isinstance(d, str):
                                text_parts.append(d)
                        elif evt.get("type") == "response.completed":
                            await record_success(provider.id)
                            return {
                                "success": True,
                                "response": "".join(text_parts),
                                "model": model,
                            }
                    await record_failure(provider.id, billing_error=False)
                    return {
                        "success": False,
                        "error": "stream ended without response.completed",
                        "model": model,
                        "billing_error": False,
                    }
    except httpx.HTTPError as e:
        err_str = str(e)
        await record_failure(provider.id, billing_error=False)
        return {
            "success": False,
            "error": err_str,
            "error_detail": err_str,
            "model": model,
            "billing_error": False,
        }


# v5.0.18 — randomized smoke-test prompts. The pre-fix test always sent
# the literal string "Reply with: OK" which is exactly the kind of
# deterministic, easily-fingerprintable payload anti-bot systems hash
# to detect probe traffic. Operator observed: manual chat works in
# noVNC but the test consistently 403s. Hypothesis: Grok's anti-bot
# has the old test string on a signature list. Randomizing the prompt
# defeats payload fingerprinting while keeping the response shape
# easy to validate (any natural-language answer is "success").

_GROK_TEST_PROMPTS = (
    "What's your favorite color?",
    "What's a good name for a friendly robot?",
    "Tell me one fun fact about octopuses.",
    "What's a tasty pairing for grilled cheese?",
    "What's your favorite season?",
    "Name a planet that isn't Earth.",
    "What's a good gift for someone who loves cats?",
    "What's a creative name for a small bookshop?",
    "What's an interesting fact about the moon?",
    "What's a good word for 'happy'?",
    "Name a city you'd recommend visiting.",
    "What's your favorite kind of weather?",
)


async def _test_grok_web(provider: Provider) -> dict:
    """v3.2.0: smoke-test grok-web with a one-shot fast-mode chat call.

    Uses the operator's pasted cookies + conversation_id. On HTTP 401/403
    we surface a re-paste hint; on any other failure we record a circuit-
    breaker hit so repeated failures rotate the provider out of routing.

    v5.0.18: prompt is randomized per call (was a fixed "Reply with: OK"
    string that anti-bot signature-fingerprinted).
    """
    from app.providers.grok_web import (
        BRIDGE_PROBE_TIMEOUT_SEC,
        GrokWebAuthError,
        GrokWebError,
        bridge_challenge,
        complete_grok_web,
        probe_reply,
    )
    from app.routing.circuit_breaker import is_billing_error, record_failure, record_success

    model = provider.default_model or "grok-3"
    extra = provider.extra_config or {}
    if extra.get("bridge_url"):
        prompt, marker = bridge_challenge()
    else:
        prompt, marker = _random.choice(_GROK_TEST_PROMPTS), None
    try:
        result = await complete_grok_web(
            extra,
            messages=[{"role": "user", "content": prompt}],
            model=model,
            timeout=BRIDGE_PROBE_TIMEOUT_SEC if extra.get("bridge_url") else 30.0,
        )
        text = probe_reply(result, marker)
        await record_success(provider.id)
        return {"success": True, "response": text, "model": model}
    except GrokWebAuthError as e:
        err = str(e)
        await record_failure(provider.id, billing_error=False)
        return {
            "success": False,
            "error": err,
            "error_detail": err,
            "model": model,
            "billing_error": False,
            "hint": "expired_cookies",
        }
    except GrokWebError as e:
        err = str(e)
        billing = is_billing_error(err)
        await record_failure(provider.id, billing_error=billing)
        return {
            "success": False,
            "error": err,
            "error_detail": err,
            "model": model,
            "billing_error": billing,
        }
