"""Verify an activity row fetches and displays its own details."""

from playwright.sync_api import expect

from tests.conftest import BASE_URL


def test_load_detail_button_wired_to_detail_endpoint(disposable_dashboard, request):
    page = disposable_dashboard
    mock = request.getfixturevalue("mock_server")
    providers = page.request.get(f"{BASE_URL}/api/providers")
    assert providers.ok
    assert [p["id"] for p in providers.json() if p["enabled"]] == [mock["id"]]
    response = page.request.post(
        f"{BASE_URL}/v1/chat/completions",
        headers=request.getfixturevalue("llm_headers"),
        data={"model": "mock-gpt", "messages": [{"role": "user", "content": "sample"}]},
    )
    assert response.status == 200
    page.goto(f"{BASE_URL}/activity")
    page.locator("div.cursor-pointer").first.click(timeout=12_000)
    expect(page.get_by_text("Correlated events (±30s)", exact=True)).to_be_visible()
    prefix = f"{BASE_URL}/api/admin/requests/detail/"
    with page.expect_response(lambda r: r.url.startswith(prefix)) as loaded:
        page.get_by_role("button", name="Load detail").click()
    detail = loaded.value
    assert detail.request.method == "GET" and detail.status == 200
    body = detail.json()
    assert detail.url == f"{prefix}{body['row']['id']}"
    count = len(body["correlated_events"])
    text = f"{count} correlated event(s):" if count else "No correlated events within ±30s"
    expect(page.get_by_text(text, exact=True)).to_be_visible()
