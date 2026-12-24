"""Dashboard HTTP responses are private independently of the browser query cache."""

from importlib import import_module
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from app.api import auth, monitoring, providers, providers_stats, users
from app.api._private_response import PrivateResponseRoute
from app.auth.admin import AdminUser, require_admin
from app.models.database import get_db


@pytest.fixture
async def dashboard():
    app = FastAPI()
    for module in (auth, monitoring, providers_stats, providers, users):
        app.include_router(module.router)
    db = Mock()
    result = Mock()
    result.scalars.return_value.all.return_value = []
    db.execute = AsyncMock(return_value=result)
    app.dependency_overrides[get_db] = lambda: db
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test.invalid"
    ) as client:
        yield app, client, db


@pytest.mark.parametrize(
    "path",
    [
        "/api/auth/me",
        "/api/users",
        "/api/providers",
        "/api/providers/example",
        "/api/providers/rolling-stats",
        "/api/monitoring/metrics",
        "/api/monitoring/activity",
        "/api/monitoring/status-pages",
        "/api/monitoring/probe-state",
    ],
)
async def test_guest_cannot_read_or_cache_dashboard_data(dashboard, path):
    _, client, db = dashboard
    response = await client.get(path)
    assert response.status_code == 401
    db.execute.assert_not_awaited()
    assert response.headers.get("cache-control") == "private, no-store"


async def test_logged_out_session_probe_is_not_reused(dashboard):
    _, client, db = dashboard
    response = await client.get("/api/auth/session")
    assert response.status_code == 200
    assert response.json() == {"authenticated": False}
    db.execute.assert_not_awaited()
    assert response.headers.get("cache-control") == "private, no-store"


async def test_account_list_is_private_for_an_administrator(dashboard):
    app, client, db = dashboard
    app.dependency_overrides[require_admin] = lambda: AdminUser("fixture", "operator", "admin")
    response = await client.get("/api/users")
    assert response.status_code == 200
    assert response.json() == []
    db.execute.assert_awaited_once()
    assert response.headers.get("cache-control") == "private, no-store"


@pytest.mark.parametrize(
    "module",
    [
        "ai_provider_supervisor",
        "anthropic_billing",
        "codex_billing",
        "cursor_billing",
        "provider_capabilities",
        "provider_lifecycle",
        "providers_oauth",
        "tool_prober",
    ],
)
def test_sibling_provider_routes_share_the_same_policy(module):
    routes = import_module(f"app.api.{module}").router.routes
    assert routes
    assert all(isinstance(route, PrivateResponseRoute) for route in routes)
