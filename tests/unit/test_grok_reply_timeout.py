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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("age", "state", "error", "timeout"),
    [
        (1, "bridge_down", "TimeoutError: fixture", True),
        (5, "bridge_down", "grok-web bridge timed out", True),
        (2, "bridge_down", "connection refused", False),
        (1, "needs_reauth", "401", False),
        (2, "ok", None, False),
        (31, "bridge_down", "timeout", False),
        (-5, "bridge_down", "timeout", False),
    ],
)
async def test_attention_uses_only_recent_local_probe(monkeypatch, age, state, error, timeout):
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.routing import attention, node_auth_state

    rows = [
        {"provider_id": "a", "provider_type": "grok-web", "reason": "unreachable"},
        {"provider_id": "b", "provider_type": "grok-web", "reason": "logged_out"},
        {"provider_id": "c", "provider_type": "other", "reason": "unreachable"},
    ]
    monkeypatch.setattr(attention, "build_attention_list", lambda _: rows)
    probe = SimpleNamespace(
        last_check_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=age),
        auth_state=state,
        last_error=error,
    )
    read = AsyncMock(return_value=probe)
    monkeypatch.setattr(node_auth_state, "read_state", read)
    answer = await attention.node_attention(None, [])
    read.assert_awaited_once_with(None, "a")
    assert (answer[0].get("last_probe") == "timeout") is timeout
    assert all("last_probe" not in row for row in answer[1:])
    assert all("last_error" not in row for row in answer)
