"""Grok recovery must tolerate a slow browser without bypassing a failed trial."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.monitoring import keepalive
from app.providers import grok_web, scanner
from app.routing import circuit_breaker as cb
from app.routing import node_auth_state, router

BRIDGE = {"bridge_url": "https://bridge.invalid"}


def test_unique_challenge():
    prompt, marker = grok_web.bridge_challenge()
    assert marker in prompt and len(marker) == 10
    assert marker != grok_web.bridge_challenge()[1]
    assert grok_web.probe_reply({"choices": [{"message": {"content": marker + "\n"}}]}, marker)
    with pytest.raises(grok_web.GrokWebError, match="did not match") as error:
        grok_web.probe_reply({"choices": [{"message": {"content": prompt}}]}, marker)
    assert cb.classify_error(str(error.value)) == "upstream_5xx"


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setattr(grok_web, "bridge_challenge", lambda: ("test", "ok"))
    monkeypatch.setattr(cb, "_local_states", {})
    monkeypatch.setattr(keepalive, "_chronic_backoff_until", {})
    return SimpleNamespace(
        id="recovery",
        name="fixture",
        default_model="test",
        provider_type="grok-web",
        extra_config=BRIDGE,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("config", "deadline"), [(BRIDGE, 120), ({}, 30)])
async def test_manual_deadline(monkeypatch, provider, config, deadline):
    provider.extra_config = config
    call = AsyncMock(return_value={"choices": [{"message": {"content": "ok"}}]})
    monkeypatch.setattr(grok_web, "complete_grok_web", call)
    result = await scanner.test_provider(provider)
    assert result["success"]
    assert call.await_args.kwargs["timeout"] == deadline


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"choices": [{"message": {"content": " "}}]},
        {"choices": [{"message": {"content": "old"}}]},
    ],
)
async def test_invalid_reply_cannot_reset_peers(monkeypatch, provider, payload):
    from app.cluster import breaker_reset
    from app.routing.attention import retest_and_reset

    monkeypatch.setattr(grok_web, "complete_grok_web", AsyncMock(return_value=payload))
    reset = AsyncMock(return_value=[])
    monkeypatch.setattr(breaker_reset, "reset_everywhere", reset)
    result = await retest_and_reset(provider)
    assert not result["success"]
    assert "old" not in result["error"]
    reset.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("second_ok", [True, False])
async def test_chronic_probe_confirms_recovery(monkeypatch, provider, second_ok):
    monkeypatch.setattr(keepalive, "_probe_allowed", lambda p: True)
    monkeypatch.setattr(keepalive, "AsyncSessionLocal", MagicMock())
    monkeypatch.setattr(
        router, "resolve_chat_model_for_provider", AsyncMock(return_value=("test", None))
    )
    monkeypatch.setattr(node_auth_state, "write_local_state", AsyncMock())

    async def record(db, *, provider_id, success, **kwargs):
        if success:
            await cb.record_success(provider_id)
        else:
            await cb.record_failure(provider_id)

    monkeypatch.setattr(keepalive, "record_outcome", record)
    ok = {"choices": [{"message": {"content": "ok"}}]}
    call = AsyncMock(side_effect=[ok, ok if second_ok else grok_web.GrokWebError("timed out")])
    monkeypatch.setattr(grok_web, "complete_grok_web", call)
    state = cb._get_local(provider.id)
    state.state = cb.CBState.HALF_OPEN
    state.consecutive_opens = 5
    state.failures = 6
    key = f"chronic_cb_{provider.id}"
    await keepalive._probe_one(provider)
    await keepalive._probe_one(provider)
    call.assert_not_awaited()
    assert keepalive._chronic_backoff_until[key] > time.time()
    keepalive._chronic_backoff_until[key] = time.time() - 1
    await keepalive._probe_one(provider)
    assert state.successes == 1 and state.state == cb.CBState.HALF_OPEN
    await keepalive._probe_one(provider)
    assert call.await_count == 2
    if second_ok:
        assert state.state == cb.CBState.CLOSED and state.consecutive_opens == 0
    else:
        assert state.state == cb.CBState.OPEN and state.consecutive_opens == 6
        assert not await cb.is_available(provider.id)
