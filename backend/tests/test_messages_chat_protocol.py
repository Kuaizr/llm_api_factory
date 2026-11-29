import json
from copy import deepcopy

import pytest

from app.services.protocol_adapters.messages_chat import (
    UnsupportedProtocolFeature,
    convert_request,
    convert_response,
)


def text(value):
    return {"type": "text", "text": value}


def chat_call(call_id, arguments='{"city":"杭州"}'):
    return {"id": call_id, "type": "function", "function": {"name": "weather", "arguments": arguments}}


def message_call(call_id):
    return {"type": "tool_use", "id": call_id, "name": "weather", "input": {"city": "杭州"}}


def chat_request(**fields):
    return {"model": "alias", "messages": [{"role": "user", "content": "Hello"}], **fields}


def message_request(**fields):
    return {"model": "alias", "messages": [{"role": "user", "content": "Hello"}], "max_tokens": 50, **fields}


def test_message_client_metadata_is_not_forwarded():
    payload = message_request(metadata={"user_id": "isolated-client"}, stream=True)
    converted = convert_request(payload, "message", "chat", "upstream")
    assert "metadata" not in converted and "user" not in converted
    assert payload["metadata"] == {"user_id": "isolated-client"}


@pytest.mark.parametrize("metadata", [{"other": "value"}, {"user_id": ["bad"]}])
def test_unsupported_message_metadata_is_rejected(metadata):
    with pytest.raises(UnsupportedProtocolFeature, match="metadata"):
        convert_request(message_request(metadata=metadata), "message", "chat", "upstream")


def chat_response(*, finish="stop", **message):
    return {
        "id": "opaque-chat-id", "object": "chat.completion", "model": "upstream",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hi", **message}, "finish_reason": finish}],
        "usage": {"prompt_tokens": 14, "completion_tokens": 3, "total_tokens": 17, "prompt_tokens_details": {"cached_tokens": 9}},
    }


def message_response(*, finish="end_turn", **fields):
    return {
        "id": "opaque-message-id", "type": "message", "role": "assistant", "model": "upstream",
        "content": [text("Hi")], "stop_reason": finish, "stop_sequence": None,
        "usage": {"input_tokens": 5, "output_tokens": 3, "cache_read_input_tokens": 9, "cache_creation_input_tokens": 2},
        **fields,
    }


def test_chat_to_messages_round_trip_preserves_tools_and_history():
    schema = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"], "additionalProperties": False}
    payload = chat_request(
        messages=[
            {"role": "system", "content": "Instruction"},
            {"role": "system", "content": [text("Another instruction")]},
            {"role": "user", "content": [text("Forecast please")]},
            {"role": "assistant", "content": "I'll look it up", "tool_calls": [chat_call("first"), chat_call("second")]},
            {"role": "tool", "tool_call_id": "first", "content": "Sunny"},
            {"role": "tool", "tool_call_id": "second", "content": [text("Also "), text("sunny")]},
            {"role": "user", "content": "Thanks"},
        ],
        tools=[{"type": "function", "function": {"name": "weather", "description": "Forecast", "parameters": schema, "strict": True}}],
        tool_choice={"type": "function", "function": {"name": "weather"}},
        parallel_tool_calls=False, max_completion_tokens=60, stop="END", stream=True,
        stream_options={"include_usage": False}, temperature=0.2, top_p=0.7, n=1,
    )
    original = deepcopy(payload)
    converted = convert_request(payload, "chat", "message", "claude")
    assert payload == original
    assert converted["model"] == "claude"
    assert converted["system"] == [text("Instruction"), text("Another instruction")]
    assert converted["messages"][1]["content"] == [text("I'll look it up"), message_call("first"), message_call("second")]
    assert converted["messages"][2]["content"] == [
        {"type": "tool_result", "tool_use_id": "first", "content": "Sunny"},
        {"type": "tool_result", "tool_use_id": "second", "content": "Also sunny"},
        text("Thanks"),
    ]
    assert converted["tool_choice"] == {"type": "tool", "name": "weather", "disable_parallel_tool_use": True}
    assert converted["tools"] == [{"name": "weather", "description": "Forecast", "input_schema": schema, "strict": True}]
    assert converted["tools"][0]["input_schema"] is not schema
    assert converted["max_tokens"] == 60
    assert converted["stop_sequences"] == ["END"]
    assert converted["temperature"] == 0.2
    assert converted["top_p"] == 0.7
    assert "stream_options" not in converted

    round_trip = convert_request(converted, "message", "chat", "chat-model")
    assert round_trip["model"] == "chat-model"
    assert round_trip["stream_options"] == {"include_usage": True}
    assert round_trip["tool_choice"] == payload["tool_choice"]
    assert round_trip["parallel_tool_calls"] is False
    assert round_trip["tools"] == payload["tools"]
    assert round_trip["max_completion_tokens"] == 60
    assert "max_tokens" not in round_trip
    assert round_trip["stop"] == ["END"]
    assert [item["role"] for item in round_trip["messages"]] == ["system", "system", "user", "assistant", "tool", "tool", "user"]
    assert json.loads(round_trip["messages"][3]["tool_calls"][0]["function"]["arguments"]) == {"city": "杭州"}
    assert round_trip["messages"][5] == {"role": "tool", "tool_call_id": "second", "content": "Also sunny"}


@pytest.mark.parametrize(("chat", "message"), [("auto", "auto"), ("required", "any"), ("none", "none")])
def test_simple_tool_choices(chat, message):
    assert convert_request(chat_request(tool_choice=chat), "chat", "message", "m")["tool_choice"] == {"type": message}
    assert convert_request(message_request(tool_choice={"type": message}), "message", "chat", "m")["tool_choice"] == chat


def test_defaults_and_text_only():
    assert convert_request(chat_request(), "chat", "message", "m") == {
        "model": "m", "messages": [{"role": "user", "content": [text("Hello")]}], "max_tokens": 4096,
    }
    assert convert_request(message_request(system="Be helpful"), "message", "chat", "m") == {
        "model": "m", "messages": [{"role": "system", "content": "Be helpful"}, {"role": "user", "content": "Hello"}], "max_completion_tokens": 50,
    }


def test_response_translation_preserves_opaque_message_and_tool_ids_and_usage():
    result = convert_response(chat_response(finish="tool_calls", tool_calls=[chat_call("id-x")], refusal=None), "chat", "message", "public")
    assert result == {
        "id": "opaque-chat-id", "type": "message", "role": "assistant", "model": "public",
        "content": [text("Hi"), message_call("id-x")], "stop_reason": "tool_use", "stop_sequence": None,
        "usage": {"input_tokens": 5, "output_tokens": 3, "cache_read_input_tokens": 9},
    }
    result = convert_response(message_response(finish="tool_use", content=[text("Hi "), message_call("toolu-x"), text("there")]), "message", "chat", "public")
    assert result["id"] == "opaque-message-id"
    assert result["model"] == "public"
    assert result["object"] == "chat.completion"
    assert result["created"] > 0
    assert result["choices"][0]["finish_reason"] == "tool_calls"
    message = result["choices"][0]["message"]
    assert message["content"] == "Hi there"
    assert message["tool_calls"][0]["id"] == "toolu-x"
    assert json.loads(message["tool_calls"][0]["function"]["arguments"]) == {"city": "杭州"}
    assert result["usage"] == {"prompt_tokens": 16, "completion_tokens": 3, "total_tokens": 19, "prompt_tokens_details": {"cached_tokens": 9}}


@pytest.mark.parametrize(("source", "target", "payload", "expected"), [
    ("chat", "message", chat_response(), "end_turn"),
    ("chat", "message", chat_response(finish="length"), "max_tokens"),
    ("message", "chat", message_response(), "stop"),
    ("message", "chat", message_response(finish="stop_sequence", stop_sequence="END"), "stop"),
    ("message", "chat", message_response(finish="max_tokens"), "length"),
])
def test_finish_translation(source, target, payload, expected):
    result = convert_response(payload, source, target, "public")
    assert (result["stop_reason"] if target == "message" else result["choices"][0]["finish_reason"]) == expected


@pytest.mark.parametrize(("source", "target", "payload", "error"), [
    ("chat", "message", chat_request(n=2), "n:"),
    ("chat", "message", chat_request(response_format={"type": "json_object"}), "unsupported fields"),
    ("chat", "message", chat_request(stream_options={"include_usage": True}), "requires stream=true"),
    ("chat", "message", chat_request(messages=[{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "<private>"}}]}]), "messages"),
    ("message", "chat", message_request(thinking={"type": "enabled"}), "unsupported fields"),
    ("message", "chat", message_request(stop_sequences=["a", "b", "c", "d", "e"]), "at most four"),
    ("message", "chat", message_request(messages=[{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "is_error": True}]}]), "is_error"),
])
def test_unsupported_requests_are_explicit(source, target, payload, error):
    with pytest.raises(UnsupportedProtocolFeature, match=error) as exc:
        convert_request(payload, source, target, "test")
    assert "<private>" not in str(exc.value)


@pytest.mark.parametrize(("source", "target", "payload", "error"), [
    ("chat", "message", chat_response(finish="content_filter"), "finish_reason"),
    ("chat", "message", chat_response(refusal="text"), "unsupported fields"),
    ("chat", "message", chat_response(finish="tool_calls", tool_calls=[chat_call("id", "[")]), "arguments"),
    ("chat", "message", chat_response(finish="tool_calls", tool_calls=[chat_call("id", '{"x":NaN}')]), "arguments"),
    ("chat", "message", {**chat_response(), "choices": []}, "exactly one completion"),
    ("chat", "message", {**chat_response(), "usage": None}, "usage"),
    ("message", "chat", message_response(finish="pause_turn"), "stop_reason"),
    ("message", "chat", message_response(content=[{"type": "thinking", "thinking": "text"}]), r"content\[0\]"),
])
def test_unsupported_responses_are_explicit(source, target, payload, error):
    with pytest.raises(UnsupportedProtocolFeature, match=error):
        convert_response(payload, source, target, "test")


def test_messages_history_can_replay_trailing_text_after_streamed_tools():
    payload = message_request(messages=[
        {"role": "user", "content": "Forecast please"},
        {"role": "assistant", "content": [text("I checked. "), message_call("a"), message_call("b"), text("Both are sunny.")]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "a", "content": "Sunny"},
            {"type": "tool_result", "tool_use_id": "b", "content": "Sunny"},
        ]},
    ])
    history = convert_request(payload, "message", "chat", "m")["messages"]
    assert history[1]["content"] == "I checked. Both are sunny."
    assert [call["id"] for call in history[1]["tool_calls"]] == ["a", "b"]
    assert [result["tool_call_id"] for result in history[2:]] == ["a", "b"]


@pytest.mark.parametrize(("source", "target", "payload", "error"), [
    ("chat", "message", chat_response(finish="tool_calls"), "requires a tool call"),
    ("message", "chat", message_response(finish="tool_use"), "requires a tool call"),
    ("chat", "message", chat_response(finish="tool_calls", tool_calls=[chat_call("a"), chat_call("a")]), "duplicate tool call IDs"),
    ("message", "chat", message_response(finish="tool_use", content=[message_call("a"), message_call("a")]), "duplicate tool call IDs"),
])
def test_tool_finish_and_call_ids_are_validated(source, target, payload, error):
    with pytest.raises(UnsupportedProtocolFeature, match=error):
        convert_response(payload, source, target, "m")


def test_invalid_protocol_pairs_are_rejected():
    with pytest.raises(UnsupportedProtocolFeature, match="protocol"):
        convert_request(chat_request(), "chat", "chat", "m")
    with pytest.raises(UnsupportedProtocolFeature, match="protocol"):
        convert_response(chat_response(), "response", "message", "m")
