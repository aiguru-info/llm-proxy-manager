"""Keep credentials out of caches, diagnostics and unsuccessful responses."""

import secrets
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.api import apikeys, integration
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
