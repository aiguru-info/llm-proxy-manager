"""Exercise bulk release only on a disposable gateway with a single mock lock.

The shared target and its LLMPROXY_TEST_ADMIN_PASS are never needed here.
"""

from playwright.sync_api import expect

from tests.conftest import BASE_URL


def test_release_now_also_enables_v386(disposable_dashboard, request):
    page = disposable_dashboard
    provider_id = request.getfixturevalue("mock_server")["id"]
    url = f"{BASE_URL}/api/providers"
    toggle = f"{url}/{provider_id}/toggle"

    def state():
        response = page.request.get(url)
        assert response.ok
        rows = response.json()
        assert not any(p["manual_override_active"] for p in rows if p["id"] != provider_id)
        mock = next(p for p in rows if p["id"] == provider_id)
        return mock["enabled"], mock["manual_override_active"]

    assert state() == (True, False)
    try:
        assert page.request.patch(toggle).ok
        assert state() == (False, True)
        page.goto(f"{BASE_URL}/providers")
        banner = page.get_by_text("1 provider under manual override", exact=True)
        expect(banner).to_be_visible()
        page.get_by_role("button", name="Release & re-enable all").click()
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url == f"{url}/_release-manual-overrides"
        ) as released:
            page.get_by_role("button", name="Yes, release & enable").click()
        assert released.value.ok and released.value.json()["released"] == 1
        expect(banner).to_be_hidden()
        assert state() == (True, False)
    finally:
        if not state()[0]:
            assert page.request.patch(toggle).ok
        assert state() == (True, False)
