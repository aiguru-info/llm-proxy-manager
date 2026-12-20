"""Actual route inventory and side effects, with no browser startup or provider calls."""

import importlib.util
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from bridge_security import BRIDGE_VERSION
from fastapi.testclient import TestClient


@pytest.fixture
def bridge(monkeypatch):
    monkeypatch.setenv("BRIDGE_TOKEN", "synthetic-bridge-test-value")
    monkeypatch.setenv("BRIDGE_PUBLIC_PATH", "/grok-bridge")
    monkeypatch.setenv("BRIDGE_PUBLIC_ORIGIN", "https://operator.example.test")
    spec = importlib.util.spec_from_file_location("grok_test_app", Path(__file__).parent / "app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # Deliberately no TestClient context manager: lifespan must not start Chromium.
    client = TestClient(module.app)
    page = AsyncMock()
    page.url = "https://grok.com/"
    module._page = page
    module._context = AsyncMock()
    module._context.cookies.return_value = []
    return module, client, page


@pytest.mark.parametrize(
    "path,method",
    [
        ("/api/status", "get"),
        ("/login", "get"),
        ("/api/conversation/new", "post"),
        ("/api/login/start", "post"),
        ("/api/login/import-cookies", "post"),
        ("/api/chat", "post"),
        ("/api/diagnostic/capture_next_send", "post"),
        ("/api/diagnostic/probe_input", "post"),
    ],
)
def test_anonymous_actual_routes_have_no_side_effects(bridge, path, method):
    module, client, page = bridge
    response = getattr(client, method)(path)
    assert response.status_code in (401, 403)
    page.goto.assert_not_called()
    page.evaluate.assert_not_called()
    module._context.cookies.assert_not_called()
    module._context.add_cookies.assert_not_called()


def _admin_session(module, monkeypatch):
    """Same mechanism as test_security.py: stub the admin-session verifier."""
    verifier = AsyncMock()
    monkeypatch.setattr(module.app.state.bridge_access, "admin_session", verifier)
    return verifier


ADMIN_HEADERS = {"Cookie": "synthetic=session", "Origin": "https://operator.example.test"}


def test_token_navigation_executes_only_after_auth(bridge, monkeypatch):
    module, client, page = bridge
    # The bridge token (valid or not) grants nothing on /api/login/start.
    for token in ("incorrect", "synthetic-bridge-test-value"):
        response = client.post("/api/login/start", headers={"X-Bridge-Token": token})
        assert response.status_code in (401, 403)
    page.goto.assert_not_called()
    # Authenticated administrator session + same origin: navigation runs.
    verifier = _admin_session(module, monkeypatch)
    response = client.post("/api/login/start", headers=ADMIN_HEADERS)
    assert response.status_code == 200
    verifier.assert_awaited_once_with("synthetic=session")
    page.goto.assert_awaited_once()


def test_health_version_and_dead_browser(bridge):
    module, client, _ = bridge
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["version"] == module.app.version == BRIDGE_VERSION
    module._context.cookies.side_effect = RuntimeError("synthetic closed context")
    assert client.get("/healthz").status_code == 503


def test_login_html_preserves_subpath_and_hides_token(bridge, monkeypatch):
    module, client, _ = bridge
    # No admin session: the bridge token must not unlock the login page.
    denied = client.get("/login", headers={"X-Bridge-Token": "synthetic-bridge-test-value"})
    assert denied.status_code in (401, 403)
    _admin_session(module, monkeypatch)
    response = client.get(
        "/login", headers={**ADMIN_HEADERS, "X-Bridge-Token": "synthetic-bridge-test-value"}
    )
    assert response.status_code == 200
    assert "synthetic-bridge-test-value" not in response.text
    assert "/grok-bridge/vnc/vnc.html" in response.text
    assert "grok-bridge/vnc/websockify" in response.text
    assert "/grok-bridge/api/login/start" in response.text


@pytest.mark.parametrize("action", ["capture_next_send", "probe_input"])
def test_retired_diagnostic_cannot_use_shared_browser(bridge, action):
    module, client, page = bridge
    response = client.post(
        f"/api/diagnostic/{action}",
        headers={"X-Bridge-Token": "synthetic-bridge-test-value"},
        json={"message": "private sample", "submit": True},
    )
    assert response.status_code == 410
    assert response.headers["cache-control"] == "no-store"
    assert "private sample" not in response.text
    assert not page.mock_calls
    assert not module._context.mock_calls


def test_chat_avoids_unused_capture(bridge, monkeypatch):
    module, client, _ = bridge
    module._context.cookies.return_value = [
        {"name": "sso", "value": "fixture"},
        {"name": "x-userid", "value": "fixture"},
    ]
    capture = AsyncMock()
    monkeypatch.setattr(module, "_capture_statsig_id", capture, raising=False)
    send = AsyncMock(return_value=(200, '{"result":{"token":"ok","messageTag":"final"}}'))
    monkeypatch.setattr(module, "_send_via_spa_ui", send)
    response = client.post(
        "/api/chat",
        headers={"X-Bridge-Token": "synthetic-bridge-test-value"},
        json={"conversation_id": "fixture", "messages": [{"role": "user", "content": "test"}]},
    )
    assert response.status_code == 200
    capture.assert_not_awaited()
    send.assert_awaited_once()


def _simulate(bridge, monkeypatch, observations, limit):
    import asyncio
    from types import SimpleNamespace

    module, _, page = bridge
    clock = [0.0]

    async def sleep(delay):
        clock[0] += delay

    monkeypatch.setenv("BRIDGE_APPEAR_TIMEOUT_SEC", "3")
    monkeypatch.setenv("BRIDGE_SETTLE_MAX_SEC", str(limit))
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(module, "asyncio", SimpleNamespace(sleep=sleep, wait_for=asyncio.wait_for))
    page.evaluate.side_effect = observations
    result = asyncio.run(module._wait_for_reply(page, object()))
    return result, clock[0]


def test_wait_restarts_after_busy_missing_and_changing_reads(bridge, monkeypatch, caplog):
    import json

    caplog.set_level("INFO", logger="grok-bridge")
    final = (True, "private complete", False, "paired")
    observations = [
        (False, "old", False, "not_new"),
        (True, "partial", False, "paired"),
        (True, "partial", True, "paired"),
        final,
        RuntimeError("private browser error"),
        final,
        (True, "", False, "paired"),
        *([final] * 5),
    ]
    (status, body), seconds = _simulate(bridge, monkeypatch, observations, 10)
    assert seconds == 5.5
    assert status == 200
    assert json.loads(body)["result"]["token"] == "private complete"
    assert "first_ms=500 stable_after_ms=3500 total_ms=5500" in caplog.text
    assert "private" not in caplog.text


@pytest.mark.parametrize(
    "sample",
    [
        (False, "old", False, "not_new"),
        (False, "other", False, "ambiguous"),
        (True, "", False, "paired"),
    ],
)
def test_missing_or_ambiguous_reply_cannot_succeed(bridge, monkeypatch, sample):
    (status, body), seconds = _simulate(bridge, monkeypatch, [sample] * 6, 50)
    assert status == 599 and seconds == 3
    assert "appearance" in body


def test_settling_timeout_never_returns_partial_reply(bridge, monkeypatch, caplog):
    samples = [(True, f"private {i}", False, "paired") for i in range(100)]
    (status, body), seconds = _simulate(bridge, monkeypatch, samples, 50)
    assert status == 599 and seconds == 50
    assert "settling" in body and "private" not in body + caplog.text


def test_uncertain_submit_is_not_repeated(bridge):
    import asyncio
    from unittest.mock import MagicMock

    module, _, page = bridge
    page.url = "https://grok.com/c/" + "a" * 32
    editor = AsyncMock()
    editor.evaluate.return_value = False
    submit = AsyncMock()
    submit.click.side_effect = TimeoutError
    page.locator = MagicMock(side_effect=[editor, submit])
    status, body = asyncio.run(module._send_via_spa_ui("a" * 32, "fixture"))
    assert status == 599 and "submit" in body
    submit.click.assert_awaited_once()
    page.keyboard.press.assert_not_awaited()
    page.evaluate_handle.return_value.dispose.assert_awaited_once()


@pytest.mark.parametrize(
    "url",
    [
        "https://notgrok.com/c/" + "a" * 32,
        "https://example.test/?next=https://grok.com/c/" + "a" * 32,
        "https://grok.com/c/" + "a" * 32 + "/extra",
        "https://grok.com/c/" + "-" * 36,
        "http://grok.com/c/" + "a" * 32,
    ],
)
def test_conversation_requires_an_exact_site_and_id(bridge, url):
    module, _, _ = bridge
    assert module._conv_id_from_url(url) is None


def test_creation_hides_navigation_errors(bridge, monkeypatch, caplog):
    module, client, page = bridge
    _admin_session(module, monkeypatch)
    module._context.cookies.return_value = [
        {"name": "sso", "value": "fixture"},
        {"name": "x-userid", "value": "fixture"},
    ]
    page.goto.side_effect = RuntimeError("private navigation detail")
    client = TestClient(module.app, raise_server_exceptions=False)
    response = client.post("/api/conversation/new", headers=ADMIN_HEADERS)
    assert response.status_code == 502
    assert response.json()["conversation_id"] is None
    assert "private navigation detail" not in response.text + caplog.text
    page.goto.assert_awaited_once()
    page.evaluate.assert_not_called()


def test_creation_requires_a_signed_in_browser(bridge, monkeypatch):
    module, client, page = bridge
    _admin_session(module, monkeypatch)
    page.goto.side_effect = RuntimeError("no navigation allowed")
    response = client.post("/api/conversation/new", headers=ADMIN_HEADERS)
    assert response.status_code == 409
    assert response.json()["conversation_id"] is None
    page.goto.assert_not_called()


def test_busy_creation_does_not_queue_or_navigate(bridge, monkeypatch):
    import asyncio

    module, client, page = bridge
    _admin_session(module, monkeypatch)
    asyncio.run(module._lock.acquire())
    try:
        response = client.post("/api/conversation/new", headers=ADMIN_HEADERS)
        assert response.status_code == 409
        assert "busy" in response.json()["hint"]
        assert response.headers["cache-control"] == "no-store"
        page.goto.assert_not_called()
    finally:
        module._lock.release()


@pytest.mark.parametrize(
    "read, reason",
    [
        ([False, "", True, "no_user"], "no_user"),
        ([False, "", True, "no_reply"], "no_reply"),
        ([False, "", True, "ambiguous"], "ambiguous"),
        ([False, "", True, "private webpage text"], "unrecognized"),
        (RuntimeError("private browser failure"), "read_failed"),
    ],
)
def test_timeout_logs_only_fixed_observation_names(bridge, monkeypatch, caplog, read, reason):
    (status, detail), seconds = _simulate(bridge, monkeypatch, [read] * 6, 50)
    assert status == 599 and seconds == 3
    assert detail == "SPA-UI: reply appearance timed out"
    assert f"observation={reason}" in caplog.text
    assert "private" not in caplog.text


@pytest.mark.parametrize("target", ["", "invalid", "../redirect", "a" * 32 + "?other"])
def test_invalid_chat_cannot_navigate_or_type(bridge, target):
    import asyncio

    module, _, page = bridge
    status, _ = asyncio.run(module._send_via_spa_ui(target, "fixture"))
    assert status == 599
    page.goto.assert_not_called()
    page.locator.assert_not_called()


def test_redirect_cannot_receive_a_prompt(bridge):
    import asyncio
    from unittest.mock import MagicMock

    module, _, page = bridge
    target = "a" * 32
    page.url = "https://example.test/?next=https://grok.com/c/" + target
    editor = AsyncMock()
    editor.evaluate.return_value = False
    page.locator = MagicMock(return_value=editor)
    status, _ = asyncio.run(module._send_via_spa_ui(target, "fixture"))
    assert status == 599
    page.goto.assert_awaited_once()
    editor.click.assert_not_awaited()
    editor.press_sequentially.assert_not_awaited()
    page.evaluate_handle.assert_not_called()


def test_final_read_error_keeps_last_safe_observation(bridge, monkeypatch, caplog):
    samples = [[False, "private text", True, "different_user_text"]] * 5
    samples.append(RuntimeError("private browser failure"))
    (status, detail), _ = _simulate(bridge, monkeypatch, samples, 50)
    assert status == 599
    assert "observation=read_failed" in caplog.text
    assert "last_read=different_user_text reads=5 failures=1" in caplog.text
    assert "private" not in detail + caplog.text
