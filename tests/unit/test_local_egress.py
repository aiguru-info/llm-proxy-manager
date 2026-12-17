"""Operator-declared private routes constrain every use of the conversation."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.api import _response_hook_runner as hooks
from app.config import settings
from app.models.db import ModelAlias, Provider
from app.routing.lmrh import parse_hint
from app.routing.local_egress import LocalEgress, local_egress, requested_local_egress
from app.routing.router import select_provider
from tests.unit.test_local_batch import BASE, MODEL
from tests.unit.test_local_batch import gateway as gateway


@pytest.mark.parametrize(
    ("model", "header", "expected"),
    [
        ("auto", "accelerator=local", None),
        ("auto", "accelerator=remote;require", None),
        ("auto", "residency=cold-ok", None),
        ("auto", "residency=warm;require", LocalEgress.ACCELERATOR),
        ("auto", "accelerator=local-gpu-0;require", LocalEgress.ACCELERATOR),
        ("coordinator-local", "accelerator=local;require", LocalEgress.ACCELERATOR),
        ("coordinator-local", "task=chat", LocalEgress.SELF_HOSTED),
    ],
)
def test_request_intent(model, header, expected):
    assert requested_local_egress(model, parse_hint(header)) is expected


def test_required_accelerator_and_dispatch_agree_on_implicit_ollama_endpoint(monkeypatch):
    from app.routing.litellm_binding import build_litellm_kwargs

    configured = "http://127.0.0.1:11434"
    provider = Provider(id="local", name="Local", provider_type="ollama")
    monkeypatch.setattr(settings, "local_accel_enabled", True)
    monkeypatch.setattr(settings, "local_accel_ollama_url", configured)
    monkeypatch.setenv("OLLAMA_API_BASE", "http://localhost:11434")
    assert LocalEgress.ACCELERATOR.permits(provider)
    assert build_litellm_kwargs(provider)["api_base"] == configured
    monkeypatch.setenv("OLLAMA_API_BASE", "http://elsewhere.invalid:11434")
    assert not LocalEgress.ACCELERATOR.permits(provider)


async def test_accelerator_secondary_requires_configured_endpoint(gateway, monkeypatch):
    _, db, _ = gateway
    monkeypatch.setattr(settings, "local_accel_ollama_url", "http://local.invalid:11434/")
    for host in ("local", "other"):
        db.add(
            Provider(
                id=host,
                name=host,
                provider_type="ollama",
                default_model="coder",
                base_url=f"http://{host}.invalid:11434",
                priority=20,
            )
        )
    await db.commit()
    token = local_egress.set(LocalEgress.ACCELERATOR)
    try:
        primary = await select_provider(db, None)
        assert primary.provider.id == "local"
        with pytest.raises(RuntimeError):
            await select_provider(db, None, exclude_provider_ids={primary.provider.id})
    finally:
        local_egress.reset(token)


def test_mislabeled_hosted_dispatch_and_unbound_shims_are_ineligible():
    for typ, base in (("claude-oauth", "https://gateway.invalid"), ("compatible", None)):
        provider = SimpleNamespace(
            provider_type=typ, base_url=base, owner_company="local", extra_config={}
        )
        assert not LocalEgress.SELF_HOSTED.permits(provider)


@pytest.mark.parametrize("endpoint", ["messages", "chat/completions", "responses"])
@pytest.mark.parametrize("outcome", ["answer", "fail", "stream"])
@pytest.mark.parametrize("model", ["coordinator-local:exacto", MODEL])
async def test_private_request_wire(gateway, monkeypatch, endpoint, outcome, model):
    client, db, _ = gateway
    db.add(
        Provider(
            id="lan",
            name="local-inference",
            provider_type="compatible",
            default_model="local-chat",
            base_url="http://private.invalid/v1",
            extra_config={"self_hosted": True},
            priority=100,
        )
    )
    await db.commit()
    monkeypatch.setattr(settings, "task_auto_detect_enabled", True)
    monkeypatch.setattr(settings, "semantic_cache_enabled", True)
    monkeypatch.setattr(settings, "shadow_traffic_rate", 1.0)
    monkeypatch.setattr(settings, "shadow_candidate_provider_id", "regular")
    monkeypatch.setattr("app.routing.router.is_available", AsyncMock(return_value=True))
    monkeypatch.setenv("OPENAI_API_KEY", "hosted-fixture")
    sent_to = []

    async def upstream(request):
        sent_to.append(request.url.host)
        assert request.headers["authorization"] == "Bearer unused"
        if outcome == "fail":
            return httpx.Response(400, json={"error": {"message": "simulated refusal"}})
        if json.loads(request.content).get("stream"):
            chunk = {
                "id": "chatcmpl-test",
                "created": 1,
                "model": "local-chat",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": "OK"},
                        "finish_reason": "stop",
                    }
                ],
            }
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
            )
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "created": 1,
                "model": "local-chat",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "OK"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
            },
        )

    transport = httpx.MockTransport(upstream)
    monkeypatch.setattr(httpx.AsyncClient, "_transport_for_url", lambda self, url: transport)
    monkeypatch.setattr(client, "_transport_for_url", lambda url: client._transport)
    spies = []
    for path in (
        "app.routing.classifier.classify",
        "app.cache.middleware.maybe_check",
        "app.proxy_tools.inject_anthropic_async",
        "app.proxy_tools.patch_inbound_tool_results",
        "app.routing.shadow.run_shadow_compare",
        "app.memory.flush.maybe_flush_provider_memory",
        "app.memory.inject.maybe_inject_memory",
    ):
        spy = AsyncMock()
        monkeypatch.setattr(path, spy)
        spies.append(spy)
    monkeypatch.setattr(hooks, "_REGISTRY", [])
    external_hook = AsyncMock(return_value={})
    hooks.register_hook("third-party", external_hook)
    body = {"model": model, "max_tokens": 8, "stream": outcome == "stream"}
    if endpoint == "responses":
        body.update(input="private turn", max_output_tokens=8)
    else:
        body["messages"] = [{"role": "user", "content": "private turn"}]
    headers = {"x-cache": "on"}
    # Without an explicit task the classifier would otherwise embed the prompt.
    response = await client.post(f"/v1/{endpoint}", headers=headers, json=body)
    if outcome == "fail":
        assert response.is_error, response.text
    else:
        assert response.is_success, response.text
        assert response.headers["x-cache-status"] == "bypass"
        assert response.headers["x-compliance-substitution"]
        assert "OK" in response.text
    target = httpx.URL(BASE).host if model == MODEL else "private.invalid"
    assert sent_to and set(sent_to) == {target}, response.text
    for spy in spies:
        spy.assert_not_awaited()
    external_hook.assert_not_awaited()
    assert local_egress.get() is None
    # An explicit conflicting callback receives a client-visible refusal.
    denied = await client.post(
        f"/v1/{endpoint}", headers={"x-webhook-url": "https://callback.invalid"}, json=body
    )
    assert denied.status_code == 400 and "Webhooks" in denied.text
    assert local_egress.get() is None


async def test_normal_request_still_uses_optional_services_after_private_refusal(
    gateway, monkeypatch
):
    client, _, _ = gateway
    monkeypatch.setattr(settings, "task_auto_detect_enabled", True)
    classifier = AsyncMock(return_value=None)
    monkeypatch.setattr("app.routing.classifier.classify", classifier)
    monkeypatch.setattr(hooks, "_REGISTRY", [])
    external_hook = AsyncMock(return_value={})
    hooks.register_hook("third-party", external_hook)
    body = {"model": "auto", "messages": [{"role": "user", "content": "test"}]}
    denied = await client.post(
        "/v1/chat/completions", json=body, headers={"llm-hint": "accelerator=local;require"}
    )
    assert denied.status_code == 503
    classifier.assert_not_awaited()
    from litellm import ModelResponse

    result = ModelResponse(
        model="gpt-4o",
        choices=[
            {"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}
        ],
        usage={"prompt_tokens": 1, "completion_tokens": 1},
    )
    dispatch = AsyncMock(return_value=result)
    monkeypatch.setattr("app.api.completions.acompletion_with_retry", dispatch)
    success = await client.post("/v1/chat/completions", json=body)
    assert success.status_code == 200, success.text
    classifier.assert_awaited_once()
    external_hook.assert_awaited_once()
    dispatch.assert_awaited_once()


async def test_database_alias_over_logical_name_reserves_batch_before_classification(
    gateway, monkeypatch
):
    client, db, local = gateway
    db.add(ModelAlias(alias="coordinator-code", model_id=MODEL, provider_id=local.id))
    await db.commit()
    monkeypatch.setattr(settings, "task_auto_detect_enabled", True)
    classifier = AsyncMock(return_value=None)
    monkeypatch.setattr("app.routing.classifier.classify", classifier)
    response = await client.post(
        "/v1/chat/completions",
        json={"model": "coordinator-code", "messages": [{"role": "user", "content": "private"}]},
    )
    assert response.status_code == 503
    classifier.assert_not_awaited()
