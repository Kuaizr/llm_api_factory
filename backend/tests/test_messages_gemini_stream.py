import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

from app.services.protocol_adapters.gemini_chat import synthetic_call_id
from app.services.protocol_adapters.messages_gemini_stream import translate_stream

_GEMINI_USAGE = {
    "promptTokenCount": 12, "toolUsePromptTokenCount": 2, "candidatesTokenCount": 3,
    "thoughtsTokenCount": 1, "cachedContentTokenCount": 4, "totalTokenCount": 18,
}
_MSG_USAGE = {"input_tokens": 5, "output_tokens": 7, "cache_read_input_tokens": 4, "cache_creation_input_tokens": 3}


def _sse(payload: dict[str, Any], event: str | None = None) -> bytes:
    prefix = f"event: {event}\n" if event is not None else ""
    return f"{prefix}data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


def _gemini(*parts: dict[str, Any], finish: str | None = None, id: str | None = "gem-native") -> bytes:
    candidate: dict[str, Any] = {"index": 0}
    if parts:
        candidate["content"] = {"role": "model", "parts": parts}
    if finish is not None:
        candidate["finishReason"] = finish
    return _sse({"candidates": [candidate], "responseId": id, "modelVersion": "native"})


def _message(kind: str, **payload: Any) -> bytes:
    return _sse({"type": kind, **payload}, kind)


def _message_start(**message: Any) -> bytes:
    return _message("message_start", message={"id": "msg-native", "type": "message", "role": "assistant",
                                              "content": [], **message})


def _block_start(index: int, **block: Any) -> bytes:
    return _message("content_block_start", index=index, content_block=block)


def _block_delta(index: int, **delta: Any) -> bytes:
    return _message("content_block_delta", index=index, delta=delta)


def _block_stop(index: int) -> bytes:
    return _message("content_block_stop", index=index)


def _message_finish(reason: str, **kwargs: Any) -> list[bytes]:
    return [_message("message_delta", delta={"stop_reason": reason, "stop_sequence": None}, **kwargs), _message("message_stop")]


def _payload(frame: bytes) -> dict[str, Any]:
    return json.loads(next(line[6:] for line in frame.splitlines() if line.startswith(b"data: ")))


async def _parts(pieces: list[bytes | str]) -> AsyncIterator[bytes | str]:
    for piece in pieces:
        yield piece


async def _translate(pieces: list[bytes | str], source: str, **kwargs: Any) -> list[bytes]:
    target = "message" if source == "gemini" else "gemini"
    return [frame async for frame in translate_stream(_parts(pieces), source, target, "client-alias", **kwargs)]


@pytest.mark.asyncio
async def test_fragmented_gemini_text_and_usage_only_tail_reports_after_clean_eof() -> None:
    raw = b"\xef\xbb\xbf: heartbeat\r\n\r\n" + b"".join([
        _sse({"usageMetadata": {"promptTokenCount": 12, "cachedContentTokenCount": 4}}),
        _gemini({"text": "你好🙂"}), _gemini({"text": " more"}, finish="STOP"),
        _sse({"usageMetadata": {k: v for k, v in _GEMINI_USAGE.items() if k not in {"promptTokenCount", "cachedContentTokenCount"}}}),
    ]).replace(b"\n", b"\r\n")
    outcomes: list[tuple[str, Any]] = []
    output = await _translate([bytes((byte,)) for byte in raw], "gemini",
                              on_native_usage=lambda usage: outcomes.append(("usage", usage)),
                              on_terminal=lambda success: outcomes.append(("terminal", success)))
    messages = [_payload(frame) for frame in output]
    assert [msg["type"] for msg in messages] == [
        "message_start", "content_block_start", "content_block_delta", "content_block_delta",
        "content_block_stop", "message_delta", "message_stop",
    ]
    assert messages[0]["message"]["id"] == "gem-native" and messages[0]["message"]["model"] == "client-alias"
    assert [messages[i]["delta"]["text"] for i in (2, 3)] == ["你好🙂", " more"]
    assert messages[-2]["delta"]["stop_reason"] == "end_turn"
    assert messages[-2]["usage"] == {"input_tokens": 10, "cache_read_input_tokens": 4, "output_tokens": 4}
    assert outcomes == [("usage", {"usageMetadata": _GEMINI_USAGE}), ("terminal", True)]


@pytest.mark.asyncio
async def test_messages_text_and_whole_gemini_tools_are_incremental_but_terminal_waits_eof() -> None:
    pulls: list[str] = []
    terminal: list[bool] = []
    usage: list[dict[str, Any]] = []

    async def upstream() -> AsyncIterator[bytes]:
        yield _message_start(usage={**_MSG_USAGE, "output_tokens": 0})
        yield _block_start(0, type="text", text="")
        yield _block_delta(0, type="text_delta", text="early")
        pulls.append("tool start")
        yield _block_stop(0)
        yield _block_start(1, type="tool_use", id="tool_a", name="lookup", input={})
        yield _block_delta(1, type="input_json_delta", partial_json='{"q":')
        yield _block_delta(1, type="input_json_delta", partial_json="1}")
        yield _block_stop(1)
        yield _block_start(2, type="tool_use", id="tool_b", name="lookup", input={"q": 2})
        yield _block_stop(2)
        pulls.append("marker")
        for frame in _message_finish("tool_use", usage={"output_tokens": 7}):
            yield frame
        yield b": allowed heartbeat\n\n"
        pulls.append("raw eof")

    stream = translate_stream(upstream(), "message", "gemini", "client-alias",
                              on_terminal=terminal.append, on_native_usage=usage.append)
    first = _payload(await anext(stream))
    assert first["candidates"][0]["content"]["parts"] == [{"text": "early"}]
    assert pulls == [] and terminal == [] and usage == []
    tool_frames = [_payload(await anext(stream)) for _ in range(2)]
    assert pulls == ["tool start"] and terminal == []
    assert [frame["candidates"][0]["content"]["parts"][0]["functionCall"] for frame in tool_frames] == [
        {"id": "tool_a", "name": "lookup", "args": {"q": 1}}, {"id": "tool_b", "name": "lookup", "args": {"q": 2}},
    ]
    terminal_frame = await anext(stream)
    assert terminal_frame.startswith(b"data: ") and terminal == [True]
    assert pulls == ["tool start", "marker", "raw eof"]
    final = _payload(terminal_frame)
    assert final["candidates"] == [{"index": 0, "finishReason": "STOP"}]
    assert final["responseId"] == "msg-native" and final["modelVersion"] == "client-alias"
    assert final["usageMetadata"] == {"promptTokenCount": 12, "candidatesTokenCount": 7, "totalTokenCount": 19,
                                      "cachedContentTokenCount": 4}
    assert usage == [{"usage": _MSG_USAGE}] and [frame async for frame in stream] == []


@pytest.mark.asyncio
async def test_gemini_same_name_native_and_synthetic_ids_and_adjacent_text() -> None:
    a = {"functionCall": {"name": "lookup", "args": {"q": 1}}}
    b = {"functionCall": {"id": "tool_b", "name": "lookup", "args": {"q": 2}}}
    frames = [_gemini({"text": "one"}, a), _gemini(b, {"text": "two"}, finish="STOP"), _sse({"usageMetadata": _GEMINI_USAGE})]
    output = [_payload(frame) for frame in await _translate(frames, "gemini")]
    starts = [frame for frame in output if frame["type"] == "content_block_start"]
    assert [frame["index"] for frame in starts] == [0, 1, 2, 3]
    assert [frame["content_block"]["type"] for frame in starts] == ["text", "tool_use", "tool_use", "text"]
    assert [frame["content_block"]["id"] for frame in starts[1:3]] == [synthetic_call_id("gem-native", 0), "tool_b"]
    assert [_payload_part["delta"]["text"] for _payload_part in output if _payload_part.get("delta", {}).get("type") == "text_delta"] == ["one", "two"]
    assert output[-2]["delta"]["stop_reason"] == "tool_use"


@pytest.mark.asyncio
async def test_gemini_fallback_identity_stable_when_native_id_arrives_late() -> None:
    call = {"functionCall": {"name": "lookup", "args": {}}}
    frames = [_gemini(call, id=None), _gemini(call, finish="STOP", id="late"), _sse({"usageMetadata": _GEMINI_USAGE})]
    output = [_payload(frame) for frame in await _translate(frames, "gemini")]
    fallback = output[0]["message"]["id"]
    assert fallback.startswith("msg_")
    ids = [frame["content_block"]["id"] for frame in output if frame["type"] == "content_block_start"]
    assert ids == [synthetic_call_id(fallback, 0), synthetic_call_id(fallback, 1)]


@pytest.mark.asyncio
async def test_truncated_text_terminal_preserves_length_in_both_directions() -> None:
    converted = await _translate([_gemini({"text": "short"}, finish="MAX_TOKENS"), _sse({"usageMetadata": _GEMINI_USAGE})], "gemini")
    assert _payload(converted[-2])["delta"]["stop_reason"] == "max_tokens"
    translated = await _translate(converted, "message")
    assert _payload(translated[-1])["candidates"][0]["finishReason"] == "MAX_TOKENS"


@pytest.mark.parametrize("source, parts", [
    ("gemini", [_gemini({"text": "partial"})]),
    ("gemini", [_gemini({"text": "finished but no usage"}, finish="STOP")]),
    ("gemini", [_gemini(finish="STOP"), _sse({"usageMetadata": {"candidatesTokenCount": 2}})]),
    ("gemini", [_gemini(finish="STOP"), b"data: partial\n"]),
    ("gemini", [_gemini(finish="STOP"), _gemini({"text": "late"})]),
    ("gemini", [_gemini(finish="SAFETY")]),
    ("gemini", [_sse({"candidates": [{"index": 1, "finishReason": "STOP"}]})]),
    ("gemini", [_sse({"candidates": [{"index": 0}, {"index": 1}]})]),
    ("gemini", [_gemini({"text": "private", "thoughtSignature": "private"}, finish="STOP")]),
    ("gemini", [_gemini({"functionCall": {"name": "run", "partialArgs": [], "willContinue": True}}, finish="STOP")]),
    ("gemini", [_gemini({"functionCall": {"name": "run", "args": {}}}, finish="MAX_TOKENS")]),
    ("gemini", [_gemini({"functionCall": {"name": "run", "id": "gemini_bridge_collision", "args": {}}}, finish="STOP")]),
    ("gemini", [_gemini(finish="STOP"), _sse({"usageMetadata": {"promptTokenCount": 1, "totalTokenCount": 2}})]),
    ("gemini", [_gemini(finish="STOP"), _sse({"error": {"message": "private"}})]),
    ("message", [_message_start(), *_message_finish("end_turn")[:-1]]),
    ("message", [_message_start(), *_message_finish("end_turn"), _message("ping")]),
    ("message", [_message_start(), *_message_finish("end_turn"), b"data: partial\n"]),
    ("message", [_message_start(), *_message_finish("refusal")]),
    ("message", [_message_start(), _block_start(0, type="thinking", thinking="private")]),
    ("message", [_message_start(), _block_start(0, type="tool_use", id="id", name="run", input={}),
                 _block_delta(0, type="input_json_delta", partial_json="{"), _block_stop(0), *_message_finish("tool_use")]),
    ("message", [_message_start(), _block_start(0, type="tool_use", id="gemini_bridge_collision", name="run", input={}),
                 _block_stop(0), *_message_finish("tool_use")]),
    ("message", [_message_start(), _message("error", error={"type": "api_error", "message": "private"})]),
])
@pytest.mark.asyncio
async def test_invalid_stream_emits_only_target_failure_not_terminal(source: str, parts: list[bytes]) -> None:
    terminal: list[bool] = []
    native_usage: list[dict[str, Any]] = []
    output = await _translate(parts, source, on_terminal=terminal.append, on_native_usage=native_usage.append)
    events = [_payload(frame) for frame in output]
    assert terminal == [False] and native_usage == [] and b"private" not in b"".join(output)
    assert sum("error" in event for event in events) == 1
    if source == "gemini":
        assert events[-1]["error"]["type"] == "api_error"
        assert not any(event.get("type") == "message_stop" for event in events)
    else:
        assert events[-1]["error"]["code"] == 502
        assert not any("finishReason" in candidate for event in events for candidate in event.get("candidates", []))


@pytest.mark.parametrize("source", ["message", "gemini"])
@pytest.mark.asyncio
async def test_transport_failure_after_native_marker_is_still_failure(source: str) -> None:
    terminal: list[bool] = []
    usage: list[dict[str, Any]] = []

    async def upstream() -> AsyncIterator[bytes]:
        if source == "gemini":
            yield _gemini(finish="STOP")
            yield _sse({"usageMetadata": _GEMINI_USAGE})
        else:
            yield _message_start(usage={**_MSG_USAGE, "output_tokens": 0})
            for frame in _message_finish("end_turn", usage={"output_tokens": 7}):
                yield frame
        raise ConnectionError("private")

    target = "gemini" if source == "message" else "message"
    output = [frame async for frame in translate_stream(upstream(), source, target, "client-alias",
                                                        on_terminal=terminal.append, on_native_usage=usage.append)]
    assert terminal == [False] and usage == []
    assert _payload(output[-1])["error"]["message"] == "Reading the upstream stream failed."


@pytest.mark.asyncio
async def test_repeated_gemini_text_deltas_do_not_retain_unbounded_fragments() -> None:
    texts = [_gemini({"text": "x"}) for _ in range(300)]
    output = [_payload(frame) for frame in await _translate([*texts, _gemini(finish="STOP"), _sse({"usageMetadata": _GEMINI_USAGE})], "gemini")]
    assert sum(frame["type"] == "content_block_start" for frame in output) == 1
    assert sum(frame["type"] == "content_block_delta" for frame in output) == 300
    assert output[-1]["type"] == "message_stop"
