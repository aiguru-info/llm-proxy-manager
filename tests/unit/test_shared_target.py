"""Shared proxy checks must leave provider and account state alone."""

from types import SimpleNamespace

import pytest

import tests.conftest as targets
from tests.integration.conftest import only_mock_routing


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "http://proxy.invalid",
        "https://user@proxy.invalid",
        "https://proxy.invalid?",
        "https://proxy.invalid#",
        "https://proxy.invalid/?ignored",
        "https://proxy.invalid/#other",
        "https://proxy.invalid:",
        "https://proxy.invalid:0",
        "https://proxy.invalid:65536",
        "https://[bad",
        "https://.",
        "https://proxy.invalid/other",
        "https://proxy.invalid/%2f",
        "https://proxy.invalid\n",
        "https://proxy.invalid\\other",
        "https://proxy.invalid//",
        "https://proxy.invalid/llm-proxy//",
        "https://proxy.invalid/llm-proxy/../other",
        "https://proxy.invalid/llm-proxy/v1/",
        "https://proxy.invalid/llm-proxy-extra",
        "https://proxy.invalid/llmProxy/",
        "https://proxy.invalid/llm-proxy2/../other",
    ],
)
def test_reject_unusable_shared_target(value):
    assert targets._shared_base(value) is None


@pytest.mark.parametrize(
    "base",
    [
        "https://proxy.invalid",
        "https://proxy.invalid/llm-proxy",
        "https://proxy.invalid:8443/llm-proxy",
        "https://proxy.invalid:8443/llm-proxy2",
        "http://127.0.0.1:8000",
        "http://127.0.0.1:8000/llm-proxy",
        "http://[::1]:8080/llm-proxy2",
    ],
)
def test_shared_origin_keeps_the_explicit_port_and_prefix(base):
    assert targets._shared_base(base) == base
    assert targets._shared_base(base + "/") == base


def test_shared_mode_cannot_start_mock(monkeypatch):
    monkeypatch.setattr(targets, "_EPHEMERAL_REQUESTED", False)
    monkeypatch.setattr(targets, "LIVE_TARGET_IS_SHARED", True)
    with pytest.raises(pytest.skip.Exception):
        next(targets.mock_server.__wrapped__(None))


def test_mock_only_routing_refuses_mixed_providers_without_writing():
    rows = [{"id": 1, "enabled": True}, {"id": 2, "enabled": False}]
    calls = []

    def read(url):
        calls.append(url)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: rows)

    session = SimpleNamespace(get=read)
    mock = {"id": 1}
    assert only_mock_routing.__wrapped__(session, mock) == mock
    rows[1]["enabled"] = True
    with pytest.raises(pytest.fail.Exception, match="only the disposable"):
        only_mock_routing.__wrapped__(session, mock)
    assert len(calls) == 2
    assert all(url.endswith("/api/providers") for url in calls)
    assert all(row["enabled"] for row in rows)
