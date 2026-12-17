"""
/v1/messages — Anthropic-format endpoint (same path as v1).
Handles both streaming and non-streaming responses.
"""

import logging
import time
from typing import Optional as Optional

import httpx as httpx
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api._messages_dispatch import (
    _select_excluding,
    dispatch_claude_oauth_chain,
    # v5.22.37 — unused HERE since the dispatch arms moved to
    # _messages_response_dispatch.py, but deliberately retained: two source-grep
    # guards assert these names appear in messages.py
    # (test_v4438_refactor_split::test_messages_delegates_cascade and
    # test_v5201_refusal_cascade). Removing them — e.g. via a blanket
    # `ruff --fix` — breaks those tests silently. If you want them gone, repoint
    # the guards at tests/unit/_handler_surface.py first.
    try_cascade_dispatch,  # noqa: F401
)
from app.api._messages_response_dispatch import (
    MessagesDispatchCtx,
    dispatch_non_streaming,
    dispatch_streaming,
)
from app.api._messages_streaming import _stream_cot_anthropic, _webhook_completion_anthropic
from app.api.image_utils import has_images_anthropic, strip_images_anthropic
from app.config import settings
from app.cot.sse import anthropic_text_response, anthropic_text_sse
from app.cot.sse import anthropic_tool_response as anthropic_tool_response
from app.cot.sse import anthropic_tool_sse as anthropic_tool_sse
from app.cot.sse import anthropic_tools_response as anthropic_tools_response
from app.cot.sse import anthropic_tools_sse as anthropic_tools_sse
from app.cot.tool_emulation import build_anthropic_tool_prompt as build_anthropic_tool_prompt
from app.cot.tool_emulation import call_with_tool_prompt as call_with_tool_prompt
from app.cot.tool_emulation import normalize_anthropic_messages as normalize_anthropic_messages
from app.cot.tool_emulation import parse_tool_calls as parse_tool_calls
from app.cot.tool_emulation import strip_thinking as strip_thinking
from app.models.database import get_db
from app.monitoring.helpers import record_outcome
from app.observability.otel import llm_span
from app.routing.aliases import resolve_alias as resolve_alias
from app.routing.litellm_binding import OWN_DISPATCHER_PROVIDER_TYPES, clamp_thinking_budget
from app.routing.local_egress import local_egress, local_egress_scope
from app.routing.retry import acompletion_with_retry  # noqa: F401  (see above)
from app.routing.router import select_provider as select_provider
from app.utils.disconnect_watchdog import watch_for_disconnect

logger = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(local_egress_scope)])


# pool-leak-audit: watchdog+bounded
# The watch_for_disconnect dep cancels the handler on client abort;
# LLM streams are bounded by upstream provider timeouts (~60s max).
# See v5.7.17 and CHANGELOG v5.21.8.
@router.post("/v1/messages")
async def messages(
    request: Request,
    background_tasks: BackgroundTasks,
    # v5.7.17 — client-disconnect watchdog. Runs in parallel with the
    # handler; on disconnect cancels the handler task so ``async with
    # db: ...`` releases the DB connection. Closes the supervisor DB
    # pool leak (2026-06-16). Listed BEFORE db so the watchdog is set
    # up before any session is checked out.
    # v5.21.14 — db BEFORE _watchdog so FastAPI's LIFO dep-cleanup closes
    # get_db LAST, after the watchdog has already stopped its watcher. Stops
    # a client-disconnect cancel from interrupting session.close() and leaking
    # a pool slot (same fix proven stable in cluster.py v5.21.12). Do NOT reorder.
    db: AsyncSession = Depends(get_db),
    _watchdog: None = Depends(watch_for_disconnect),
    x_api_key: str | None = Header(None, alias="x-api-key"),
    llm_hint: str | None = Header(None, alias="llm-hint"),
    x_session_id: str | None = Header(None, alias="x-session-id"),
    x_cot_iterations: str | None = Header(None, alias="x-cot-iterations"),
    x_cot_verify: str | None = Header(None, alias="x-cot-verify"),
    x_cot_samples: str | None = Header(None, alias="x-cot-samples"),
    x_cot_mode: str | None = Header(None, alias="x-cot-mode"),
    x_webhook_url: str | None = Header(None, alias="x-webhook-url"),
    anthropic_beta: str | None = Header(None, alias="anthropic-beta"),
    x_cache: str | None = Header(None, alias="x-cache"),
    x_cache_ttl: str | None = Header(None, alias="x-cache-ttl"),
    x_hedge: str | None = Header(None, alias="x-hedge"),
    x_cot_cascade: str | None = Header(None, alias="x-cot-cascade"),
    x_context_strategy: str | None = Header(None, alias="x-context-strategy"),
    x_conversation_id: str | None = Header(None, alias="x-conversation-id"),
    x_memory_tag: str | None = Header(None, alias="x-memory-tag"),
):
    # v5.7.18/v5.7.23 — pre-route setup extracted to
    # ``_handler_shared`` (was ``_messages_pre_route`` in v5.7.18;
    # Phase 2 lifted to shared with /v1/chat/completions). Behavior
    # unchanged; see the helper module for what fires here.
    from app.api._handler_shared import prepare_request_context

    key_record = await prepare_request_context(
        request,
        db,
        x_api_key,
        endpoint="messages",
        x_conversation_id=x_conversation_id,
        x_memory_tag=x_memory_tag,
    )

    body = await request.json()
    # v5.7.19/v5.7.23 — Phase 1 sub-block 2 was ``normalize_request_body``
    # in ``_messages_pre_route``; Phase 2 lifted it to ``_handler_shared``
    # so /v1/chat/completions uses the same logic. Behavior unchanged.
    from app.api._handler_shared import normalize_request_body

    body, _orig_request_model, parsed_slug, is_auto, alias = await normalize_request_body(
        body,
        x_webhook_url,
        db,
        endpoint="messages",
        llm_hint=llm_hint,
    )
    messages_list = body.get("messages", [])
    stream = body.get("stream", False)
    # v5.21.6 — buffered-cascade mode detection extracted to
    # ``_buffered_cascade_mode.detect_buffered_cascade_mode``. See that
    # module for the trade-off table (buffered vs buffered-heartbeat vs
    # pass-through).
    # v5.21.9 — this function no longer touches resp_headers directly
    # (it's not yet built at this point). Returns the header VALUE; we
    # stash it and apply after resp_headers exists (~line 476).
    from app.api._buffered_cascade_mode import detect_buffered_cascade_mode

    _buffered_cascade_stream, _buffered_cascade_heartbeat, _buffered_cascade_mode_hdr = (
        detect_buffered_cascade_mode(
            stream,
            key_record,
        )
    )
    if _buffered_cascade_stream:
        stream = False  # rest of the handler runs non-streaming
    max_tokens = body.get("max_tokens", 1024)
    system = body.get("system")
    thinking = body.get("thinking")
    # v5.6.0 / v5.7.1 / v5.6.1 — proxy-injected tools.
    #
    # v5.6.0: Anthropic-shape tool injection on /v1/messages (non-stream).
    # v5.7.1: switched to ``inject_anthropic_async`` which sources
    #   from BOTH the static registry (Excel) AND the FastMCP
    #   aggregator bridge (markitdown + future sub-server tools).
    # v5.6.1: lifted the ``if not stream`` gate. Streaming requests
    #   now get the same tool injection. Round-trip works via the
    #   client-side flow:
    #     1. Stream emits ``tool_use`` for the proxy tool.
    #     2. Client sends a follow-up /v1/messages with placeholder
    #        ``tool_result`` block.
    #     3. ``patch_inbound_tool_results`` (called BEFORE upstream
    #        dispatch) detects the tool_use → tool_result pair, runs
    #        the proxy tool server-side, and patches the placeholder
    #        with the real output. Upstream model never sees the
    #        placeholder.
    _proxy_tools_injected = False
    if local_egress.get() is None:
        # v5.7.4 — propagate the API key's MCP policy into the
        # ContextVar the FastMCP wrapper consults so the bridge's
        # list_tools / call_tool round-trip filters by the same
        # allow/deny rules that the /mcp endpoint enforces. Without
        # this, Path B injection would expose tools the key is denied.
        _policy_token = None
        try:
            from app.mcp_server.server import current_mcp_policy

            _policy_token = current_mcp_policy.set(
                {
                    "mcp_tools_allow": getattr(key_record, "mcp_tools_allow", None),
                    "mcp_tools_deny": getattr(key_record, "mcp_tools_deny", None),
                    "mcp_schema_token_budget": getattr(
                        key_record,
                        "mcp_schema_token_budget",
                        None,
                    ),
                }
            )
        except Exception:
            pass  # mcp module not available (graceful)
        try:
            from app.proxy_tools import inject_anthropic_async

            await inject_anthropic_async(body)
            _proxy_tools_injected = True
        except Exception as exc:
            logger.warning("proxy_tools.inject_failed err=%s", exc)
        # v5.6.1 — server-side tool_result patcher for streaming
        # round-trips. When a streaming client receives a tool_use it
        # can't execute, it sends a follow-up /v1/messages with a
        # placeholder tool_result. We detect the (tool_use →
        # tool_result) pair, execute the real tool, and replace the
        # placeholder content BEFORE the upstream model sees it.
        try:
            from app.proxy_tools import patch_inbound_tool_results

            _patched = await patch_inbound_tool_results(body.get("messages") or [])
            if _patched:
                logger.info("proxy_tools.tool_result_patched count=%d", _patched)
        except Exception as exc:
            logger.warning("proxy_tools.patch_inbound_failed err=%s", exc)
        # Note: we INTENTIONALLY do not reset _policy_token here.
        # The response interception path (find_proxy_tool_use_async +
        # run_tool) also goes through the FastMCP wrapper and needs
        # the policy visible. The contextvar dies with the request
        # naturally when the handler returns.

    # v5.7.1 — system-prompt augmentation. Per-key opt-in flag in
    # ``api_keys.system_prompt_mcp_augmentation``. When True AND
    # tools were injected, prepend a one-line nudge to ``body["system"]``
    # telling the model that proxy-injected tools exist and to prefer
    # them over saying "I can't read X". Default off — operator opts
    # in per key.
    if _proxy_tools_injected and getattr(key_record, "system_prompt_mcp_augmentation", False):
        try:
            _MCP_NUDGE = (
                "You have access to proxy-injected tools for reading "
                "Excel/Word/PDF/PowerPoint/HTML/EPUB documents, "
                "fetching URLs, and converting documents to markdown. "
                "When the user asks about content that would benefit "
                'from these tools, call them instead of saying "I '
                'can\'t read X" or "I don\'t have access".'
            )
            existing_system = body.get("system")
            if isinstance(existing_system, str):
                body["system"] = _MCP_NUDGE + "\n\n" + existing_system
            elif isinstance(existing_system, list):
                # Anthropic also accepts a list-of-text-blocks shape
                body["system"] = [{"type": "text", "text": _MCP_NUDGE}] + existing_system
            else:
                body["system"] = _MCP_NUDGE
            system = body.get("system")
        except Exception as exc:
            logger.warning("proxy_tools.system_nudge_failed err=%s", exc)

    # v5.20.0 — refusal_prompt_hardening. Per-key opt-in that appends
    # "if you can't fulfill this, reply with REFUSED: <reason>"
    # instructions to body["system"]. Makes silent task substitution
    # ("I can't write X but here's Y") machine-detectable so the
    # response-tail can log/retry deterministically. Independent of
    # the v5.7.1 MCP nudge; a key can enable both.
    if getattr(key_record, "refusal_prompt_hardening", False):
        try:
            from app.refusal_detection import REFUSAL_HARDENING_INSTRUCTION

            existing_system = body.get("system")
            if isinstance(existing_system, str):
                body["system"] = REFUSAL_HARDENING_INSTRUCTION + "\n\n" + existing_system
            elif isinstance(existing_system, list):
                body["system"] = [
                    {"type": "text", "text": REFUSAL_HARDENING_INSTRUCTION}
                ] + existing_system
            else:
                body["system"] = REFUSAL_HARDENING_INSTRUCTION
            system = body.get("system")
        except Exception as exc:
            logger.warning("refusal_detection.hardening_failed err=%s", exc)
    tools = body.get("tools")
    # v5.22.7 — litellm adapters need OpenAI-shaped tools; `tools` stays in the
    # caller's Anthropic shape because the claude-oauth path converts it itself.
    from app.api._oauth_chat_translate import normalize_tools_for_litellm

    litellm_tools = normalize_tools_for_litellm(tools)

    from app.api._request_pipeline import (
        apply_context_compression,
        apply_privacy_filters,
        build_base_response_headers,
        build_hint_with_auto_task,
    )

    messages_list, _pii_masked_count = apply_privacy_filters(messages_list, body)
    # v5.21.2 — inject the per-key default refuse-tolerance dim into the
    # LMRH-Hint header when the caller didn't already specify one.
    # Caller-passed value ALWAYS wins over the per-key default. Header
    # injection happens BEFORE build_hint_with_auto_task so the parser
    # sees a single unified string.
    # v5.21.9 — stash whether we injected, apply header after
    # resp_headers is built (~line 479). Prior code touched
    # resp_headers here → UnboundLocalError for any key with a
    # ``default_refuse_tolerance`` set (latent bug, no key had it in
    # prod yet — caught by v5.21.9's regression pin).
    _key_rt_default = getattr(key_record, "default_refuse_tolerance", None)
    _lmrh_dim_injected: str | None = None
    if _key_rt_default and (llm_hint or "").find("refuse-tolerance=") < 0:
        _rt_dim = f"refuse-tolerance={_key_rt_default}"
        llm_hint = f"{llm_hint};{_rt_dim}" if llm_hint else _rt_dim
        _lmrh_dim_injected = "refuse-tolerance"
    hint, auto_task = await build_hint_with_auto_task(llm_hint, messages_list)
    has_tools = bool(tools)
    has_images = has_images_anthropic(messages_list)

    # v3.9.5 (#267 Phase 8) — memory injection moved here from pre-route
    # to post-route so we can gate on route.provider.memory_disabled.
    # The actual inject call site is below, after Phase 6 flush and
    # cross-family body rewrite, but before Fix B translation (which
    # consumes Anthropic-shape body['system']).
    _mem_injected = False

    # v5.7.19 — suffix-strip + embedding guard + auto-resolution moved
    # into ``normalize_request_body`` above. parsed_slug, is_auto, alias
    # are unpacked at the call site.
    # v3.0.x refactor: provider selection + 503 conversion + auto-model
    # resolution moved into _request_pipeline shared helpers. Both
    # /v1/messages and /v1/chat/completions now go through the same code
    # path here — prevents future divergence bugs like the v3.0.99
    # gemini-routing-to-claude-oauth incident.
    from app.api._accelerator_queue import queue_or_refuse, replay_if_requested
    from app.api._compliance_handler import raise_for_no_substitute_exception
    from app.api._request_pipeline import (
        resolve_auto_model_into_body,
        select_provider_with_503,
    )

    # v5.0.0 → v5.0.9 — `ComplianceNoSubstituteError` / `…NoLocalProviderError`
    # → 503 conversion extracted to ``_compliance_handler.raise_for_no_substitute_exception``.
    # The except catches both because NoLocalProvider is a subclass.
    from app.compliance import ComplianceNoSubstituteError
    from app.resources.errors import ResourceUnavailable

    if replay := await replay_if_requested(db, request, key_record):
        return replay
    try:
        route = await select_provider_with_503(
            db,
            hint,
            has_tools=has_tools,
            has_images=has_images,
            key_record=key_record,
            parsed_slug=parsed_slug,
            alias=alias,
            detailed_503=True,
            messages=body.get("messages"),
            # v5.22.13 — let the router skip providers whose model cannot
            # emit this many output tokens, instead of discovering it as an
            # upstream client-error rejection that trips their breaker.
            requested_max_tokens=max_tokens,
        )
    except ResourceUnavailable as exc:
        return await queue_or_refuse(exc, db, request, key_record, body, messages_list, hint)
    except ComplianceNoSubstituteError as _exc:
        await raise_for_no_substitute_exception(
            _exc,
            request=request,
            db=db,
            key_record=key_record,
            orig_request_model=_orig_request_model,
        )

    # v3.9.1 (#269 Fix A) — Safety net for cross-family fallback to
    # non-OpenAI-shape providers (e.g. Gemini, Cohere) when the request
    # carries Anthropic-shape tool_use/tool_result content. The B
    # translator below covers OpenAI-shape targets; everything else
    # would still 400 on the upstream, so we walk past those providers
    # until either an OpenAI-shape provider is picked (Fix B handles it)
    # or every cross-family path is exhausted — 503 cleanly in the
    # latter case rather than burning upstream cost on guaranteed-400.
    from app.routing.tool_content import (
        has_anthropic_tool_content,
    )

    # Provider types that speak the OpenAI wire shape, so an Anthropic
    # tool-using conversation can be translated for them.
    #
    # v5.22.42 (BUG-097) — ``compatible`` and ``cursor-oauth`` were missing.
    # ``compatible`` is the project's GENERIC "OpenAI-compatible endpoint" type;
    # ``litellm_binding.py:203`` maps it straight to the ``openai`` provider
    # ("OpenAI-compatible uses openai provider with custom base_url"). Omitting
    # it meant a tool-using Anthropic request that fell back to any
    # self-hosted or third-party OpenAI-compatible endpoint got a spurious
    # 503 "non-translatable upstream" for a provider that could have served it.
    # A hand-maintained allowlist that forgets the generic case is the worst
    # one to forget.
    #
    # NOT derived from ``PROVIDER_TYPE_TO_LITELLM``, though that is tempting:
    # only four types map to ``openai`` there, while ten of the entries below
    # map to their own litellm provider (openrouter, groq, mistral, …) and are
    # nonetheless OpenAI-wire-shaped. The binding map's target is not the wire
    # shape, so deriving from it would drop ten correct entries to fix two.
    #
    # Own-dispatcher types (``claude-oauth``, ``grok-web``, retired
    # ``ChatGPT-oauth-plan``) never reach the litellm path, so their presence or
    # absence here is inert; ``grok-web`` is listed for historical reasons.
    _openai_shape_providers = {
        "openai",
        "openrouter",
        "grok",
        "grok-bridge",
        "grok-web",
        "groq",
        "mistral",
        "perplexity",
        "ollama",
        "deepseek",
        "fireworks",
        "compatible",
        "cursor-oauth",
    }
    _anthropic_types = {"anthropic", "claude-oauth"}
    _has_tool_blocks = has_anthropic_tool_content(messages_list)
    _cross_family_skipped: list[str] = []
    if _has_tool_blocks:
        while (
            route.cross_family_fallback
            and route.profile.provider_type not in _anthropic_types
            and route.profile.provider_type not in _openai_shape_providers
        ):
            _cross_family_skipped.append(route.provider.name)
            tried_ids = {route.provider.id, *(getattr(route, "_tried_ids", []) or [])}
            try:
                route = await _select_excluding(
                    db,
                    hint,
                    has_tools,
                    has_images,
                    key_record.key_type,
                    tried_ids,
                    api_key_id=key_record.id,
                )
            except Exception:
                raise HTTPException(
                    503,
                    "Cross-family fallback to a non-translatable upstream "
                    "for a tool-using Anthropic request. Providers skipped: "
                    f"{', '.join(_cross_family_skipped)}",
                )

    body = resolve_auto_model_into_body(body, route, is_auto)

    # v3.0.36: cross-family fallback — rewrite body['model'] to the resolved
    # served model for the claude-oauth dispatcher (which reads body['model']
    # not route.litellm_model). Original requested model surfaced in
    # LLM-Capability response header.
    if route.cross_family_fallback and route.served_model_native:
        body = {**body, "model": route.served_model_native}

    # v3.9.3 (#267) Phase 6 — proxy-side caller-memory provider flush.
    # All routing decisions (incl. cross-family fallback + safety-net
    # walking) are now final. If the memory marker shows a different
    # provider was the last writer for this (api_key, conversation,
    # tag), emit a best-effort flush to that old provider and bump the
    # marker. Silent degrade on failure — never breaks live traffic.
    from app.memory.flush import maybe_flush_provider_memory

    if local_egress.get() is None:
        await maybe_flush_provider_memory(
            db,
            api_key_id=key_record.id,
            conversation_id=x_conversation_id,
            memory_tag=x_memory_tag,
            new_provider_id=route.provider.id,
        )

    # v3.8.9 (#267) Phase 4 — proxy-side caller-memory injection.
    # Relocated here in v3.9.5 (Phase 8) so we can gate on the chosen
    # provider's memory_disabled flag. Must run BEFORE Fix B translation
    # below (which consumes Anthropic-shape body['system']).
    # Silent degrade on any store error.
    if local_egress.get() is None and not getattr(route.provider, "memory_disabled", False):
        from app.memory.inject import maybe_inject_memory

        body, _mem_injected = await maybe_inject_memory(
            db,
            body=body,
            api_key_id=key_record.id,
            conversation_id=x_conversation_id,
            memory_tag=x_memory_tag,
            endpoint="messages",
        )
        if _mem_injected:
            # Re-extract since we may have just prepended to system / messages.
            system = body.get("system")
            messages_list = body.get("messages", messages_list)

    # v5.7.20 — Phase 1 sub-block 3 of the messages.py extract: the
    # Anthropic→OpenAI body translation block moved into
    # ``_messages_pre_route.translate_to_openai_if_needed``. Behavior
    # unchanged; the helper returns the (possibly translated) body
    # + system + messages_list + tools + ``translated`` flag.
    from app.api._messages_pre_route import translate_to_openai_if_needed

    body, system, messages_list, tools, _cross_family_translated = translate_to_openai_if_needed(
        body=body,
        route=route,
        system=system,
        messages_list=messages_list,
        tools=tools,
        has_tool_blocks=_has_tool_blocks,
        has_images=has_images,
    )

    # OTEL GenAI span: routing-decision metadata (no-op if OTLP endpoint unset)
    with llm_span(
        operation="chat",
        provider_type=route.profile.provider_type,
        requested_model=body.get("model") or "",
        resolved_model=route.litellm_model,
        lmrh_hint=llm_hint,
        cot_engaged=route.cot_engaged,
        unmet_hints=route.unmet_hints,
        extra={"gen_ai.request.max_tokens": max_tokens},
    ):
        pass

    # Build extra kwargs for litellm
    extra = {**route.litellm_kwargs, "max_tokens": max_tokens}
    if system:
        extra["system"] = system
    if litellm_tools:
        extra["tools"] = litellm_tools
    # Native reasoning injection:
    # - Gemini 2.5 / o-series: inject from router-computed params
    # - Anthropic extended-thinking: forward the client's `thinking` block as-is
    if route.native_thinking_params:
        extra.update(route.native_thinking_params)
        # v5.3.7 — keep Gemini thinking budget below max_tokens (empty-success fix)
        clamp_thinking_budget(extra)
    elif thinking and route.profile.provider_type == "anthropic":
        extra["thinking"] = thinking

    # Forward anthropic-beta header when routing to Anthropic — some cache
    # directives (e.g. 1-hour TTL) require this. No-op for other providers.
    if anthropic_beta and route.profile.provider_type == "anthropic":
        extra["extra_headers"] = {"anthropic-beta": anthropic_beta}

    # v5.21.3 — heartbeat mode early-return. When both
    # ``refusal_retry_enabled`` AND
    # ``refusal_retry_streaming_heartbeat`` are on for this key AND the
    # caller asked for stream=true, delegate to the buffered-cascade
    # streaming helper which returns a StreamingResponse whose
    # generator emits SSE keepalive frames DURING the dispatch. Skips
    # the rest of the handler (tool hops, memory injection, MCP
    # injection, response tail) — that's the documented trade-off.
    # v5.21.0 no-heartbeat mode falls through unchanged.
    # v5.21.9 — early-return moved BELOW resp_headers construction (was
    # here in v5.21.3, referenced resp_headers before it existed →
    # UnboundLocalError for any key with refusal_retry_streaming_heartbeat=True).
    # Real early-return is at "buffered-heartbeat early-return v5.21.9"
    # marker below.

    vision_routed_count = 0
    if route.vision_stripped:
        if local_egress.get() is not None:
            raise HTTPException(422, "The selected local provider cannot process images.")
        if settings.vision_route_enabled:
            from app.api.vision_route import transcribe_anthropic

            messages_list, vision_routed_count = await transcribe_anthropic(
                messages_list,
                db,
                exclude_provider_id=route.provider.id,
            )
        else:
            messages_list = strip_images_anthropic(messages_list)

    messages_list, context_strategy_applied = await apply_context_compression(
        messages_list,
        route=route,
        x_context_strategy=x_context_strategy,
        extra=extra,
        system=str(system or ""),
    )

    resp_headers = build_base_response_headers(
        route=route,
        auto_task=auto_task,
        vision_routed_count=vision_routed_count,
        context_strategy_applied=context_strategy_applied,
        pii_masked_count=_pii_masked_count,
        hint=hint,
        max_tokens=max_tokens,
    )
    # v5.21.9 — apply the buffered-cascade mode header stashed at
    # request entry (see line 120 area). Was previously mutated
    # directly into resp_headers by detect_buffered_cascade_mode,
    # which required resp_headers to already exist. Bug: it didn't.
    if _buffered_cascade_mode_hdr:
        resp_headers["X-Refusal-Cascade-Mode"] = _buffered_cascade_mode_hdr
    # v5.21.9 — same class as above: v5.21.2 injected the LMRH dim
    # header directly into resp_headers before it existed.
    if _lmrh_dim_injected:
        resp_headers["X-LMRH-Injected-Dim"] = _lmrh_dim_injected

    # buffered-heartbeat early-return v5.21.9 — moved here (from ~line 447)
    # so resp_headers is populated when the StreamingResponse is built.
    if _buffered_cascade_heartbeat:
        # v5.22.4 release boundary — free the connection before this stream.
        try:
            await db.commit()
        except Exception:
            pass
        from app.api._buffered_cascade_stream import (
            run_buffered_cascade_stream_with_heartbeat,
        )

        return StreamingResponse(
            run_buffered_cascade_stream_with_heartbeat(
                route=route,
                key_record=key_record,
                messages_list=messages_list,
                extra=extra,
                system=system,
                max_tokens=max_tokens,
                has_images=has_images,
                hint=hint,
                db=db,
            ),
            media_type="text/event-stream",
            headers=resp_headers,
        )
    # v2.8.0 — surface the slug-shortcut + auto-routing decision so clients
    # can introspect what happened (parity with OpenRouter's response.model).
    if parsed_slug.sort_mode:
        resp_headers["X-Sort-Mode"] = parsed_slug.sort_mode
    if is_auto:
        resp_headers["X-Auto-Routed"] = f"{route.provider.name}:{route.profile.model_id}"
    if _mem_injected:
        resp_headers["X-Caller-Memory"] = "injected"
    if _cross_family_skipped:
        resp_headers["X-Cross-Family-Skipped"] = ",".join(_cross_family_skipped)
    if _cross_family_translated:
        resp_headers["X-Cross-Family-Translated"] = "anthropic->openai"
    # Budget visibility headers (soft-cap warning, remaining $ today/this hour)
    if key_record.budget_status is not None:
        from app.budget.tracker import warnings_for

        resp_headers.update(warnings_for(key_record.budget_status))

    # v5.0.0 — compliance substitution disclosure (decision 8 + 15 + 23).
    # When the router pre-filter forced a substitution, surface the 7
    # X-Compliance-* headers + audit row, and prepare the SSE-prelude
    # payload for the streaming paths below.
    # v5.0.9 — substitution disclosure extracted to
    # ``_compliance_handler.emit_substitution_disclosure_for_route``.
    from app.api._compliance_handler import emit_substitution_disclosure_for_route

    (
        _headers_to_merge,
        _compliance_disclosure,
        _compliance_wants_sse_prelude,
    ) = await emit_substitution_disclosure_for_route(
        request,
        db,
        route,
        key_record,
        _orig_request_model,
    )
    if _headers_to_merge:
        resp_headers.update(_headers_to_merge)

    # ── v5.22.4 RELEASE BOUNDARY (connection-hold leak fix, option A) ───────
    # All pre-dispatch DB work (auth, routing, memory inject, compliance
    # disclosure) is done above. COMMIT now to return the pooled aiosqlite
    # connection to the pool BEFORE the upstream dispatch/stream. Without
    # this, the open read-transaction from provider selection pins the
    # connection for the ENTIRE request — minutes on a stream (proven via
    # DB_POOL_TRACE: get_db sessions held 15-18 min) — exhausting the pool.
    # Verified mechanic: commit() checks the connection back in (checkedout
    # 1→0); the session stays usable and re-acquires lazily on the next db
    # op. The write-side helpers (record_outcome, maybe_extract_memory_writes)
    # now self-manage their own short sessions, so nothing pins THIS session
    # across the upstream wait.
    try:
        await db.commit()
    except Exception:
        pass

    # ── claude-oauth dispatch ──────────────────────────────────────────────
    # The claude-oauth provider-chain walk lives in _messages_dispatch.py
    # (extracted v3.10.9). It short-circuits the pipeline when the route is
    # claude-oauth and returns a Response; otherwise it returns (None, route)
    # with route advanced to a non-claude-oauth provider so we fall through
    # to the litellm path below.
    _route_pre_dispatch = route
    _oauth_response, route = await dispatch_claude_oauth_chain(
        route,
        body=body,
        db=db,
        key_record=key_record,
        resp_headers=resp_headers,
        stream=stream,
        max_tokens=max_tokens,
        llm_hint=llm_hint,
        hint=hint,
        has_tools=has_tools,
        has_images=has_images,
        conversation_id=x_conversation_id,
        memory_tag=x_memory_tag,
    )
    if _oauth_response is not None:
        return _oauth_response
    # v3.10.12 BUG-024: dispatch_claude_oauth_chain can advance `route`
    # to a litellm provider after exhausting the claude-oauth chain.
    # `extra` was built (above) from the pre-fallthrough route's
    # litellm_kwargs — swap in the NEW route's so the litellm dispatch
    # below uses the right credentials / base_url / headers, not the
    # dead OAuth provider's.
    if route is not _route_pre_dispatch:
        for _k in _route_pre_dispatch.litellm_kwargs:
            extra.pop(_k, None)
        extra.update(route.litellm_kwargs)

    # ── v3.2.0: grok-web dispatch ──────────────────────────────────────────
    # Operator's grok.com web subscription. Like claude-oauth/codex-oauth,
    # short-circuits the rest of the pipeline (no CoT, no tool emulation,
    # no cascade) — Grok serves a single text response and we return it.
    # v3.2.9: shared dispatcher in _grok_web_dispatch (was duplicated 1:1
    # in completions.py). See design.md "Subscription-as-a-provider pattern".
    # v5.0.23 / remediation Batch 2.5 — failover wiring: on a
    # failover-eligible failure (any GrokWebError that maps to 502 or
    # 429), the dispatcher returns None instead of raising. We
    # re-select a provider that excludes the failed grok-web id (the
    # router naturally picks OpenRouter for grok-3 next in priority)
    # and fall through to the litellm dispatch path below.
    if route.provider.provider_type == "grok-web":
        from app.api._grok_web_dispatch import dispatch_grok_web_anthropic

        gw_resp = await dispatch_grok_web_anthropic(
            route=route,
            body=body,
            stream=stream,
            resp_headers=resp_headers,
            db=db,
            key_record_id=key_record.id,
            t0=time.monotonic(),
            llm_hint=llm_hint,
        )
        if gw_resp is not None:
            return gw_resp
        # Failover — re-resolve route excluding the failed grok-web
        # provider. select_provider returns the next-priority match
        # (OpenRouter for grok-3 in the standard fleet config). If
        # nothing else can serve the request, propagate a 502 so the
        # caller knows the chain is exhausted.
        from app.routing.router import select_provider

        failed_id = route.provider.id
        new_route = await select_provider(
            db=db,
            hint=hint,
            has_tools=_has_tool_blocks,
            has_images=False,
            key_type=key_record.key_type or "standard",
            model_override=body.get("model"),
            exclude_provider_id=failed_id,
            # v5.22.22 — this failover falls through to the litellm
            # dispatch path, so a provider with its own dispatcher
            # must not be a candidate. Same reasoning as v5.22.21.
            excluded_provider_types=OWN_DISPATCHER_PROVIDER_TYPES,
        )
        if new_route is None or new_route.provider.provider_type == "grok-web":
            raise HTTPException(
                502,
                "grok-web upstream failed and no alternative provider "
                "is available for the requested model.",
            )
        logger.info(
            "grok_web.failover_to provider=%s (was=%s, model=%s)",
            new_route.provider.name,
            failed_id,
            body.get("model"),
        )
        # v5.0.23 — preserve the caller's model intent through the failover.
        # v5.22.22 — but ONLY when the new provider can actually serve it.
        # This was written for OpenRouter, where build_litellm_model maps
        # `grok-3` to `openrouter/x-ai/grok-3`. For any other target it forced
        # a nonsense pairing: 41 failovers in 24h on 2026-09-22 all produced
        # `anthropic/grok-3` on a claude-oauth provider. Clearing the flag is
        # also why the v5.22.21 cross-family guard missed this.
        from app.routing.litellm_binding import build_litellm_model as _bld
        from app.routing.router import failover_preserves_model

        if failover_preserves_model(new_route.provider, body.get("model")):
            new_route.cross_family_fallback = False
            new_route.served_model_native = None
            new_route.litellm_model = _bld(new_route.provider, body.get("model"))
        else:
            # Substitute the provider's own default and keep the
            # cross-family signal so disclosure headers stay honest.
            new_route.cross_family_fallback = True
            new_route.litellm_model = _bld(new_route.provider, None)
            logger.info(
                "grok_web.failover_model_substituted provider=%s type=%s requested=%s served=%s",
                new_route.provider.name,
                new_route.provider.provider_type,
                body.get("model"),
                new_route.litellm_model,
            )
        # v5.1.0 / Batch A4 — swap extra (litellm_kwargs) to the new
        # provider's. See completions.py for the rationale.
        for _k in list(route.litellm_kwargs.keys()):
            extra.pop(_k, None)
        extra.update(new_route.litellm_kwargs)
        route = new_route
        resp_headers["X-Grok-Web-Failover"] = "true"
        resp_headers["X-Grok-Web-Failover-Target"] = new_route.provider.provider_type
        # Fall through to the litellm dispatch path below with the
        # new route in scope.

    # Semantic cache — check before anything LLM-ish runs.
    # v3.5.x R1 (2026-05-09): orchestration extracted to
    # _request_pipeline.maybe_serve_from_cache so the same logic isn't
    # also copy-pasted into completions.py. Wire-format builders
    # (anthropic_text_sse / anthropic_text_response) are passed in.
    from app.api._request_pipeline import maybe_serve_from_cache

    cache_decision, cache_resp = await maybe_serve_from_cache(
        x_cache_header=x_cache,
        api_key_opt_in=bool(getattr(key_record, "semantic_cache_enabled", False)),
        key_type=key_record.key_type,
        route=route,
        has_tools=has_tools,
        webhook_url=x_webhook_url,
        body=body,
        messages_list=messages_list,
        system=system,
        tools=tools,
        x_cache_ttl_header=x_cache_ttl,
        tenant_id=key_record.id,
        endpoint="messages",
        text_sse_fn=anthropic_text_sse,
        text_response_fn=anthropic_text_response,
        resp_headers=resp_headers,
        stream=stream,
    )
    if cache_resp is not None:
        return cache_resp

    # Webhook async: fire-and-forget completion, return 202 immediately
    if x_webhook_url:
        background_tasks.add_task(
            _webhook_completion_anthropic,
            x_webhook_url,
            route.litellm_model,
            messages_list,
            extra,
            route.provider.id,
            db,
            key_record.id,
            llm_hint=llm_hint,
        )
        return JSONResponse(
            {"status": "queued", "webhook_url": x_webhook_url},
            status_code=202,
            headers=resp_headers,
        )

    try:
        if route.tool_emulation_engaged:
            from app.api._messages_tool_emulation import dispatch_tool_emulation

            return await dispatch_tool_emulation(
                body=body,
                tools=tools,
                route=route,
                messages_list=messages_list,
                system=system,
                extra=extra,
                db=db,
                key_record=key_record,
                resp_headers=resp_headers,
                stream=stream,
            )

        # CoT-E engagement.
        # v3.5.x R2 (2026-05-09): orchestration extracted to
        # _request_pipeline.maybe_engage_cot. The Anthropic flow passes
        # ``requested_model`` + ``llm_hint`` through extra_kwargs_for_stream
        # because _stream_cot_anthropic accepts them; the OpenAI flow
        # doesn't. The helper handles header parsing, task-branch
        # selection, cross-provider critique pick, and StreamingResponse
        # construction (all identical between the two endpoints).
        from app.api._request_pipeline import maybe_engage_cot

        cot_resp = await maybe_engage_cot(
            route=route,
            stream=stream,
            db=db,
            key_record=key_record,
            hint=hint,
            body=body,
            messages_list=messages_list,
            extra=extra,
            x_cot_iterations=x_cot_iterations,
            x_cot_verify=x_cot_verify,
            x_cot_samples=x_cot_samples,
            x_cot_mode=x_cot_mode,
            x_session_id=x_session_id,
            resp_headers=resp_headers,
            stream_cot_fn=_stream_cot_anthropic,
            extra_kwargs_for_stream={
                "requested_model": body.get("model") if isinstance(body, dict) else "",
                "llm_hint": llm_hint,
                # v3.10.11 — thread caller-memory context into the CoT
                # streaming path so it runs memory write-back too.
                "conversation_id": x_conversation_id,
                "memory_tag": x_memory_tag,
            },
        )
        if cot_resp is not None:
            return cot_resp

        # v5.22.37 — the two dispatch arms moved to
        # ``_messages_response_dispatch``; see that module for why this is a
        # context object and not 25 keyword arguments.
        _dispatch_ctx = MessagesDispatchCtx(
            _buffered_cascade_stream=_buffered_cascade_stream,
            _compliance_disclosure=_compliance_disclosure,
            _compliance_wants_sse_prelude=_compliance_wants_sse_prelude,
            _proxy_tools_injected=_proxy_tools_injected,
            alias=alias,
            anthropic_beta=anthropic_beta,
            background_tasks=background_tasks,
            body=body,
            cache_decision=cache_decision,
            db=db,
            extra=extra,
            has_images=has_images,
            has_tools=has_tools,
            hint=hint,
            is_auto=is_auto,
            key_record=key_record,
            litellm_tools=litellm_tools,
            llm_hint=llm_hint,
            max_tokens=max_tokens,
            messages_list=messages_list,
            parsed_slug=parsed_slug,
            request=request,
            resp_headers=resp_headers,
            route=route,
            system=system,
            thinking=thinking,
            x_conversation_id=x_conversation_id,
            x_cot_cascade=x_cot_cascade,
            x_hedge=x_hedge,
            x_memory_tag=x_memory_tag,
        )
        if stream:
            return await dispatch_streaming(_dispatch_ctx)
        return await dispatch_non_streaming(_dispatch_ctx)

    except Exception as e:
        err_str = str(e)
        # v5.22.57: when the fallback chain fell through to a different
        # provider that raised the final exception, attribute the ERROR row to
        # the provider that actually failed (not the stale primary ``route``).
        # The attribute is absent when fallback is disabled or the primary
        # itself raised; ``route`` is already correct in that case.
        failed_route = getattr(e, "_llmproxy_attributed_route", None) or route
        await record_outcome(
            db,
            failed_route.provider.id,
            failed_route.litellm_model,
            success=False,
            key_record_id=key_record.id,
            error_str=err_str,
            provider_name=failed_route.provider.name,
            request_body=body,
            requested_model=body.get("model") if isinstance(body, dict) else None,
            had_lmrh_hint=bool(llm_hint),
            lmrh_hint_raw=llm_hint or None,
        )
        # 2026-09-10 diagnostic — a ChatGPT-oauth-plan provider
        # (Devin-Codex-Gmail) was observed dispatching an ``xai/``-prefixed
        # model, so litellm posted a ChatGPT OAuth token to api.x.ai and got
        # back "Incorrect API key provided". The old message named only the
        # provider id, which hid the mismatch. Logging the provider type and
        # the resolved litellm target together makes it self-identifying.
        # Prefix kept byte-identical so existing log greps still match.
        logger.error(
            "Provider %s failed: %s [name=%s type=%s litellm_model=%s "
            "requested=%s cross_family=%s api_base=%s]",
            failed_route.provider.id,
            err_str,
            failed_route.provider.name,
            failed_route.provider.provider_type,
            failed_route.litellm_model,
            (body.get("model") if isinstance(body, dict) else None),
            getattr(failed_route, "cross_family_fallback", False),
            # v5.22.21 — api_base is the one field that can explain a vendor
            # mismatch. Production reported XaiException/console.x.ai while a
            # direct call with the same model and credentials returned
            # OpenAIException, so something is steering the request at x.ai.
            # Never log the key itself; the base URL carries no secret.
            (extra.get("api_base") if isinstance(extra, dict) else None),
        )
        # v3.5.8 BUG-007/008 fix — sanitize before sending to client.
        # Pre-fix the raw litellm/Gemini exception text leaked
        # /usr/local/lib/python3.13/site-packages/litellm/... paths.
        from app.api._input_validation import sanitize_upstream_error
        from app.routing.circuit_breaker import classify_error

        cls = classify_error(err_str or "")
        clean = sanitize_upstream_error(err_str)
        # bad_request → HTTP 400 (it was the caller's fault); other
        # classes stay as 502 (upstream / network / billing).
        status_code = 400 if cls == "bad_request" else 502
        # v5.0.0 — when the dispatch FAILED but the route was a compliance
        # substitution, the caller still deserves to know the substitution
        # happened (the substituted provider is the one that failed; not
        # the originally-requested-and-banned one). Merge the disclosure
        # headers onto the error response + rewrite the audit row's
        # http_status to reflect the actual outcome.
        # v5.0.9 — upstream-error disclosure extracted to
        # ``_compliance_handler.disclosure_headers_for_upstream_error``.
        from app.api._compliance_handler import disclosure_headers_for_upstream_error

        error_headers = await disclosure_headers_for_upstream_error(
            request,
            db,
            route,
            key_record,
            _orig_request_model,
            status_code,
        )
        raise HTTPException(
            status_code,
            f"Upstream provider error ({cls}): {clean}",
            headers=error_headers or None,
        )
