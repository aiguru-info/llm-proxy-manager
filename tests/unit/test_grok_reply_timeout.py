"""Bridge reply deadlines must not request another sign-in."""

import httpx
import pytest

from app.providers.grok_web import GrokWebError, _bridge_chat
from app.routing.circuit_breaker import classify_error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "detail", "category", "outward"),
    [
        (599, "grok.com 599: SPA-UI: no reply rendered after submit", "timeout", 502),
        (599, "grok.com 599: SPA-UI: reply appearance timed out", "timeout", 502),
        (599, "grok.com 599: SPA-UI: reply settling timed out", "timeout", 502),
        (599, "grok.com 599: SPA-UI: no usable textarea found", "unknown", 502),
        (401, "unauthorized", "auth", 401),
        (429, "rate limit", "rate_limit", 429),
    ],
)
async def test_bridge_probe_failure(monkeypatch, status, detail, category, outward):
    async def post(self, url, **kwargs):
        return httpx.Response(status, json={"detail": detail})

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with pytest.raises(GrokWebError) as caught:
        await _bridge_chat({"bridge_url": "https://bridge.invalid"}, [], "test", False, 1)
    error = caught.value
    assert error.status_code == outward
    assert classify_error(f"{type(error).__name__}: {str(error)[:200]}") == category
