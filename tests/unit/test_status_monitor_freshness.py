"""A provider incident needs current, product-specific evidence."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.monitoring import status


@pytest.fixture
def feed(monkeypatch):
    replies = []

    def answer(request):
        item = replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(answer), **kwargs)

    monkeypatch.setattr(status, "httpx", SimpleNamespace(AsyncClient=client))
    monkeypatch.setattr(status, "_cache", {})
    return replies


@pytest.mark.parametrize(
    "product,ended,expected",
    [
        ("Vertex AI", False, True),
        ("Vertex AI Online Prediction", False, True),
        ("Vertex AI", True, False),
        ("Hybrid Connectivity", False, False),
        ("Generative Language API", False, False),
    ],
)
async def test_vertex_incidents_are_product_specific(feed, product, ended, expected):
    incident = {"affected_products": [{"title": product}], "external_desc": "incident"}
    if ended:
        incident["end"] = "2026-01-01T00:00:00Z"
    feed.append(httpx.Response(200, json=[incident]))
    degraded, description = await status._check_one("vertex")
    assert degraded is expected
    assert description == ("incident" if expected else "")


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout("fixture"),
        httpx.Response(503, json={"status": {"indicator": "major"}}),
        httpx.Response(200, json={"status": {"indicator": "invalid"}}),
        httpx.Response(200, json={}),
    ],
)
async def test_failed_refresh_cannot_reopen_a_recovered_circuit(monkeypatch, feed, failure):
    now = 1000
    monkeypatch.setattr(status, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(status, "STATUS_PAGES", {"anthropic": "https://fixture.invalid/status"})
    monkeypatch.setattr(status, "_provider_type_map", {"mock": "anthropic"})
    monkeypatch.setattr(status, "get_all_states", lambda: {"mock": {"state": "closed"}})
    opened = AsyncMock()
    monkeypatch.setattr(status, "force_open", opened)
    monkeypatch.setattr(
        status,
        "asyncio",
        SimpleNamespace(sleep=AsyncMock(side_effect=[None, asyncio.CancelledError()])),
    )
    feed.extend(
        [
            httpx.Response(200, json={"status": {"indicator": "major", "description": "old"}}),
            failure,
            httpx.Response(200, json={"status": {"indicator": "none"}}),
        ]
    )
    assert await status._check_one("anthropic") == (True, "old")
    now += status._POLL_INTERVAL
    with pytest.raises(asyncio.CancelledError):
        await status._monitor_loop()
    opened.assert_not_awaited()
    assert (await status.get_status_summary())["anthropic"] == {
        "available": False,
        "degraded": False,
        "description": "",
    }
    assert len(feed) == 1
    now += status._POLL_INTERVAL
    assert (await status.get_status_summary())["anthropic"] == {
        "available": True,
        "degraded": False,
        "description": "",
    }
    assert not feed


async def test_openai_alerts_once_until_confirmed_clear_without_changing_routing(monkeypatch):
    monkeypatch.setattr(status, "_provider_type_map", {"api": "openai", "other": "anthropic"})
    # An unavailable poll between two incident reports cannot re-arm the alert.
    observations = iter([True, None, True, False, True])

    async def check(provider_type):
        if provider_type == "openai":
            return next(observations), "aggregate"
        return True, "current"

    monkeypatch.setattr(status, "_check_one", check)
    monkeypatch.setattr(
        status,
        "asyncio",
        SimpleNamespace(sleep=AsyncMock(side_effect=[None] * 5 + [asyncio.CancelledError()])),
    )
    opened, closed, notified = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(status, "force_open", opened)
    monkeypatch.setattr(status, "force_close", closed)
    monkeypatch.setattr(
        status,
        "get_all_states",
        lambda: {
            "api": {"state": "closed"},
            "other": {"state": "open" if opened.await_count else "closed"},
        },
    )
    with pytest.raises(asyncio.CancelledError):
        await status._monitor_loop(notified)
    opened.assert_awaited_once_with("other")
    closed.assert_not_awaited()
    assert [call.args[2] for call in notified.await_args_list] == ["api", "other", "api"]
