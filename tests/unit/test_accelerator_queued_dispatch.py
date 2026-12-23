from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.config import settings
from app.models.db import ApiKey, Provider, SystemSetting
from app.resources import queued_dispatch as dispatch


@pytest.fixture
def pin(monkeypatch):
    for key in (
        "local_accel_enabled",
        "local_accel_admission_enabled",
        "local_accel_async_enabled",
    ):
        monkeypatch.setattr(settings, key, True)
    return dispatch.Pin(
        settings.cluster_node_id or "local",
        "k",
        "p",
        settings.local_accel_ollama_url,
        "fixture",
        "/v1/chat/completions",
        "",
    )


@pytest.fixture
def auth_db(monkeypatch, pin):
    rows = {
        ApiKey: SimpleNamespace(
            id="k", enabled=True, deleted_at=None, key_type="standard", allowed_paths=None
        ),
        Provider: SimpleNamespace(
            id="p",
            enabled=True,
            deleted_at=None,
            provider_type="ollama",
            default_model="fixture",
            base_url=pin.base,
            owned_by_key_id=None,
            api_key=None,
        ),
        SystemSetting: None,
    }
    db = SimpleNamespace(get=AsyncMock(side_effect=lambda kind, id: rows[kind]))
    monkeypatch.setattr(dispatch, "check_key_budget", AsyncMock())
    monkeypatch.setattr(
        dispatch,
        "get_effective_policy",
        AsyncMock(return_value=SimpleNamespace(blocked_companies=set())),
    )
    monkeypatch.setattr(dispatch, "evaluate_policy", lambda *_: (True, None))
    route = SimpleNamespace(
        provider=rows[Provider],
        litellm_model="ollama/fixture",
        native_thinking_params={},
        cot_engaged=False,
        tool_emulation_engaged=False,
    )
    route_select = AsyncMock(return_value=route)
    monkeypatch.setattr("app.routing.router.select_provider", route_select)
    return rows, db, route_select


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,field,value",
    [
        (ApiKey, "enabled", False),
        (ApiKey, "deleted_at", True),
        (ApiKey, "allowed_paths", ["/v1/models"]),
        (Provider, "owned_by_key_id", "other"),
        (Provider, "enabled", False),
        (Provider, "provider_type", "compatible"),
        (Provider, "base_url", "https://hosted.invalid"),
        (Provider, "default_model", "other"),
        (Provider, "api_key", "fixture"),
    ],
)
async def test_recheck_scope_before_selection(pin, auth_db, kind, field, value):
    rows, db, select = auth_db
    setattr(rows[kind], field, value)
    with pytest.raises(dispatch.DispatchDenied):
        await dispatch.authorize(db, pin, None, [], 20)
    select.assert_not_called()


@pytest.mark.asyncio
async def test_node_emergency_explicit_policy_and_hosted_substitute(pin, auth_db, monkeypatch):
    rows, db, select = auth_db
    with pytest.raises(dispatch.DispatchDenied):
        await dispatch.authorize(db, replace(pin, node="other"), None, [], 20)
    rows[SystemSetting] = SimpleNamespace(value="true")
    with pytest.raises(dispatch.DispatchDenied):
        await dispatch.authorize(db, pin, None, [], 20)
    rows[SystemSetting] = None
    with monkeypatch.context() as m:
        m.setattr(dispatch, "evaluate_policy", lambda *_: (False, "blocked"))
        with pytest.raises(dispatch.DispatchDenied):
            await dispatch.authorize(db, pin, None, [], 20)
    select.assert_not_called()
    await dispatch.authorize(db, pin, None, [], 20)
    assert select.await_args.kwargs["api_key_id"] == "k"
    assert select.await_args.kwargs["pinned_provider_id"] == "p"
    select.return_value.litellm_model = "openai/hosted"
    with pytest.raises(dispatch.DispatchDenied):
        await dispatch.authorize(db, pin, None, [], 20)


@pytest.mark.asyncio
async def test_native_transport_no_redirect_proxy_or_fallback(pin, monkeypatch):
    seen = []
    real_client = httpx.AsyncClient

    def handler(request):
        seen.append(request)
        return httpx.Response(307, headers={"Location": "https://hosted.invalid"})

    def client(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        return real_client(**kwargs, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(dispatch.httpx, "AsyncClient", client)
    with pytest.raises(httpx.HTTPStatusError):
        await dispatch.infer(pin, [{"role": "user", "content": "fixture"}], 20)
    assert [str(r.url) for r in seen] == [pin.base + "/api/chat"]
    assert "authorization" not in seen[0].headers


@pytest.mark.parametrize(
    "url,ok",
    [
        ("http://127.0.0.1:11434", True),
        ("http://10.0.0.3", True),
        ("http://[fd12::3]", True),
        ("http://100.22.3.5", False),
        ("https://hosted.invalid", False),
        ("http://user:pass@127.0.0.1", False),
        ("http://127.0.0.1/redirect", False),
        ("https://[::1]:0", False),
        ("http://192.168.1.2?param=value", False),
    ],
)
def test_local_origin(url, ok):
    assert dispatch.local_origin(url) is ok
