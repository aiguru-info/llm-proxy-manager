"""Translate the gateway's Chat Completions SSE into Responses events."""

import json
import time
import uuid
from collections.abc import AsyncIterator

from fastapi.responses import StreamingResponse
from openai._streaming import SSEDecoder


def _id(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:24]}"


class _ResponseEvents:
    def __init__(self, model):
        self.response = {
            "id": _id("resp"),
            "object": "response",
            "created_at": int(time.time()),
            "model": model,
            "status": "in_progress",
            "output": [],
            "usage": None,
            "error": None,
            "incomplete_details": None,
        }
        self.sequence = 0
        self.positions = {}
        self.finish_reason = None

    def event(self, kind, **fields):
        payload = {"type": kind, "sequence_number": self.sequence, **fields}
        self.sequence += 1
        return f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()

    def append_item(self, key, item):
        output = self.response["output"]
        index = len(output)
        self.positions[key] = index
        output.append(item)
        return self.event("response.output_item.added", output_index=index, item=item)

    def text_delta(self, field, value):
        if "message" not in self.positions:
            yield self.append_item(
                "message",
                {
                    "type": "message",
                    "role": "assistant",
                    "id": _id("msg"),
                    "status": "in_progress",
                    "content": [],
                },
            )
        index = self.positions["message"]
        item = self.response["output"][index]
        parts = item["content"]
        kind = "output_text" if field == "text" else "refusal"
        part_index = next((i for i, p in enumerate(parts) if p["type"] == kind), len(parts))
        where = {"output_index": index, "item_id": item["id"], "content_index": part_index}
        if part_index == len(parts):
            part = {"type": kind, field: ""}
            if field == "text":
                part["annotations"] = []
            parts.append(part)
            yield self.event("response.content_part.added", **where, part=part)
        parts[part_index][field] += value
        yield self.event(f"response.{kind}.delta", **where, delta=value)

    def tool_delta(self, call):
        key = ("tool", call["index"])
        fn = call.get("function") or {}
        if key not in self.positions:
            yield self.append_item(
                key,
                {
                    "type": "function_call",
                    "id": _id("fc"),
                    "call_id": call.get("id") or _id("call"),
                    "name": fn.get("name") or "",
                    "arguments": "",
                    "status": "in_progress",
                },
            )
        elif fn.get("name"):
            self.response["output"][self.positions[key]]["name"] += fn["name"]
        index = self.positions[key]
        item = self.response["output"][index]
        if call.get("id"):
            item["call_id"] = call["id"]
        if fn.get("arguments"):
            item["arguments"] += fn["arguments"]
            yield self.event(
                "response.function_call_arguments.delta",
                output_index=index,
                item_id=item["id"],
                delta=fn["arguments"],
            )

    def chunk(self, data):
        if data.get("error") is not None:
            raise ValueError("upstream stream reported failure")
        if data.get("model"):
            self.response["model"] = data["model"]
        usage = data.get("usage")
        if usage:
            self.response["usage"] = {
                "input_tokens": usage.get("prompt_tokens", 0),
                "output_tokens": usage.get("completion_tokens", 0),
                "total_tokens": usage.get("total_tokens", 0),
            }
        for choice in data.get("choices", []):
            if choice.get("index", 0) != 0:
                continue
            delta = choice.get("delta") or {}
            if delta.get("content"):
                yield from self.text_delta("text", delta["content"])
            if delta.get("refusal"):
                yield from self.text_delta("refusal", delta["refusal"])
            for call in delta.get("tool_calls") or []:
                yield from self.tool_delta(call)
            if choice.get("finish_reason"):
                self.finish_reason = choice["finish_reason"]

    def terminal(self):
        reason = {"length": "max_output_tokens", "content_filter": "content_filter"}.get(
            self.finish_reason
        )
        if self.finish_reason is None:
            raise ValueError("upstream stream ended before a finish reason")
        status = "incomplete" if reason else "completed"
        for index, item in enumerate(self.response["output"]):
            where = {"output_index": index, "item_id": item["id"]}
            for i, part in enumerate(item.get("content", [])):
                field = "text" if part["type"] == "output_text" else "refusal"
                yield self.event(
                    f"response.{part['type']}.done",
                    **where,
                    content_index=i,
                    **{field: part[field]},
                )
                yield self.event("response.content_part.done", **where, content_index=i, part=part)
            if item["type"] == "function_call":
                yield self.event(
                    "response.function_call_arguments.done",
                    **where,
                    name=item["name"],
                    arguments=item["arguments"],
                )
            item["status"] = status
            yield self.event("response.output_item.done", output_index=index, item=item)
        self.response["status"] = status
        self.response["incomplete_details"] = {"reason": reason} if reason else None
        yield self.event(f"response.{status}", response=self.response)


async def translate_stream(source, model) -> AsyncIterator[bytes]:
    events = _ResponseEvents(model)

    async def chunks():
        async for chunk in source:
            yield chunk.encode() if isinstance(chunk, str) else bytes(chunk)

    try:
        yield events.event("response.created", response=events.response)
        yield events.event("response.in_progress", response=events.response)
        async for sse in SSEDecoder().aiter_bytes(chunks()):
            if sse.data == "[DONE]":
                break
            if sse.data:
                for event in events.chunk(sse.json()):
                    yield event
        for event in events.terminal():
            yield event
    except Exception:
        events.response.update(
            status="failed",
            error={
                "code": "server_error",
                "message": "Upstream stream failed or ended unexpectedly.",
            },
        )
        yield events.event("response.failed", response=events.response)
    finally:
        close = getattr(source, "aclose", None)
        if close is not None:
            await close()


def responses_stream(chat_response, model):
    headers = dict(chat_response.headers)
    for name in ("content-length", "content-type"):
        headers.pop(name, None)
    return StreamingResponse(
        translate_stream(chat_response.body_iterator, model),
        headers=headers,
        media_type="text/event-stream",
        background=chat_response.background,
    )
