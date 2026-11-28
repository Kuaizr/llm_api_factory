import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

from app.services.protocol_adapters import gemini_stream as adapter
from app.services.protocol_adapters.gemini_chat import synthetic_call_id
from app.services.protocol_adapters.gemini_stream import translate_stream

_DONE = b"data: [DONE]\n\n"
_NATIVE_USAGE = {
    "promptTokenCount": 11, "toolUsePromptTokenCount": 2, "candidatesTokenCount": 4,
    "thoughtsTokenCount": 1, "cachedContentTokenCount": 3, "totalTokenCount": 18,
}
_CHAT_USAGE = {
    "prompt_tokens": 13, "completion_tokens": 5, "total_tokens": 18,
    "prompt_tokens_details": {"cached_tokens": 3}, "completion_tokens_details": {"reasoning_tokens": 1},
}


def _sse(payload: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


def _gemini(*parts: dict[str, Any], finish: str | None = None, id: str | None = "gemini-response") -> bytes:
    candidate: dict[str, Any] = {"index": 0}
    if parts:
        candidate["content"] = {"role": "model", "parts": parts}
    if finish is not None:
        candidate["finishReason"] = finish
    return _sse({"candidates": [candidate], "responseId": id, "modelVersion": "native-model"})


def _chat(delta: dict[str, Any] | None, finish: str | None = None) -> bytes:
    return _sse({"id": "chatcmpl-native", "object": "chat.completion.chunk", "model": "native-model",
                 "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})


def _tool(index: int, args: str, *, id: str | None = None, name: str | None = None) -> dict[str, Any]:
    return {"index": index, "id": id, "type": "function", "function": {"name": name, "arguments": args}}


def _payload(frame: bytes) -> dict[str, Any]:
    assert frame.startswith(b"data: ") and frame.endswith(b"\n\n")
    return json.loads(frame[6:-2])


async def _source(parts: list[bytes | str]) -> AsyncIterator[bytes | str]:
    for part in parts:
        yield part


async def _translate(parts: list[bytes | str], source: str, **kwargs: Any) -> list[bytes]:
    target = "gemini" if source == "chat" else "chat"
    return [frame async for frame in translate_stream(_source(parts), source, target, "client-model", **kwargs)]


@pytest.mark.asyncio
async def test_gemini_fragmented_text_and_usage_tail() -> None:
    initial_usage = _sse({"usageMetadata": {"promptTokenCount": 11, "cachedContentTokenCount": 3}})
    late_usage = _sse({"usageMetadata": {key: value for key, value in _NATIVE_USAGE.items()
                                         if key not in ("promptTokenCount", "cachedContentTokenCount")}})
    raw = b"\xef\xbb\xbf: heartbeat\n\n" + initial_usage + _gemini({"text": "你好🙂"}) + _gemini(finish="STOP") + late_usage
    raw = raw.replace(b"\n", b"\r\n")
    observations: list[tuple[str, Any]] = []
    translated = await _translate(
        [bytes((b,)) for b in raw], "gemini", include_chat_usage=True,
        on_native_usage=lambda usage: observations.append(("usage", usage)),
        on_terminal=lambda success: observations.append(("terminal", success)),
    )
    assert translated[-1] == _DONE
    assert observations == [("usage", {"usageMetadata": _NATIVE_USAGE}), ("terminal", True)]
    chunks = [_payload(frame) for frame in translated[:-1]]
    assert {chunk["id"] for chunk in chunks} == {"gemini-response"}
    assert {chunk["model"] for chunk in chunks} == {"client-model"}
    assert len({chunk["created"] for chunk in chunks}) == 1
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    assert chunks[1]["choices"][0]["delta"]["content"] == "你好🙂"
    assert chunks[2]["choices"][0]["finish_reason"] == "stop"
    assert all(chunk["usage"] is None for chunk in chunks[:-1])
    assert chunks[-1]["choices"] == []
    assert chunks[-1]["usage"] == _CHAT_USAGE


@pytest.mark.asyncio
async def test_gemini_text_arrives_before_raw_eof_and_done_only_after_eof() -> None:
    pulls: list[str] = []
    terminal: list[bool] = []

    async def raw() -> AsyncIterator[bytes]:
        yield _gemini({"text": "available"}, id=None)
        pulls.append("finish")
        yield _gemini(finish="MAX_TOKENS", id=None)
        pulls.append("clean eof")

    stream = translate_stream(raw(), "gemini", "chat", "client-model", on_terminal=terminal.append)
    start = _payload(await anext(stream))
    content = _payload(await anext(stream))
    assert start["id"].startswith("chatcmpl-") and content["id"] == start["id"]
    assert content["choices"][0]["delta"]["content"] == "available"
    assert pulls == []
    finish = _payload(await anext(stream))
    assert terminal == [] and pulls == ["finish", "clean eof"]
    assert finish["choices"][0]["finish_reason"] == "length"
    assert await anext(stream) == _DONE and terminal == [True]
    assert [frame async for frame in stream] == []


@pytest.mark.asyncio
async def test_gemini_native_and_synthetic_parallel_call_ids() -> None:
    native = [_gemini({"text": "Look up"}, {"functionCall": {"name": "lookup", "args": {"x": 1}}}),
              _gemini({"functionCall": {"id": "provided", "name": "lookup"}}, finish="STOP")]
    translated = await _translate(native, "gemini")
    assert translated[-1] == _DONE
    choices = [_payload(frame)["choices"][0] for frame in translated[:-1]]
    calls = [choice["delta"]["tool_calls"][0] for choice in choices if "tool_calls" in choice["delta"]]
    assert [call["index"] for call in calls] == [0, 1]
    assert [call["id"] for call in calls] == [synthetic_call_id("gemini-response", 0), "provided"]
    assert [json.loads(call["function"]["arguments"]) for call in calls] == [{"x": 1}, {}]
    assert choices[-1]["finish_reason"] == "tool_calls"
    assert all("usage" not in _payload(frame) for frame in translated[:-1])


@pytest.mark.asyncio
async def test_gemini_idless_calls_keep_stable_scope_even_when_response_id_arrives_late() -> None:
    call = {"functionCall": {"name": "lookup", "args": {}}}
    output = await _translate([_gemini(call, id=None), _gemini(call, finish="STOP", id="late-response-id")], "gemini")
    chunks = [_payload(frame) for frame in output[:-1]]
    ids = {chunk["id"] for chunk in chunks}
    assert len(ids) == 1
    response_id = ids.pop()
    assert response_id.startswith("chatcmpl-")
    deltas = [choice["delta"] for chunk in chunks for choice in chunk["choices"]]
    calls = [tool for delta in deltas for tool in delta.get("tool_calls", [])]
    assert [tool["id"] for tool in calls] == [synthetic_call_id(response_id, i) for i in range(2)]


@pytest.mark.asyncio
async def test_chat_parallel_tool_arguments_and_usage_become_whole_gemini_parts() -> None:
    pulls: list[str] = []
    terminal: list[bool] = []

    async def raw() -> AsyncIterator[bytes]:
        yield _chat({"content": "preparing"})
        pulls.append("calls")
        yield _chat({"tool_calls": [_tool(1, '{"y":', id="call_b", name="beta")]})
        yield _chat({"tool_calls": [_tool(0, '{"x":', id="call_a", name="alpha")]})
        yield _chat({"tool_calls": [_tool(0, "1}"), _tool(1, "2}")]})
        yield _chat(None, "tool_calls")
        yield _sse({"choices": [], "usage": _CHAT_USAGE})
        yield _DONE
        yield b": a complete comment after [DONE]\n\n"
        pulls.append("clean eof")

    stream = translate_stream(raw(), "chat", "gemini", "client-model", on_terminal=terminal.append)
    first = _payload(await anext(stream))
    assert pulls == [] and terminal == []
    assert first["candidates"][0]["content"] == {"role": "model", "parts": [{"text": "preparing"}]}
    tools = [_payload(await anext(stream)), _payload(await anext(stream))]
    assert pulls == ["calls", "clean eof"] and terminal == []
    calls = [frame["candidates"][0]["content"]["parts"][0]["functionCall"] for frame in tools]
    assert calls == [{"id": "call_a", "name": "alpha", "args": {"x": 1}},
                     {"id": "call_b", "name": "beta", "args": {"y": 2}}]
    final = _payload(await anext(stream))
    assert terminal == [True]
    assert final["candidates"] == [{"index": 0, "finishReason": "STOP"}]
    assert final["responseId"] == "chatcmpl-native" and final["modelVersion"] == "client-model"
    assert final["usageMetadata"] == {"promptTokenCount": 13, "candidatesTokenCount": 4,
                                      "totalTokenCount": 18, "cachedContentTokenCount": 3, "thoughtsTokenCount": 1}
    assert [frame async for frame in stream] == []


@pytest.mark.asyncio
async def test_chat_length_maps_to_gemini_max_tokens() -> None:
    translated = await _translate([_chat({"content": "truncated"}), _chat({}, "length"), _DONE], "chat")
    assert _payload(translated[-1])["candidates"][0]["finishReason"] == "MAX_TOKENS"
    assert _DONE not in translated


@pytest.mark.asyncio
async def test_empty_chat_success_has_an_explicit_empty_gemini_text_part() -> None:
    result = await _translate([_chat({}, "stop"), _DONE], "chat")
    assert len(result) == 1
    assert _payload(result[0])["candidates"] == [{
        "index": 0, "finishReason": "STOP", "content": {"role": "model", "parts": [{"text": ""}]},
    }]


@pytest.mark.parametrize("source, parts", [
    ("gemini", [_gemini({"text": "partial"})]),
    ("gemini", [_gemini(finish="STOP"), b"data: incomplete\n"]),
    ("gemini", [_gemini(finish="STOP"), _gemini({"text": "late"})]),
    ("gemini", [_gemini(finish="SAFETY")]),
    ("gemini", [_sse({"promptFeedback": {"blockReason": "SAFETY"}, "candidates": []})]),
    ("gemini", [_sse({"candidates": [{"index": 1, "finishReason": "STOP"}]})]),
    ("gemini", [_sse({"candidates": [{"index": 0}, {"index": 1}]})]),
    ("gemini", [_gemini({"text": "secret", "thoughtSignature": "hidden"}, finish="STOP")]),
    ("gemini", [_gemini({"text": "secret", "thought": True}, finish="STOP")]),
    ("gemini", [_gemini({"text": "also unsupported", "thought": False}, finish="STOP")]),
    ("gemini", [_gemini(finish="STOP"), _sse({"unknownExtension": "unsupported"})]),
    ("gemini", [_gemini({"functionCall": {"name": "run", "partialArgs": [], "willContinue": True}}, finish="STOP")]),
    ("gemini", [_gemini(finish="STOP"), _sse({"usageMetadata": {"promptTokenCount": 2, "totalTokenCount": 1}})]),
    ("gemini", [_gemini({"functionCall": {"id": "call", "name": "run", "args": {}}}, finish="MAX_TOKENS")]),
    ("gemini", [_gemini({"functionCall": {"id": "gemini_bridge_collision", "name": "run"}}, finish="STOP")]),
    ("gemini", [_gemini({"text": "ok"}), _gemini(finish="STOP", id="different")]),
    ("gemini", [_gemini(finish="STOP"), _sse({"error": {"message": "private upstream detail"}})]),
    ("chat", [_chat({"content": "partial"}), _chat({}, "stop")]),
    ("chat", [_chat({}, "stop"), _DONE, b"data: incomplete\n"]),
    ("chat", [_chat({}, "stop"), _DONE, _chat({"content": "late"})]),
    ("chat", [_chat({"content": "partial"}), _DONE]),
    ("chat", [_chat({}, "content_filter"), _DONE]),
    ("chat", [_chat({"reasoning_content": "secret"}), _chat({}, "stop"), _DONE]),
    ("chat", [_chat({"tool_calls": [_tool(0, "{", id="c", name="f")]}), _chat({}, "tool_calls"), _DONE]),
    ("chat", [_chat({"tool_calls": [_tool(0, "[]", id="c", name="f")]}), _chat({}, "tool_calls"), _DONE]),
    ("chat", [_chat({"tool_calls": [_tool(0, "{}", id="gemini_bridge_collision", name="f")]}), _chat({}, "tool_calls"), _DONE]),
    ("chat", [_chat({"tool_calls": [_tool(1, "{}", id="c", name="f")]}), _chat({}, "tool_calls"), _DONE]),
])
@pytest.mark.asyncio
async def test_invalid_streams_never_emit_success(source: str, parts: list[bytes]) -> None:
    terminal: list[bool] = []
    usage: list[dict[str, Any]] = []
    output = await _translate(parts, source, on_terminal=terminal.append, on_native_usage=usage.append)
    assert terminal == [False] and usage == [] and _DONE not in output
    assert b"private upstream detail" not in b"".join(output)
    payloads = [_payload(frame) for frame in output]
    assert sum("error" in frame for frame in payloads) == 1
    if source == "gemini":
        assert payloads[-1]["error"]["code"] == "stream_translation_error"
        assert not any(choice["finish_reason"] for frame in payloads for choice in frame.get("choices", []))
    else:
        assert payloads[-1]["error"]["code"] == 502
        assert not any("finishReason" in candidate for frame in payloads for candidate in frame.get("candidates", []))


@pytest.mark.parametrize("source", ["chat", "gemini"])
@pytest.mark.asyncio
async def test_transport_error_after_native_finish_is_not_success(source: str) -> None:
    terminal: list[bool] = []

    async def raw() -> AsyncIterator[bytes]:
        if source == "chat":
            yield _chat({}, "stop")
            yield _DONE
        else:
            yield _gemini(finish="STOP")
        raise ConnectionError("private upstream detail")

    target = "gemini" if source == "chat" else "chat"
    output = [item async for item in translate_stream(raw(), source, target, "client-model", on_terminal=terminal.append)]
    assert terminal == [False] and _DONE not in output
    assert _payload(output[-1])["error"]["message"] == "Reading the upstream stream failed."


@pytest.mark.asyncio
async def test_fragment_limit_fails_without_draining(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter, "_MAX_RETAINED_BYTES", 4)
    pulls: list[str] = []

    async def raw() -> AsyncIterator[bytes]:
        yield _chat({"tool_calls": [_tool(0, '{"a":', id="c", name="f")]})
        pulls.append("not read")
        yield _DONE

    upstream = raw()
    try:
        output = [frame async for frame in translate_stream(upstream, "chat", "gemini", "client-model")]
    finally:
        await upstream.aclose()
    assert len(output) == 1 and pulls == []
    assert "exceeds its limit" in _payload(output[0])["error"]["message"]
