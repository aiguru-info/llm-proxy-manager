"""Playwright tests for the dashboard. See docs/testing.md for target selection."""

import os
import re
import time
import uuid

import pytest

# v5.22.42 — needed by the transport-reset retry in TestCacheHeaderLive.
# It was absent, so that `except requests.exceptions.ConnectionError`
# would have raised NameError on the one path it exists to handle —
# turning a clear ConnectionError into a confusing one. The branch is
# rare by nature, so nothing would have caught this until it fired.
import requests
from playwright.sync_api import Page, expect

# v5.22.38 — target and credentials come from tests/conftest.py, the single
# source of truth. This file used to carry its own BASE_URL default of production, which meant:
#   - it could not be pointed at the ephemeral instance (LLMPROXY_TEST_EPHEMERAL=1),
#     so it could only run where that URL resolves;
#   - it sat outside the live gate, so a bare `pytest tests/integration` sent it
#     at a shared deployment;
from tests.conftest import ADMIN_PASS, ADMIN_USER, BASE_URL  # noqa: F401


# Only the disposable gateway provisions a test administrator.
def login(page: Page):
    last_err = None
    for attempt in range(2):
        try:
            page.goto(f"{BASE_URL}/login")
            page.wait_for_load_state("networkidle")
            page.fill('input[autocomplete="username"]', ADMIN_USER)
            page.fill('input[autocomplete="current-password"]', ADMIN_PASS)
            page.click('button[type="submit"]')
            page.wait_for_function(
                "() => !window.location.href.includes('/login')",
                timeout=15_000,
            )
            page.wait_for_load_state("networkidle")
            return
        except Exception as e:
            last_err = e
            # transient: short backoff and retry once
            time.sleep(2)
    raise last_err  # type: ignore[misc]


@pytest.mark.skipif(
    os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1",
    reason="Key visibility checks require a disposable gateway",
)
class TestKeyVisibility:
    def open_page(self, page):
        from urllib.parse import urlsplit

        assert urlsplit(BASE_URL).hostname in ("127.0.0.1", "localhost")
        item = {
            "id": "sample",
            "name": "Display test",
            "key_type": "standard",
            "key_prefix": "prefix",
            "can_reveal": True,
            "enabled": True,
            "created_at": "2026-01-01T00:00:00Z",
            "total_requests": 0,
            "total_tokens": 0,
            "total_cost_usd": 0,
            "rate_limit_rpm": None,
        }
        page.route("**/api/keys", lambda route: route.fulfill(json=[item]))
        page.add_init_script("""
            const realFetch = window.fetch.bind(window);
            window.reveals = 0;
            window.pending = [];
            window.fetch = async (url, options) => {
                if (!String(url).endsWith('/api/keys/sample/reveal')) {
                    return realFetch(url, options);
                }
                ++window.reveals;
                if (window.hold) await new Promise(resolve => window.pending.push(resolve));
                return Response.json({id: 'sample', raw_key: 'display-marker'});
            };
        """)
        login(page)
        page.evaluate("sessionStorage.setItem('apikeys.show_all', '1')")
        page.goto(f"{BASE_URL}/keys")
        page.get_by_text("Display test", exact=True).first.wait_for()
        self.show = page.get_by_role("button", name="Show keys", exact=True)
        self.hide = page.get_by_role("button", name="Hide keys", exact=True)
        self.marker = page.get_by_text("display-marker", exact=True)
        expect(self.show).to_be_visible()
        assert page.evaluate("window.reveals") == 0

    @pytest.mark.parametrize("bulk", [True, False])
    def test_late_reply_stays_hidden(self, page, bulk):
        self.open_page(page)
        page.evaluate("window.hold = true")
        if bulk:
            self.show.click()
        else:
            page.get_by_title("Reveal full key").click()
        page.wait_for_function("window.pending.length > 0")
        if bulk:
            self.hide.click()
        else:
            page.get_by_title("Hide key", exact=True).click()
        page.evaluate("window.pending.splice(0).forEach(resolve => resolve())")
        page.evaluate("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        expect(self.marker).to_have_count(0)
        assert page.evaluate("window.reveals") == 1
        page.evaluate("window.hold = false")
        self.show.click()
        expect(self.marker).to_be_visible()
        assert page.evaluate("window.reveals") == 2
        page.get_by_title("Hide key", exact=True).click()
        expect(self.marker).to_have_count(0)

    def test_visibility_lasts_only_within_signed_in_navigation(self, page):
        self.open_page(page)
        self.show.click()
        expect(self.marker).to_be_visible()
        page.get_by_role("link", name="Dashboard", exact=True).click()
        expect(self.hide).to_have_count(0)
        page.get_by_role("link", name="API Keys", exact=True).click()
        expect(self.marker).to_be_visible()
        assert page.evaluate("window.reveals") == 2
        page.reload()
        expect(self.show).to_be_visible()
        expect(self.marker).to_have_count(0)
        assert page.evaluate("window.reveals") == 0
        self.show.click()
        expect(self.marker).to_be_visible()
        page.get_by_title("Sign out", exact=True).click()
        page.wait_for_url("**/login")
        login(page)
        page.goto(f"{BASE_URL}/keys")
        page.get_by_text("Display test", exact=True).first.wait_for()
        expect(self.show).to_be_visible()
        expect(self.marker).to_have_count(0)
        assert page.evaluate("window.reveals") == 0


def test_reset_and_sso_links_use_the_dashboard_mount(page):
    page.route(
        "**/api/auth/sso/config",
        lambda route: route.fulfill(json={"enabled": True, "label": "Fixture SSO"}),
    )
    page.goto(f"{BASE_URL}/reset-password/")
    back = page.get_by_role("link", name="Back to sign in")
    assert back.evaluate("link => link.href") == f"{BASE_URL}/login"
    back.click()
    sso_link = page.get_by_role("link", name="Fixture SSO")
    expect(sso_link).to_be_visible()
    assert sso_link.evaluate("link => link.href") == f"{BASE_URL}/api/auth/sso/start"


@pytest.mark.skipif(
    os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1",
    reason="Peer configuration changes require a disposable gateway",
)
def test_required_peer_https_is_local_to_the_selected_peer(page):
    login(page)
    peer_api = f"{BASE_URL}/cluster/peers"
    peer_ids = ("test-tls-selected", "test-tls-control")
    try:
        for peer_id in peer_ids:
            response = page.request.post(
                peer_api, data={"id": peer_id, "url": f"https://{peer_id}.invalid"}
            )
            assert response.ok
        page.goto(f"{BASE_URL}/cluster")
        expect(
            page.get_by_label("Require verified HTTPS for this peer", exact=True)
        ).to_be_checked()
        selected, control = [
            page.get_by_label(f"Require verified HTTPS for {peer_id} on this node", exact=True)
            for peer_id in peer_ids
        ]
        expect(selected).to_be_checked()
        expect(control).to_be_checked()
        for required in (False, True):
            with page.expect_response(
                lambda r: (
                    r.request.method == "PUT" and r.url == f"{peer_api}/{peer_ids[0]}/transport"
                )
            ) as saved:
                selected.click()
            assert saved.value.ok
            assert saved.value.json()["allow_legacy_transport"] is (not required)
            page.reload()
            expect(selected).to_be_checked(checked=required)
            expect(control).to_be_checked()
            assert page.request.get(f"{BASE_URL}/api/auth/session").json()["authenticated"] is True
    finally:
        for peer_id in peer_ids:
            page.request.delete(f"{peer_api}/{peer_id}")


@pytest.mark.skipif(
    os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1",
    reason="Passphrase rotation requires a disposable gateway",
)
class TestIntegrationPassphrase:
    def open_page(self, page):
        login(page)
        page.get_by_role("link", name="AI Integration").click()
        expect(page.get_by_role("button", name="Rotate")).to_be_visible()

    def rotate(self, page):
        page.once("dialog", lambda dialog: dialog.accept())
        with page.expect_response(
            lambda r: r.url.endswith("/integration/rotate-passphrase")
        ) as res:
            page.get_by_role("button", name="Rotate").click()
        return res.value.status

    def test_login_from_integration_deep_link(self, page):
        page.goto(f"{BASE_URL}/admin/integration")
        expect(page).to_have_url(f"{BASE_URL}/login")
        password = page.get_by_label("Password", exact=True)
        page.get_by_label("Username", exact=True).fill(ADMIN_USER)
        password.fill(ADMIN_PASS)
        expect(password).to_have_attribute("type", "password")
        show = page.get_by_role("button", name="Show password")
        show.focus()
        show.press("Space")
        expect(password).to_have_attribute("type", "text")
        page.get_by_role("button", name="Hide password").click()
        expect(password).to_have_attribute("type", "password")

        with page.expect_response(lambda r: r.url.endswith("/api/auth/login")) as login_response:
            password.press("Enter")
        response = login_response.value
        assert (response.request.method, response.url, response.status) == (
            "POST",
            f"{BASE_URL}/api/auth/login",
            200,
        )
        page.get_by_role("link", name="AI Integration").click()
        expect(page.get_by_role("button", name="Rotate")).to_be_visible()

    def test_rotation_keeps_login_and_proxy_key(self, page, mock_server, llm_headers):
        self.open_page(page)
        handoff_url = f"{BASE_URL}/api/admin/integration/dev-handoff"
        chat_url = f"{BASE_URL}/v1/chat/completions"
        request = {"model": "mock-gpt", "messages": [{"role": "user", "content": "hello"}]}

        def check_proxy():
            response = page.request.post(chat_url, headers=llm_headers, data=request)
            assert response.status == 200
            assert response.json()["choices"][0]["message"]["role"] == "assistant"

        page.reload()
        expect(page.get_by_role("button", name="Rotate")).to_be_visible()
        assert page.request.get(f"{BASE_URL}/api/auth/session").json()["authenticated"]
        check_proxy()
        previous = page.request.get(handoff_url).json()["passphrase"]
        assert self.rotate(page) == 200
        expect(page.get_by_role("button", name="Hide")).to_be_visible()
        current = page.request.get(handoff_url).json()
        # Compare as booleans to keep generated values out of failure diagnostics.
        rotated = bool(current["passphrase"]) and current["passphrase"] != previous
        matches = page.locator("main code.break-all").last.inner_text() == current["passphrase"]
        assert rotated and matches
        assert page.request.get(f"{BASE_URL}/api/auth/session").json()["authenticated"]
        check_proxy()
        page.reload()
        expect(page.get_by_role("button", name="Reveal")).to_be_visible()
        page.get_by_role("button", name="Reveal").click()
        matches = page.locator("main code.break-all").last.inner_text() == current["passphrase"]
        assert matches

    def test_rotation_error_preserves_session_until_expiry(self, page):
        self.open_page(page)
        action = "**/api/admin/integration/rotate-passphrase"
        page.route(action, lambda route: route.fulfill(status=500, json={"detail": "Save failed"}))
        assert self.rotate(page) == 500
        assert page.request.get(f"{BASE_URL}/api/auth/session").json()["authenticated"]
        expect(page.get_by_text("Save failed", exact=True)).to_be_visible()
        expect(page).to_have_url(f"{BASE_URL}/admin/integration")

        page.unroute(action)
        page.context.clear_cookies()
        assert self.rotate(page) == 401
        expect(page).to_have_url(f"{BASE_URL}/login")

    @pytest.mark.parametrize("theme", ["light", "dark"])
    def test_readable_content(self, page, theme):
        page.add_init_script(f"localStorage.setItem('theme', '{theme}')")
        self.open_page(page)
        page.locator("main summary").click()
        # Canvas resolves Tailwind's native OKLCH colors into sRGB, including alpha.
        failures = page.locator("main").evaluate("""main => {
            const c = document.createElement('canvas').getContext('2d', {willReadFrequently: true});
            function luminance() {
                const [r,g,b] = Array.from(c.getImageData(0,0,1,1).data, n => {
                    const v = n/255;
                    return v <= .04045 ? v/12.92 : ((v+.055)/1.055)**2.4;
                });
                return .2126*r + .7152*g + .0722*b;
            }
            function paint(color) { c.fillStyle = color; c.fillRect(0,0,1,1); }
            const failures = [];
            for (const el of main.querySelectorAll('*')) {
                const hasText = Array.from(el.childNodes).some(
                    n => n.nodeType === 3 && n.textContent.trim());
                if (!hasText || !el.getClientRects().length || el.closest(':disabled')) continue;
                const layers = [];
                for (let n = el; n; n = n.parentElement) {
                    layers.unshift(getComputedStyle(n).backgroundColor);
                }
                paint('white'); layers.forEach(paint);
                const bg = luminance();
                paint(getComputedStyle(el).color);
                const fg = luminance();
                const ratio = (Math.max(fg,bg)+.05)/(Math.min(fg,bg)+.05);
                if (ratio < 4.5) failures.push([el.tagName, ratio.toFixed(2)]);
            }
            return failures;
        }""")
        assert failures == []


# ── Existing services sanity checks ──────────────────────────────────────────


# These checks exercise routing on the shared deployment.
@pytest.mark.shared_deployment
class TestExistingServices:
    def test_retired_numbered_gateway_url(self, page: Page):
        from urllib.parse import urlsplit

        origin = urlsplit(BASE_URL)
        for path in ("/llm-proxy2", "/llm-proxy2/health"):
            response = page.request.get(f"{origin.scheme}://{origin.netloc}{path}", max_redirects=0)
            assert response.status == 410

    def test_legacy_inference_prefix_uses_gateway_auth(self, page: Page):
        from urllib.parse import urlsplit

        origin = urlsplit(BASE_URL)
        for prefix in ("/llm-proxy", "/llm-proxy2"):
            response = page.request.post(
                f"{origin.scheme}://{origin.netloc}{prefix}/v1/chat/completions",
                data={},
                max_redirects=0,
            )
            assert response.status == 401

    def test_coordinator_hub_reachable(self, page: Page):
        """Coordinator hub still accessible."""
        resp = page.request.get(
            "https://www.voipguru.org/claudeCoordinator/",
            max_redirects=5,
        )
        # 200 (login page) or 302 — either means it's up
        assert resp.status in (200, 302, 401)

    def test_paperless_reachable(self, page: Page):
        """Paperless-web still accessible."""
        resp = page.request.get(
            "https://www.voipguru.org/paperless/",
            max_redirects=5,
        )
        assert resp.status in (200, 302, 301)


# ── llm-proxy2 API checks ─────────────────────────────────────────────────────


class TestLLMProxy2API:
    def test_health_endpoint(self, page: Page):
        resp = page.request.get(f"{BASE_URL}/health")
        assert resp.status == 200
        data = resp.json()
        # v5.22.42 — was ``startswith("2.")``. The project has been on 3.x, 4.x
        # and now 5.22.x since this was written, so it had been failing against
        # the live deployment too — nobody saw it because this file had never
        # run in CI. Assert the shape, not a frozen major.
        assert re.match(r"^\d+\.\d+", data["version"]), data["version"]
        assert int(data["version"].split(".")[0]) >= 5, f"version went backwards: {data['version']}"
        assert set(data) == {"status", "version", "totalProviders", "healthyProviders"}
        assert page.request.get(f"{BASE_URL}/cluster/health").status == 401

    def test_health_no_auth_required(self, page: Page):
        """Health must be public (cluster peers call it without auth)."""
        resp = page.request.get(f"{BASE_URL}/health")
        assert resp.status == 200

    def test_api_requires_auth(self, page: Page):
        """Protected API endpoints return 401 without auth."""
        resp = page.request.get(f"{BASE_URL}/api/providers")
        assert resp.status == 401

    def test_login_api(self, page: Page):
        import json

        resp = page.request.post(
            f"{BASE_URL}/api/auth/login",
            data=json.dumps({"username": ADMIN_USER, "password": ADMIN_PASS}),
            headers={"Content-Type": "application/json"},
        )
        assert resp.status == 200
        data = resp.json()
        assert data["username"] == ADMIN_USER
        assert data["role"] == "admin"

    def test_wrong_password_rejected(self, page: Page):
        resp = page.request.post(
            f"{BASE_URL}/api/auth/login",
            data={"username": ADMIN_USER, "password": "wrongpassword"},
        )
        assert resp.status == 401


# ── llm-proxy2 UI tests ───────────────────────────────────────────────────────


def _delete_test_key(admin_session, name):
    response = admin_session.get(f"{BASE_URL}/api/keys")
    response.raise_for_status()
    for key in response.json():
        if key["name"] == name:
            admin_session.delete(f"{BASE_URL}/api/keys/{key['id']}").raise_for_status()
            return


class TestLLMProxy2UI:
    def test_root_redirects_to_login(self, page: Page):
        """Unauthenticated root redirects to login."""
        page.goto(BASE_URL + "/")
        expect(page).to_have_url(f"{BASE_URL}/login")

    def test_login_page_renders(self, page: Page):
        page.goto(f"{BASE_URL}/login")
        expect(page.locator("h1")).to_contain_text("llm-proxy")
        expect(page.locator('button[type="submit"]')).to_be_visible()

    def test_login_with_wrong_creds_shows_error(self, page: Page):
        page.goto(f"{BASE_URL}/login")
        page.fill('input[autocomplete="username"]', "admin")
        page.fill('input[autocomplete="current-password"]', "bad")
        page.click('button[type="submit"]')
        # Error message should appear (could say "Invalid credentials", "Login failed", etc.)
        expect(page.locator(".text-red-400, .border-red-800")).to_be_visible(timeout=5_000)

    def test_login_success_reaches_dashboard(self, page: Page):
        login(page)
        assert page.url.startswith(BASE_URL)
        expect(page.locator("h1")).to_contain_text("Dashboard")

    def test_dashboard_distinguishes_missing_status_from_recovery(self, page: Page):
        # Also accept older gateways that omit the availability flag.
        page.route(
            "**/api/monitoring/status-pages",
            lambda route: route.fulfill(
                json={
                    "openai": {"available": False, "degraded": False, "description": ""},
                    "anthropic": {"degraded": False, "description": ""},
                    "google": {"available": True, "degraded": True, "description": "fixture"},
                }
            ),
        )
        login(page)
        for label, status in (
            ("openai", "Unavailable"),
            ("anthropic", "Operational"),
            ("google", "Degraded"),
        ):
            row = page.get_by_text(label, exact=True).locator("..")
            expect(row.get_by_text(status, exact=True)).to_be_visible()

    def test_dashboard_requests_private_diagnostics(self, page: Page):
        with page.expect_response("**/cluster/health") as observed:
            login(page)
        response = observed.value
        assert response.status == 200
        assert "no-store" in response.headers["cache-control"]
        assert "circuitBreakers" in response.json()
        summary = page.request.get(f"{BASE_URL}/health").json()
        assert set(summary) == {"status", "version", "totalProviders", "healthyProviders"}

    @pytest.mark.skipif(
        os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1", reason="Creates a disposable dashboard user"
    )
    def test_private_badge_clears_on_denial_and_account_switch(self, page: Page, admin_session):
        import secrets

        username = f"health-{secrets.token_hex(5)}"
        password = secrets.token_urlsafe(24)
        response = admin_session.post(
            f"{BASE_URL}/api/users", json={"username": username, "password": password}
        )
        assert response.status_code == 200
        user_id = response.json()["id"]
        private_requests = []
        summary = {
            "status": "healthy",
            "version": "fixture",
            "totalProviders": 2,
            "healthyProviders": 1,
        }

        def diagnostics(route):
            private_requests.append(route.request.method)
            if len(private_requests) > 1:
                route.fulfill(status=403, json={"detail": "Denied"})
            else:
                route.fulfill(json={**summary, "circuitBreakers": {"fixture": {"state": "open"}}})

        try:
            page.route("**/cluster/health", diagnostics)
            login(page)
            badge = page.locator("header").get_by_text("Provider tripped", exact=False)
            expect(badge).to_be_visible()
            page.locator('[title="Refresh health"]').click()
            expect(badge).to_be_hidden()
            page.locator('[title="Sign out"]').click()
            expect(page).to_have_url(f"{BASE_URL}/login", timeout=8_000)
            before = len(private_requests)
            page.fill('input[autocomplete="username"]', username)
            page.fill('input[autocomplete="current-password"]', password)
            page.click('button[type="submit"]')
            expect(page.locator("header")).to_contain_text(username)
            expect(page.locator("header")).to_contain_text("providers")
            expect(badge).to_be_hidden()
            assert len(private_requests) == before
        finally:
            admin_session.delete(f"{BASE_URL}/api/users/{user_id}")

    def test_dashboard_stat_cards_visible(self, page: Page):
        login(page)
        # Stat card labels are inside <p> elements with small text
        expect(page.locator("p:has-text('Cost (24h)')").first).to_be_visible()
        expect(page.locator("p:has-text('Requests')").first).to_be_visible()
        expect(page.locator("h1:has-text('Dashboard')")).to_be_visible()

    @pytest.mark.skipif(
        os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1", reason="Synthetic dashboard metrics only"
    )
    def test_dashboard_weights_requests_and_labels_the_window(self, page: Page):
        summaries = [
            {"provider_id": "busy", "requests": 99, "avg_latency_ms": 100, "total_cost_usd": 0.5},
            {"provider_id": "quiet", "requests": 1, "avg_latency_ms": 900, "total_cost_usd": 0.5},
            {
                "provider_id": "missing",
                "requests": 15,
                "avg_latency_ms": 0,
                "latency_samples": 0,
                "total_cost_usd": 0,
            },
        ]
        page.route(
            re.compile(r"/api/monitoring/metrics\?hours=24$"),
            lambda route: route.fulfill(
                json={"providers": summaries, "hours": 24, "circuit_breakers": {}}
            ),
        )
        login(page)
        latency = page.get_by_text("Avg Latency", exact=True)
        expect(latency.locator("xpath=following-sibling::p[1]")).to_have_text("108ms")
        cost = page.get_by_text("Cost (24h)", exact=True)
        expect(cost.locator("xpath=following-sibling::p[1]")).to_have_text("$1.000")

    def test_sidebar_navigation_links(self, page: Page):
        login(page)
        sidebar = page.locator("aside")
        expect(sidebar.locator("text=Dashboard").first).to_be_visible()
        expect(sidebar.locator("text=Providers").first).to_be_visible()
        expect(sidebar.locator("text=API Keys")).to_be_visible()
        expect(sidebar.locator("text=Users")).to_be_visible()
        expect(sidebar.locator("text=Metrics")).to_be_visible()
        expect(sidebar.locator("text=Activity")).to_be_visible()
        expect(sidebar.locator("text=Settings")).to_be_visible()

    def test_navigate_to_providers_page(self, page: Page):
        login(page)
        page.click("text=Providers")
        expect(page).to_have_url(f"{BASE_URL}/providers")
        expect(page.locator("h1")).to_contain_text("Providers")
        expect(page.locator("text=Add Provider")).to_be_visible()

    def test_half_open_grok_shows_recovery(self, page: Page):
        login(page)
        item = {
            "provider_id": "fixture",
            "name": "Browser fixture",
            "provider_type": "grok-web",
            "reason": "unreachable",
            "breaker_state": "half-open",
            "retry_in_sec": None,
        }
        page.route(
            "**/api/provider-attention",
            lambda route: route.fulfill(json={"items": [item], "scope": "this-node"}),
        )
        page.goto(f"{BASE_URL}/providers")
        expect(page.get_by_text("Checking recovery", exact=True)).to_be_visible()
        expect(page.get_by_text("Unreachable", exact=True)).to_have_count(0)
        expect(page.get_by_text("Upstream not responding", exact=False)).to_have_count(0)
        expect(page.get_by_text("reachable peers", exact=False)).to_be_visible()

    def test_navigate_to_api_keys_page(self, page: Page):
        login(page)
        page.click("text=API Keys")
        expect(page).to_have_url(f"{BASE_URL}/keys")
        expect(page.locator("h1")).to_contain_text("API Keys")
        expect(page.locator("text=Create Key")).to_be_visible()

    def test_navigate_to_users_page(self, page: Page):
        login(page)
        page.locator("aside").locator("text=Users").click()
        expect(page).to_have_url(f"{BASE_URL}/users")
        expect(page.locator("h1")).to_contain_text("Users")
        expect(page.locator("td:has-text('admin'), p:has-text('admin')").first).to_be_visible()

    def test_navigate_to_activity_page(self, page: Page):
        login(page)
        page.click("text=Activity")
        expect(page).to_have_url(f"{BASE_URL}/activity")
        expect(page.locator("h1")).to_contain_text("Activity Log")

    def test_navigate_to_metrics_page(self, page: Page):
        login(page)
        page.click("text=Metrics")
        expect(page).to_have_url(f"{BASE_URL}/metrics")
        expect(page.locator("h1")).to_contain_text("Metrics")

    def test_navigate_to_routing_page(self, page: Page):
        login(page)
        page.locator("aside").locator("a[href*='/routing']").click()
        expect(page).to_have_url(f"{BASE_URL}/routing")
        expect(page.locator("text=LMRH").first).to_be_visible()

    def test_navigate_to_settings_page(self, page: Page):
        login(page)
        page.click("text=Settings")
        expect(page).to_have_url(f"{BASE_URL}/settings")
        expect(page.locator("h1")).to_contain_text("Settings")

    def test_theme_toggle_works(self, page: Page):
        login(page)
        _html = page.locator("html")
        # Toggle dark/light
        page.locator('[title*="mode"]').click()
        time.sleep(0.3)
        # Toggle back
        page.locator('[title*="mode"]').click()

    def test_sidebar_collapse(self, page: Page):
        login(page)
        # Find the collapse button (ChevronLeft icon at sidebar bottom)
        collapse_btn = page.locator("aside button").last
        collapse_btn.click()
        time.sleep(0.3)
        # Sidebar should now be narrow (w-14)
        aside = page.locator("aside")
        assert "w-14" in (aside.get_attribute("class") or "")

    def test_create_provider_modal_opens(self, page: Page):
        login(page)
        page.goto(f"{BASE_URL}/providers")
        page.click("text=Add Provider")
        # Modal should appear
        expect(page.locator("text=Add Provider").nth(1)).to_be_visible(timeout=3_000)
        expect(
            page.locator('input[placeholder*="Name"]', has_text="").or_(
                page.locator('label:has-text("Name") + input')
            )
        ).to_be_visible()
        # Close modal
        page.keyboard.press("Escape")

    def test_create_api_key_flow(self, page: Page, admin_session):
        # v3.1.x: unique name per run + try/finally cleanup. The previous
        # version hardcoded "test-playwright-key" and never deleted it,
        # leaving one tombstoned row per CI run. Across 7-day cluster-sync
        # tombstone retention this can accumulate enough rows to slow
        # apply_sync (root cause of the 2026-05-07 sync-latency incident).
        key_name = f"test-playwright-{uuid.uuid4().hex[:8]}"
        login(page)
        try:
            page.goto(f"{BASE_URL}/keys")
            page.click("text=Create Key")
            page.fill('input[placeholder*="production"]', key_name)
            page.locator('.fixed.inset-0 button:has-text("Create Key")').click()
            # Avoid dumping a DOM snapshot of the newly generated key on failure.
            page.get_by_text("Your New API Key", exact=True).wait_for(timeout=8_000)
            page.get_by_text("Copy it to a secure location now.").wait_for()
            page.get_by_text("Administrators can reveal a saved copy when available.").wait_for()
            page.get_by_role("button", name="I've saved the key — Done").click()
            page.get_by_text("Your New API Key", exact=True).wait_for(state="detached")
            page.get_by_role("checkbox", name=f"Select {key_name}", exact=True).wait_for()
        finally:
            _delete_test_key(admin_session, key_name)

    def test_logout_redirects_to_login(self, page: Page):
        login(page)
        page.locator('[title="Sign out"]').click()
        expect(page).to_have_url(f"{BASE_URL}/login", timeout=8_000)

    def test_topbar_health_badge_visible(self, page: Page):
        login(page)
        # TopBar shows health status badge (providers count or Connecting…)
        header = page.locator("header")
        expect(header).to_be_visible()
        # Badge text is either "X/Y providers" or "Connecting…"
        expect(
            header.locator("text=providers").or_(header.locator("text=Connecting"))
        ).to_be_visible(timeout=8_000)

    def test_navigate_to_cluster_page(self, page: Page):
        login(page)
        page.click("text=Cluster")
        expect(page).to_have_url(f"{BASE_URL}/cluster")
        expect(page.locator("h1")).to_contain_text("Cluster")

    def test_cluster_page_shows_circuit_breakers(self, page: Page):
        login(page)
        page.goto(f"{BASE_URL}/cluster")
        # "Provider Circuit Breakers" card heading is unique to this page
        expect(page.get_by_text("Provider Circuit Breakers")).to_be_visible(timeout=8_000)
        # Wait for breakers to load (spinner disappears)
        page.wait_for_function(
            "() => document.querySelector('.animate-spin') === null",
            timeout=10_000,
        )
        # At least one circuit breaker badge or empty state should be visible
        page.wait_for_function(
            (
                "() => document.querySelector('.divi"
                "de-y') !== null || "
                "document.body.innerText.includes('N"
                "o providers')"
            ),
            timeout=8_000,
        )

    def test_cluster_page_force_online_button(self, page: Page):
        """Force Online button visible on circuit breakers."""
        login(page)
        page.goto(f"{BASE_URL}/cluster")
        page.wait_for_function(
            "() => document.querySelector('.animate-spin') === null",
            timeout=10_000,
        )
        # If providers exist, Force Online/Trip buttons should be visible
        force_online = page.locator("text=Force Online").first
        if force_online.is_visible():
            # Verify Force Trip button also exists
            expect(page.locator("text=Force Trip").first).to_be_visible()


# ── Provider Action Tests ─────────────────────────────────────────────────────


class TestProviderActions:
    def test_provider_test_button_shows_result(self, page: Page):
        """Test button on a provider returns OK or Error badge."""
        login(page)
        page.goto(f"{BASE_URL}/providers")
        # Expand the first provider card
        first_card = page.locator("div.cursor-pointer").first
        first_card.click()
        page.wait_for_timeout(500)
        # Click the Test button
        test_btn = page.locator("button:has-text('Test')").first
        expect(test_btn).to_be_visible(timeout=5_000)
        test_btn.click()
        # Wait for test to complete (button re-enables)
        page.wait_for_timeout(2_000)
        page.wait_for_function(
            (
                "() => !Array.from(document.querySel"
                "ectorAll('button')).some(b => "
                "b.disabled && "
                "b.textContent.includes('Test'))"
            ),
            timeout=30_000,
        )
        # Result badge in the card header. The actual copy is
        # "Test OK" / "Test failed" (see ProvidersPage.tsx).
        result_badge = page.locator("span:has-text('Test OK'), span:has-text('Test failed')").first
        expect(result_badge).to_be_visible(timeout=5_000)

    def test_scan_models_button_shows_toast(self, page: Page):
        """Scan Models button completes and shows a toast."""
        login(page)
        page.goto(f"{BASE_URL}/providers")
        # Expand the first provider card
        first_card = page.locator("div.cursor-pointer").first
        first_card.click()
        page.wait_for_timeout(500)
        # Click Scan Models
        scan_btn = page.locator("button:has-text('Scan Models')").first
        expect(scan_btn).to_be_visible(timeout=5_000)
        scan_btn.click()
        # Wait for toast in the fixed bottom-right toast container
        toast_container = page.locator(".fixed.bottom-4.right-4")
        expect(toast_container).to_be_visible(timeout=30_000)

    def test_provider_logs_button_navigates(self, page: Page):
        """Logs button on a provider navigates to activity page filtered by provider."""
        login(page)
        page.goto(f"{BASE_URL}/providers")
        first_card = page.locator("div.cursor-pointer").first
        first_card.click()
        page.wait_for_timeout(500)
        logs_btn = page.locator("button:has-text('Logs')").first
        expect(logs_btn).to_be_visible(timeout=5_000)
        logs_btn.click()
        page.wait_for_url(f"{BASE_URL}/activity**", timeout=8_000)
        # URL should have ?provider= query param
        assert "provider=" in page.url

    def test_activity_page_provider_filter(self, page: Page):
        """Activity page ?provider= filter shows filter label and clear button."""
        login(page)
        page.goto(f"{BASE_URL}/activity?provider=testprovider123")
        marker = page.get_by_text("testprovider123", exact=True)
        expect(marker).to_be_visible(timeout=8_000)
        page.get_by_role("button", name="Clear all", exact=True).click()
        page.wait_for_url(f"{BASE_URL}/activity", timeout=5_000)
        expect(marker).to_have_count(0)


# ── User Management Tests ─────────────────────────────────────────────────────


class TestUserManagement:
    @pytest.mark.skipif(
        os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1", reason="Synthetic peer outage only"
    )
    def test_pending_user_change_warning(self, page: Page):
        login(page)
        target = {"id": "fixture", "username": "test-peer", "role": "admin"}
        page.route("**/api/users", lambda route: route.fulfill(json=[target]))
        page.route(
            "**/api/users/fixture",
            lambda route: route.fulfill(
                json={**target, "role": "user", "pending_user_sync_peers": 1}
            ),
        )
        page.goto(f"{BASE_URL}/users")
        page.get_by_role("button", name="Edit test-peer").click()
        page.locator(".fixed.inset-0 select").select_option("user")
        page.get_by_role("button", name="Save Changes").click()
        alert = page.get_by_role("alert").filter(has_text="Account change saved locally")
        expect(alert).to_contain_text("1 peer did not confirm")
        expect(alert).to_contain_text("Old sessions may still work")
        expect(page.get_by_text("User updated", exact=True)).to_have_count(0)
        alert.get_by_role("button", name="Dismiss").click()
        expect(alert).to_have_count(0)

    def test_create_and_delete_user(self, page: Page):
        """Create a new user then delete it."""
        import time as _time

        unique_name = f"pw-test-{int(_time.time()) % 100000}"
        login(page)
        page.goto(f"{BASE_URL}/users")
        # Click Add User
        page.click("text=Add User")
        page.wait_for_timeout(500)
        # Wait for modal — form has a label "Username" then an input
        expect(page.locator("text=Add User").nth(1)).to_be_visible(timeout=5_000)
        # Fill username and password
        page.locator(".fixed.inset-0 input").first.fill(unique_name)
        page.locator('.fixed.inset-0 input[type="password"]').fill("TestPass!123")
        # Submit
        page.locator('.fixed.inset-0 button:has-text("Create")').click()
        # Wait for user to appear in list (modal closes on success)
        expect(page.locator(f"text={unique_name}")).to_be_visible(timeout=10_000)
        # Delete it — find the row containing the username
        user_row = page.locator(f".px-5.py-4:has-text('{unique_name}')").first
        # The delete button has the red danger style (Trash2 icon)
        user_row.locator(
            "button[class*='bg-red'], button[class*='danger'], button:last-child"
        ).last.click()
        # Confirm deletion via ConfirmDialog
        page.wait_for_timeout(300)
        confirm = page.locator(".fixed.inset-0 button:has-text('Delete')").first
        if confirm.is_visible(timeout=3_000):
            confirm.click()
        # User should be gone
        page.wait_for_timeout(1000)
        expect(page.locator(f"text={unique_name}")).not_to_be_visible(timeout=5_000)


# ── Session & UX Tests ────────────────────────────────────────────────────────


class TestSessionBehavior:
    def test_session_persists_across_page_reload(self, page: Page):
        """Login then reload — user must remain authenticated (no redirect to /login)."""
        login(page)
        page.goto(f"{BASE_URL}/providers")
        page.wait_for_load_state("networkidle")
        page.reload()
        page.wait_for_load_state("networkidle")
        # Must NOT be redirected to login
        assert "/login" not in page.url, f"Redirected to login after reload: {page.url}"
        # Providers heading should be visible
        expect(page.locator("h1:has-text('Providers')")).to_be_visible(timeout=8_000)

    def test_scan_models_shows_model_list(self, page: Page):
        """After scanning models, the model capability list appears in the expanded row."""
        login(page)
        page.goto(f"{BASE_URL}/providers")
        # Expand first provider card
        first_card = page.locator("div.cursor-pointer").first
        first_card.click()
        page.wait_for_timeout(500)
        # Click Scan Models
        scan_btn = page.locator("button:has-text('Scan Models')").first
        expect(scan_btn).to_be_visible(timeout=5_000)
        scan_btn.click()
        # Wait for scan to complete (spinner goes away)
        page.wait_for_function(
            (
                "() => !Array.from(document.querySel"
                "ectorAll('button')).some(b => "
                "b.disabled && "
                "b.textContent.includes('Scan'))"
            ),
            timeout=30_000,
        )
        # Either a model table or the "no models indexed" message should appear
        page.wait_for_function(
            (
                "() => document.body.innerText.inclu"
                "des('models indexed') || "
                "document.body.innerText.includes('N"
                "o models indexed') || "
                "document.body.innerText.includes('m"
                "odel indexed')"
            ),
            timeout=10_000,
        )


# ── API Key Limits UI Tests ───────────────────────────────────────────────────


class TestAPIKeyLimitsUI:
    """Tests for the spending cap and rate-limit edit modal added in the recent sprint."""

    def test_api_keys_table_has_cap_and_rate_limit_columns(self, page: Page):
        login(page)
        page.goto(f"{BASE_URL}/keys")
        page.wait_for_load_state("networkidle")
        body_text = page.locator("body").inner_text()
        assert "Cap" in body_text or "Spending" in body_text, "Expected spending cap column"
        assert "Rate" in body_text or "RPM" in body_text or "Limit" in body_text, (
            "Expected rate limit column"
        )

    @pytest.fixture
    def limits_key(self, admin_session):
        """Edit a dedicated disposable key, independent of row order."""
        if os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1":
            pytest.skip("Limit edits require the ephemeral fixture")
        name = f"test-limits-{uuid.uuid4().hex[:12]}"
        url = f"{BASE_URL}/api/keys"
        created = admin_session.post(url, json={"name": name, "key_type": "standard"})
        created.raise_for_status()
        key_id = created.json()["id"]
        try:
            yield name, key_id
        finally:
            admin_session.delete(f"{url}/{key_id}").raise_for_status()

    def _open_limits(self, page, name):
        login(page)
        page.goto(f"{BASE_URL}/keys")
        row = page.get_by_role("checkbox", name=f"Select {name}", exact=True).locator("..")
        row.get_by_title("Edit limits + compliance policy", exact=True).click()
        modal = page.locator(".fixed.inset-0").filter(has_text=f"Edit — {name}")
        modal.wait_for(timeout=8_000)
        return row, modal

    def test_edit_limits_modal_opens_via_pencil(self, page: Page, limits_key):
        _, modal = self._open_limits(page, limits_key[0])
        modal.get_by_text("Lifetime spending cap in USD").wait_for()
        modal.get_by_text("Rate limit (requests/minute").wait_for()
        modal.get_by_role("button", name="Cancel", exact=True).click()
        modal.wait_for(state="hidden")

    @pytest.mark.parametrize(
        "placeholder,value,display,cap,rpm",
        [("e.g. 10.00", "25", "$25.00", 25, None), ("e.g. 60", "60", "60/min", None, 60)],
        ids=["spending-cap", "rate-limit"],
    )
    def test_edit_limits_persists(
        self, page: Page, admin_session, limits_key, placeholder, value, display, cap, rpm
    ):
        name, key_id = limits_key
        row, modal = self._open_limits(page, name)
        modal.get_by_placeholder(placeholder, exact=True).fill(value)
        modal.get_by_role("button", name="Save", exact=True).click()
        modal.wait_for(state="hidden")
        row.get_by_text(display, exact=True).wait_for()
        response = admin_session.get(f"{BASE_URL}/api/keys")
        response.raise_for_status()
        saved = next(k for k in response.json() if k["id"] == key_id)
        assert saved["spending_cap_usd"] == cap
        assert saved["rate_limit_rpm"] == rpm

    def test_create_key_with_limits_flow(self, page: Page, admin_session):
        """Creation offers a rate limit. The lifetime cap is set in Edit."""
        name = f"test-limits-{uuid.uuid4().hex[:12]}"
        login(page)
        page.goto(f"{BASE_URL}/keys")
        page.click("text=Create Key")
        modal = page.locator(".fixed.inset-0")
        modal.locator('input[placeholder*="production"]').fill(name)
        modal.get_by_role("spinbutton").fill("45")
        try:
            modal.get_by_role("button", name="Create Key", exact=True).click()
            modal.get_by_role("button", name="I've saved the key — Done").click()
            row = page.get_by_role("checkbox", name=f"Select {name}", exact=True).locator("..")
            row.get_by_text("45/min", exact=True).wait_for()
        finally:
            _delete_test_key(admin_session, name)


# ── Provider Capability Edit UI Tests ─────────────────────────────────────────


class TestProviderCapabilityEditUI:
    """Tests for the model capability edit modal (pencil icon per model row)."""

    def _expand_first_provider_and_scan(self, page: Page):
        page.goto(f"{BASE_URL}/providers")
        first_card = page.locator("div.cursor-pointer").first
        first_card.click()
        page.wait_for_timeout(500)
        scan_btn = page.locator("button:has-text('Scan Models')").first
        expect(scan_btn).to_be_visible(timeout=5_000)
        scan_btn.click()
        page.wait_for_function(
            (
                "() => !Array.from(document.querySel"
                "ectorAll('button')).some(b => "
                "b.disabled && "
                "b.textContent.includes('Scan'))"
            ),
            timeout=30_000,
        )
        page.wait_for_timeout(1_000)

    def test_model_table_shows_after_scan(self, page: Page):
        login(page)
        self._expand_first_provider_and_scan(page)
        page.wait_for_function(
            (
                "() => document.body.innerText.inclu"
                "des('indexed') || "
                "document.body.innerText.includes('N"
                "o models')"
            ),
            timeout=10_000,
        )
        # Either a model count or an empty state is visible
        body_text = page.locator("body").inner_text()
        assert "indexed" in body_text or "No models" in body_text

    def test_capability_edit_pencil_opens_modal(self, page: Page):
        """If models are indexed, clicking the pencil icon opens the capability modal."""
        login(page)
        self._expand_first_provider_and_scan(page)

        # Check if any models were found
        body_text = page.locator("body").inner_text()
        if "No models indexed" in body_text:
            pytest.skip("No models indexed — cannot test capability edit")

        # Click first pencil (edit capability) button inside the provider card
        pencil = page.locator(
            "table button[title*='capabilit'], table button svg.lucide-pencil"
        ).first
        if not pencil.is_visible(timeout=3_000):
            # Broader selector: any small pencil button in the model table
            pencil = page.locator("td button").first

        expect(pencil).to_be_visible(timeout=5_000)
        pencil.click()
        page.wait_for_timeout(500)

        # Modal should show capability fields
        expect(page.locator(".fixed.inset-0")).to_be_visible(timeout=5_000)
        modal_text = page.locator(".fixed.inset-0").inner_text()
        assert any(
            kw in modal_text for kw in ("Latency", "Cost tier", "Tasks", "Modalities", "Context")
        ), f"Capability modal content not found. Got: {modal_text[:300]}"

    def test_capability_edit_modal_has_task_checkboxes(self, page: Page):
        login(page)
        self._expand_first_provider_and_scan(page)

        body_text = page.locator("body").inner_text()
        if "No models indexed" in body_text:
            pytest.skip("No models indexed")

        pencil = page.locator("td button").first
        expect(pencil).to_be_visible(timeout=5_000)
        pencil.click()
        page.wait_for_timeout(500)

        modal = page.locator(".fixed.inset-0")
        expect(modal).to_be_visible(timeout=5_000)

        # Task toggle buttons (chat, code, reasoning etc.) should be present
        task_buttons = modal.locator("button").all()
        assert len(task_buttons) > 0, "No task toggle buttons found in capability modal"

    def test_capability_edit_save_closes_modal(self, page: Page):
        """Clicking Save in the capability modal closes it without error."""
        login(page)
        self._expand_first_provider_and_scan(page)

        body_text = page.locator("body").inner_text()
        if "No models indexed" in body_text:
            pytest.skip("No models indexed")

        pencil = page.locator("td button").first
        expect(pencil).to_be_visible(timeout=5_000)
        pencil.click()
        page.wait_for_timeout(500)

        modal = page.locator(".fixed.inset-0")
        expect(modal).to_be_visible(timeout=5_000)

        save_btn = modal.locator("button:has-text('Save')").first
        if save_btn.is_visible(timeout=3_000):
            save_btn.click()
            # Modal should close after save
            page.wait_for_function(
                "() => document.querySelectorAll('.fixed.inset-0').length === 0",
                timeout=8_000,
            )
        else:
            # Cancel if no Save button visible
            page.keyboard.press("Escape")

    def test_capability_edit_cancel_closes_modal(self, page: Page):
        """Pressing Escape or clicking Cancel closes the modal."""
        login(page)
        self._expand_first_provider_and_scan(page)

        body_text = page.locator("body").inner_text()
        if "No models indexed" in body_text:
            pytest.skip("No models indexed")

        pencil = page.locator("td button").first
        expect(pencil).to_be_visible(timeout=5_000)
        pencil.click()
        page.wait_for_timeout(500)

        expect(page.locator(".fixed.inset-0")).to_be_visible(timeout=5_000)
        page.keyboard.press("Escape")
        page.wait_for_function(
            "() => document.querySelectorAll('.fixed.inset-0').length === 0",
            timeout=5_000,
        )


class TestAiriTTS:
    """v4.3 — AIRI text-to-speech: a completed assistant message is read
    aloud via the speaker toggle. Regression cover for BUG-021 (the
    message->speak wiring previously had only a manual live smoke).

    The AIRI chat SSE is stubbed so the test is deterministic and costs no
    LLM call; /api/airi/speak is stubbed to a minimal WAV and its invocation
    is recorded — the assertion is that a completed message triggers it.
    Stub the feature status so the test also runs on a fresh installation."""

    # a valid, empty 16-bit PCM WAV (44-byte header, zero data)
    _WAV = (
        b"RIFF"
        + (36).to_bytes(4, "little")
        + b"WAVE"
        + b"fmt "
        + (16).to_bytes(4, "little")
        + (1).to_bytes(2, "little")
        + (1).to_bytes(2, "little")
        + (22050).to_bytes(4, "little")
        + (44100).to_bytes(4, "little")
        + (2).to_bytes(2, "little")
        + (16).to_bytes(2, "little")
        + b"data"
        + (0).to_bytes(4, "little")
    )

    def test_completed_message_triggers_speak(self, page: Page):
        login(page)

        page.route(
            "**/api/airi/status",
            lambda route: route.fulfill(
                json={"enabled": True, "voice_enabled": False, "tts_enabled": True}
            ),
        )
        canned_sse = (
            'event: conversation\ndata: {"conversation_id":"qa-tts-wiring"}\n\n'
            'event: message\ndata: {"text":"Yes, the supervisor is enabled."}\n\n'
        )
        page.route(
            "**/api/airi/chat",
            lambda route: route.fulfill(
                status=200, content_type="text/event-stream", body=canned_sse
            ),
        )

        page.route(
            "**/api/airi/speak",
            lambda route: route.fulfill(status=200, content_type="audio/wav", body=self._WAV),
        )
        page.goto(f"{BASE_URL}/routing")
        spk = page.get_by_role("button", name=re.compile("spoken replies", re.I))
        spk.click(timeout=8_000)
        expect(spk).to_have_attribute("aria-pressed", "true")
        page.get_by_placeholder(re.compile("Ask AIRI", re.I)).fill("Is the supervisor enabled?")
        with page.expect_request("**/api/airi/speak", timeout=8_000) as spoken:
            page.get_by_role("button", name="Send").first.click()
        assert spoken.value.method == "POST"
        assert spoken.value.post_data_json["text"] == "Yes, the supervisor is enabled."


# ── F2 coverage: BUG-027 Activity Log deep filters ────────────────────────────


class TestActivityLogFilters:
    """BUG-027 part 1 — exercise the Activity Log filter surfaces beyond the
    single `?provider=` URL-param case that was already covered."""

    def test_search_input_accepts_and_triggers_query(self, page: Page):
        login(page)
        page.goto(f"{BASE_URL}/activity")
        # `load` not `networkidle` — Activity Log has continuous polling
        # so networkidle never fires.
        page.wait_for_load_state("load")
        search = page.locator("input[placeholder*='Search messages']")
        expect(search).to_be_visible(timeout=8_000)
        # Record any activity-API request that carries the search term
        # (either in URL params or POST body).
        marker = "zzz_no_match_token_xyz"
        search_requests = []

        def capture(req):
            if "/api/" not in req.url:
                return
            if "activity" not in req.url and "monitoring" not in req.url:
                return
            payload = ""
            try:
                payload = req.post_data or ""
            except Exception:
                pass
            if marker in req.url or marker in payload:
                search_requests.append(req.url)

        page.on("request", capture)
        search.fill(marker)
        # Search is Enter-triggered (or click-triggered via the Search
        # button); typing alone only updates input state. Click the
        # primary "Search" button to be explicit + robust against any
        # focus quirks.
        page.locator("button:has-text('Search')").first.click()
        page.wait_for_timeout(2500)
        assert search.input_value() == marker
        assert search_requests, (
            "submitting the Activity search box should trigger an "
            "activity API request carrying the search term; saw none"
        )

    def test_severity_filter_changes_url_or_view(self, page: Page):
        login(page)
        page.goto(f"{BASE_URL}/activity")
        page.wait_for_load_state("load")
        sev = page.locator("select").first
        expect(sev).to_be_visible(timeout=8_000)
        options = sev.locator("option").all_text_contents()
        assert len(options) >= 2, f"severity select should have options, got {options}"
        sev.select_option(index=1)
        page.wait_for_timeout(800)
        expect(page.locator("text=Clear all")).to_be_visible(timeout=5_000)

    def test_clear_all_filters_resets_state(self, page: Page):
        login(page)
        page.goto(f"{BASE_URL}/activity?provider=ghost123")
        page.wait_for_load_state("load")
        expect(page.locator("text=Clear all")).to_be_visible(timeout=8_000)
        page.click("text=Clear all")
        page.wait_for_function(
            "() => !window.location.search.includes('provider=')",
            timeout=5_000,
        )


# ── F2 coverage: BUG-027 Metrics page render ──────────────────────────────────


class TestMetricsPageRender:
    """BUG-027 part 2 — Metrics page renders without console errors and
    surfaces its primary stat cards. Console-error capture is the same
    pattern used in the v4.3.0 QA pass."""

    def test_metrics_page_renders_with_no_console_errors(self, page: Page):
        errors = []

        def capture(msg):
            if msg.type == "error":
                txt = msg.text
                if "404" in txt or "401" in txt or "Failed to load resource" in txt:
                    return
                errors.append(txt)

        page.on("console", capture)
        login(page)
        page.click("text=Metrics")
        page.wait_for_url(f"{BASE_URL}/metrics", timeout=8_000)
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(1500)
        # Match the same pattern as TestLLMProxy2UI.test_navigate_to_metrics_page
        expect(page.locator("h1").first).to_contain_text("Metrics")
        body = page.locator("body").inner_text()
        assert "Provider performance" in body or "Hit Rate" in body, (
            "Metrics page should render its primary content"
        )
        assert not errors, f"Metrics page produced console errors: {errors}"

    def test_metrics_window_selector_buttons_clickable(self, page: Page):
        login(page)
        page.click("text=Metrics")
        page.wait_for_url(f"{BASE_URL}/metrics", timeout=8_000)
        page.wait_for_load_state("networkidle")
        # MetricsPage renders a row of window pill buttons ("24h", "7d", etc.)
        window_btn = page.locator("button:has-text('24h')").first
        expect(window_btn).to_be_visible(timeout=8_000)
        window_btn.click()
        # Click changed selected window without throwing — implicit assertion


# ── F2 coverage: BUG-027 + BUG-029 — Settings panel save/reload ───────────────


@pytest.mark.skipif(os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1", reason="disposable dashboard only")
def test_administrator_local_email_policy(page: Page):
    """A dedicated password confirmation writes one revision. All policy calls are simulated."""
    import secrets
    from urllib.parse import parse_qs, urlsplit

    assert urlsplit(BASE_URL).hostname in ("127.0.0.1", "localhost")
    policy = {"required": False, "revision": None, "delivery": "standalone"}
    attempts = []
    reconciled = False
    confirmation = secrets.token_urlsafe()

    def handle(route):
        req = route.request
        url = urlsplit(req.url)
        if url.path.endswith("/history"):
            older = parse_qs(url.query).get("before") == ["older+1"]
            change = {
                "revision": "first" if older else "second",
                "actor_id": "sample",
                "actor_username": "Earlier admin" if older else "Recent admin",
                "previous": older,
                "required": not older,
                "changed_at": "2026-01-01T00:00:00Z",
                "origin": "test",
            }
            rows = [change]
            if reconciled and older:
                rows.append({**change, "revision": "other", "actor_username": "Peer admin"})
            return route.fulfill(
                json={"changes": rows, "next_before": None if older else "older+1"}
            )
        if req.method == "GET":
            return route.fulfill(json=policy)
        assert req.method == "PUT"
        body = req.post_data_json
        assert set(body) == {"required", "current_password", "expected_revision"}
        attempts.append(
            (body["required"], body["expected_revision"], body["current_password"] == confirmation)
        )
        if len(attempts) == 1:
            return route.fulfill(status=403, json={"detail": "private-rejection-marker"})
        if len(attempts) == 2:
            policy.update(required=True, revision="second", delivery="unverified")
            return route.fulfill(status=409, json={"detail": "private-conflict-marker"})
        policy.update(required=False, revision="third", delivery="confirmed")
        return route.fulfill(json=policy)

    page.route("**/api/auth/local-email-policy**", handle)
    login(page)
    page.goto(f"{BASE_URL}/settings")
    switch = page.get_by_role("switch", name="Require email for password sign-in")
    password = page.get_by_label("Current local password")
    save = page.get_by_role("button", name="Save sign-in policy")
    expect(switch).to_have_attribute("aria-checked", "false")
    expect(password).to_have_count(0)
    switch.click()
    password.fill(confirmation)
    save.click()
    expect(page.get_by_text("Could not confirm the change.", exact=False)).to_be_visible()
    expect(password).to_have_value("")
    expect(page.get_by_text("private-rejection-marker", exact=False)).to_have_count(0)
    password.fill(confirmation)
    save.click()
    expect(page.get_by_text("Delivery is unverified.", exact=False)).to_be_visible()
    expect(password).to_have_count(0)
    expect(switch).to_have_attribute("aria-checked", "true")
    switch.click()
    password.fill(confirmation)
    save.click()
    expect(page.get_by_text("All peers confirmed this rule.")).to_be_visible()
    expect(password).to_have_count(0)
    assert attempts == [(True, None, True), (True, None, True), (False, "second", True)]
    page.get_by_role("button", name="Show change history").click()
    expect(page.get_by_text("Recent admin")).to_be_visible()
    expect(page.get_by_text("Optional → Required", exact=False)).to_be_visible()
    page.get_by_role("button", name="Load older changes").click()
    expect(page.get_by_text("Earlier admin")).to_be_visible()
    expect(page.get_by_text("Required → Optional", exact=False)).to_be_visible()
    expect(page.get_by_role("button", name="Load older changes")).to_have_count(0)
    expect(page.get_by_text(re.compile("private-(rejection|conflict)-marker"))).to_have_count(0)
    assert page.evaluate(
        """marker => !JSON.stringify([localStorage, sessionStorage]).includes(marker)""",
        confirmation,
    )
    # Full sync can add a concurrent branch without changing the winning revision.
    reconciled = True
    page.get_by_role("button", name="Refresh policy").click()
    expect(page.get_by_role("button", name="Load older changes")).to_be_visible()
    page.get_by_role("button", name="Load older changes").click()
    expect(page.get_by_text("Peer admin")).to_be_visible()
    policy.clear()
    page.get_by_role("button", name="Refresh policy").click()
    expect(page.get_by_text("Sign-in policy unavailable.")).to_be_visible()
    expect(switch).to_have_count(0)
    expect(page.get_by_text("Recent admin")).to_have_count(0)


@pytest.mark.skipif(os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1", reason="disposable dashboard only")
def test_local_email_policy_uncertain_and_superseded_saves(page: Page):
    """Only an explicit status read can resolve a lost save result."""
    import secrets
    from urllib.parse import urlsplit

    assert urlsplit(BASE_URL).hostname in ("127.0.0.1", "localhost")
    policy = {"required": False, "revision": None, "delivery": "confirmed"}
    attempts = []

    def handle(route):
        if route.request.method == "GET":
            return route.fulfill(json=policy)
        body = route.request.post_data_json
        attempts.append((body["required"], body["expected_revision"]))
        if len(attempts) == 1:
            return route.fulfill(status=429, json={"detail": "private-throttle-marker"})
        if len(attempts) == 2:
            policy.update(
                required=True, revision="first", delivery="unverified", recovery_warning=True
            )
            return route.fulfill(status=503, json={"detail": "private-failure-marker"})
        if len(attempts) == 3:
            policy.update(revision="third", delivery="confirmed", recovery_warning=False)
            return route.fulfill(json=policy)
        return route.abort()

    page.route("**/api/auth/local-email-policy", handle)
    login(page)
    page.goto(f"{BASE_URL}/settings")
    switch = page.get_by_role("switch", name="Require email for password sign-in")
    password = page.get_by_label("Current local password")
    save = page.get_by_role("button", name="Save sign-in policy")
    refresh = page.get_by_role("button", name="Refresh policy")
    confirmed = page.get_by_text("All peers confirmed this rule.")
    unknown = page.get_by_text("The save result is unknown.", exact=False)
    warning = page.get_by_text("No administrator on this gateway", exact=False)

    expect(confirmed).to_be_visible()
    switch.click()
    password.fill(secrets.token_urlsafe())
    save.click()
    expect(page.get_by_text("Too many attempts.", exact=False)).to_be_visible()
    expect(password).to_have_value("")
    password.fill(secrets.token_urlsafe())
    save.click()
    expect(unknown).to_be_visible()
    expect(confirmed).to_have_count(0)
    expect(switch).to_have_count(0)
    expect(password).to_have_count(0)
    expect(page.get_by_text("Check your password", exact=False)).to_have_count(0)
    expect(page.get_by_text(re.compile("private-(throttle|failure)-marker"))).to_have_count(0)
    refresh.click()
    expect(warning).to_be_visible()
    expect(page.get_by_text("Delivery is unverified.", exact=False)).to_be_visible()
    switch.click()
    password.fill(secrets.token_urlsafe())
    save.click()
    expect(page.get_by_text("A newer change superseded", exact=False)).to_be_visible()
    expect(page.get_by_text("Sign-in policy saved on this gateway.")).to_have_count(0)
    expect(switch).to_have_attribute("aria-checked", "true")
    expect(warning).to_have_count(0)
    expect(confirmed).to_be_visible()
    switch.click()
    password.fill(secrets.token_urlsafe())
    save.click()
    expect(unknown).to_be_visible()
    expect(confirmed).to_have_count(0)
    refresh.click()
    expect(confirmed).to_be_visible()
    assert attempts == [(True, None), (True, None), (False, "first"), (False, "third")]

    switch.click()
    password.fill(secrets.token_urlsafe())
    page.evaluate("window.dispatchEvent(new Event('offline'))")
    expect(page.get_by_text("Your browser reported going offline.", exact=False)).to_be_visible()
    expect(refresh).to_be_enabled()
    expect(confirmed).to_have_count(0)
    expect(password).to_have_count(0)
    page.evaluate("window.dispatchEvent(new Event('online'))")
    expect(refresh).to_be_enabled()
    expect(switch).to_have_count(0)
    refresh.click()
    expect(confirmed).to_be_visible()
    assert len(attempts) == 4

    # A disconnected request can otherwise keep Refresh disabled until the browser times out.
    page.evaluate("""() => {
        const fetch = window.fetch.bind(window)
        window.fetch = (url, options) => {
            if (!String(url).endsWith('/local-email-policy') || options.method !== 'PUT')
                return fetch(url, options)
            return new Promise((_, reject) => {
                options.signal.addEventListener('abort', () => reject(options.signal.reason))
                setTimeout(() => window.dispatchEvent(new Event('offline')), 0)
            })
        }
    }""")
    switch.click()
    password.fill(secrets.token_urlsafe())
    save.click()
    expect(unknown).to_be_visible()
    expect(confirmed).to_have_count(0)
    expect(refresh).to_be_enabled()
    refresh.click()
    expect(confirmed).to_be_visible()


class TestSettingsPagePersistence:
    """BUG-027 part 3 + BUG-029 — Settings page renders and a representative
    field round-trips through save+reload.

    Targets `circuit_breaker_threshold` (an integer field with no operational
    blast-radius for small changes — saved + reverted in the same test)."""

    def test_settings_renders_main_sections(self, page: Page):
        login(page)
        page.goto(f"{BASE_URL}/settings")
        page.wait_for_load_state("networkidle")
        expect(page.locator("h1:has-text('Settings')")).to_be_visible(timeout=8_000)
        body = page.locator("body").inner_text()
        assert "Circuit Breaker" in body, "Circuit-breaker section should be visible"
        assert "Email" in body, "Email-alerts section should be visible"

    def test_circuit_breaker_threshold_round_trips_through_reload(self, page: Page, admin_session):
        """Edit -> save -> reload -> verify persisted -> restore."""
        # Snapshot original value via API (the safe-restore path)
        r = admin_session.get(f"{BASE_URL}/api/settings")
        assert r.status_code == 200
        original = r.json().get("circuit_breaker_threshold")
        try:
            login(page)
            page.goto(f"{BASE_URL}/settings")
            page.wait_for_load_state("networkidle")
            _field = (
                page.locator("input[type='number']")
                .filter(has=page.locator("xpath=./preceding::label[1]"))
                .first
            )
            # Fallback: target the input whose accessible label contains
            # "Failure threshold". Use the input below that label.
            label = page.get_by_text(re.compile("Failure threshold", re.I)).first
            expect(label).to_be_visible(timeout=8_000)
            target = label.locator("xpath=./following::input[1]")
            expect(target).to_be_visible(timeout=5_000)
            # Pick a delta that isn't the current value
            new_value = (int(original) if original else 5) + 1
            target.fill(str(new_value))
            page.locator("button:has-text('Save Settings')").click()
            # Toast or success — wait for the API to settle
            page.wait_for_timeout(1500)
            # Reload + verify
            page.reload()
            page.wait_for_load_state("networkidle")
            label2 = page.get_by_text(re.compile("Failure threshold", re.I)).first
            target2 = label2.locator("xpath=./following::input[1]")
            assert target2.input_value() == str(new_value), (
                "circuit_breaker_threshold should persist across reload"
            )
        finally:
            # Restore via API regardless of test outcome
            if original is not None:
                admin_session.put(
                    f"{BASE_URL}/api/settings",
                    json={"circuit_breaker_threshold": original},
                )


# ── F2 coverage: BUG-028 — Form validation negative tests ─────────────────────


class TestFormValidationNegatives:
    """BUG-028 — empty / malformed inputs are rejected.

    Note: the Create-Key form's name field is intentionally optional
    (label says "Key Name (optional)"); empty-name acceptance is
    not a bug.

    BUG-041 + BUG-042 (originally surfaced as xfail markers in F2) are
    now fixed at the Pydantic-validator layer; these tests are
    regression guards."""

    def test_create_user_form_rejects_empty_password(self, page: Page, admin_session):
        """Username has HTML5 `required`; the typical UX is that submitting
        empty fields triggers browser validation tooltips and keeps the
        modal open. Verify a user is NOT created via the API as a side
        effect of an empty submit."""
        import uuid

        marker = f"pw-validation-{uuid.uuid4().hex[:8]}"
        # Snapshot user list pre-submit
        r0 = admin_session.get(f"{BASE_URL}/api/users")
        if r0.status_code != 200:
            pytest.skip(f"users API unreachable: {r0.status_code}")
        before = {u.get("username") for u in r0.json()}
        login(page)
        page.goto(f"{BASE_URL}/users")
        page.click("text=Add User")
        page.wait_for_timeout(400)
        # Fill username only; leave password empty (required)
        page.locator(".fixed.inset-0 input").first.fill(marker)
        submit = page.locator(".fixed.inset-0 button:has-text('Create')")
        expect(submit).to_be_visible(timeout=5_000)
        submit.click()
        page.wait_for_timeout(1200)
        # Either the modal stayed open (HTML5 blocked submit), OR closed
        # without persisting the user. Both are acceptable; what we test
        # is that no user named `marker` ended up in the DB.
        r1 = admin_session.get(f"{BASE_URL}/api/users")
        after = {u.get("username") for u in r1.json()}
        new_users = after - before
        assert marker not in new_users, (
            f"add-user form persisted a user with empty password; unexpected new users: {new_users}"
        )
        # Cleanup if any user did get through
        if marker in new_users:
            for u in r1.json():
                if u.get("username") == marker:
                    admin_session.delete(f"{BASE_URL}/api/users/{u['id']}")

    def test_create_api_key_rejects_malformed_rate_limit(self, page: Page, admin_session):
        """Rate-limit field is type='number'. The form should not allow a
        negative value to be persisted. Verify via API that no key with
        a negative rate_limit_rpm ends up created."""
        import uuid

        marker = f"pw-ratelimit-{uuid.uuid4().hex[:8]}"
        login(page)
        page.goto(f"{BASE_URL}/keys")
        page.click("text=Create Key")
        page.wait_for_timeout(400)
        # Fill name + bad rate limit
        name_input = page.locator("input[placeholder*='production']").first
        expect(name_input).to_be_visible(timeout=5_000)
        name_input.fill(marker)
        # The second number input is the rate limit (first is none on this form
        # since there's no rate-limit field above it — the modal has 1 number input)
        rate_input = page.locator(".fixed.inset-0 input[type='number']").first
        rate_input.fill("-5")
        submit = page.locator(".fixed.inset-0 button:has-text('Create Key')")
        submit.click()
        page.wait_for_timeout(1500)
        # Read back keys; the new one (if created) must NOT have rate_limit_rpm<0
        r = admin_session.get(f"{BASE_URL}/api/keys")
        assert r.status_code == 200
        keys = r.json()
        bad = [k for k in keys if k.get("name") == marker and (k.get("rate_limit_rpm") or 0) < 0]
        try:
            assert not bad, f"API-key form persisted a negative rate_limit_rpm: {bad}"
        finally:
            # Cleanup: delete any key with our marker name
            for k in keys:
                if k.get("name") == marker:
                    admin_session.delete(f"{BASE_URL}/api/keys/{k['id']}")


# ── F2 coverage: BUG-029 — Persistence + reload extras ────────────────────────


class TestProviderPersistence:
    """BUG-029 — non-AIRI persistence example. The existing
    TestSessionBehavior covers only session reload; this one covers a
    durable artifact (a freshly created provider) surviving a reload."""

    def test_created_provider_survives_reload(self, page: Page, admin_session):
        """Create a stub provider via API, confirm it appears on the page,
        reload, confirm still there, then delete via API (cleanup)."""
        import uuid

        name = f"pw-persist-{uuid.uuid4().hex[:8]}"
        # Create via API to keep the test fast + deterministic
        r = admin_session.post(
            f"{BASE_URL}/api/providers",
            json={
                "name": name,
                "provider_type": "litellm",
                "base_url": "http://example.invalid/",
                "api_key": "stub",
                "priority": 999,
                "enabled": False,
            },
        )
        assert r.status_code in (200, 201), f"create failed: {r.status_code} {r.text}"
        pid = r.json().get("id")
        try:
            login(page)
            page.goto(f"{BASE_URL}/providers")
            page.wait_for_load_state("networkidle")
            expect(page.locator(f"text={name}")).to_be_visible(timeout=10_000)
            page.reload()
            page.wait_for_load_state("networkidle")
            expect(page.locator(f"text={name}")).to_be_visible(timeout=10_000)
        finally:
            if pid:
                admin_session.delete(f"{BASE_URL}/api/providers/{pid}")


# ── F2 coverage: BUG-030 — Cache header live ──────────────────────────────────


class TestCacheHeaderLive:
    """BUG-030 — the cache layer's X-Cache-Status header is set on every
    response. The only reliable live signal is the header itself; whether
    the value is `miss` / `hit` / `bypass` depends on live cache config.
    The test confirms the header is wired up and that on a duplicate
    request the value does NOT regress in a way that would indicate the
    cache layer was bypassed entirely (i.e. header absent on the second
    call)."""

    def test_cache_status_header_present(self, admin_session, request):
        """Check both responses over the same client session."""
        if os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1":
            self._check_configured_cache(admin_session)
            return

        # A default key bypasses the cache. No Redis, embedding service or
        # live provider is required. Exercise the duplicate without a retry.
        mock = request.getfixturevalue("mock_ctl")
        headers = request.getfixturevalue("llm_headers")
        payload = {
            "model": "claude-haiku-4-5",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "cache header fixture"}],
        }
        for text in ("first", "second"):
            mock.queue(type="text", content=text)
            response = admin_session.post(
                f"{BASE_URL}/v1/messages", json=payload, headers=headers, timeout=30
            )
            assert response.status_code == 200
            assert response.headers["X-Cache-Status"] == "bypass"
            assert response.json()["content"][0]["text"] == text
        assert len(mock.received()) == 2

    def _check_configured_cache(self, admin_session):
        # Use a dedicated key so the spending-cap counter is clean
        import uuid

        keyname = f"pw-cache-{uuid.uuid4().hex[:8]}"
        kr = admin_session.post(
            f"{BASE_URL}/api/keys",
            json={"name": keyname, "key_type": "standard"},
        )
        if kr.status_code not in (200, 201):
            pytest.skip(f"could not create test API key: {kr.status_code}")
        # API returns the raw secret only on creation, under `raw_key`
        # (see tests/conftest.py's test_api_key fixture).
        key = kr.json().get("raw_key")
        key_id = kr.json().get("id")
        try:
            if not key:
                pytest.skip("API-key creation did not return a usable secret")
            payload = {
                "model": "claude-haiku-4-5",
                "max_tokens": 32,
                "messages": [{"role": "user", "content": "ping pw cache test"}],
            }
            headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
            # First call
            r1 = admin_session.post(
                f"{BASE_URL}/v1/messages",
                json=payload,
                headers=headers,
                timeout=60,
            )
            if r1.status_code != 200:
                pytest.skip(
                    f"upstream provider returned {r1.status_code}; cache test "
                    "needs at least one successful request to evaluate"
                )
            assert "X-Cache-Status" in r1.headers, (
                "X-Cache-Status header missing on first request — cache layer "
                "is not wired into the response pipeline"
            )

            # Second identical call — header must still be present (independent
            # of hit/miss outcome, since live cache TTL/config may vary).
            #
            # v5.22.42 — retried once on a transport fault. CI attempt 4 failed
            # here with ConnectionResetError(104) on this second call, after the
            # first had returned 200 and the header assertion had passed. Not
            # reproducible locally: three identical calls return 200 with
            # X-Cache-Status='bypass' and the server logs nothing. A reset is a
            # transport fault rather than an assertion failure, so one retry
            # distinguishes a transient from a real one — if it resets twice,
            # this fails with the original error rather than being swallowed.
            def _second_call():
                return admin_session.post(
                    f"{BASE_URL}/v1/messages",
                    json=payload,
                    headers=headers,
                    timeout=60,
                )

            try:
                r2 = _second_call()
            except requests.exceptions.ConnectionError:
                time.sleep(1.0)
                r2 = _second_call()  # a second reset raises and fails the test

            assert r2.status_code == 200
            assert "X-Cache-Status" in r2.headers, (
                "X-Cache-Status header missing on duplicate request — cache "
                "decision short-circuited out of the response path"
            )
        finally:
            if key_id:
                admin_session.delete(f"{BASE_URL}/api/keys/{key_id}")


# ── F2 deferred: BUG-031 — notifications dispatch ─────────────────────────────
# AIRI rule-fire email path (app/airi/notify.py) requires either a stubbed
# SMTP destination at the server side or a test-mode flag in the notifier
# that suppresses the real send. Either approach needs a code-side change
# before a live integration test can be added safely without spamming the
# operator's inbox. Marked OPEN against BUG-031; live test deferred until
# the notifier gains a `dry_run` / test-mode parameter that returns the
# rendered email body without sending. The unit test suite covers
# rendering + recipient-filter logic today.

# ── F2 coverage: BUG-032 — Mobile / responsive sweep ──────────────────────────


class TestResponsiveLayout:
    """BUG-032 — render the main pages at mobile + tablet widths; verify
    the heading is on screen and the page doesn't horizontally overflow.

    `document.documentElement.scrollWidth > clientWidth` is the canonical
    "page is wider than viewport" check (horizontal scrollbar present)."""

    VIEWPORTS = [
        ("mobile", 375, 812),
        ("tablet", 768, 1024),
    ]
    PAGES = [
        ("/providers", "Providers"),
        ("/keys", "API Keys"),
        ("/users", "Users"),
        ("/activity", "Activity Log"),
        ("/metrics", "Metrics"),
        ("/settings", "Settings"),
    ]

    @pytest.mark.parametrize("vp_name,width,height", VIEWPORTS)
    @pytest.mark.parametrize("path,heading", PAGES)
    def test_no_horizontal_overflow(self, browser, vp_name, width, height, path, heading):
        ctx = browser.new_context(viewport={"width": width, "height": height})
        pg = ctx.new_page()
        try:
            login(pg)
            # Direct goto works at both viewports; sidebar clicking fails
            # at mobile width because the sidebar is hidden off-canvas.
            pg.goto(f"{BASE_URL}{path}")
            pg.wait_for_load_state("load")
            # Wait for ANY meaningful content (page rendered past splash).
            # `aside` works on most pages but /metrics sometimes does not
            # surface it on direct load — body text length is the
            # most-resilient cross-page "rendered" signal.
            pg.wait_for_function(
                "() => document.body && document.body.innerText.length > 80",
                timeout=15_000,
            )
            pg.wait_for_timeout(1000)
            # No body-level horizontal overflow (tables may scroll
            # internally but the document shouldn't).
            overflow = pg.evaluate(
                "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
            )
            assert overflow <= 4, (
                f"{path} at {vp_name} ({width}x{height}) overflows by {overflow}px horizontally"
            )
        finally:
            ctx.close()


@pytest.mark.skipif(
    os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1",
    reason="Preflight checks use a disposable gateway",
)
class TestComplianceReadiness:
    def open_page(self, page):
        from urllib.parse import urlsplit

        assert urlsplit(BASE_URL).hostname in ("127.0.0.1", "localhost")
        login(page)
        page.goto(f"{BASE_URL}/admin/compliance")
        page.get_by_role("button", name="Cluster preflight").click()

    def test_standalone_explains_missing_activity(self, page):
        self.open_page(page)
        expect(page.get_by_text("Single node", exact=True)).to_be_visible()
        expect(page.get_by_text("Unavailable", exact=True)).to_have_count(3)
        expect(page.get_by_text("READY", exact=True)).to_have_count(0)

    def test_legacy_counts_and_failed_refresh_are_not_readiness(self, page):
        target = "**/api/admin/cluster/compliance-ready?view=dashboard-v2"
        legacy = {
            "ready_for_policy_change": True,
            "current_compliance_state_consistent": True,
            "cluster_size": 2,
            "quorum_size": 1,
            "cluster_enabled": True,
            "active_requests_cluster_wide": 0,
            "active_streams_cluster_wide": 0,
            "oldest_active_request_started_at": None,
            "peers": [{"name": "example", "healthy": True, "current_state_hash": None}],
        }
        page.route(target, lambda route: route.fulfill(json=legacy))
        self.open_page(page)
        expect(page.get_by_text("Policy unverified", exact=True)).to_be_visible()
        expect(page.get_by_text("Unavailable", exact=True)).to_have_count(3)
        expect(page.get_by_role("row").filter(has_text="example")).to_contain_text("Healthy")
        expect(page.get_by_text("READY", exact=True)).to_have_count(0)
        page.unroute(target)
        page.route(target, lambda route: route.fulfill(status=503, json={}))
        page.get_by_role("button", name="Cluster preflight").click()
        expect(page.get_by_text("Could not load cluster readiness.")).to_be_visible()
        expect(page.get_by_text("Policy unverified", exact=True)).to_have_count(0)


@pytest.mark.skipif(
    os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1",
    reason="Policy history tests need the disposable dashboard",
)
class TestPolicyHistory:
    def open_page(self, page):
        from urllib.parse import urlsplit

        assert urlsplit(BASE_URL).hostname in ("127.0.0.1", "localhost")
        login(page)
        page.route(
            "**/api/keys",
            lambda route: route.fulfill(
                json=[{"name": "Training", "id": "one"}, {"name": "Reporting", "id": "two"}]
            ),
        )

    def test_history_matches_server_fields_and_ignores_unrelated_rows(self, page):
        self.open_page(page)
        first = {
            "policy_change_id": "edit1",
            "scope": "per_key",
            "target_id": "one",
            "changed_at": "2026-01-01T00:00:00Z",
            "changed_by_user_id": "actor-01",
            "reason": "Enable reporting",
            "before_state": {"blocked_companies": [], "allowed_paths": None},
            "after_state": {"blocked_companies": ["fixture-value"], "allowed_paths": None},
        }
        rows = [
            first,
            {**first, "policy_change_id": "edit2", "scope": "api_key", "reason": "Update tools"},
            {
                **first,
                "policy_change_id": "edit3",
                "scope": "per_provider",
                "reason": "Update provider",
            },
            {**first, "policy_change_id": "edit4", "target_id": "two", "reason": "Other key"},
            {
                **first,
                "policy_change_id": "edit5",
                "scope": "system",
                "target_id": None,
                "reason": "System edit",
            },
        ]
        # An older gateway ignores the selected key. Its response must not
        # make a change to another resource look like a key edit.
        page.route(
            "**/api/admin/compliance-policy-changes?*",
            lambda route: route.fulfill(json={"changes": rows}),
        )
        page.goto(f"{BASE_URL}/admin/compliance")
        row = page.get_by_role("row").filter(has_text="Enable reporting")
        expect(row).to_contain_text("Training")
        expect(row).to_contain_text("Blocked companies")
        expect(row).to_contain_text("actor-01")
        expect(row).to_contain_text("No verification recorded")
        expect(row).not_to_contain_text("Allowed paths")
        expect(row).not_to_contain_text("fixture-value")
        expect(page.get_by_role("row").filter(has_text="System edit")).to_contain_text("System")
        expect(page.get_by_role("row").filter(has_text="Update provider")).to_contain_text(
            "Provider"
        )
        page.locator("#filter-key").select_option("one")
        expect(page.get_by_text("Other key", exact=True)).to_have_count(0)
        expect(page.get_by_text("Update provider", exact=True)).to_have_count(0)
        expect(page.get_by_text("System edit", exact=True)).to_have_count(0)
        expect(page.get_by_text("Update tools", exact=True)).to_be_visible()
        expect(row).to_be_visible()

    def test_history_distinguishes_local_from_unverified_peer_delivery(self, page):
        self.open_page(page)
        cases = [
            ("local_only", "Local record only"),
            ("local-only", "Local record only"),
            ("unverified", "Peer delivery unverified"),
            ("fully-acked", "No verification recorded"),
            ("future-status", "No verification recorded"),
            (None, "No verification recorded"),
        ]
        rows = [
            {
                "policy_change_id": f"test-{i}",
                "scope": "system",
                "changed_at": "2026-01-01T00:00:00Z",
                "reason": f"Delivery test {i}",
                "cluster_sync_status": status,
            }
            for i, (status, _) in enumerate(cases)
        ]
        page.route(
            "**/api/admin/compliance-policy-changes?*",
            lambda route: route.fulfill(json={"changes": rows}),
        )
        page.goto(f"{BASE_URL}/admin/compliance")
        expect(page.get_by_text("Delivery at edit time")).to_be_visible()
        for i, (_, label) in enumerate(cases):
            row = page.get_by_role("row").filter(has_text=f"Delivery test {i}")
            expect(row).to_contain_text(label)
        expect(page.get_by_text("fully-acked")).to_have_count(0)
        expect(page.get_by_text("future-status")).to_have_count(0)

    def test_history_unavailable_is_not_empty(self, page):
        self.open_page(page)
        page.route(
            "**/api/admin/compliance-policy-changes?*",
            lambda route: route.fulfill(status=503, json={}),
        )
        page.goto(f"{BASE_URL}/admin/compliance")
        expect(page.get_by_text("Could not load policy changes.")).to_be_visible()
        expect(page.get_by_text("No policy changes recorded yet.")).to_have_count(0)


@pytest.mark.skipif(
    os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1",
    reason="Personal policy checks need the disposable dashboard",
)
class TestPersonalPolicy:
    def sign_in_user(self, page, admin_session):
        import secrets
        from urllib.parse import urlsplit

        assert urlsplit(BASE_URL).hostname in ("127.0.0.1", "localhost")
        credentials = {
            "username": "reader-" + uuid.uuid4().hex[:10],
            "password": secrets.token_urlsafe(32),
        }
        response = admin_session.post(
            f"{BASE_URL}/api/users", json={**credentials, "role": "user"}, timeout=9
        )
        assert response.status_code == 200
        assert page.request.post(f"{BASE_URL}/api/auth/login", data=credentials).status == 200

    def test_personal_policy_limits_ordinary_session(self, page, admin_session):
        self.sign_in_user(page, admin_session)
        route = f"{BASE_URL}/api/me/compliance"
        denied = page.request.get(route)
        assert denied.status == 403
        assert denied.headers["cache-control"] == "private, no-store"
        limited = page.request.get(route + "/summary")
        assert limited.status == 200
        assert limited.headers["cache-control"] == "private, no-store"
        assert set(limited.json()) == {
            "view",
            "system_blocked_companies",
            "compliance_disclaimer_url",
            "policy_active_at",
        }
        page.goto(f"{BASE_URL}/compliance")
        expect(page.get_by_text("System restrictions", exact=True)).to_be_visible()
        expect(page.get_by_text("Last policy change", exact=True)).to_have_count(0)
        expect(page.get_by_text("Operator view", exact=False)).to_have_count(0)
        expect(page.get_by_text("451 Unavailable For Legal Reasons", exact=True)).to_have_count(0)

    def test_personal_policy_handles_unexpected_summary(self, page, admin_session):
        self.sign_in_user(page, admin_session)
        page.route(
            re.compile(r"/api/me/compliance(?:/summary)?$"),
            lambda route: route.fulfill(
                json={
                    "view": "system",
                    "system_blocked_companies": [],
                    "effective_blocked_companies": [],
                    "fleet_recent_451_count_24h": 1,
                    "fleet_recent_substitutions_24h": 2,
                    "last_policy_change": {
                        "changed_at": "2026-01-01T00:00:00Z",
                        "scope": "per_key",
                        "reason": "Internal fixture",
                    },
                    "keys_with_per_key_policy": 3,
                    "viewer_username": "fixture",
                }
            ),
        )
        page.goto(f"{BASE_URL}/compliance")
        expect(page.get_by_text("Compliance summary unavailable.", exact=True)).to_be_visible()
        expect(page.get_by_text("Internal fixture", exact=True)).to_have_count(0)


@pytest.mark.skipif(
    os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1",
    reason="Quota checks need the disposable dashboard",
)
class TestSubscriptionLimit:
    def open_admin(self, page):
        from urllib.parse import urlsplit

        assert urlsplit(BASE_URL).hostname in ("localhost", "127.0.0.1")
        login(page)

    def test_provider_and_dashboard_show_reset(self, page):
        self.open_admin(page)
        reset = 2000000000
        item = {
            "provider_id": "fixture",
            "provider_type": "ChatGPT-oauth-plan",
            "name": "Training",
            "reason": "rate_limit",
            "breaker_state": "half-open",
            "retry_in_sec": 1800,
            "usage_resets_at": reset,
        }
        state = {
            "providers_in_backoff": {
                "fixture": {
                    "consecutive_rate_limits": 1,
                    "backoff_remaining_sec": 1800,
                    "usage_resets_at": reset,
                }
            }
        }
        page.route(
            "**/api/provider-attention",
            lambda route: route.fulfill(json={"items": [item], "scope": "this-node"}),
        )
        page.route("**/api/monitoring/probe-state", lambda route: route.fulfill(json=state))
        page.goto(f"{BASE_URL}/providers")
        expect(page.get_by_text("Subscription limit reached", exact=True)).to_be_visible()
        expect(page.locator('time[datetime="2033-05-18T03:33:20.000Z"]')).to_be_visible()
        expect(page.get_by_text("Estimated retry in ~30 min.", exact=True)).to_be_visible()
        expect(page.get_by_text("Re-test now", exact=True)).to_have_count(0)
        page.goto(f"{BASE_URL}/")
        expect(page.get_by_text("Next automatic check in 30m 0s", exact=False)).to_be_visible()
        expect(page.locator('time[datetime="2033-05-18T03:33:20.000Z"]')).to_be_visible()

    @pytest.mark.parametrize(
        "status,expected", [(503, "Probe status unavailable."), (200, "No active backoff")]
    )
    def test_probe_status_has_no_inferred_health(self, page, status, expected):
        self.open_admin(page)
        page.route(
            "**/api/monitoring/probe-state",
            lambda route: route.fulfill(status=status, json={"providers_in_backoff": {}}),
        )
        page.goto(f"{BASE_URL}/")
        expect(page.get_by_text(expected, exact=True)).to_be_visible()
        expect(page.get_by_text("All healthy", exact=True)).to_have_count(0)


# ── F2 coverage: BUG-033 — Keyboard accessibility ─────────────────────────────


class TestKeyboardAccessibility:
    """BUG-033 — keyboard-only flow: the login form is reachable + submittable
    via Tab + Enter, and the post-login dashboard has tab-able interactive
    elements with visible focus.

    Note: full keyboard walk-through across every page is the F2 roadmap;
    this test pins the most-trafficked surface (login + dashboard nav)."""

    def test_login_form_submittable_via_keyboard(self, page: Page):
        page.goto(f"{BASE_URL}/login")
        page.wait_for_load_state("networkidle")
        # Tab into the username field — depending on the focus-trap setup
        # the input may already be auto-focused. Either way, type works.
        page.keyboard.press("Tab")
        # Type the credentials directly (the focused element should be one
        # of the two inputs; press Tab once more if not on username)
        username = page.locator('input[autocomplete="username"]')
        username.focus()
        page.keyboard.type(ADMIN_USER)
        page.keyboard.press("Tab")
        page.keyboard.type(ADMIN_PASS)
        page.keyboard.press("Enter")
        page.wait_for_function(
            "() => !window.location.href.includes('/login')",
            timeout=15_000,
        )

    def test_sidebar_links_are_focusable(self, page: Page):
        login(page)
        # Sidebar nav links should be real <a> or <button> (focusable). Pick
        # a known nav link and confirm it can receive focus.
        link = page.locator("aside a[href*='/providers']").first
        expect(link).to_be_visible(timeout=8_000)
        link.focus()
        focused_tag = page.evaluate(
            "() => document.activeElement && document.activeElement.tagName"
        )
        assert focused_tag in ("A", "BUTTON"), (
            f"sidebar Providers link should be a focusable element, got {focused_tag}"
        )
        page.keyboard.press("Enter")
        page.wait_for_url(f"{BASE_URL}/providers", timeout=8_000)


@pytest.mark.skipif(
    os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1",
    reason="Breaker diagnostics checks require a disposable gateway",
)
class TestBreakerReadout:
    def test_gateway_defaults_and_active_wait(self, page: Page, mock_server):
        login(page)
        snapshot = {
            "breakerDefaults": {"failureThreshold": 1, "holdDownSec": 4, "openTimeoutSec": 95},
            "circuitBreakers": {
                mock_server["id"]: {
                    "state": "open",
                    "failures": 1,
                    "hold_down_remaining": 0,
                    "retry_in_sec": 90.1,
                }
            },
        }
        page.route("**/cluster/health", lambda route: route.fulfill(json=snapshot))
        page.goto(f"{BASE_URL}/providers")
        page.locator("div.cursor-pointer").first.click()
        expect(page.get_by_text("1 (global)", exact=True)).to_be_visible()
        expect(page.get_by_text("4s (global)", exact=True)).to_be_visible()
        expect(page.get_by_text("Retry delay at last check 91s", exact=True)).to_be_visible()
        page.get_by_role("button", name="Add Provider").click()
        expect(page.get_by_placeholder("1 (global)", exact=True)).to_be_visible()
        expect(page.get_by_placeholder("4 (global)", exact=True)).to_be_visible()
        expect(page.get_by_text("Minimum time before a retry", exact=False)).to_contain_text("95s")

    def test_older_gateway_without_defaults(self, page: Page):
        login(page)
        page.route("**/cluster/health", lambda route: route.fulfill(json={"circuitBreakers": {}}))
        page.goto(f"{BASE_URL}/providers")
        page.locator("div.cursor-pointer").first.click()
        expect(page.get_by_text("Global setting", exact=True)).to_have_count(2)
        expect(page.get_by_text("120s (global)", exact=True)).to_have_count(0)
        expect(page.get_by_text("3 (global)", exact=True)).to_have_count(0)

    def test_rejected_diagnostics_show_no_cached_status(self, page: Page):
        login(page)
        page.route("**/cluster/health", lambda route: route.fulfill(status=503, json={}))
        page.goto(f"{BASE_URL}/providers")
        expect(page.get_by_text("Status unavailable", exact=True).first).to_be_visible()
        page.locator("div.cursor-pointer").first.click()
        expect(page.get_by_text("Global setting", exact=True)).to_have_count(2)


@pytest.mark.skipif(
    os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1", reason="Requires disposable dashboard accounts"
)
@pytest.mark.parametrize("scenario", ["cached", "late", "sibling"])
def test_dashboard_switch_account(page: Page, admin_session, scenario):
    """Retire earlier queries in this dashboard and other tabs sharing its session."""
    import secrets
    from urllib.parse import urlsplit

    assert urlsplit(BASE_URL).hostname in ("127.0.0.1", "localhost")
    username = f"dashboard-{secrets.token_hex(5)}"
    password = secrets.token_urlsafe(24)
    created = admin_session.post(
        f"{BASE_URL}/api/users",
        json={"username": username, "password": password, "role": "user"},
        timeout=10,
    )
    assert created.status_code == 200
    user_id = created.json()["id"]
    marker = f"fixture-{secrets.token_hex(6)}"
    provider_id = None
    held = []

    def hold(route):
        held.append((route, route.fetch()))
        page.evaluate("window.providerReplyHeld = true")

    try:
        created = admin_session.post(
            f"{BASE_URL}/api/providers",
            json={
                "name": marker,
                "provider_type": "ollama",
                "base_url": "http://127.0.0.1:11434",
                "default_model": "fixture",
                "enabled": False,
            },
            timeout=10,
        )
        assert created.status_code in (200, 201)
        provider_id = created.json()["id"]
        login(page)
        entry = page.get_by_text(marker, exact=True)
        expect(entry.first).to_be_visible()
        sign_out = page.get_by_title("Sign out", exact=True)
        if scenario == "late":
            page.route("**/api/providers", hold, times=1)
            with page.expect_request("**/api/providers"):
                page.reload(wait_until="domcontentloaded")
            page.wait_for_function("() => window.providerReplyHeld === true", timeout=10_000)
            assert len(held) == 1 and held[0][1].status == 200
            assert marker in held[0][1].text()
        if scenario == "sibling":
            other = page.context.new_page()
            other.goto(f"{BASE_URL}/")
            expect(other.get_by_text(marker, exact=True).first).to_be_visible()
            page.bring_to_front()
        sign_out.click()
        expect(page).to_have_url(f"{BASE_URL}/login")
        assert page.request.get(f"{BASE_URL}/api/providers").status in (401, 403)

        if scenario == "sibling":
            expect(other).to_have_url(f"{BASE_URL}/login")
            expect(other.get_by_text(marker, exact=True)).to_have_count(0)

        # Watch for a brief display as well as a persistent result.
        page.evaluate(
            """name => {
                window.sawPreviousEntry = false
                new MutationObserver(() => {
                    if (document.body.innerText.includes(name)) window.sawPreviousEntry = true
                }).observe(document.body, {subtree: true, childList: true, characterData: true})
            }""",
            marker,
        )
        page.fill('input[autocomplete="username"]', username)
        page.fill('input[autocomplete="current-password"]', password)
        page.click('button[type="submit"]')
        expect(sign_out).to_be_visible()
        assert page.request.get(f"{BASE_URL}/api/providers").status == 403
        if scenario == "late":
            route, response = held.pop()
            route.fulfill(response=response)
        page.wait_for_load_state("networkidle")
        assert page.evaluate("window.sawPreviousEntry") is False
        expect(entry).to_have_count(0)
        if scenario == "sibling":
            expect(other.get_by_title("Sign out", exact=True)).to_be_visible()
            expect(other.get_by_text(marker, exact=True)).to_have_count(0)
            assert other.request.get(f"{BASE_URL}/api/providers").status == 403
    finally:
        if provider_id:
            admin_session.delete(f"{BASE_URL}/api/providers/{provider_id}", timeout=10)
        admin_session.delete(f"{BASE_URL}/api/users/{user_id}", timeout=10)


@pytest.mark.skipif(
    os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1", reason="Requires disposable dashboard accounts"
)
@pytest.mark.parametrize("available", [True, False])
def test_ordinary_dashboard_home(page: Page, admin_session, available):
    """Only public health and the user's own summary belong on this path."""
    import secrets
    from urllib.parse import urlsplit

    base = urlsplit(BASE_URL)
    assert base.hostname in ("127.0.0.1", "localhost")
    credentials = {
        "username": f"reader-{uuid.uuid4().hex[:10]}",
        "password": secrets.token_urlsafe(),
    }
    response = admin_session.post(
        f"{BASE_URL}/api/users", json={**credentials, "role": "user"}, timeout=10
    )
    assert response.status_code == 200
    user_id = response.json()["id"]
    try:
        assert page.request.post(f"{BASE_URL}/api/auth/login", data=credentials).status == 200
        paths = set()

        def record(request):
            if request.resource_type in ("fetch", "xhr"):
                paths.add(urlsplit(request.url).path.removeprefix(base.path.rstrip("/")))

        def health(route):
            if not available:
                return route.fulfill(status=503, json={})
            return route.fulfill(
                json={
                    "status": "degraded",
                    "version": "fixture",
                    "totalProviders": 7,
                    "healthyProviders": 5,
                }
            )

        page.on("request", record)
        page.route(f"{BASE_URL}/health", health)
        page.goto(f"{BASE_URL}/")
        main = page.get_by_role("main")
        expect(main.get_by_role("heading", name="Dashboard")).to_be_visible()
        page.wait_for_load_state("networkidle")
        assert paths == {"/api/auth/session", "/health"}
        summary = "5 of 7 providers healthy" if available else "Health unavailable"
        expect(main.get_by_text(summary, exact=True)).to_be_visible()
        panels = ("Requests", "Cost (24h)", "Avg Latency", "Circuit Breakers", "Probe Back-off")
        for title in panels:
            expect(main.get_by_text(title, exact=True)).to_have_count(0)
        link = main.get_by_role("link", name="My Compliance")
        expect(link).to_have_attribute("href", base.path.rstrip("/") + "/compliance")
        link.click()
        expect(main.get_by_role("heading", name="My Compliance")).to_be_visible()
        page.wait_for_load_state("networkidle")
        assert paths == {"/api/auth/session", "/health", "/api/me/compliance/summary"}
    finally:
        admin_session.delete(f"{BASE_URL}/api/users/{user_id}", timeout=10)


@pytest.mark.skipif(os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1", reason="disposable dashboard only")
def test_ordinary_navigation(page: Page, admin_session):
    """Exercise both the sidebar and direct bookmarks as an ordinary account."""
    import secrets
    from urllib.parse import urlsplit

    base = urlsplit(BASE_URL)
    assert base.hostname in ("127.0.0.1", "localhost")
    prefix = base.path.rstrip("/")
    credentials = {
        "username": f"reader-{uuid.uuid4().hex[:10]}",
        "password": secrets.token_urlsafe(),
    }
    created = admin_session.post(
        f"{BASE_URL}/api/users", json={**credentials, "role": "user"}, timeout=10
    )
    assert created.status_code == 200
    user_id = created.json()["id"]
    try:
        assert page.request.post(f"{BASE_URL}/api/auth/login", data=credentials).status == 200
        requests = set()

        def record(request):
            if request.resource_type in ("fetch", "xhr"):
                requests.add(urlsplit(request.url).path.removeprefix(prefix))

        page.on("request", record)
        page.goto(f"{BASE_URL}/")
        main = page.get_by_role("main")
        expect(main.get_by_role("heading", name="Dashboard")).to_be_visible()
        menu = page.get_by_role("button", name="Open menu")
        if menu.is_visible():
            menu.click()
        links = page.locator("aside nav a")
        expect(links).to_have_count(4)
        paths = links.evaluate_all("items => items.map(item => item.pathname)")
        assert {path.rstrip("/") for path in paths} == {
            prefix,
            f"{prefix}/routing",
            f"{prefix}/compliance",
            f"{prefix}/settings",
        }

        page.get_by_role("link", name="Routing / LMRH").click()
        expect(main.get_by_text("Protocol Overview", exact=True)).to_be_visible()
        expect(main.get_by_text("Provider Capability Profiles", exact=True)).to_have_count(0)
        page.wait_for_load_state("networkidle")
        assert requests == {"/api/auth/session", "/health"}

        page.goto(f"{BASE_URL}/settings")
        expect(main.get_by_text("Display Preferences", exact=True)).to_be_visible()
        expect(main.get_by_text("Loading settings…")).to_have_count(0)
        main.get_by_label("Time format").select_option("24h")
        with page.expect_response(f"{BASE_URL}/api/auth/preferences") as saved:
            main.get_by_role("button", name="Save Preferences").click()
        assert saved.value.status == 200
        page.reload()
        expect(main.get_by_label("Time format")).to_have_value("24h")
        for slug in ("providers", "keys", "users", "cluster", "metrics", "activity"):
            page.goto(f"{BASE_URL}/{slug}")
            expect(main.get_by_role("heading", name="Dashboard")).to_be_visible()
            assert page.url.rstrip("/") == BASE_URL.rstrip("/")
        page.wait_for_load_state("networkidle")
        assert requests == {"/api/auth/session", "/health", "/api/auth/preferences"}
    finally:
        admin_session.delete(f"{BASE_URL}/api/users/{user_id}", timeout=10)


@pytest.mark.skipif(os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1", reason="disposable dashboard only")
def test_administrator_navigation(page: Page):
    from urllib.parse import urlsplit

    base = urlsplit(BASE_URL)
    assert base.hostname in ("127.0.0.1", "localhost")
    login(page)
    page.goto(f"{BASE_URL}/routing")
    main = page.get_by_role("main")
    expect(main.get_by_text("Provider Capability Profiles", exact=True)).to_be_visible()
    links = page.locator("aside nav a")
    paths = links.evaluate_all("items => items.map(item => item.pathname)")
    for slug in ("providers", "keys", "users", "cluster", "metrics", "activity"):
        assert f"{base.path.rstrip('/')}/{slug}" in paths
    page.goto(f"{BASE_URL}/settings")
    expect(main.get_by_text("Display Preferences", exact=True)).to_be_visible()
    expect(main.get_by_text("Chain-of-Thought Emulation (CoT-E)", exact=True)).to_be_visible()


@pytest.mark.skipif(
    os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1",
    reason="Settings checks require a disposable gateway",
)
def test_secret_settings_only_send_deliberate_edits(page):
    login(page)
    submitted = []
    replacement = uuid.uuid4().hex
    mask = "*" * 8

    def settings_request(route):
        if route.request.method == "GET":
            route.fulfill(json={"smtp_pass": mask, "smtp_port": 2525, "sso_client_secret": None})
            return
        data = route.request.post_data_json
        submitted.append(
            (set(data), data.get("smtp_pass") == replacement, data.get("smtp_pass") == "")
        )
        route.fulfill(json={"saved": list(data)})

    page.route("**/api/settings", settings_request)
    page.route(
        "**/api/settings/cluster-diff",
        lambda route: route.fulfill(
            json={"cluster_enabled": True, "comparison_complete": False, "peers": []}
        ),
    )
    page.goto(f"{BASE_URL}/settings")
    smtp = page.get_by_label(re.compile("^SMTP password"))
    expect(smtp).to_have_attribute("type", "password")
    expect(page.get_by_label(re.compile("^OIDC client secret"))).to_have_attribute(
        "type", "password"
    )
    save = page.get_by_role("button", name="Save Settings")
    expect(save).to_be_disabled()
    smtp.fill(replacement)
    save.click()
    expect(smtp).to_have_value(mask)
    expect(save).to_be_disabled()
    page.get_by_label(re.compile("^SMTP port")).fill("2526")
    save.click()
    expect(save).to_be_disabled()
    smtp.fill("")
    save.click()
    expect(save).to_be_disabled()
    assert submitted == [
        ({"smtp_pass"}, True, False),
        ({"smtp_port"}, False, False),
        ({"smtp_pass"}, False, True),
    ]
    page.get_by_role("button", name="Check Nodes").click()
    expect(page.get_by_text(re.compile("Comparison incomplete"))).to_be_visible()


@pytest.mark.skipif(
    os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1",
    reason="Settings checks require a disposable gateway",
)
def test_secret_settings_wait_for_a_valid_baseline(page):
    login(page)
    available = False
    private_detail = uuid.uuid4().hex
    writes = []

    def settings_request(route):
        if route.request.method != "GET":
            writes.append(True)
            route.fulfill(status=409, json={})
        elif not available:
            route.fulfill(status=503, json={"detail": private_detail})
        else:
            route.fulfill(json={"smtp_pass": "*" * 8, "smtp_port": 2525})

    page.route("**/api/settings", settings_request)
    page.goto(f"{BASE_URL}/settings")
    retry = page.get_by_role("button", name="Retry settings")
    expect(retry).to_be_visible(timeout=10000)
    expect(page.get_by_text(private_detail)).to_have_count(0)
    save = page.get_by_role("button", name="Save Settings")
    expect(save).to_have_count(0)
    available = True
    retry.click()
    expect(page.get_by_label(re.compile("^SMTP password"))).to_have_value("*" * 8)
    expect(save).to_be_disabled()
    assert not writes
