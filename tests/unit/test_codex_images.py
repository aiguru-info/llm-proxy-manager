"""Synthetic Chat and Responses image inputs for the Codex path."""

import json
import logging
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api.responses import _translate_request
from app.config import settings
from app.providers.codex_translate import chat_completions_to_responses
from app.routing.router import RouteResult
from tests.unit.test_local_batch import gateway as gateway

URL = "HTTPS://images.invalid/picture?a=1&b=2"
DATA = "data:image/png;base64,AA=="


def test_mixed_images_preserve_order_and_only_forward_image_fields(caplog, capsys):
    caplog.set_level(logging.DEBUG)
    content = [
        "See ",
        {"type": "text", "text": "first"},
        {"type": "image_url", "image_url": {"url": URL, "detail": "low", "note": "private"}},
        {"type": "text", "text": " then "},
        {"type": "image_url", "image_url": {"url": DATA, "detail": "high"}},
        " last",
    ]
    body = {"messages": [{"role": "user", "content": content}], "store": True}
    original = deepcopy(body)
    result = chat_completions_to_responses(body)
    assert body == original
    assert result["store"] is False
    assert result["input"][0]["content"] == [
        {"type": "input_text", "text": "See first"},
        {"type": "input_image", "image_url": URL, "detail": "low"},
        {"type": "input_text", "text": " then "},
        {"type": "input_image", "image_url": DATA, "detail": "high"},
        {"type": "input_text", "text": " last"},
    ]
    output = capsys.readouterr()
    for value in (URL, DATA, "private"):
        assert value not in caplog.text + output.out + output.err


@pytest.mark.parametrize("source", [URL, {"url": URL}, {"url": URL, "detail": ["unknown"]}])
def test_image_only_user_message(source):
    content = [{"type": "image_url", "image_url": source}]
    out = chat_completions_to_responses({"messages": [{"role": "user", "content": content}]})
    assert out["input"] == [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_image", "image_url": URL, "detail": "auto"}],
        }
    ]


def test_unsupported_images_and_non_user_roles_do_not_forward_image_data():
    bad = [
        None,
        {},
        {"url": "  "},
        {"url": [URL]},
        "file:///sample",
        "data:text/plain,ignored",
        "https://",
        "data:image/",
    ]
    unsupported = [{"type": "image_url", "image_url": source} for source in bad]
    unsupported.append({"type": "image", "source": {"data": DATA}})
    messages = [{"role": "user", "content": unsupported}, {"role": "user", "content": None}]
    for role in ("system", "assistant", "tool"):
        content = [{"type": "text", "text": role}, {"type": "image_url", "image_url": URL}]
        messages.append({"role": role, "content": content})
    out = chat_completions_to_responses({"messages": messages})
    assert out["instructions"] == "system"
    assert [m["content"] for m in out["input"]] == [
        [{"type": "output_text", "text": "assistant"}],
        [{"type": "input_text", "text": "[tool_result] tool"}],
    ]


def test_responses_through_chat_to_codex_preserves_image_positions_and_detail():
    content = [
        {"type": "input_image", "image_url": URL, "detail": "original"},
        {"type": "input_text", "text": "a"},
        {"type": "input_text", "text": "b"},
        {"type": "input_image", "image_url": DATA, "detail": "auto"},
        {"type": "input_text", "text": "c"},
    ]
    source = {"input": [{"role": "user", "content": content}]}
    original = deepcopy(source)
    chat = _translate_request(source)
    result = chat_completions_to_responses(chat)
    assert original == source
    assert result["input"][0]["content"] == [
        content[0],
        {"type": "input_text", "text": "a\nb"},
        content[3],
        content[4],
    ]


@pytest.mark.parametrize("mode", ["strip", "transcribe", "native"])
async def test_codex_dispatch_respects_vision_decision(gateway, monkeypatch, mode):
    client, _, _ = gateway
    provider = SimpleNamespace(
        id="test", name="fixture", provider_type="ChatGPT-oauth-plan", memory_disabled=True
    )
    route = RouteResult(
        provider=provider,
        profile=SimpleNamespace(provider_type=provider.provider_type, context_length=8192),
        litellm_model="gpt-4o",
        litellm_kwargs={},
        unmet_hints=[],
        cot_engaged=False,
        tool_emulation_engaged=False,
        vision_stripped=mode != "native",
        capability_header="fixture",
    )
    monkeypatch.setattr(settings, "vision_route_enabled", mode == "transcribe")
    transcript = [{"role": "user", "content": "synthetic caption"}]
    transcribe = AsyncMock(return_value=(transcript, 1))
    monkeypatch.setattr("app.api.vision_route.transcribe_openai", transcribe)
    monkeypatch.setattr(
        "app.api._request_pipeline.select_provider_with_503", AsyncMock(return_value=route)
    )
    dispatch = AsyncMock(return_value={"choices": [{"message": {"content": "ok"}}]})
    monkeypatch.setattr("app.api._codex_oauth_dispatch.dispatch_codex_oauth", dispatch)
    image = {"type": "input_image", "image_url": DATA, "detail": "low"}
    response = await client.post(
        "/v1/responses",
        json={"model": "gpt-4o", "input": [{"role": "user", "content": [image]}]},
    )
    assert response.status_code == 200
    dispatch.assert_awaited_once()
    body = dispatch.await_args.kwargs["body"]
    content = chat_completions_to_responses(body)["input"][0]["content"]
    if mode == "native":
        assert content == [image]
    else:
        assert DATA not in json.dumps(body)
        assert content[0]["type"] == "input_text"
    if mode == "transcribe":
        transcribe.assert_awaited_once()
        assert content[0]["text"] == "synthetic caption"
    else:
        transcribe.assert_not_awaited()
