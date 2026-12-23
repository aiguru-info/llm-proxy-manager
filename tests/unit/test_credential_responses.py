"""Keep credentials out of caches, diagnostics and unsuccessful responses."""

import secrets
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from app.api import apikeys, integration
from app.auth import admin, keys
from app.auth.admin import AdminUser, require_admin
from app.config import settings
from app.integration import chat


@pytest.fixture
async def client(monkeypatch):
    app = FastAPI()
    app.include_router(apikeys.router)
    app.include_router(integration.router)
    monkeypatch.setattr(settings, "integration_enabled", True)
    monkeypatch.setattr(settings, "integration_passphrase", secrets.token_urlsafe(32))
    monkeypatch.setattr(chat, "_SESSIONS", {})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test.invalid"
    ) as browser:
        yield app, browser


@pytest.mark.parametrize(
    "path", ["/api/keys", "/api/keys/example/reveal", "/api/admin/integration/dev-handoff"]
)
async def test_missing_session_denied_without_caching(client, path):
    _, browser = client
    reply = await browser.get(path)
    assert reply.status_code == 401
    assert reply.headers.get("cache-control") == "private, no-store"


async def test_handoff_cache_policy_keeps_announcement_public(client):
    app, browser = client
    public = await browser.get("/announce")
    assert public.status_code == 200
    assert settings.integration_passphrase not in public.text
    assert "private" not in public.headers.get("cache-control", "")
    app.dependency_overrides[require_admin] = lambda: AdminUser("fixture", "operator", "admin")
    reply = await browser.get("/api/admin/integration/dev-handoff")
    assert reply.status_code == 200
    assert reply.json()["passphrase"] == settings.integration_passphrase
    assert reply.headers.get("cache-control") == "private, no-store"


async def test_integration_chat_cache_policy(client, monkeypatch):
    _, browser = client
    monkeypatch.setattr(chat, "handle_chat", AsyncMock(return_value={"response": "done"}))
    result = await browser.post(
        "/api/integration/chat",
        json={"passphrase": settings.integration_passphrase, "message": "fixture"},
    )
    assert result.status_code == 200
    assert result.headers.get("cache-control") == "private, no-store"


@pytest.mark.parametrize("stage", ["provision", "handler"])
async def test_integration_failure_is_private(client, monkeypatch, caplog, stage):
    _, browser = client
    marker = secrets.token_hex(24)
    failure = AsyncMock(side_effect=RuntimeError(marker))
    if stage == "provision":
        tool = {"type": "tool_use", "name": "create_api_key", "id": "sample", "input": {}}
        response = AsyncMock(return_value={"content": [tool]})
        monkeypatch.setattr(chat, "_call_management_llm", response)
        monkeypatch.setattr(chat, "_provision_api_key", failure)
    else:
        monkeypatch.setattr(chat, "handle_chat", failure)

    result = await browser.post(
        "/api/integration/chat",
        json={
            "passphrase": settings.integration_passphrase,
            "project_name": marker,
            "message": "fixture",
        },
    )
    failure.assert_awaited_once()
    if stage == "provision":
        assert result.status_code == 200
        assert result.json()["provisioned"] is None
    else:
        assert result.status_code == 500
    assert marker not in result.text
    assert marker not in caplog.text
    assert result.headers.get("cache-control") == "private, no-store"


async def test_missing_saved_copy_suggests_checking_recovery(client, monkeypatch):
    app, browser = client
    app.dependency_overrides[require_admin] = lambda: AdminUser("fixture", "operator", "admin")
    key = apikeys.ApiKey(id="sample", encrypted_key=None)
    monkeypatch.setattr(apikeys, "_get_or_404", AsyncMock(return_value=key))
    reply = await browser.get("/api/keys/sample/reveal")
    assert reply.status_code == 404
    assert "recovery settings" in reply.json()["detail"]
    assert reply.headers.get("cache-control") == "private, no-store"


@pytest.mark.parametrize("kind", ["default", "empty", "spaces", "padded"])
@pytest.mark.parametrize("copy", [False, True])
async def test_setup_required_before_any_key_generation(client, monkeypatch, kind, copy):
    app, browser = client
    app.dependency_overrides[require_admin] = lambda: AdminUser("fixture", "operator", "admin")
    db = AsyncMock()
    app.dependency_overrides[apikeys.get_db] = lambda: db
    default = type(settings).model_fields["secret_key"].default
    values = {"default": default, "empty": "", "spaces": "   ", "padded": f" {default} "}
    monkeypatch.setattr(settings, "secret_key", values[kind])
    generate = Mock(side_effect=AssertionError("unexpected key creation"))
    monkeypatch.setattr(keys, "generate_api_key", generate)

    data = {"name": "new"}
    if copy:
        data["copy_from_id"] = "example"
    reply = await browser.post("/api/keys", json=data)
    assert reply.status_code == 503
    assert reply.headers["cache-control"] == "private, no-store"
    assert "SECRET_KEY" in reply.json()["detail"]
    assert "recovery" in reply.json()["detail"]
    assert default not in reply.text
    generate.assert_not_called()
    assert not db.mock_calls


async def test_only_admin_sees_issuance_setup_advice(client, monkeypatch):
    _, browser = client
    monkeypatch.setattr(settings, "secret_key", "")
    monkeypatch.setattr(admin, "_get_session", AsyncMock(return_value={"role": "user"}))
    for headers, expected in [({}, 401), ({"Authorization": "Bearer fixture"}, 403)]:
        reply = await browser.post("/api/keys", json={"name": "new"}, headers=headers)
        assert reply.status_code == expected
        assert "SECRET_KEY" not in reply.text
        assert reply.headers["cache-control"] == "private, no-store"


async def test_chat_keeps_non_issuing_turns_without_claiming_key_creation(client, monkeypatch):
    app, browser = client
    db = AsyncMock()
    app.dependency_overrides[apikeys.get_db] = lambda: db
    monkeypatch.setattr(settings, "secret_key", "")
    generate = Mock(side_effect=AssertionError("unexpected key creation"))
    monkeypatch.setattr(keys, "generate_api_key", generate)
    marker = secrets.token_hex(20)
    tool = {"type": "tool_use", "name": "create_api_key", "id": "sample", "input": {}}
    model = AsyncMock(
        side_effect=[
            {"content": [{"type": "text", "text": "welcome"}]},
            {"content": [{"type": "text", "text": marker}, tool]},
            {"content": [{"type": "text", "text": "continue"}]},
        ]
    )
    monkeypatch.setattr(chat, "_call_management_llm", model)
    path = "/api/integration/chat"
    data = {"passphrase": settings.integration_passphrase, "message": "fixture"}
    first = await browser.post(path, json=data)
    assert first.status_code == 200 and first.json()["response"] == "welcome"
    data["conversation_id"] = first.json()["conversation_id"]
    reply = await browser.post(path, json=data)
    assert reply.status_code == 503
    assert reply.headers["cache-control"] == "private, no-store"
    assert "No key was created" in reply.json()["detail"]
    assert "SECRET_KEY" not in reply.text
    assert marker not in reply.text
    history = chat._SESSIONS[data["conversation_id"]]["messages"]
    assert marker not in str(history)
    assert "tool_use" not in str(history)
    last = await browser.post(path, json=data)
    assert last.status_code == 200 and last.json()["response"] == "continue"
    generate.assert_not_called()
    assert not db.mock_calls
