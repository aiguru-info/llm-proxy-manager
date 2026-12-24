"""Exercise integration provisioning only on the suite's disposable gateway."""

import secrets

import httpx
import pytest

from tests.conftest import BASE_URL, LIVE_TARGET_IS_SHARED, LIVE_TESTS_ENABLED


@pytest.fixture
def client():
    if not LIVE_TESTS_ENABLED or LIVE_TARGET_IS_SHARED:
        pytest.skip("Integration provisioning requires a disposable gateway")
    with httpx.Client(
        base_url=BASE_URL, trust_env=False, follow_redirects=False, timeout=30
    ) as session:
        yield session


def test_announce_is_public_and_describes_proxy(client):
    response = client.get("/announce")
    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "llm-proxy v2"
    assert "/v1/messages" in body["endpoints"]["messages"]["path"]
    assert body["integration"]["endpoint"] == "/api/integration/chat"
    assert "passphrase" in body["integration"]["request_shape"]


def test_integration_chat_rejects_bad_passphrase(client):
    response = client.post(
        "/api/integration/chat",
        json={"passphrase": secrets.token_urlsafe(), "project_name": "test", "message": "hi"},
    )
    assert response.status_code == 401


def test_full_integration_flow_mints_a_key_and_the_key_works(
    client, admin_session, only_mock_routing, mock_ctl, request
):
    """Use the mock for both the provisioning decision and the caller's request."""
    settings_url = f"{BASE_URL}/api/settings"
    baseline = admin_session.get(settings_url, allow_redirects=False)
    assert baseline.status_code == 200
    original = baseline.json()
    fields = (
        "integration_enabled",
        "integration_passphrase",
        "ai_provider_supervisor_internal_api_key",
    )
    if any(original[field] for field in fields):
        pytest.fail("Expected a clean disposable integration configuration")

    phrase = secrets.token_urlsafe()
    # Keep raw keys out of pytest's fixture representations on failure.
    overrides = {
        "integration_enabled": True,
        "integration_model": "mock-gpt",
        "integration_passphrase": phrase,
        "ai_provider_supervisor_internal_api_key": request.getfixturevalue("test_api_key"),
    }
    mock_ctl.queue(
        type="tool_emulation",
        tool_name="create_api_key",
        tool_input={
            "name": "disposable-protocol",
            "key_type": "standard",
            "daily_budget_usd": 2,
            "mcp_tools_allow": [],
        },
    )
    key_id = None
    try:
        saved = admin_session.put(settings_url, json=overrides, allow_redirects=False)
        assert saved.status_code == 200
        body = {"project_name": "fixture", "message": "Please provision a test key."}
        refused = client.post(
            "/api/integration/chat", json={**body, "passphrase": secrets.token_urlsafe()}
        )
        assert refused.status_code == 401
        assert not mock_ctl.received()
        accepted = client.post("/api/integration/chat", json={**body, "passphrase": phrase})
        assert accepted.status_code == 200
        assert accepted.headers.get("cache-control") == "private, no-store"
        issued = accepted.json().get("provisioned")
        if not issued:
            pytest.fail("The mock tool call did not provision a key")
        key_id = issued["key_id"]
        assert issued["mcp_tools_allow"] == []
        assert issued["daily_budget_usd"] == 2
        policy = admin_session.get(
            f"{BASE_URL}/api/admin/mcp/keys/{key_id}/policy", allow_redirects=False
        )
        assert policy.status_code == 200
        assert policy.json()["mcp_tools_allow"] == []
        headers = {"x-api-key": issued["api_key"], "anthropic-version": "2023-06-01"}
        message = {
            "model": "mock-gpt",
            "max_tokens": 30,
            "messages": [{"role": "user", "content": "test"}],
        }
        response = client.post("/v1/messages", headers=headers, json=message)
        assert response.status_code == 200
        assert len(mock_ctl.received()) == 2
    finally:
        restored = admin_session.put(
            settings_url, json={k: original[k] for k in overrides}, allow_redirects=False
        )
        if key_id:
            retired = admin_session.delete(f"{BASE_URL}/api/keys/{key_id}", allow_redirects=False)
            assert retired.status_code in (200, 204)
        assert restored.status_code == 200
    assert client.post("/v1/messages", headers=headers, json=message).status_code == 401
    assert len(mock_ctl.received()) == 2
    final = admin_session.get(settings_url, allow_redirects=False)
    assert final.status_code == 200
    current = final.json()
    assert current["integration_enabled"] is False
    assert current["integration_model"] == original["integration_model"]
    # The settings API normalizes cleared strings to null.
    for field in ("integration_passphrase", "ai_provider_supervisor_internal_api_key"):
        if current[field] not in (None, ""):
            pytest.fail("A temporary integration credential is still configured")
    disabled = client.post("/api/integration/chat", json={**body, "passphrase": phrase})
    assert disabled.status_code == 401
    assert len(mock_ctl.received()) == 2
