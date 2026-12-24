"""
Root conftest — session-scoped fixtures shared by all test layers.
"""

import os
import uuid
from urllib.parse import urlsplit

import pytest
import requests

# ── Where the integration suite points ───────────────────────────────────────
#
# v5.22.38 — three modes, and NONE of them is "production by default".
#
#   1. LLMPROXY_TEST_EPHEMERAL=1 — boot a private throwaway instance for this
#      run (see tests/_ephemeral.py). Self-contained: no network, no shared
#      deployment, generated admin password, deleted at exit. This is what CI uses and what
#      you want locally almost always.
#   2. LLMPROXY_TEST_BASE_URL=<url> with LLMPROXY_TEST_LIVE=1 — point at a real
#      gateway for four anonymous read-only checks.
#   3. Neither — every live test SKIPS, and BASE_URL is a deliberately
#      unroutable sentinel.
#
# Mode 3's sentinel matters. Before this, BASE_URL defaulted to a
# shared gateway and the guard against
# using it was ``require_live_deployment()``, reached only via the
# ``admin_session`` fixture. Any test that built its own ``requests.Session``
# or Playwright ``page`` from BASE_URL walked straight past it: measured
# 2026-09-28 as 3 failures + 71 errors against the live deployment from a bare
# ``pytest tests/integration``. The skip is now structural (see
# ``pytest_collection_modifyitems``), and the sentinel means that even if a
# future test finds a way around it, it connects to nothing instead of to
# production.
_EPHEMERAL_REQUESTED = os.environ.get("LLMPROXY_TEST_EPHEMERAL") == "1"
_EXPLICIT_BASE_URL = os.environ.get("LLMPROXY_TEST_BASE_URL")

# ``.invalid`` is reserved by RFC 2606 and can never resolve.
_UNROUTABLE = "http://llmproxy-tests-not-configured.invalid/llm-proxy2"

# No administrator credentials are needed in shared or skipped mode.
ADMIN_USER = "admin"
ADMIN_PASS = uuid.uuid4().hex if _EPHEMERAL_REQUESTED else None


def _shared_base(value: str | None) -> str | None:
    """Never accept an embedded credential, query, fragment or arbitrary service path."""
    if not value or not value.isprintable() or any(c in value for c in " \\?#%"):
        return None
    try:
        target = urlsplit(value)
        port = target.port
    except ValueError:
        return None
    if not target.hostname or port == 0 or target.username is not None:
        return None
    allowed_paths = ("", "/", "/llm-proxy", "/llm-proxy/", "/llm-proxy2", "/llm-proxy2/")
    if target.netloc.endswith(":") or target.path not in allowed_paths:
        return None
    if target.hostname.strip(".") == "":
        return None
    if target.scheme != "https" and not (
        target.scheme == "http" and target.hostname in ("127.0.0.1", "::1")
    ):
        return None
    return value.rstrip("/")


_SHARED_BASE = _shared_base(_EXPLICIT_BASE_URL) if os.getenv("LLMPROXY_TEST_LIVE") == "1" else None
LIVE_TESTS_ENABLED = _EPHEMERAL_REQUESTED or _SHARED_BASE is not None
LIVE_TARGET_IS_SHARED = LIVE_TESTS_ENABLED and not _EPHEMERAL_REQUESTED

if _EPHEMERAL_REQUESTED:
    from tests._ephemeral import start_ephemeral

    BASE_URL = start_ephemeral(ADMIN_PASS)
else:
    BASE_URL = _SHARED_BASE or _UNROUTABLE


_SHARED_CHECKS = frozenset(
    f"tests/integration/test_auth.py::TestUnauthorized::{name}"
    for name in (
        "test_providers_requires_auth",
        "test_settings_requires_auth",
        "test_apikeys_requires_auth",
        "test_health_is_public",
    )
)


def pytest_addoption(parser):
    parser.addoption(
        "--run-real",
        action="store_true",
        default=False,
        help="Run real-provider compatibility and settings-permutation tests (costs API credits)",
    )


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "real_providers: needs real LLM calls — use --run-real to enable"
    )
    config.addinivalue_line("markers", "live_deployment: needs a deployment to run against")
    config.addinivalue_line(
        "markers",
        "shared_deployment: historical cross-service check outside this suite",
    )


def pytest_collection_modifyitems(config, items):
    if not config.getoption("--run-real"):
        skip = pytest.mark.skip(reason="real-provider test — pass --run-real to enable")
        for item in items:
            if "real_providers" in item.keywords:
                item.add_marker(skip)

    # Skip by location before any session-scoped fixtures can authenticate.
    # Test clients can create sessions and browser contexts without admin_session.
    # Checks covering other applications do not belong to either gateway run.
    skip_shared = pytest.mark.skip(reason="This service is outside the tested gateway")
    for item in items:
        if "shared_deployment" in item.keywords:
            item.add_marker(skip_shared)

    if _EPHEMERAL_REQUESTED:
        return
    skip_live = pytest.mark.skip(reason=_LIVE_SKIP_REASON)
    for item in items:
        path = str(getattr(item, "fspath", "") or "")
        in_integration = f"{os.sep}tests{os.sep}integration{os.sep}" in path
        targeted = "live_deployment" in item.keywords or "real_providers" in item.keywords
        if in_integration or targeted:
            if not (LIVE_TARGET_IS_SHARED and item.nodeid in _SHARED_CHECKS):
                item.add_marker(skip_live)


_LIVE_SKIP_REASON = (
    "Use LLMPROXY_TEST_EPHEMERAL=1 for integration tests. "
    "LLMPROXY_TEST_LIVE=1 with LLMPROXY_TEST_BASE_URL only allows four anonymous reads."
)


def require_live_deployment() -> None:
    """Skip the calling test unless live-deployment access was opted into."""
    if not LIVE_TESTS_ENABLED:
        pytest.skip(_LIVE_SKIP_REASON)


def _api_session() -> requests.Session:
    """New session with admin credentials and API-friendly headers."""
    require_live_deployment()
    if not _EPHEMERAL_REQUESTED:
        pytest.skip("Only a disposable gateway can accept a test login")
    s = requests.Session()
    # Keep explicit CA trust while excluding workstation proxies and netrc.
    s.trust_env = False
    s.verify = os.getenv("REQUESTS_CA_BUNDLE") or os.getenv("CURL_CA_BUNDLE") or True
    s.headers.update({"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"})
    r = s.post(
        f"{BASE_URL}/api/auth/login",
        json={"username": ADMIN_USER, "password": ADMIN_PASS},
        allow_redirects=False,
    )
    assert r.status_code == 200, f"Admin login failed: {r.status_code}"
    return s


@pytest.fixture(scope="session")
def admin_session() -> requests.Session:
    return _api_session()


@pytest.fixture(scope="session")
def settings_snapshot(admin_session):
    """Capture settings at session start; restore unconditionally at session end."""
    r = admin_session.get(f"{BASE_URL}/api/settings")
    assert r.status_code == 200
    original = r.json()
    yield original
    # Restore — strip keys the API doesn't accept (None SMTP fields etc)
    restorable = {k: v for k, v in original.items() if v is not None}
    admin_session.put(f"{BASE_URL}/api/settings", json=restorable)


@pytest.fixture(scope="session")
def test_api_key(admin_session) -> str:
    """Create a standard API key for LLM endpoint calls; delete at session end."""
    r = admin_session.post(
        f"{BASE_URL}/api/keys",
        json={"name": f"pytest-{uuid.uuid4().hex[:8]}", "key_type": "standard"},
    )
    assert r.status_code == 200, f"API key creation failed: {r.status_code}"
    data = r.json()
    key_id = data["id"]
    raw_key = data["raw_key"]
    yield raw_key
    admin_session.delete(f"{BASE_URL}/api/keys/{key_id}")


@pytest.fixture(scope="session")
def cot_api_key(admin_session) -> str:
    """Create a claude-code API key to trigger CoT-E automatically."""
    r = admin_session.post(
        f"{BASE_URL}/api/keys",
        json={"name": f"pytest-cot-{uuid.uuid4().hex[:8]}", "key_type": "claude-code"},
    )
    assert r.status_code == 200, f"CoT API key creation failed: {r.status_code}"
    data = r.json()
    key_id = data["id"]
    raw_key = data["raw_key"]
    yield raw_key
    admin_session.delete(f"{BASE_URL}/api/keys/{key_id}")


@pytest.fixture(scope="session")
def real_providers(admin_session) -> list[dict]:
    """Enabled real providers that have API keys configured, ordered by priority.
    Excludes any mock/test providers (names containing 'mock') and unconfigured providers."""
    r = admin_session.get(f"{BASE_URL}/api/providers")
    assert r.status_code == 200
    return sorted(
        [
            p
            for p in r.json()
            if p["enabled"] and "mock" not in p["name"].lower() and p.get("api_key")
        ],
        key=lambda p: p["priority"],
    )


@pytest.fixture(scope="session")
def mock_server(admin_session):
    """Run the mock only on a unique loopback port."""
    from tests.mock_llm_server import start_mock_server

    if not _EPHEMERAL_REQUESTED:
        pytest.skip("Mock registration requires a disposable gateway")
    srv = start_mock_server()
    try:
        # Register as a provider in the proxy (lowest priority — never selected unless forced)
        r = admin_session.post(
            f"{BASE_URL}/api/providers",
            json={
                "name": "pytest-mock",
                "provider_type": "compatible",
                "api_key": "mock-key",
                "base_url": srv.url,
                "default_model": "mock-gpt",
                "priority": 99,
                "enabled": True,
                "timeout_sec": 15,
                "exclude_from_tool_requests": False,
            },
        )
        assert r.status_code == 200, f"Mock provider registration failed: {r.status_code}"
        provider_id = r.json()["id"]
        try:
            yield {"id": provider_id, "srv": srv}
        finally:
            admin_session.delete(f"{BASE_URL}/api/providers/{provider_id}")
    finally:
        srv.stop()


# ── Ephemeral runs need at least one provider ─────────────────────────────────
#
# v5.22.38 — a freshly booted instance has an empty providers table, so anything
# that actually calls an LLM endpoint gets
# ``503 No providers configured. Operator action: enable at least one provider``.
# Measured: 14 of 66 runnable integration tests failed on exactly that.
#
# The suite already has the machinery — ``mock_server`` starts the local mock LLM
# and registers it as a provider — but only tests that *request* that fixture got
# it. Against a shared deployment that was fine, because real providers were
# already configured there. An ephemeral instance has to provide its own.
#
# Autouse only in ephemeral mode: against a real deployment this must not
# silently add a provider row.
@pytest.fixture(scope="session", autouse=True)
def _ephemeral_default_provider(request):
    if not _EPHEMERAL_REQUESTED:
        yield
        return
    # Reuse the existing fixture rather than duplicating registration, so the
    # mock's lifecycle and teardown stay in one place.
    request.getfixturevalue("mock_server")
    # v5.22.42 — also seed one API key.
    #
    # A freshly booted instance has an empty api_keys table, so the UI renders
    # "No API keys yet" and every Playwright test that inspects the API-keys
    # table fails on absent columns rather than on anything real. Those tests
    # had never run anywhere before v5.22.42, so this had never surfaced.
    request.getfixturevalue("test_api_key")
    yield
