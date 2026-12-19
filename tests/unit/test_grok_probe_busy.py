"""A deferred background check has no effect on provider health."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.monitoring import keepalive
from app.providers.grok_web import GrokWebError, complete_grok_web
from app.providers.grok_web_bridge import BridgeProbeDeferred
from app.routing import node_auth_state, router

CONFIG = {"bridge_url": "https://bridge.invalid", "conversation_id": "example"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("probe", "code", "payload", "exc"),
    [
        (True, 409, b'{"detail":"bridge_busy"}', BridgeProbeDeferred),
        (False, 409, b'{"detail":"bridge_busy"}', GrokWebError),
        (True, 409, b"invalid", GrokWebError),
        (True, 409, b'{"detail":"other"}', GrokWebError),
        (True, 503, b'{"detail":"bridge_busy"}', GrokWebError),
    ],
)
async def test_busy_protocol(monkeypatch, probe, code, payload, exc):
    post = AsyncMock(return_value=httpx.Response(code, content=payload))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with pytest.raises(exc):
        await complete_grok_web(CONFIG, [], "test", probe=probe)
    assert post.await_count == 1
    assert post.await_args.kwargs["json"].get("skip_if_busy") is (True if probe else None)


@pytest.mark.asyncio
async def test_deferred_check_leaves_health_untouched(monkeypatch):
    provider = SimpleNamespace(
        id="busy",
        name="test",
        provider_type="grok-web",
        extra_config=CONFIG,
        default_model="test",
    )
    post = AsyncMock(return_value=httpx.Response(409, json={"detail": "bridge_busy"}))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setattr(keepalive, "_probe_allowed", lambda _: True)
    monkeypatch.setattr(keepalive, "AsyncSessionLocal", MagicMock())
    resolve = AsyncMock(return_value=("test", None))
    monkeypatch.setattr(router, "resolve_chat_model_for_provider", resolve)
    monkeypatch.setattr(node_auth_state, "write_local_state", AsyncMock())
    monkeypatch.setattr(keepalive, "record_outcome", AsyncMock())
    monkeypatch.setattr(keepalive, "_record_probe_outcome_for_backoff", MagicMock())
    await keepalive._probe_one(provider)
    assert post.await_count == 1
    assert provider.id not in keepalive._probing
    node_auth_state.write_local_state.assert_not_awaited()
    keepalive.record_outcome.assert_not_awaited()
    keepalive._record_probe_outcome_for_backoff.assert_not_called()
