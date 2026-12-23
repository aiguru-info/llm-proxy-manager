"""
Integration-test conftest — fixtures that manipulate live proxy state.
"""

import os
import time
import uuid
from urllib.parse import urlsplit

import pytest
import requests

from tests.conftest import ADMIN_PASS as ADMIN_PASS
from tests.conftest import ADMIN_USER as ADMIN_USER
from tests.conftest import BASE_URL, LIVE_TARGET_IS_SHARED


class _RedactedHeaders(dict):
    """A headers dict that will not print its API key.

    v5.22.42 — pytest includes fixture values in a failure header, so a failing
    test printed the raw key:

        cot_headers = {'Content-Type': 'application/json', 'x-api-key': 'llmp-GiE...'}

    Harmless in an ephemeral run (that DB is deleted seconds later), but the
    same suite run against a real deployment would put a live credential into
    the CI log, where it is durable and visible to anyone with read access. The
    repo has lost credentials to incidental exposure twice before (v4.4.29, and
    test_playwright_ui.py found again on 2026-08-12), both times because a
    secret ended up somewhere nobody was looking.

    Masks on repr only. The value is unchanged for the request itself.
    """

    _SENSITIVE = ("x-api-key", "authorization", "x-auth-token", "api-key")

    def __repr__(self) -> str:  # pragma: no cover - diagnostic only
        safe = {}
        for k, v in self.items():
            if k.lower() in self._SENSITIVE and isinstance(v, str):
                safe[k] = f"<redacted {len(v)} chars, prefix {v[:5]!r}>"
            else:
                safe[k] = v
        return repr(safe)

    __str__ = __repr__


def _llm_headers(api_key: str) -> dict:
    return _RedactedHeaders({"x-api-key": api_key, "Content-Type": "application/json"})


def collect_sse(resp: requests.Response) -> list[dict]:
    """Parse SSE stream, return list of JSON event dicts.

    Excludes:
      - ``[DONE]`` sentinel
      - Events from non-default ``event:`` channels. v5.0.12 dropped the
        proxy's ``event: budget`` frame (broke Vercel-AI-SDK consumers);
        kept the channel-skip logic so future custom channels stay
        opt-in for downstream tests.

    The ``event: <kind>`` line precedes the ``data:`` line on a custom
    channel; we track the most recent ``event:`` and skip its data.
    """
    import json

    events = []
    current_event_channel = None  # None = default Anthropic stream
    for line in resp.iter_lines():
        if isinstance(line, bytes):
            line = line.decode()
        if line.startswith("event: "):
            current_event_channel = line[7:].strip()
            continue
        if line == "":
            current_event_channel = None  # blank line resets per SSE spec
            continue
        if line.startswith("data: ") and line[6:] != "[DONE]":
            if current_event_channel is not None:
                # Skip non-default-channel data (budget, error, run_recovered, etc.)
                continue
            try:
                evt = json.loads(line[6:])
            except Exception:
                continue
            if isinstance(evt, dict):
                events.append(evt)
    return events


@pytest.fixture
def llm_headers(test_api_key):
    return _llm_headers(test_api_key)


@pytest.fixture
def cot_headers(cot_api_key):
    return _llm_headers(cot_api_key)


@pytest.fixture
def only_mock_routing(admin_session, all_non_mock_providers, mock_server):
    """
    Force-open circuit breakers AND temporarily disable ALL non-mock providers so
    the mock is the only available route. Belt-and-suspenders: CB-open alone
    didn't always keep traffic off broken anthropic providers in claude-oauth
    dispatch (which short-circuits CB checks). Restores enabled state and CB
    state on teardown.

    v2.7.8 BUG-005: previously CB-open only — broken real providers leaked into
    streaming tests, causing 7 spurious failures.
    """
    tripped: list[str] = []
    disabled: list[str] = []  # (id, was_originally_enabled) — only restore if it was enabled
    for p in all_non_mock_providers:
        # CB open
        r = admin_session.post(f"{BASE_URL}/cluster/circuit-breaker/{p['id']}/open")
        if r.status_code == 200:
            tripped.append(p["id"])
        # Disable if currently enabled
        if p.get("enabled"):
            r = admin_session.patch(f"{BASE_URL}/api/providers/{p['id']}/toggle")
            if r.status_code == 200 and r.json().get("enabled") is False:
                disabled.append(p["id"])
    time.sleep(0.5)  # let state propagate
    yield mock_server
    # Restore: re-toggle enabled providers, then reset CBs
    for pid in disabled:
        admin_session.patch(f"{BASE_URL}/api/providers/{pid}/toggle")
    for pid in tripped:
        admin_session.post(f"{BASE_URL}/cluster/circuit-breaker/{pid}/reset")
    time.sleep(0.3)


@pytest.fixture
def native_tool_mock(admin_session, mock_server):
    """Let planning run even when the proxy adds tools to a request."""
    if os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1":
        pytest.skip("Capability overrides require the ephemeral mock")
    from dataclasses import asdict

    from app.routing.capability_inference import infer_capability_profile

    provider_id = mock_server["id"]
    url = f"{BASE_URL}/api/providers/{provider_id}/model-capabilities"
    response = admin_session.get(url)
    response.raise_for_status()
    original = next(
        (c for c in response.json() if c["model_id"] == "mock-gpt"),
        asdict(infer_capability_profile(provider_id, "compatible", "mock-gpt", 99)),
    )
    endpoint = f"{url}/mock-gpt"
    try:
        admin_session.put(endpoint, json={**original, "native_tools": True}).raise_for_status()
        yield
    finally:
        # A new mock may have no saved profile. Restore its inferred defaults.
        admin_session.put(endpoint, json=original).raise_for_status()


@pytest.fixture
def mock_ctl(mock_server):
    """Per-test helper: queue responses on the mock and read what it received.

    v3.5.11 BUG-001 fix — also drains any leftover queued responses
    from prior tests that may have errored before consuming them.
    Pre-fix, an unconsumed queued response from test N would be served
    to test N+1, breaking N+1's assertions in subtle ways (most
    visible on test_text_only_request_passes_through_unchanged).
    """
    mock_server["srv"].clear_received()
    mock_server["srv"].clear_queue()

    class Ctl:
        def queue(self, **kwargs):
            mock_server["srv"].queue_response(**kwargs)

        def received(self) -> list[dict]:
            return mock_server["srv"].get_received()

        def last(self) -> dict:
            r = self.received()
            return r[-1] if r else {}

    return Ctl()


@pytest.fixture(scope="session")
def browser():
    # Playwright permits a single synchronous driver on the current thread.
    from playwright.sync_api import sync_playwright

    with sync_playwright() as driver:
        browser = driver.chromium.launch(headless=True, args=["--no-sandbox"])
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture
def page(browser):
    context = browser.new_context()
    try:
        yield context.new_page()
    finally:
        context.close()


@pytest.fixture
def disposable_dashboard(request):
    """Skip before obtaining a browser or authenticating to any shared deployment."""
    if (
        os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1"
        or LIVE_TARGET_IS_SHARED
        or urlsplit(BASE_URL).hostname != "127.0.0.1"
    ):
        pytest.skip("These controls require an isolated gateway and synthetic records")
    page = request.getfixturevalue("page")
    response = page.request.post(
        f"{BASE_URL}/api/auth/login", data={"username": ADMIN_USER, "password": ADMIN_PASS}
    )
    assert response.status == 200
    return page


@pytest.fixture
def key_editor(disposable_dashboard):
    """Open a fresh key by name and remove only that key even on test failure."""
    page = disposable_dashboard
    name = f"test-controls-{uuid.uuid4().hex[:12]}"
    url = f"{BASE_URL}/api/keys"
    created = page.request.post(url, data={"name": name, "key_type": "standard"})
    assert created.ok
    key_id = created.json()["id"]
    try:
        page.goto(f"{BASE_URL}/keys")
        row = page.get_by_role("checkbox", name=f"Select {name}", exact=True).locator("..")
        edit = row.get_by_title("Edit limits + compliance policy", exact=True)
        edit.click()
        modal = page.locator(".fixed.inset-0").filter(has_text=f"Edit — {name}")
        modal.wait_for(timeout=8_000)
        yield page, key_id, edit, modal
    finally:
        assert page.request.delete(f"{url}/{key_id}").ok
