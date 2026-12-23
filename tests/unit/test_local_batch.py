"""Exercise the local coding preset without talking to an inference service."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import completions, messages, models, providers, responses
from app.api._provider_schemas import ProviderCreate, ProviderUpdate
from app.auth.keys import generate_api_key
from app.cache.semantic import SemanticCache
from app.config import settings
from app.models.database import get_db
from app.models.db import ApiKey, Base, ModelAlias, ModelCapability, Provider
from app.monitoring import keepalive, tool_capability_prober
from app.routing.router import select_provider
from app.routing.shadow import _embed_cosine
from app.runs.compaction import _pick_compaction_model

PRESET = json.loads(Path("docs/examples/local-qwen.json").read_text())
MODEL = "qwen3-coder-30b-a3b"
BASE = "http://10.0.0.123:8080/v1"


@pytest.fixture
async def gateway(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.models.database.AsyncSessionLocal", sessions)
    monkeypatch.setattr(settings, "task_auto_detect_enabled", False)
    monkeypatch.setattr(settings, "fallback_enabled", True)
    monkeypatch.setattr(completions, "record_outcome", AsyncMock())
    async with sessions() as db:
        raw, digest = generate_api_key()
        db.add(ApiKey(id="batch", name="test", key_hash=digest, key_prefix="test"))
        db.add(
            Provider(
                id="regular",
                name="Regular",
                provider_type="openai",
                default_model="gpt-4o",
                priority=PRESET["priority"],
            )
        )
        await db.commit()
        entry = await providers.create_provider(
            ProviderCreate(**{**PRESET, "enabled": True}, base_url=BASE, owned_by_key_id="batch"),
            db,
        )
        app = FastAPI()
        app.include_router(completions.router)
        app.include_router(messages.router)
        app.include_router(models.router)
        app.include_router(responses.router)
        app.dependency_overrides[get_db] = lambda: db
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://proxy.invalid",
            headers={"x-api-key": raw},
        ) as client:
            yield client, db, await db.get(Provider, entry["id"])


def test_local_preset_is_dormant_and_requires_private_upstream():
    preset = ProviderCreate(**PRESET, base_url=BASE)
    assert not preset.enabled and not preset.api_key
    assert preset.default_model == MODEL
    for url in (None, "https://example.org/v1", "http://8.8.8.8/v1", "http://169.254.169.254/v1"):
        with pytest.raises(ValidationError):
            ProviderCreate(**{**PRESET, "enabled": True, "base_url": url})
    for invalid in ({"default_model": "auto"}, {"timeout_sec": 30}, {"default_model": ""}):
        with pytest.raises(ValidationError):
            ProviderCreate(**{**PRESET, **invalid}, base_url=BASE)


async def test_batch_provider_cannot_displace_or_become_a_default(gateway):
    _, db, local = gateway
    regular = await db.get(Provider, "regular")
    assert regular.priority == PRESET["priority"]
    assert await providers.normalize_priority_ties(db) == 0
    with pytest.raises(HTTPException) as exc:
        await providers.update_provider(
            local.id, ProviderUpdate(name=local.name, provider_type="compatible"), db
        )
    assert exc.value.status_code == 422
    regular.enabled = False
    await db.commit()
    for model in (None, "auto", "gpt-4o"):
        with pytest.raises(RuntimeError, match="No providers"):
            await select_provider(db, None, model_override=model, api_key_id="batch")


async def test_failed_ordinary_request_never_uses_batch_as_backup(gateway, monkeypatch):
    client, _, _ = gateway
    dispatch = AsyncMock(side_effect=RuntimeError("simulated upstream failure"))
    monkeypatch.setattr("litellm.acompletion", dispatch)
    response = await client.post(
        "/v1/chat/completions",
        json={"model": "gpt-4o", "messages": [{"role": "user", "content": "test"}]},
    )
    assert response.status_code >= 500
    dispatch.assert_awaited_once()
    assert dispatch.await_args.kwargs["model"] == "openai/gpt-4o"


async def test_no_background_inference(gateway, monkeypatch):
    _, db, local = gateway
    regular = await db.get(Provider, "regular")
    regular.enabled = False
    await db.commit()
    probe = AsyncMock()
    monkeypatch.setattr(tool_capability_prober, "probe_one_model", probe)
    assert (await tool_capability_prober._probe_loop_once())["skipped"] == 1
    probe.assert_not_awaited()
    monkeypatch.setattr(keepalive.litellm, "acompletion", probe)
    await keepalive._probe_one(local)
    probe.assert_not_awaited()


async def test_compaction_skips_local_capabilities(gateway):
    _, db, local = gateway
    db.add(ModelCapability(provider_id=local.id, model_id=MODEL, cost_tier="economy"))
    await db.commit()
    assert await _pick_compaction_model(db) == ("claude-haiku-4-5", None)
    with pytest.raises(ValueError, match="Local batch"):
        await _pick_compaction_model(db, override=MODEL)
    db.add(ModelCapability(provider_id=local.id, model_id="haiku-test"))
    db.add(ModelCapability(provider_id="regular", model_id="gpt-4o", cost_tier="economy"))
    await db.commit()
    model, provider = await _pick_compaction_model(db)
    assert (model, provider.id) == ("gpt-4o", "regular")


async def test_batch_cannot_be_pinned_for_background_embeddings(gateway, monkeypatch):
    _, _, local = gateway
    embed = AsyncMock()
    monkeypatch.setattr("litellm.aembedding", embed)
    monkeypatch.setattr(settings, "semantic_cache_provider_id", local.id)
    assert await SemanticCache()._embed("test") is None
    assert await _embed_cosine("a", "b", MODEL, 2) is None
    embed.assert_not_awaited()


async def test_alias_cannot_route_into_or_out_of_local_batch(gateway, monkeypatch):
    client, db, local = gateway
    db.add(ModelAlias(alias="some-alias", model_id=MODEL, provider_id=local.id))
    db.add(ModelAlias(alias=MODEL, model_id="gpt-4o", provider_id="regular"))
    await db.commit()
    dispatch = AsyncMock()
    monkeypatch.setattr("litellm.acompletion", dispatch)
    for model in ("some-alias", MODEL):
        response = await client.post(
            "/v1/chat/completions",
            json={"model": model, "messages": [{"role": "user", "content": "test"}]},
        )
        assert response.status_code == 503
    dispatch.assert_not_awaited()


async def test_explicit_only_even_when_no_other_candidate(gateway, monkeypatch):
    client, db, local = gateway
    assert local.name == "Local Qwen3 Coder"
    catalog = (await client.get("/v1/models")).json()["data"]
    assert any(m["id"] == MODEL and m["owned_by"] == local.name for m in catalog)
    other, digest = generate_api_key()
    db.add(ApiKey(id="other", name="other", key_hash=digest, key_prefix="other"))
    await db.commit()
    other_catalog = await client.get("/v1/models", headers={"x-api-key": other})
    assert all(m["id"] != MODEL for m in other_catalog.json()["data"])
    route = await select_provider(db, None, model_override=MODEL, api_key_id="batch")
    assert route.provider == local
    assert route.profile.context_length == 32768
    assert route.litellm_model == f"openai/{MODEL}"
    assert route.litellm_kwargs["timeout"] == 900
    assert route.litellm_kwargs["api_base"] == BASE
    assert route.litellm_kwargs["max_retries"] == route.litellm_kwargs["num_retries"] == 0
    for model in (None, "auto", "gpt-4o", "unknown"):
        default = await select_provider(db, None, model_override=model, api_key_id="batch")
        assert default.provider.id == "regular"
    with pytest.raises(RuntimeError):
        await select_provider(db, None, model_override=MODEL, api_key_id="other")
    for exclusion in ({"exclude_provider_id": "regular"}, {"exclude_provider_ids": {"regular"}}):
        for model in (None, MODEL):
            with pytest.raises(RuntimeError):
                await select_provider(
                    db, None, model_override=model, api_key_id="batch", **exclusion
                )
    monkeypatch.setattr("app.routing.external_rotation.is_currently_at_capacity", lambda p: True)
    assert (await select_provider(db, None, api_key_id="batch")).provider.id == "regular"
    with pytest.raises(RuntimeError):
        await select_provider(db, None, model_override=MODEL, api_key_id="batch")
    local.enabled = False
    await db.commit()
    with pytest.raises(RuntimeError, match="No providers"):
        await select_provider(db, None, model_override=MODEL, api_key_id="batch")


@pytest.mark.parametrize(
    ("endpoint", "outcome"),
    [
        ("chat/completions", "answer"),
        ("chat/completions", "stream"),
        ("chat/completions", "empty_stream"),
        ("chat/completions", "busy"),
        ("chat/completions", "timeout"),
        ("messages", "answer"),
        ("messages", "stream"),
        ("messages", "stream_no_tools"),
        ("responses", "answer"),
        ("responses", "stream"),
    ],
)
async def test_local_chat_wire(gateway, monkeypatch, endpoint, outcome):
    """Exercise the actual handler, router, retry wrapper, LiteLLM and OpenAI client."""
    client, _, local = gateway
    requests = []
    # Even with a hedging header and a learned latency budget, no backup may start.
    budget = Mock(return_value=1)
    cache = AsyncMock(return_value=None)
    monkeypatch.setattr(settings, "semantic_cache_enabled", True)
    monkeypatch.setattr("app.cache.middleware.maybe_check", cache)
    monkeypatch.setattr(settings, "hedge_enabled", True)
    monkeypatch.setattr(completions, "wait_budget_ms", budget)
    monkeypatch.setattr("app.api._messages_response_dispatch.wait_budget_ms", budget)
    if outcome == "stream_no_tools":
        # Tool emulation can buffer a JSON answer and render it as SSE.
        # Also exercise pass-through streaming without injected tools.
        monkeypatch.setattr("app.proxy_tools.inject_anthropic_async", AsyncMock(return_value=[]))

    async def upstream(request):
        requests.append(request)
        if outcome == "timeout":
            raise httpx.ReadTimeout("simulated slow model", request=request)
        if outcome == "busy":
            return httpx.Response(429, json={"error": {"message": "busy"}})
        message = {"role": "assistant", "content": "OK"}
        reply = {"id": "chatcmpl-test", "created": 1, "model": MODEL}
        if json.loads(request.content).get("stream"):
            if outcome == "empty_stream":
                message["content"] = ""
            reply.update(
                object="chat.completion.chunk",
                choices=[{"index": 0, "delta": message, "finish_reason": "stop"}],
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=f"data: {json.dumps(reply)}\n\ndata: [DONE]\n\n",
            )
        reply.update(
            object="chat.completion",
            choices=[{"index": 0, "message": message, "finish_reason": "stop"}],
            usage={"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
        )
        return httpx.Response(200, json=reply)

    transport = httpx.MockTransport(upstream)
    monkeypatch.setattr(httpx.AsyncClient, "_transport_for_url", lambda self, url: transport)
    monkeypatch.setattr(client, "_transport_for_url", lambda url: client._transport)
    if endpoint == "responses":
        body = {
            "model": MODEL,
            "input": "Say OK",
            "max_output_tokens": 10,
            "stream": outcome == "stream",
        }
    else:
        body = {
            "model": MODEL,
            "messages": [{"role": "user", "content": "Say OK"}],
            "max_tokens": 10,
            "stream": outcome in ("stream", "stream_no_tools", "empty_stream"),
        }
    response = await client.post(
        f"/v1/{endpoint}",
        json=body,
        headers={"x-hedge": "on", "x-cot-cascade": "on", "x-cache": "on"},
    )
    budget.assert_not_called()
    cache.assert_not_awaited()
    assert len(requests) == 1, response.text
    request = requests[0]
    assert str(request.url) == f"{BASE}/chat/completions"
    assert request.headers["authorization"] == "Bearer unused"
    assert json.loads(request.content)["model"] == MODEL
    if outcome in ("empty_stream", "stream_no_tools") or (
        endpoint == "chat/completions" and outcome == "stream"
    ):
        assert json.loads(request.content)["stream"] is True
    assert request.extensions["timeout"]["read"] == 900
    if outcome in ("busy", "empty_stream", "timeout"):
        assert response.status_code >= 400
        return
    assert response.status_code == 200, response.text
    assert response.headers["x-provider"] == local.name
    if outcome in ("stream", "stream_no_tools"):
        terminal = {
            "messages": "message_stop",
            "responses": "response.completed",
            "chat/completions": "[DONE]",
        }[endpoint]
        assert "OK" in response.text and terminal in response.text
    elif endpoint == "responses":
        assert response.json()["output"][0]["content"][0]["text"] == "OK"
    elif endpoint == "messages":
        assert response.json()["content"][0]["text"] == "OK"
    else:
        assert response.json()["choices"][0]["message"]["content"] == "OK"
