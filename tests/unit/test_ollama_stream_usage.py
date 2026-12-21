"""Internal usage collection must not change ordinary Chat stream delivery."""

import json
import time
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from app.api import _completions_streaming as chat
from app.api import _messages_streaming as messages
from app.providers import ollama_usage


class Delta(BaseModel):
    content: str | None = None
    tool_calls: list | None = None


class Choice(BaseModel):
    delta: Delta = Delta()
    finish_reason: str | None = None


class Usage(BaseModel):
    prompt_tokens: int = 3
    completion_tokens: int = 2


class Chunk(BaseModel):
    choices: list[Choice]
    usage: Usage | None = None


async def run_stream(monkeypatch, module, handler, trailer, **kwargs):
    async def stream():
        yield Chunk(choices=[Choice(delta=Delta(content="ok"))])
        yield Chunk(choices=[Choice(finish_reason="stop")])
        yield Chunk(choices=trailer, usage=Usage())

    provider = AsyncMock(return_value=stream())
    outcome = AsyncMock()
    monkeypatch.setattr(module, "acompletion_with_retry", provider)
    monkeypatch.setattr(module, "record_outcome", outcome)
    extra = {"stream_options": {"include_usage": False}}
    result = handler("ollama/test", [], extra, "provider", None, "key", time.monotonic(), **kwargs)
    data = b"".join([part async for part in result])
    assert data.endswith(b"data: [DONE]\n\n")
    assert provider.await_args.kwargs["stream_options"]["include_usage"] is True
    assert extra["stream_options"]["include_usage"] is False
    outcome.assert_awaited_once()
    counts = outcome.await_args.kwargs
    assert (counts["success"], counts["in_tok"], counts["out_tok"]) == (True, 3, 2)
    return [json.loads(line[6:]) for line in data.splitlines() if line.startswith(b"data: {")]


@pytest.mark.asyncio
@pytest.mark.parametrize("include", [False, True])
@pytest.mark.parametrize("trailer", [[], [Choice()]])
async def test_accounting_independent_of_opt_in(monkeypatch, include, trailer):
    events = await run_stream(
        monkeypatch, chat, chat._stream_openai, trailer, include_usage=include
    )
    assert events[0]["choices"][0]["delta"]["content"] == "ok"
    assert events[1]["choices"][0]["finish_reason"] == "stop"
    assert len(events) == (3 if include else 2)
    assert [e["usage"] for e in events if e.get("usage")] == (
        [Usage().model_dump()] if include else []
    )


@pytest.mark.asyncio
async def test_messages_collects_empty_choices_usage(monkeypatch):
    events = await run_stream(monkeypatch, messages, messages._stream_anthropic, [])
    assert events[-2]["usage"] == {"input_tokens": 3, "output_tokens": 2}


@pytest.mark.parametrize(
    "choice",
    [
        Choice(delta=Delta(content="ok")),
        Choice(delta=Delta(tool_calls=[{}])),
        Choice(finish_reason="stop"),
    ],
)
def test_combined_chunk_preserves_choices(choice):
    chunk = Chunk(choices=[choice], usage=Usage())
    result = ollama_usage.client_chunk("ollama/test", chunk, False)
    assert result.choices == [choice]
    assert "usage" not in result.model_dump()
    assert chunk.usage == Usage()


def test_other_adapters_are_unchanged():
    extra = {"temperature": 0}
    chunk = Chunk(choices=[], usage=Usage())
    assert ollama_usage.stream_kwargs("openai/test", extra) is extra
    assert ollama_usage.client_chunk("openai/test", chunk, False) is chunk
