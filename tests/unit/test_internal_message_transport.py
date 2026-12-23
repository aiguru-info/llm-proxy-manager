"""Internal traffic must be delivered to the gateway process itself."""

import secrets
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException

from app.airi import agent
from app.config import settings
from app.integration import chat
from app.monitoring import ai_provider_supervisor as supervisor
from app.monitoring import ai_rate_limiter as limiter
from app.monitoring import tool_capability_prober as prober


@pytest.fixture
def configured(monkeypatch):
    token = secrets.token_hex(24)
    for name in ("ai_provider_supervisor", "ai_rate_limiter", "ai_tool_prober"):
        monkeypatch.setattr(settings, name + "_internal_api_key", token)
    for worker in (supervisor, limiter):
        monkeypatch.setattr(worker, "build_prompt", lambda *_: "test")
    monkeypatch.setattr(chat, "verify_passphrase", lambda _: True)
    monkeypatch.setattr(chat, "_SESSIONS", {})
    return token


def intercept(monkeypatch, handler):
    original = httpx.AsyncClient
    options = []

    def isolated(**kwargs):
        options.append(kwargs)
        return original(**kwargs, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(httpx, "AsyncClient", isolated)
    return options


@pytest.mark.asyncio
async def test_internal_requests_are_pinned_and_tagged(monkeypatch, configured):
    seen = {}

    def capture(request):
        assert request.headers["x-api-key"] == configured
        assert request.method == "POST"
        seen[request.headers["x-internal-source"]] = str(request.url)
        return httpx.Response(200, json={"content": [{"type": "text", "text": "{}"}]})

    options = intercept(monkeypatch, capture)
    await supervisor.classify_with_llm("example", "compatible", {})
    await limiter.classify_with_llm({}, [], "example")
    db = SimpleNamespace(add=Mock(), commit=AsyncMock())
    await prober.probe_one_model(db, SimpleNamespace(id="test", name="test"), "example")
    messages = [{"role": "user", "content": "hello"}]
    await chat._call_management_llm(messages)
    await agent._call_llm(configured, "example", messages)
    assert set(seen) == {
        "ai_provider_supervisor",
        "ai_rate_limiter",
        "ai_tool_prober",
        "integration_chat",
        "airi",
    }
    assert set(seen.values()) == {"http://127.0.0.1:3000/v1/messages"}
    assert len(options) == 5
    for kwargs in options:
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        assert kwargs.get("verify") is not False
        assert kwargs["timeout"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["http", "network", "redirect"])
async def test_failure_diagnostics_exclude_internal_data(monkeypatch, configured, caplog, failure):
    marker = secrets.token_hex(16)
    requests = []

    def fail(request):
        requests.append(request)
        if failure == "network":
            raise httpx.ReadTimeout(marker)
        if failure == "redirect":
            return httpx.Response(307, headers={"location": f"https://example.invalid/{marker}"})
        return httpx.Response(502, text=marker)

    intercept(monkeypatch, fail)
    assert await supervisor.classify_with_llm("test", "compatible", {}) is None
    assert await limiter.classify_with_llm({}, [], "example") is None
    db = SimpleNamespace(add=Mock(), commit=AsyncMock())
    result = await prober.probe_one_model(db, SimpleNamespace(id="test", name="test"), "example")
    probe = db.add.call_args.args[0]
    with pytest.raises(HTTPException) as exc:
        await chat.handle_chat(
            db, passphrase="test", conversation_id=None, project_name="example", message="hello"
        )
    assert exc.value.status_code == 503
    events = [event async for event in agent.run_airi_turn([{"role": "user", "content": "hello"}])]
    assert events[-1][0] == "error"
    assert len(requests) == 5
    observed = str((caplog.text, probe.error, probe.raw_excerpt, result, exc.value.detail, events))
    assert marker not in observed
    assert configured not in observed
    assert probe.raw_excerpt is None
    assert ("ReadTimeout" if failure == "network" else "http") in probe.error
