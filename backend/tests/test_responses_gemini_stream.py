import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

from app.services.protocol_adapters.gemini_chat import synthetic_call_id
from app.services.protocol_adapters.responses_gemini_stream import translate_stream

_GEMINI_USAGE = {"promptTokenCount": 10, "toolUsePromptTokenCount": 3, "candidatesTokenCount": 4,
                 "thoughtsTokenCount": 2, "cachedContentTokenCount": 5, "totalTokenCount": 19}
_RESPONSES_USAGE = {"input_tokens": 13, "input_tokens_details": {"cached_tokens": 5, "cache_write_tokens": 2},
                    "output_tokens": 6, "output_tokens_details": {"reasoning_tokens": 2}, "total_tokens": 19}


def _sse(body: dict[str, Any], event: str | None = None) -> bytes:
    prefix = f"event: {event}\n" if event else ""
    return f"{prefix}data: {json.dumps(body, ensure_ascii=False)}\n\n".encode()


def _g(*parts: dict[str, Any], finish: str | None = None, id: str = "gem-native") -> bytes:
    candidate: dict[str, Any] = {"index": 0}
    if parts:
        candidate["content"] = {"role": "model", "parts": parts}
    if finish is not None:
        candidate["finishReason"] = finish
    return _sse({"responseId": id, "candidates": [candidate]})


def _r(kind: str, **fields: Any) -> bytes:
    return _sse({"type": kind, **fields}, kind)


def _r_start(**resource: Any) -> bytes:
    return _r("response.created", response={"id": "resp-native", "object": "response", "created_at": 123,
                                             "status": "in_progress", "output": [], **resource})


def _r_end(items: list[dict[str, Any]], status: str = "completed", **resource: Any) -> bytes:
    return _r(f"response.{status}", response={"id": "resp-native", "object": "response", "status": status,
                                               **{"output": items, "usage": _RESPONSES_USAGE, **resource}})


def _tool(index: int, call: str, arguments: str, name: str = "lookup") -> tuple[bytes, dict[str, Any]]:
    item = {"id": f"fc_{index}", "type": "function_call", "status": "completed", "call_id": call,
            "name": name, "arguments": arguments}
    return _r("response.output_item.added", output_index=index, item={**item, "status": "in_progress", "arguments": ""}), item


def _args(index: int, value: str) -> bytes:
    return _r("response.function_call_arguments.delta", output_index=index, item_id=f"fc_{index}", delta=value)


def _tool_done(index: int, item: dict[str, Any]) -> list[bytes]:
    return [
        _r("response.function_call_arguments.done", output_index=index, item_id=item["id"], name=item["name"], arguments=item["arguments"]),
        _r("response.output_item.done", output_index=index, item=item),
    ]


def _text(index: int, text: str, status: str = "completed") -> tuple[list[bytes], dict[str, Any]]:
    part = {"type": "output_text", "text": text, "annotations": [], "logprobs": []}
    item = {"id": f"msg_{index}", "type": "message", "status": status, "role": "assistant", "content": [part]}
    at = {"output_index": index, "item_id": item["id"], "content_index": 0}
    return [
        _r("response.output_item.added", output_index=index, item={**item, "status": "in_progress", "content": []}),
        _r("response.content_part.added", **at, part={**part, "text": ""}),
        _r("response.output_text.delta", **at, delta=text),
        _r("response.output_text.done", **at, text=text),
        _r("response.content_part.done", **at, part=part),
        _r("response.output_item.done", output_index=index, item=item),
    ], item


def _payload(frame: bytes) -> dict[str, Any]:
    return json.loads(next(line[6:] for line in frame.splitlines() if line.startswith(b"data: ")))


async def _parts(chunks: list[bytes | str]) -> AsyncIterator[bytes | str]:
    for chunk in chunks:
        yield chunk


async def _translate(chunks: list[bytes | str], source: str, **kwargs: Any) -> list[bytes]:
    target = "gemini" if source == "responses" else "responses"
    return [frame async for frame in translate_stream(_parts(chunks), source, target, "client-alias", **kwargs)]


def _gemini_parts(frame: bytes) -> list[dict[str, Any]]:
    return _payload(frame)["candidates"][0].get("content", {}).get("parts", [])


@pytest.mark.asyncio
async def test_gemini_late_usage_becomes_responses_usage_at_clean_eof() -> None:
    raw = b"\xef\xbb\xbf: heartbeat\r\n\r\n" + b"".join([
        _sse({"usageMetadata": {"promptTokenCount": 10, "cachedContentTokenCount": 5}}),
        _g({"text": "你好🙂"}), _g({"text": " more"}, finish="STOP"),
        _sse({"usageMetadata": {k: v for k, v in _GEMINI_USAGE.items() if k not in {"promptTokenCount", "cachedContentTokenCount"}}}),
    ]).replace(b"\n", b"\r\n")
    outcomes: list[tuple[str, Any]] = []
    output = await _translate([bytes((byte,)) for byte in raw], "gemini",
                              on_native_usage=lambda usage: outcomes.append(("usage", usage)),
                              on_terminal=lambda success: outcomes.append(("terminal", success)),
                              request_echo={"max_output_tokens": 50, "tool_choice": "required", "input": "not echoed"})
    events = [_payload(frame) for frame in output]
    assert [event["sequence_number"] for event in events] == list(range(len(events)))
    assert all(frame.startswith(f"event: {event['type']}\n".encode()) for frame, event in zip(output, events))
    assert events[0]["response"]["id"] == "gem-native" and events[0]["response"]["usage"] is None
    assert [event["delta"] for event in events if event["type"] == "response.output_text.delta"] == ["你好🙂", " more"]
    terminal = events[-1]["response"]
    assert terminal["status"] == "completed" and terminal["model"] == "client-alias"
    assert terminal["output"][0]["content"][0]["text"] == "你好🙂 more"
    assert terminal["usage"] == {**_RESPONSES_USAGE, "input_tokens_details": {"cached_tokens": 5, "cache_write_tokens": 0}}
    assert terminal["max_output_tokens"] == 50 and terminal["tool_choice"] == "required"
    assert b"not echoed" not in b"".join(output)
    assert outcomes == [("usage", {"usageMetadata": _GEMINI_USAGE}), ("terminal", True)]


@pytest.mark.asyncio
async def test_responses_interleaved_parallel_tools_emit_whole_gemini_calls_in_addition_order() -> None:
    a, item_a = _tool(0, "call_a", '{"x":1}')
    b, item_b = _tool(1, "call_b", '{"x":2}')
    text, item_text = _text(2, "following text")
    checks: list[str] = []
    terminal: list[bool] = []
    usage: list[dict[str, Any]] = []

    async def raw() -> AsyncIterator[bytes]:
        yield _r_start()
        yield a
        yield _args(0, '{"x":')
        yield b
        yield _args(1, '{"x":2}')
        for frame in _tool_done(1, item_b):
            yield frame
        for frame in text:
            yield frame
        checks.append("first closes")
        yield _args(0, "1}")
        for frame in _tool_done(0, item_a):
            yield frame
        checks.append("native terminal")
        yield _r_end([item_a, item_b, item_text])
        yield b": clean tail\n\n"
        checks.append("raw eof")

    stream = translate_stream(raw(), "responses", "gemini", "client-alias",
                              on_terminal=terminal.append, on_native_usage=usage.append)
    calls = [_gemini_parts(await anext(stream))[0]["functionCall"] for _ in range(2)]
    assert calls == [{"id": "call_a", "name": "lookup", "args": {"x": 1}}, {"id": "call_b", "name": "lookup", "args": {"x": 2}}]
    assert _gemini_parts(await anext(stream)) == [{"text": "following text"}]
    assert checks == ["first closes"] and terminal == [] and usage == []
    final = _payload(await anext(stream))
    assert checks == ["first closes", "native terminal", "raw eof"]
    assert terminal == [True] and usage == [{"usage": _RESPONSES_USAGE}]
    assert final["responseId"] == "resp-native" and final["modelVersion"] == "client-alias"
    assert final["candidates"] == [{"index": 0, "finishReason": "STOP"}]
    assert final["usageMetadata"] == {"promptTokenCount": 13, "candidatesTokenCount": 4, "totalTokenCount": 19,
                                      "cachedContentTokenCount": 5, "thoughtsTokenCount": 2}
    assert [frame async for frame in stream] == []


@pytest.mark.asyncio
async def test_gemini_correlation_ids_survive_distinct_responses_output_items() -> None:
    native = [
        _g({"functionCall": {"name": "lookup", "args": {"x": 1}}}),
        _g({"functionCall": {"id": "provided", "name": "lookup", "args": {"x": 2}}}, finish="STOP"),
        _sse({"usageMetadata": _GEMINI_USAGE}),
    ]
    responses = [_payload(frame) for frame in await _translate(native, "gemini")]
    calls = responses[-1]["response"]["output"]
    assert [call["call_id"] for call in calls] == [synthetic_call_id("gem-native", 0), "provided"]
    assert [call["name"] for call in calls] == ["lookup", "lookup"]
    assert len({call["id"] for call in calls}) == 2 and all(call["id"] != call["call_id"] for call in calls)
    assert [json.loads(call["arguments"]) for call in calls] == [{"x": 1}, {"x": 2}]


@pytest.mark.asyncio
async def test_visible_text_length_roundtrip_preserves_non_normal_finish() -> None:
    native = await _translate([_g({"text": "short"}, finish="MAX_TOKENS"), _sse({"usageMetadata": _GEMINI_USAGE})], "gemini")
    terminal = _payload(native[-1])
    assert terminal["type"] == "response.incomplete"
    assert terminal["response"]["incomplete_details"] == {"reason": "max_output_tokens"}
    converted = await _translate(native, "responses")
    assert _payload(converted[-1])["candidates"][0]["finishReason"] == "MAX_TOKENS"
    assert _gemini_parts(converted[0]) == [{"text": "short"}]


@pytest.mark.parametrize("source, raw", [
    ("gemini", [_g({"text": "no terminal"}), _sse({"usageMetadata": _GEMINI_USAGE})]),
    ("gemini", [_g(finish="STOP")]),
    ("gemini", [_g(finish="STOP"), _sse({"usageMetadata": {"totalTokenCount": 2}})]),
    ("gemini", [_g(finish="STOP"), _sse({"usageMetadata": _GEMINI_USAGE}), b"data: partial\n"]),
    ("gemini", [_g(finish="STOP"), _g({"text": "must not reach client"})]),
    ("gemini", [_g({"text": "confidential", "thought": False}, finish="STOP")]),
    ("gemini", [_g({"functionCall": {"name": "lookup", "willContinue": True}}, finish="STOP")]),
    ("gemini", [_sse({"candidates": [{"index": 1, "finishReason": "STOP"}]})]),
    ("gemini", [_g(finish="SAFETY")]),
    ("responses", [_r_start()]),
    ("responses", [_r_start(), _r_end([], usage=None)]),
    ("responses", [_r_start(), _r_end([]), b"data: [DONE]\n\n"]),
    ("responses", [_r_start(), _r_end([])[:-1]]),
    ("responses", [_r_start(), _r_end([]), _r("response.failed", response={"error": {"message": "confidential"}})]),
    ("responses", [_r_start(), _r_end([], "incomplete", incomplete_details={"reason": "content_filter"})]),
    ("responses", [_r_start(previous_response_id="confidential"), _r_end([])]),
    ("responses", [_r_start(), _r("response.output_item.added", output_index=0, item={"type": "reasoning", "id": "rs_1"})]),
    ("responses", [_r_start(), _r_end([], "incomplete", incomplete_details={"reason": "max_output_tokens"}, usage={"input_tokens": 3, "output_tokens": 1, "total_tokens": 100})]),
])
@pytest.mark.asyncio
async def test_invalid_or_incomplete_stream_does_not_acknowledge_success(source: str, raw: list[bytes]) -> None:
    terminal: list[bool] = []
    usage: list[dict[str, Any]] = []
    result = await _translate(raw, source, on_terminal=terminal.append, on_native_usage=usage.append)
    events = [_payload(frame) for frame in result]
    assert terminal == [False] and usage == []
    assert b"confidential" not in b"".join(result)
    if source == "gemini":
        assert events[-1]["type"] == "error"
        assert [event["sequence_number"] for event in events] == list(range(len(events)))
        assert {"response.completed", "response.incomplete"}.isdisjoint(event["type"] for event in events)
    else:
        assert events[-1]["error"]["status"] == "UNAVAILABLE"
        assert not any("finishReason" in candidate for event in events for candidate in event.get("candidates", []))


@pytest.mark.parametrize("source", ["gemini", "responses"])
@pytest.mark.asyncio
async def test_raw_failure_after_native_lifecycle_terminal_is_not_semantic_success(source: str) -> None:
    terminal: list[bool] = []
    snapshots: list[dict[str, Any]] = []

    async def raw() -> AsyncIterator[bytes]:
        if source == "gemini":
            yield _g(finish="STOP")
            yield _sse({"usageMetadata": _GEMINI_USAGE})
        else:
            yield _r_start()
            yield _r_end([])
        raise ConnectionError("confidential")

    target = "gemini" if source == "responses" else "responses"
    result = [frame async for frame in translate_stream(raw(), source, target, "client-alias",
                                                        on_terminal=terminal.append, on_native_usage=snapshots.append)]
    assert terminal == [False] and snapshots == []
    error = _payload(result[-1])
    reason = error["message"] if target == "responses" else error["error"]["message"]
    assert reason == "Reading the upstream stream failed."
