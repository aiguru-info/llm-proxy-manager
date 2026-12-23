"""Subscription quota handling without any external traffic."""

from __future__ import annotations

import secrets
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.models.db import Provider
from app.monitoring import keepalive
from app.routing import attention, router


@pytest.fixture
def isolated_probe(monkeypatch):
    for key in (
        "_probe_backoff_until",
        "_consecutive_rate_limits",
        "_chronic_backoff_until",
        "_PROBE_AUTH_FAILURE_STREAK",
        "_usage_resets",
    ):
        monkeypatch.setattr(keepalive, key, {}, raising=False)
    monkeypatch.setattr(keepalive.settings, "keepalive_probe_interval_sec", 300)
    monkeypatch.setattr(keepalive.settings, "keepalive_probe_rate_limit_backoff_max_sec", 1800)
    monkeypatch.setattr(keepalive.settings, "keepalive_probe_rate_limit_backoff_factor", 2.0)
    clock = [2000000000]
    monkeypatch.setattr(
        keepalive, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic)
    )
    outcome = AsyncMock()
    monkeypatch.setattr(keepalive, "record_outcome", outcome)
    monkeypatch.setattr(keepalive, "AsyncSessionLocal", AsyncMock)
    monkeypatch.setattr(
        router, "resolve_chat_model_for_provider", AsyncMock(return_value=("fixture", None))
    )
    provider = Provider(
        id="fixture-limit",
        name="Fixture",
        enabled=True,
        provider_type="ChatGPT-oauth-plan",
        api_key=secrets.token_urlsafe(32),
        last_user_edit_at=10,
    )
    replies = []
    calls = []
    client = httpx.AsyncClient

    def respond(request):
        calls.append(clock[0])
        return replies.pop(0)

    monkeypatch.setattr(
        keepalive.httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(respond), trust_env=False, **kw),
    )
    return provider, clock, replies, calls, outcome


def _quota(now, seconds=3 * 86400, **overrides):
    return httpx.Response(
        429,
        json={
            "error": {
                "type": "usage_limit_reached",
                "message": "fixture reply should be private",
                "resets_at": now + seconds,
                "resets_in_seconds": seconds,
                **overrides,
            }
        },
    )


@pytest.mark.asyncio
async def test_reset_display_keeps_normal_probe_schedule(isolated_probe):
    provider, clock, replies, calls, outcome = isolated_probe
    start = clock[0]
    reset = start + 3 * 86400
    for delay in (600, 1200, 1800, 1800):
        now = clock[0]
        replies.append(_quota(now, seconds=reset - now))
        await keepalive._probe_one(provider)
        assert calls[-1] == now
        state = keepalive.get_backoff_state()[provider.id]
        assert state["backoff_remaining_sec"] == delay
        assert state["usage_resets_at"] == reset
        assert "fixture reply" not in outcome.await_args.kwargs["error_str"]
        row = attention.build_attention_list([provider])[0]
        assert row["reason"] == "rate_limit" and row["usage_resets_at"] == reset
        assert row["retry_in_sec"] == delay and "fixture reply" not in str(row)
        clock[0] += delay - 1
        await keepalive._probe_one(provider)
        assert calls[-1] == now
        clock[0] += 1
        assert provider.id not in keepalive.get_backoff_state()
    assert calls == [start, start + 600, start + 1800, start + 3600]
    replies.append(httpx.Response(429, json={"error": {"type": "rate_limit"}}))
    await keepalive._probe_one(provider)
    assert len(calls) == 5 and calls[-1] == start + 5400
    assert "usage_resets_at" not in keepalive.get_backoff_state()[provider.id]


@pytest.mark.asyncio
async def test_reset_expiry_does_not_cancel_backoff(isolated_probe):
    provider, clock, replies, _, _ = isolated_probe
    replies.append(_quota(clock[0], seconds=60))
    await keepalive._probe_one(provider)
    assert keepalive.get_backoff_state()[provider.id]["usage_resets_at"] == clock[0] + 60
    clock[0] += 60
    assert keepalive.get_backoff_state()[provider.id] == {
        "consecutive_rate_limits": 1,
        "backoff_remaining_sec": 540,
    }
    assert not keepalive._probe_allowed(provider)


def test_long_rate_limit_streak_keeps_configured_cap(isolated_probe):
    provider, _, _, _, _ = isolated_probe
    keepalive._consecutive_rate_limits[provider.id] = 1049
    keepalive._record_probe_outcome_for_backoff(provider.id, "429")
    assert keepalive.get_backoff_state()[provider.id] == {
        "consecutive_rate_limits": 1050,
        "backoff_remaining_sec": 1800,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"type": "other"},
        {"resets_at": True},
        {"resets_in_seconds": "259200"},
        {"resets_at": 1999999999},
        {"resets_at": 2000000000 + 259200000},
        {"resets_in_seconds": 1},
        {"resets_in_seconds": None},
        {"seconds": -5},
        {"seconds": 60 * 86400},
    ],
)
async def test_subscription_limit_rejects_unverified_resets(isolated_probe, changes):
    provider, clock, replies, calls, outcome = isolated_probe
    replies.append(_quota(clock[0], **changes))
    await keepalive._probe_one(provider)
    assert calls == [clock[0]]
    result = keepalive.get_backoff_state()[provider.id]
    assert result == {"backoff_remaining_sec": 600, "consecutive_rate_limits": 1}
    assert "fixture reply" not in outcome.await_args.kwargs["error_str"]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["reset", "account edit", "success", "disabled"])
async def test_subscription_limit_can_clear_early(isolated_probe, action, monkeypatch):
    provider, clock, replies, calls, _ = isolated_probe
    if action == "disabled":
        monkeypatch.setattr(keepalive.settings, "keepalive_probe_rate_limit_backoff_max_sec", 0)
    replies.append(_quota(clock[0]))
    await keepalive._probe_one(provider)
    if action == "reset":
        assert keepalive.clear_chronic_gate(provider.id)
    elif action == "account edit":
        provider.last_user_edit_at += 1
    elif action == "success":
        keepalive.clear_usage_reset(provider.id)
    if action in ("account edit", "success"):
        assert not keepalive._probe_allowed(provider)
        assert keepalive.get_backoff_state()[provider.id] == {
            "backoff_remaining_sec": 600,
            "consecutive_rate_limits": 1,
        }
    else:
        assert keepalive._probe_allowed(provider)
        assert provider.id not in keepalive.get_backoff_state()
    assert calls == [clock[0]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,category",
    [
        (b"not-json", "rate_limit"),
        (b"[]", "rate_limit"),
        (b"{" + b" " * 8300 + b"}", "rate_limit"),
        (b'{"error":{"type":"insufficient_quota"}}', "billing"),
    ],
)
async def test_subscription_bad_body_and_billing_stay_distinct(isolated_probe, body, category):
    from app.routing.circuit_breaker import classify_error

    provider, _, replies, _, outcome = isolated_probe
    replies.append(httpx.Response(429, content=body))
    await keepalive._probe_one(provider)
    assert classify_error(outcome.await_args.kwargs["error_str"]) == category
    assert "usage_resets_at" not in keepalive.get_backoff_state()[provider.id]
