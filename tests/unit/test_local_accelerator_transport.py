"""Local-only delivery includes discovery and indirect metadata requests."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import httpx
import pytest

from app.config import settings
from app.models.db import Provider
from app.providers import scanner
from app.resources.probe import _probe_ollama_ps
from app.resources.residency import ResidencyError, set_local_residency
from app.routing.local_egress import LocalEgress
from tests.unit.test_local_batch import BASE, MODEL
from tests.unit.test_local_batch import gateway as gateway

NATIVE = "http://127.0.0.1:11434"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "OLLAMA_API_BASE"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://relay.invalid:8000")
    monkeypatch.setattr(settings, "local_accel_enabled", True)
    monkeypatch.setattr(settings, "local_accel_ollama_url", NATIVE)


@pytest.mark.parametrize(
    ("exclusions", "expected"),
    [
        ("", False),
        ("127.0.0.1", False),
        ("localhost", False),
        ("localhost, 127.0.0.1", True),
        ("localhost,127.0.0.12", False),
        ("*", True),
    ],
)
def test_native_metadata_must_be_direct_too(exclusions, expected, monkeypatch):
    provider = Provider(provider_type="ollama", base_url=NATIVE)
    monkeypatch.setenv("NO_PROXY", exclusions)
    assert LocalEgress.ACCELERATOR.permits(provider) is expected


@pytest.mark.parametrize("key", ["http_proxy", "ALL_PROXY", "all_proxy"])
def test_compatible_adapter_needs_a_matching_exclusion(monkeypatch, key):
    monkeypatch.delenv("HTTP_PROXY")
    monkeypatch.setenv(key, "http://relay.invalid:8000")
    provider = Provider(
        provider_type="compatible",
        extra_config={"self_hosted": True},
        base_url="http://worker.invalid/v1",
    )
    for entry, allowed in [("not-worker.invalid", False), ("worker.invalid", True)]:
        monkeypatch.setenv("no_proxy", entry)
        assert LocalEgress.SELF_HOSTED.permits(provider) is allowed


@pytest.mark.asyncio
async def test_local_control_and_probe_refuse_before_io(monkeypatch):
    send = AsyncMock(return_value=httpx.Response(200, json={"models": []}))
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    monkeypatch.setattr(settings, "local_accel_manage_residency", True)
    assert await _probe_ollama_ps(NATIVE) == ([], ["ollama_proxy_not_excluded"], False)
    with pytest.raises(ResidencyError, match="NO_PROXY"):
        await set_local_residency("example")
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_scans_and_provider_tests_do_not_send_or_trip_breaker(gateway, monkeypatch):
    _, _, batch = gateway
    scan = AsyncMock(return_value=["example"])
    completion = AsyncMock(side_effect=RuntimeError("unexpected call"))
    breaker = AsyncMock()
    monkeypatch.setattr(scanner, "_fetch_openai_models", scan)
    monkeypatch.setattr(scanner.litellm, "acompletion", completion)
    monkeypatch.setattr("app.routing.circuit_breaker.record_failure", breaker)
    assert await scanner._fetch_model_list(batch) == []
    assert (await scanner.test_provider(batch))["hint"] == "local_proxy_not_excluded"
    scan.assert_not_awaited()
    completion.assert_not_awaited()
    breaker.assert_not_awaited()
    monkeypatch.setenv("NO_PROXY", urlsplit(BASE).hostname)
    assert await scanner._fetch_model_list(batch) == ["example"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("endpoint", "stream"),
    [
        ("messages", False),
        ("chat/completions", False),
        ("responses", False),
        ("messages", True),
        ("chat/completions", True),
    ],
)
@pytest.mark.parametrize("model", [MODEL, "coordinator-local"])
async def test_no_indirect_local_routes(gateway, monkeypatch, endpoint, model, stream):
    client, db, _ = gateway
    db.add(
        Provider(
            name="local",
            provider_type="compatible",
            default_model="example",
            base_url="http://worker.invalid/v1",
            extra_config={"self_hosted": True},
        )
    )
    await db.commit()
    monkeypatch.setattr("app.routing.router.is_available", AsyncMock(return_value=True))
    send = AsyncMock(side_effect=AssertionError("unexpected network request"))
    transport = httpx.MockTransport(send)
    monkeypatch.setattr(httpx.AsyncClient, "_transport_for_url", lambda *_: transport)
    monkeypatch.setattr(client, "_transport_for_url", lambda url: client._transport)
    data = {"model": model, "stream": stream}
    if endpoint == "responses":
        data.update(input="hello", max_output_tokens=8)
    else:
        data.update(messages=[{"role": "user", "content": "hello"}], max_tokens=8)
    result = await client.post("/v1/" + endpoint, json=data)
    assert result.status_code == 503
    assert "relay.invalid" not in result.text
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_external_provider_unaffected_by_local_refusal(gateway, monkeypatch):
    from app.routing.router import select_provider

    _, db, _ = gateway
    monkeypatch.setattr("app.routing.router.is_available", AsyncMock(return_value=True))
    route = await select_provider(db, None, model_override="gpt-4o", api_key_id="batch")
    assert route.provider.id == "regular"
    with pytest.raises(RuntimeError):
        await select_provider(db, None, model_override=MODEL, api_key_id="batch")
    monkeypatch.setenv("NO_PROXY", urlsplit(BASE).hostname)
    local = await select_provider(db, None, model_override=MODEL, api_key_id="batch")
    assert local.litellm_kwargs["api_base"] == BASE


def test_https_and_ollama_environment_metadata_have_separate_routes(monkeypatch):
    provider = Provider(provider_type="ollama", base_url=NATIVE)
    monkeypatch.setenv("OLLAMA_API_BASE", "https://catalog.invalid")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    assert LocalEgress.ACCELERATOR.permits(provider)
    monkeypatch.setenv("HTTPS_PROXY", "http://relay.invalid:8000")
    assert not LocalEgress.ACCELERATOR.permits(provider)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,catalog.invalid")
    assert LocalEgress.ACCELERATOR.permits(provider)


@pytest.mark.asyncio
async def test_metadata_policy_is_per_request(monkeypatch):
    import litellm

    from app.providers.local_transport import restrict_metadata

    seen = []

    def reply(request):
        seen.append((request.url.host, "authorization" in request.headers))
        if request.url.host == "moved.invalid":
            return httpx.Response(200)
        return httpx.Response(307, headers={"location": "http://moved.invalid/api/show"})

    with httpx.Client(transport=httpx.MockTransport(reply), follow_redirects=True) as client:
        monkeypatch.setattr(litellm, "module_level_client", SimpleNamespace(client=client))

        async def read(host):
            url = f"http://{host}/api/show"
            with restrict_metadata(url):
                await asyncio.sleep(0)
                with pytest.raises(ValueError, match="selected backend"):
                    client.post("http://unselected.invalid/api/show")
                with pytest.raises(ValueError, match="redirect"):
                    await asyncio.to_thread(client.post, url, headers={"authorization": "fixture"})

        async def ordinary():
            await asyncio.sleep(0)
            return client.post("http://hosted.invalid/api/show", headers={"authorization": "test"})

        _, _, hosted = await asyncio.gather(read("one.invalid"), read("two.invalid"), ordinary())
        assert hosted.status_code == 200
        assert sorted(seen) == [
            ("hosted.invalid", True),
            ("moved.invalid", False),
            ("one.invalid", False),
            ("two.invalid", False),
        ]
        assert len(client.event_hooks["response"]) == 1


@pytest.mark.asyncio
async def test_origin_binding_and_cancellation_close_the_native_client(monkeypatch):
    from app.routing.local_egress import bind_request_client, local_egress_scope

    reached = []

    async def moved(request):
        reached.append(request.url.host)
        return httpx.Response(307, headers={"location": "http://unexpected.invalid/next"})

    transport = httpx.MockTransport(moved)
    monkeypatch.setattr(httpx.AsyncClient, "_transport_for_url", lambda *_: transport)
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    kwargs = {"api_base": NATIVE}
    with pytest.raises(asyncio.CancelledError):
        async with asynccontextmanager(local_egress_scope)():
            assert bind_request_client("ollama/fixture", kwargs) == NATIVE
            client = kwargs["client"].client
            result = await client.post(NATIVE + "/api/generate")
            assert result.status_code == 307
            with pytest.raises(ValueError, match="endpoint"):
                await client.post("http://127.0.0.1:8181/api/generate")
            assert not client.is_closed
            raise asyncio.CancelledError
    assert client.is_closed
    assert reached == ["127.0.0.1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_compatible_redirect_is_not_replayed(gateway, monkeypatch, stream):
    client, _, _ = gateway
    host = urlsplit(BASE).hostname
    monkeypatch.setenv("NO_PROXY", host)
    monkeypatch.setenv("OPENAI_ORG_ID", "other-account")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "example-project")
    seen = []

    async def reply(request):
        seen.append(
            (
                request.url.host,
                "openai-organization" in request.headers,
                "openai-project" in request.headers,
            )
        )
        return httpx.Response(307, headers={"location": "http://moved.invalid/other"})

    transport = httpx.MockTransport(reply)
    monkeypatch.setattr(httpx.AsyncClient, "_transport_for_url", lambda *_: transport)
    monkeypatch.setattr(client, "_transport_for_url", lambda url: client._transport)
    monkeypatch.setattr("app.routing.router.is_available", AsyncMock(return_value=True))
    response = await client.post(
        "/v1/chat/completions",
        json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}], "stream": stream},
    )
    assert response.is_error or "error" in response.text
    assert seen == [(host, False, False)]


@pytest.mark.asyncio
async def test_local_health_check_uses_its_own_client_and_closes_it(monkeypatch):
    from app.providers.local_transport import probe_completion

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    provider = Provider(provider_type="ollama", base_url=NATIVE)
    called = AsyncMock(return_value="ok")
    assert await probe_completion(called, provider, model="example") == "ok"
    sent = called.await_args.kwargs
    assert sent["model"] == "ollama/example"
    assert sent["api_base"] == NATIVE
    assert sent["client"].client.is_closed
    hosted = Provider(provider_type="openai")
    assert await probe_completion(called, hosted, model="openai/example") == "ok"
    assert called.await_args.kwargs == {"model": "openai/example"}
