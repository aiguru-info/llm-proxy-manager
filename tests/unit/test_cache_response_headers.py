"""Wire headers for eligible requests, independent of a Redis deployment."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api._request_pipeline import maybe_serve_from_cache
from app.cache import middleware
from app.cot.sse import anthropic_text_response, anthropic_text_sse


@pytest.mark.parametrize("stream", [False, True])
async def test_cache_miss_then_hit_preserves_namespace_and_headers(monkeypatch, stream):
    monkeypatch.setattr(middleware.settings, "semantic_cache_enabled", True)
    lookup = AsyncMock(side_effect=[None, middleware.CacheHit("cached reply", 0.9876)])
    monkeypatch.setattr(middleware, "maybe_check", lookup)
    route = SimpleNamespace(cot_engaged=False, tool_emulation_engaged=False, litellm_model="mock")

    async def send(headers):
        return await maybe_serve_from_cache(
            x_cache_header=None,
            api_key_opt_in=True,
            key_type="standard",
            route=route,
            has_tools=False,
            webhook_url=None,
            body={"temperature": 0},
            messages_list=[{"role": "user", "content": "Describe a rainbow"}],
            system=None,
            tools=None,
            x_cache_ttl_header=None,
            tenant_id="fixture",
            endpoint="messages",
            text_sse_fn=anthropic_text_sse,
            text_response_fn=anthropic_text_response,
            resp_headers=headers,
            stream=stream,
        )

    headers = {}
    miss, response = await send(headers)
    assert miss.eligible and response is None
    assert headers == {"X-Cache-Status": "miss"}
    hit, response = await send({})
    assert hit.namespace == miss.namespace and hit.namespace
    assert lookup.await_count == 2
    assert response.headers["X-Cache-Status"] == "hit"
    assert response.headers["X-Cache-Similarity"] == "0.988"
    if stream:
        chunks = [chunk async for chunk in response.body_iterator]
        assert b"cached reply" in b"".join(chunks)
    else:
        assert json.loads(response.body)["content"][0]["text"] == "cached reply"
