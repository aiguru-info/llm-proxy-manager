"""
Tail functions for /v1/messages (Anthropic endpoint).

Extracted from ``app/api/messages.py`` in the 2026-04-23 refactor so the
POST handler can stay focused on routing + response assembly. In v4.4.12
the claude-oauth section was further extracted into
``_messages_streaming_oauth.py`` (pre-split this file was 979 LOC).

Functions defined HERE:
  _exc_str                       — non-empty error string helper
  _sse_frame_error               — detect terminal SSE error frames
  preflight_sse                  — first-frame extract for fail-loud streams
  http_status_for_stream_error   — map error msg → HTTP status
  _sse_frame_has_content         — detect a meaningful content/tool delta frame
  buffer_sse_until_content       — v5.3.9 streaming empty-success detection
  stream_with_empty_guard        — v5.3.9 guarded dispatch + provider failover
  _stream_cot_anthropic          — pass-through around run_cot_pipeline + metrics
  _stream_anthropic              — the main Anthropic streaming translator (litellm path)
  _webhook_completion_anthropic  — fire-and-forget async delivery

Re-exported from `_messages_streaming_oauth.py` (existing
``from app.api._messages_streaming import _stream_claude_oauth, ...``
imports keep working unchanged):
  _inject_claude_code_system     — required system-prompt prefix
  _complete_claude_oauth         — non-streaming claude-oauth dispatch
  _stream_claude_oauth           — streaming claude-oauth dispatch
  + internal helpers + timeout constants
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator

import httpx as httpx
from sqlalchemy.ext.asyncio import AsyncSession

# ── Claude OAuth re-exports (v4.4.12 split) ──────────────────────────────────
# The claude-oauth dispatch helpers were extracted into a sibling module to
# keep this file under 1,000 LOC (pre-split: 979 LOC). Existing
# ``from app.api._messages_streaming import _stream_claude_oauth, ...``
# imports continue to work unchanged via these re-exports.
from app.api._messages_streaming_oauth import (
    _ALLOWED_SYS_MARKERS as _ALLOWED_SYS_MARKERS,
)
from app.api._messages_streaming_oauth import (
    _CLAUDE_CODE_SYS_MARKER as _CLAUDE_CODE_SYS_MARKER,
)
from app.api._messages_streaming_oauth import (
    _CLAUDE_OAUTH_STREAM_TIMEOUT as _CLAUDE_OAUTH_STREAM_TIMEOUT,
)
from app.api._messages_streaming_oauth import (
    _CLAUDE_OAUTH_TIMEOUT as _CLAUDE_OAUTH_TIMEOUT,
)
from app.api._messages_streaming_oauth import (
    _complete_claude_oauth as _complete_claude_oauth,
)
from app.api._messages_streaming_oauth import (
    _count_cache_control_markers as _count_cache_control_markers,
)
from app.api._messages_streaming_oauth import (
    _inject_claude_code_system as _inject_claude_code_system,
)
from app.api._messages_streaming_oauth import (
    _oauth_complete_timeout as _oauth_complete_timeout,
)
from app.api._messages_streaming_oauth import (
    _prepare_claude_oauth_request as _prepare_claude_oauth_request,
)
from app.api._messages_streaming_oauth import (
    _refresh_oauth_token as _refresh_oauth_token,
)
from app.api._messages_streaming_oauth import (
    _stream_claude_oauth as _stream_claude_oauth,
)
from app.api.webhook import post_webhook
from app.cache.middleware import maybe_store
from app.cot.pipeline import run_cot_pipeline
from app.cot.sse import FINISH_TO_STOP, extract_cache_tokens, to_anthropic_response
from app.monitoring.helpers import record_outcome
from app.providers import claude_oauth as _claude_oauth_module
from app.providers import ollama_usage
from app.providers.claude_oauth import PLATFORM_BASE_URL as PLATFORM_BASE_URL
from app.routing.retry import acompletion_with_retry

_claude_oauth_headers = _claude_oauth_module.build_headers

logger = logging.getLogger(__name__)


def _exc_str(e: BaseException) -> str:
    """v2.8.10: produce a non-empty error string. ``str(httpx.ReadTimeout())``
    returns ``""`` when no message is attached, which made activity_log show
    ``error: null`` for every upstream timeout — losing the most important
    diagnostic signal. Fall back to the exception class name when str(e)
    is blank."""
    s = str(e) if e else ""
    return s if s else f"{type(e).__name__} (no message)"


async def _stream_cot_anthropic(
    model: str,
    messages: list,
    session_id: str | None,
    extra: dict,
    max_iterations: int | None,
    provider_id: str,
    db: AsyncSession,
    key_record_id: str,
    force_verify: bool | None = None,
    critique_model: str | None = None,
    critique_kwargs: dict | None = None,
    samples: int = 1,
    task_branch: str | None = None,
    requested_model: str = "",  # v3.0.44: caller's bare model id for activity log
    llm_hint: str | None = None,  # v3.0.59: capture in event_meta.lmrh_hint
    # v3.10.11 (#267) — caller-memory write-back for the CoT streaming
    # path (the one streaming path that was missing it). When
    # ``conversation_id`` is set, memory-tool tool_use blocks are
    # accumulated across the SSE passthrough and fed through the same
    # maybe_extract_memory_writes() the other streaming paths use.
    conversation_id: str | None = None,
    memory_tag: str | None = None,
    # v5.0.0 — compliance substitution SSE prelude (decision 15 + 28).
    compliance_disclosure: dict | None = None,
    accept_compliance_events: bool = False,
) -> AsyncIterator[bytes]:
    """Pass-through wrapper around run_cot_pipeline; records metrics after completion."""
    import json as _json

    in_tok = out_tok = 0
    cache_creation = cache_read = 0
    t0 = time.monotonic()
    if compliance_disclosure and accept_compliance_events:
        from app.compliance import sse_prelude_anthropic

        yield sse_prelude_anthropic(compliance_disclosure)
    # v3.10.11 — accumulate memory-tool tool_use blocks across the SSE
    # passthrough, keyed by content-block index, so the assembled
    # response can be fed through maybe_extract_memory_writes once the
    # CoT stream completes.
    tool_acc: dict = {}
    # v5.22.20 — start a fresh CoT usage accumulator for this request. The
    # pipeline's internal critique calls never reach the SSE stream, so
    # without this their tokens are billed upstream and recorded nowhere.
    from app.cot.usage import fold_cot_usage, reset_cot_usage

    reset_cot_usage()
    try:
        async for chunk in run_cot_pipeline(
            model,
            messages,
            session_id,
            extra,
            max_iterations,
            force_verify,
            critique_model=critique_model,
            critique_kwargs=critique_kwargs,
            samples=samples,
            task_branch=task_branch,
        ):
            yield chunk
            for line in chunk.decode(errors="ignore").splitlines():
                line = line.strip()
                if not line.startswith("data: "):
                    continue
                try:
                    evt = _json.loads(line[6:])
                except ValueError:
                    continue
                etype = evt.get("type")
                if etype == "message_delta":
                    usage = evt.get("usage", {})
                    in_tok = usage.get("input_tokens", in_tok)
                    out_tok = usage.get("output_tokens", out_tok)
                    cache_creation = (
                        usage.get("cache_creation_input_tokens", cache_creation) or cache_creation
                    )
                    cache_read = usage.get("cache_read_input_tokens", cache_read) or cache_read
                elif etype == "content_block_start":
                    cb = evt.get("content_block") or {}
                    if cb.get("type") == "tool_use":
                        tool_acc[evt.get("index")] = {
                            "id": cb.get("id", ""),
                            "name": cb.get("name", ""),
                            "json": "",
                        }
                elif etype == "content_block_delta":
                    delta = evt.get("delta") or {}
                    if delta.get("type") == "input_json_delta" and evt.get("index") in tool_acc:
                        tool_acc[evt["index"]]["json"] += delta.get("partial_json", "")
        # v5.22.20 — internal CoT calls bill upstream but never reach this
        # SSE stream, so fold them in before recording.
        in_tok, out_tok = fold_cot_usage(in_tok, out_tok, provider_id)
        await record_outcome(
            db,
            provider_id,
            model,
            success=True,
            in_tok=in_tok,
            out_tok=out_tok,
            t0=t0,
            key_record_id=key_record_id,
            cache_creation=cache_creation,
            cache_read=cache_read,
            requested_model=requested_model or None,
            had_lmrh_hint=bool(llm_hint),
            lmrh_hint_raw=llm_hint or None,
        )
        # v3.10.11 — caller-memory write-back. Mirror the other streaming
        # paths: call extract whenever the caller opted into memory
        # (conversation_id set), even with no memory-tool blocks, so the
        # extract metric increments consistently. Silent degrade.
        if conversation_id and key_record_id:
            try:
                content_blocks = []
                for slot in tool_acc.values():
                    try:
                        parsed = _json.loads(slot["json"]) if slot["json"] else {}
                    except ValueError:
                        parsed = {}
                    content_blocks.append(
                        {
                            "type": "tool_use",
                            "id": slot["id"],
                            "name": slot["name"],
                            "input": parsed,
                        }
                    )
                from app.memory.extract import maybe_extract_memory_writes

                await maybe_extract_memory_writes(
                    db,
                    response_dict={"content": content_blocks},
                    api_key_id=key_record_id,
                    conversation_id=conversation_id,
                    memory_tag_default=memory_tag,
                    source_provider_id=provider_id,
                )
            except Exception:
                pass  # never break the stream's success path
    except Exception as e:
        await record_outcome(
            db,
            provider_id,
            model,
            success=False,
            key_record_id=key_record_id,
            error_str=_exc_str(e),
            requested_model=requested_model or None,
            had_lmrh_hint=bool(llm_hint),
            lmrh_hint_raw=llm_hint or None,
        )
        yield (
            b"data: "
            + json.dumps({"type": "error", "error": {"message": _exc_str(e)}}).encode()
            + b"\n\n"
        )
        yield b'data: {"type":"message_stop"}\n\ndata: [DONE]\n\n'


async def _stream_anthropic(
    model: str,
    messages: list,
    extra: dict,
    provider_id: str,
    db: AsyncSession,
    key_record_id: str,
    t0: float,
    budget_total: int = 0,
    cache_decision=None,
    llm_hint: str | None = None,  # v3.0.59
    # v3.9.14 (#267 Phase 5.5 follow-up) — memory write-back for the
    # litellm streaming Anthropic path. Same shape as _stream_claude_oauth:
    # when conversation_id is set, accumulate tool_use blocks across the
    # SSE stream + feed the assembled response dict through the same
    # maybe_extract_memory_writes() the non-streaming path uses. No-op
    # when conversation_id is None.
    api_key_id: str | None = None,
    conversation_id: str | None = None,
    memory_tag: str | None = None,
    # v5.0.0 — compliance substitution SSE prelude (decision 15 + 28).
    # When both are set, emit ``event: compliance_substitution`` BEFORE
    # ``message_start`` (opt-in via ``Accept-Compliance-Events: true``).
    compliance_disclosure: dict | None = None,
    accept_compliance_events: bool = False,
) -> AsyncIterator[bytes]:
    try:
        if compliance_disclosure and accept_compliance_events:
            from app.compliance import sse_prelude_anthropic

            yield sse_prelude_anthropic(compliance_disclosure)
        response = await acompletion_with_retry(
            model=model, messages=messages, stream=True, **ollama_usage.stream_kwargs(model, extra)
        )
        index = 0
        text_started = False
        tool_started = False
        finish_reason = "stop"
        input_tokens = 0
        output_tokens = 0
        cache_creation = 0
        cache_read = 0
        streamed_chars = 0
        tool_id: str = ""
        tool_name: str = ""
        ttft_ms: float = 0.0
        full_text_buf: list[str] = []
        # v3.9.14 — accumulate tool_use blocks for memory extraction at
        # end-of-stream. tool_calls_acc[tool_id] = {id, name, input_str}
        tool_calls_acc: dict[str, dict] = {}

        yield (
            f'data: {{"type":"message_start","message":{{"id":"msg_proxy","type":"message",'
            f'"role":"assistant","content":[],"model":"{model}",'
            f'"stop_reason":null,"stop_sequence":null,'
            f'"usage":{{"input_tokens":0,"output_tokens":0}}}}}}\n\n'
        ).encode()

        async for chunk in response:
            if hasattr(chunk, "usage") and chunk.usage:
                input_tokens = getattr(chunk.usage, "prompt_tokens", input_tokens)
                output_tokens = getattr(chunk.usage, "completion_tokens", output_tokens)
                c_create, c_read = extract_cache_tokens(chunk.usage)
                if c_create:
                    cache_creation = c_create
                if c_read:
                    cache_read = c_read

            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            delta = choice.delta
            if choice.finish_reason:
                finish_reason = choice.finish_reason

            # Tool call streaming
            tool_calls = getattr(delta, "tool_calls", None) or []
            for tc_delta in tool_calls:
                fn = getattr(tc_delta, "function", None)
                if not fn:
                    continue
                if not tool_started:
                    if not ttft_ms:
                        ttft_ms = (time.monotonic() - t0) * 1000
                    tool_id = getattr(tc_delta, "id", "") or f"toolu_{id(tc_delta)}"
                    tool_name = getattr(fn, "name", "") or ""
                    yield (
                        f'data: {{"type":"content_block_start","index":{index},'
                        f'"content_block":{{"type":"tool_use","id":"{tool_id}",'
                        f'"name":"{tool_name}","input":{{}}}}}}\n\n'
                    ).encode()
                    tool_started = True
                    # v3.9.14 — seed accumulator for memory extraction
                    tool_calls_acc.setdefault(
                        tool_id,
                        {
                            "id": tool_id,
                            "name": tool_name,
                            "input_str": "",
                        },
                    )
                args_fragment = getattr(fn, "arguments", "") or ""
                if args_fragment:
                    escaped = json.dumps(args_fragment)[1:-1]
                    yield (
                        f'data: {{"type":"content_block_delta","index":{index},'
                        f'"delta":{{"type":"input_json_delta","partial_json":"{escaped}"}}}}\n\n'
                    ).encode()
                    # v3.9.14 — accumulate partial JSON for end-of-stream parse
                    if tool_id in tool_calls_acc:
                        tool_calls_acc[tool_id]["input_str"] += args_fragment

            # Text streaming
            content = getattr(delta, "content", None) or ""
            if not text_started and content:
                if not ttft_ms:
                    ttft_ms = (time.monotonic() - t0) * 1000
                yield (
                    f'data: {{"type":"content_block_start","index":{index},'
                    f'"content_block":{{"type":"text","text":""}}}}\n\n'
                ).encode()
                text_started = True
            if content:
                streamed_chars += len(content)
                full_text_buf.append(content)
                escaped = json.dumps(content)[1:-1]
                yield (
                    f'data: {{"type":"content_block_delta","index":{index},'
                    f'"delta":{{"type":"text_delta","text":"{escaped}"}}}}\n\n'
                ).encode()

        # v4.4.5 BUG-056 — ensure the Anthropic streaming protocol
        # always emits at least one content_block_start/_stop pair.
        # Gemini (and any provider that truncates at max_tokens or
        # returns an empty body) can emit a stream where no chunk
        # ever carries delta.content — leaving the stream with
        # message_start + message_delta + message_stop but no
        # content block events. Anthropic SDK clients depend on
        # content_block_start to construct the assistant message
        # object; without it they emit empty / null content. Emit
        # an explicit empty text block in that case.
        if not text_started and not tool_started:
            yield (
                f'data: {{"type":"content_block_start","index":{index},'
                f'"content_block":{{"type":"text","text":""}}}}\n\n'
            ).encode()
            yield f'data: {{"type":"content_block_stop","index":{index}}}\n\n'.encode()
        else:
            yield f'data: {{"type":"content_block_stop","index":{index}}}\n\n'.encode()

        if output_tokens == 0 and streamed_chars > 0:
            output_tokens = max(1, streamed_chars // 4)

        stop_reason = FINISH_TO_STOP.get(finish_reason, "end_turn")
        # v5.22.42 (BUG-096) — report input_tokens to the caller.
        #
        # ``message_start`` above sends input_tokens=0 because a streaming proxy
        # does not know the real figure yet: for an OpenAI-shaped upstream the
        # usage frame arrives with the LAST chunk. The closing ``message_delta``
        # then carried only output_tokens, so a streaming caller never learned
        # its input tokens at all — while ``record_outcome`` below was given the
        # real value, so proxy-side accounting was right and the caller's was
        # not. Any client costing a request from the response read input as 0.
        #
        # Emitted only when known, so a provider that reports no usage still
        # produces the previous frame shape rather than a misleading zero.
        usage_parts = [f'"output_tokens":{output_tokens}']
        if input_tokens:
            usage_parts.append(f'"input_tokens":{input_tokens}')
        if cache_creation:
            usage_parts.append(f'"cache_creation_input_tokens":{cache_creation}')
        if cache_read:
            usage_parts.append(f'"cache_read_input_tokens":{cache_read}')
        yield (
            f'data: {{"type":"message_delta","delta":{{"stop_reason":"{stop_reason}",'
            f'"stop_sequence":null}},"usage":{{{",".join(usage_parts)}}}}}\n\n'
        ).encode()
        # v5.0.12 — removed mid-stream ``event: budget`` SSE frame.
        # See _completions_streaming.py for context (Vercel-AI-SDK consumer
        # incompatibility). Budget remains on X-Token-Budget-Remaining header.
        yield b'data: {"type":"message_stop"}\n\ndata: [DONE]\n\n'
        await record_outcome(
            db,
            provider_id,
            model,
            success=True,
            in_tok=input_tokens,
            out_tok=output_tokens,
            t0=t0,
            key_record_id=key_record_id,
            ttft_ms=ttft_ms,
            cache_creation=cache_creation,
            cache_read=cache_read,
            had_lmrh_hint=bool(llm_hint),
            lmrh_hint_raw=llm_hint or None,
        )
        # v3.9.14 (#267 Phase 5.5 follow-up) — memory write-back for the
        # litellm streaming path. Assemble a non-streaming-shape response
        # dict from the accumulated tool_use blocks + feed through the
        # same maybe_extract_memory_writes the non-streaming and
        # claude-oauth paths use. Gated on (conversation_id, api_key_id);
        # silent-degrade so a memory store error never breaks the stream.
        if conversation_id and api_key_id and tool_calls_acc:
            try:
                content_list = []
                for tid, tc in tool_calls_acc.items():
                    raw = tc.get("input_str") or ""
                    try:
                        parsed = json.loads(raw) if raw else {}
                    except ValueError:
                        # malformed JSON — skip this block rather than
                        # corrupting the extractor's view of intent
                        continue
                    content_list.append(
                        {
                            "type": "tool_use",
                            "id": tc.get("id"),
                            "name": tc.get("name"),
                            "input": parsed,
                        }
                    )
                if content_list:
                    assembled = {
                        "id": "msg_proxy_stream",
                        "type": "message",
                        "role": "assistant",
                        "model": model,
                        "content": content_list,
                        "usage": {
                            "input_tokens": input_tokens,
                            "output_tokens": output_tokens,
                        },
                    }
                    from app.memory.extract import maybe_extract_memory_writes

                    await maybe_extract_memory_writes(
                        db,
                        response_dict=assembled,
                        api_key_id=api_key_id,
                        conversation_id=conversation_id,
                        memory_tag_default=memory_tag,
                        source_provider_id=provider_id,
                    )
            except Exception:
                # Silent degrade — memory store errors never break the
                # stream's success path. Per the operator-locked design
                # (feedback_caller_memory_design_locked), all memory
                # side effects are best-effort.
                pass
        if cache_decision is not None and cache_decision.eligible:
            try:
                await maybe_store(cache_decision, "".join(full_text_buf))
            except Exception:
                pass
    except Exception as e:
        await record_outcome(
            db,
            provider_id,
            model,
            success=False,
            key_record_id=key_record_id,
            error_str=_exc_str(e),
            had_lmrh_hint=bool(llm_hint),
            lmrh_hint_raw=llm_hint or None,
        )
        yield (
            b"data: "
            + json.dumps({"type": "error", "error": {"message": _exc_str(e)}}).encode()
            + b"\n\n"
        )
        yield b'data: {"type":"message_stop"}\n\ndata: [DONE]\n\n'


async def _webhook_completion_anthropic(
    webhook_url: str,
    model: str,
    messages: list,
    extra: dict,
    provider_id: str,
    db: AsyncSession,
    key_record_id: str,
    llm_hint: str | None = None,  # v3.0.59
) -> None:
    """Run a non-streaming completion and POST the result to webhook_url."""
    t0 = time.monotonic()
    try:
        result = await acompletion_with_retry(model=model, messages=messages, stream=False, **extra)
        in_tok = getattr(result.usage, "prompt_tokens", 0)
        out_tok = getattr(result.usage, "completion_tokens", 0)
        cache_creation, cache_read = extract_cache_tokens(result.usage)
        await record_outcome(
            db,
            provider_id,
            model,
            success=True,
            in_tok=in_tok,
            out_tok=out_tok,
            t0=t0,
            key_record_id=key_record_id,
            cache_creation=cache_creation,
            cache_read=cache_read,
            had_lmrh_hint=bool(llm_hint),
            lmrh_hint_raw=llm_hint or None,
        )
        await post_webhook(
            webhook_url,
            {
                "provider": provider_id,
                "model": model,
                "response": to_anthropic_response(result),
            },
        )
    except Exception as exc:
        await record_outcome(
            db,
            provider_id,
            model,
            success=False,
            key_record_id=key_record_id,
            error_str=_exc_str(exc),
            had_lmrh_hint=bool(llm_hint),
            lmrh_hint_raw=llm_hint or None,
        )
        await post_webhook(webhook_url, {"error": _exc_str(exc), "model": model})


# ── SSE-guard re-exports (v5.22.36 split) ────────────────────────────────────
# The generic SSE plumbing + empty-completion guard moved into a sibling module
# to bring this file back under the 700-LOC ceiling that
# ``test_v4412_streaming_split`` enforces (pre-split: 741 LOC). Same
# back-compat approach as the v4.4.12 claude-oauth split above, and for the
# same reason: ``preflight_sse`` / ``stream_with_empty_guard`` and friends are
# imported by messages.py, completions.py, app/routing/hedging.py and six test
# modules, all of which keep working unchanged through these re-exports.
from app.api._sse_guard import (  # noqa: E402,F401
    _sse_frame_error,
    _sse_frame_has_content,
    buffer_sse_until_content,
    http_status_for_stream_error,
    preflight_sse,
    stream_with_empty_guard,
)
