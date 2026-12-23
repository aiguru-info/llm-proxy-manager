"""Single-slot batch routes must refuse overlap before calling a busy provider."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Depends, FastAPI
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from app.api._provider_schemas import ProviderCreate
from app.main import accelerator_refusal
from app.resources.admission import admit_route
from app.resources.errors import ResourceUnavailable
from app.routing.local_egress import local_egress_scope
from tests.unit.test_local_batch import BASE, MODEL, PRESET
from tests.unit.test_local_batch import gateway as gateway

scope = asynccontextmanager(local_egress_scope)


def provider(*, base=BASE, single=True):
    config = dict(PRESET["extra_config"], local_batch_single_slot=single)
    return SimpleNamespace(**{**PRESET, "extra_config": config}, base_url=base)


@pytest.mark.parametrize("value", ["false", 1, None])
def test_single_slot_requires_a_boolean(value):
    with pytest.raises(ValidationError, match="local_batch_single_slot"):
        ProviderCreate(**vars(provider(single=value)))


async def test_busy_route_refuses_all_formats_and_recovers(gateway, monkeypatch):
    client, db, local = gateway
    local.extra_config = {**local.extra_config, "local_batch_single_slot": True}
    await db.commit()
    client._transport.app.add_exception_handler(ResourceUnavailable, accelerator_refusal)
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def upstream(request):
        calls.append(request.url)
        if len(calls) == 1:
            started.set()
            await release.wait()
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "created": 1,
                "model": MODEL,
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "OK"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
            },
        )

    stub = httpx.MockTransport(upstream)
    monkeypatch.setattr(httpx.AsyncClient, "_transport_for_url", lambda self, url: stub)
    monkeypatch.setattr(client, "_transport_for_url", lambda url: client._transport)
    body = {"model": MODEL, "messages": [{"role": "user", "content": "test"}], "max_tokens": 10}
    first = asyncio.create_task(client.post("/v1/chat/completions", json=body))
    try:
        await asyncio.wait_for(started.wait(), 5)
        for api in ("messages", "chat/completions", "responses"):
            response = await client.post(
                f"/v1/{api}",
                json={"model": MODEL, "input": "test"} if api == "responses" else body,
                headers={"X-LLMP-Async": "allow"},
            )
            assert response.status_code == 503
            assert response.headers["retry-after"] == "15"
            assert response.headers["x-llmp-accelerator"] == "local"
            assert response.json()["error"]["code"] == "accelerator_busy"
            assert BASE not in response.text
            assert len(calls) == 1
    finally:
        release.set()
        assert (await first).status_code == 200
    assert (await client.post("/v1/chat/completions", json=body)).status_code == 200
    assert len(calls) == 2


async def test_shared_endpoint_and_cancellation():
    started = asyncio.Event()
    model = "openai/" + MODEL

    async def hold():
        async with scope():
            await admit_route(provider(), model, None, "one")
            await admit_route(provider(), model, None, "one")
            started.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(hold())
    try:
        await asyncio.wait_for(started.wait(), 3)
        async with scope():
            with pytest.raises(ResourceUnavailable):
                await admit_route(provider(base=BASE + "/"), model, None, "other")
            alternate = provider(base=BASE.replace(":8080", ":8081"))
            await admit_route(alternate, model, None, "other")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    async with scope():
        await admit_route(provider(), model, None, "other")


async def test_default_unlimited_and_unscoped_opt_in():
    await admit_route(provider(single=False), MODEL, None, "one")
    with pytest.raises(ResourceUnavailable):
        await admit_route(provider(), MODEL, None, "one")


def test_single_slot_cannot_be_enabled_on_an_ordinary_provider():
    with pytest.raises(ValidationError, match="requires a local batch provider"):
        ProviderCreate(
            name="ordinary",
            provider_type="compatible",
            extra_config={"local_batch_single_slot": True},
        )


async def test_stream_holds_capacity_through_the_last_chunk():
    app = FastAPI(dependencies=[Depends(local_egress_scope)])
    app.add_exception_handler(ResourceUnavailable, accelerator_refusal)
    waiting, release = asyncio.Event(), asyncio.Event()

    @app.get("/stream")
    async def stream():
        await admit_route(provider(), MODEL, None, "one")

        async def body():
            yield b"start"
            waiting.set()
            await release.wait()
            yield b"end"

        return StreamingResponse(body())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        first = asyncio.create_task(client.get("/stream"))
        try:
            await asyncio.wait_for(waiting.wait(), 3)
            other = await asyncio.wait_for(client.get("/stream"), 3)
            assert other.status_code == 503
            assert other.headers["retry-after"] == "15"
        finally:
            release.set()
            assert (await first).content == b"startend"
        assert (await client.get("/stream")).content == b"startend"
