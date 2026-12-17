import json

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

from app.api import completions, responses
from app.api._responses_stream import translate_stream
from app.models.database import get_db


async def upstream(frames):
    for frame in frames:
        data = frame if isinstance(frame, str) else json.dumps(frame, ensure_ascii=False)
        # Include a split multi-byte character and CRLF-delimited SSE records.
        wire = ("data: " + data + "\r\n\r\n").encode()
        for i in range(0, len(wire), 3):
            yield wire[i : i + 3]


def decode(frame):
    event, data = frame.decode().strip().split("\n")
    payload = json.loads(data.removeprefix("data: "))
    assert event == "event: " + payload["type"]
    return payload


def choice(delta, reason=None):
    return {"model": "fixture", "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}


@pytest.mark.asyncio
async def test_real_responses_route_emits_text_and_parallel_function_calls(monkeypatch):
    calls = [
        {"index": i, "id": f"call-{i}", "function": {"name": f"f{i}", "arguments": "{"}}
        for i in range(2)
    ]
    frames = [
        choice({"content": "hé"}),
        choice({"tool_calls": calls}),
        choice(
            {"tool_calls": [{"index": i, "function": {"arguments": "}"}} for i in (1, 0)]},
            "tool_calls",
        ),
        {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}},
        "[DONE]",
    ]

    async def chat(request, x_api_key, **kwargs):
        assert x_api_key == "fixture"
        body = await request.json()
        assert (
            body["stream_options"]["include_usage"] and body["tools"][0]["function"]["name"] == "f0"
        )
        return StreamingResponse(upstream(frames), headers={"x-policy": "fixture"})

    app = FastAPI()
    app.include_router(responses.router)
    app.dependency_overrides[get_db] = lambda: None
    monkeypatch.setattr(completions, "chat_completions", chat)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        result = await client.post(
            "/v1/responses",
            headers={"x-api-key": "fixture"},
            json={
                "input": "hi",
                "model": "fixture",
                "stream": True,
                "tools": [{"type": "function", "name": "f0"}],
            },
        )
    assert result.status_code == 200 and result.headers["x-policy"] == "fixture"
    assert result.headers["content-type"].startswith("text/event-stream")
    events = [decode(frame.encode()) for frame in result.text.strip().split("\n\n")]
    assert [e["sequence_number"] for e in events] == list(range(len(events)))
    assert events[0]["response"]["status"] == "in_progress"
    assert events[-1]["type"] == "response.completed"
    out = events[-1]["response"]["output"]
    assert out[0]["content"][0]["text"] == "hé"
    assert [(i["name"], i["arguments"]) for i in out[1:]] == [("f0", "{}"), ("f1", "{}")]
    for e in events:
        if "item_id" in e:
            assert out[e["output_index"]]["id"] == e["item_id"]
    assert events[-1]["response"]["usage"]["total_tokens"] == 7


@pytest.mark.parametrize(
    ("frames", "status"),
    [
        ([choice({"content": "partial"}), "[DONE]"], "failed"),
        ([{"error": "fixture upstream error"}], "failed"),
        (["invalid json"], "failed"),
        ([choice({"content": "partial"}, "length")], "incomplete"),
        ([choice({"refusal": "declined"}, "content_filter")], "incomplete"),
    ],
)
@pytest.mark.asyncio
async def test_terminal_condition(frames, status):
    events = [decode(e) async for e in translate_stream(upstream(frames), "fixture")]
    assert events[-1]["type"] == "response." + status
    assert events[-1]["response"]["status"] == status


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [True, False])
async def test_delegated_stream_accounting_runs_after_done(bad):
    from openai.types.responses import ResponseStreamEvent
    from pydantic import TypeAdapter

    recorded = []

    async def chat():
        frames = (
            [{"error": "dummy"}]
            if bad
            else [
                choice({"content": "ok"}, "stop"),
                {
                    "choices": [],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
                },
            ]
        )
        async for chunk in upstream([*frames, "[DONE]"]):
            yield chunk
        recorded.append(True)

    events = [decode(frame) async for frame in translate_stream(chat(), "fixture")]
    assert recorded == [True]
    assert events[-1]["type"] == ("response.failed" if bad else "response.completed")
    adapter = TypeAdapter(ResponseStreamEvent)
    for event in events:
        adapter.validate_python(event)


@pytest.mark.asyncio
async def test_json_chat_results_respect_stream_and_queued_status(monkeypatch):
    from fastapi.responses import JSONResponse
    from starlette.background import BackgroundTask

    background = []
    replies = [
        JSONResponse(
            {"status": "queued"},
            status_code=202,
            background=BackgroundTask(background.append, "queued"),
        ),
        JSONResponse(
            {"choices": [{"message": {"content": "cached"}, "finish_reason": "stop"}]},
            headers={"x-test": "cache"},
        ),
    ]

    async def chat(**kwargs):
        return replies.pop(0)

    app = FastAPI()
    app.include_router(responses.router)
    app.dependency_overrides[get_db] = lambda: None
    monkeypatch.setattr(completions, "chat_completions", chat)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        body = {"model": "fixture", "stream": True, "input": "hello"}
        ack = await client.post("/v1/responses", json=body)
        assert (ack.status_code, ack.json(), background) == (202, {"status": "queued"}, ["queued"])
        result = await client.post("/v1/responses", json=body)
    assert result.headers["content-type"].startswith("text/event-stream")
    assert result.headers["x-test"] == "cache"
    final = decode(result.text.strip().split("\n\n")[-1].encode())
    assert final["response"]["output"][0]["content"][0]["text"] == "cached"


@pytest.mark.asyncio
async def test_opt_in_first_frame_preserves_substitution_notice():
    notice = {"requested_model": "fixture", "served_model": "alternate"}
    frame = {**choice({"content": "ok"}, "stop"), "compliance_substitution": notice}
    events = [
        decode(e)
        async for e in translate_stream(upstream([frame, "[DONE]"]), "fixture", disclose=True)
    ]
    assert events[0]["type"] == "response.created"
    assert events[0]["compliance_substitution"] == notice


@pytest.mark.asyncio
async def test_disconnect_while_sending_closes_delegated_stream():
    from app.api._responses_stream import responses_stream

    closed = []

    async def source():
        try:
            async for payload in upstream(
                [choice({"content": "first"}), choice({"content": "last"}, "stop")]
            ):
                yield payload
        finally:
            closed.append(True)

    async def send(message):
        if b"response.output_text.delta" in message.get("body", b""):
            raise OSError("fixture disconnect")

    response = responses_stream(StreamingResponse(source()), {"model": "fixture"}, False)
    with pytest.raises(OSError, match="fixture disconnect"):
        await response.stream_response(send)
    assert closed == [True]
