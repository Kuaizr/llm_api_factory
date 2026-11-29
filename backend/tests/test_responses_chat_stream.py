import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

from app.services.protocol_adapters import responses_stream as adapter
from app.services.protocol_adapters.responses_stream import translate_stream

_DONE = b"data: [DONE]\n\n"
_START = {"id": "resp_native", "object": "response", "status": "in_progress", "output": [], "created_at": 123}
_USAGE = {
    "input_tokens": 13, "output_tokens": 3, "total_tokens": 16,
    "input_tokens_details": {"cached_tokens": 5}, "output_tokens_details": {"reasoning_tokens": 2},
}
_CHAT_USAGE = {
    "prompt_tokens": 13, "completion_tokens": 3, "total_tokens": 16,
    "prompt_tokens_details": {"cached_tokens": 5}, "completion_tokens_details": {"reasoning_tokens": 2},
}


def _response(kind: str, **fields: Any) -> bytes:
    return f"event: {kind}\ndata: {json.dumps({'type': kind, **fields}, ensure_ascii=False)}\n\n".encode()


def _chat(delta: dict[str, Any] | None, finish: str | None = None) -> bytes:
    body = {"id": "chatcmpl_native", "object": "chat.completion.chunk", "created": 321,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return f"data: {json.dumps(body)}\n\n".encode()


def _chat_usage() -> bytes:
    return f"data: {json.dumps({'choices': [], 'usage': _CHAT_USAGE})}\n\n".encode()


def _chunk(frame: bytes) -> dict[str, Any]:
    return json.loads(next(line[6:] for line in frame.splitlines() if line.startswith(b"data: ")))


async def _source(raw: list[bytes | str]) -> AsyncIterator[bytes | str]:
    for frame in raw:
        yield frame


async def _translate(raw: list[bytes | str], source: str, **kwargs: Any) -> list[bytes]:
    target = "chat" if source == "responses" else "responses"
    return [frame async for frame in translate_stream(_source(raw), source, target, "client-alias", **kwargs)]


def _native_text(*, status: str = "completed", reason: str | None = None) -> list[bytes]:
    text = {"type": "output_text", "text": "你好 world", "annotations": []}
    item = {"id": "msg_native", "type": "message", "role": "assistant", "status": status, "content": [text]}
    ref = {"output_index": 0, "item_id": item["id"], "content_index": 0}
    final = {**_START, "status": status, "output": [item], "usage": _USAGE,
             "incomplete_details": {"reason": reason} if reason else None}
    return [
        _response("response.created", response=_START),
        _response("response.in_progress", response=_START),
        _response("response.output_item.added", output_index=0, item={**item, "status": "in_progress", "content": []}),
        _response("response.content_part.added", **ref, part={**text, "text": ""}),
        _response("response.output_text.delta", **ref, delta="你好 ", logprobs=[]),
        _response("response.output_text.delta", **ref, delta="world", logprobs=[]),
        _response("response.output_text.done", **ref, text=text["text"], logprobs=[]),
        _response("response.content_part.done", **ref, part=text),
        _response("response.output_item.done", output_index=0, item=item),
        _response(f"response.{status}", response=final),
    ]


@pytest.mark.asyncio
async def test_responses_text_fragmented_sse_and_optional_late_usage() -> None:
    raw = b"\xef\xbb\xbf: ping\r\n\r\n" + b"".join(_native_text()).replace(b"\n", b"\r\n")
    stream = await _translate([bytes((byte,)) for byte in raw], "responses", include_chat_usage=True)
    assert stream[-1] == _DONE
    chunks = [_chunk(frame) for frame in stream[:-1]]
    assert {chunk["id"] for chunk in chunks} == {"resp_native"}
    assert {chunk["model"] for chunk in chunks} == {"client-alias"}
    assert {chunk["created"] for chunk in chunks} == {123}
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    assert [chunk["choices"][0]["delta"]["content"] for chunk in chunks[1:3]] == ["你好 ", "world"]
    assert chunks[3]["choices"][0]["finish_reason"] == "stop"
    assert all(chunk["usage"] is None for chunk in chunks[:-1])
    assert chunks[-1]["choices"] == [] and chunks[-1]["usage"] == _CHAT_USAGE
    stream_without_usage = await _translate(_native_text(), "responses")
    assert all("usage" not in _chunk(frame) for frame in stream_without_usage[:-1])


@pytest.mark.asyncio
async def test_responses_max_output_tokens_maps_to_chat_length() -> None:
    output = await _translate(_native_text(status="incomplete", reason="max_output_tokens"), "responses")
    assert output[-1] == _DONE
    assert _chunk(output[-2])["choices"][0]["finish_reason"] == "length"


@pytest.mark.asyncio
async def test_chat_text_named_responses_events_and_exact_completed_snapshot() -> None:
    terminal: list[bool] = []
    pulls: list[str] = []

    async def raw() -> AsyncIterator[bytes]:
        yield _chat({"role": "assistant", "content": "first"})
        pulls.append("text continuation")
        yield _chat({"content": " second"})
        yield _chat(None, "stop")
        yield _chat_usage()
        yield _DONE
        pulls.append("drain")
        yield b"data: ignored after terminal\n\n"

    translated = translate_stream(raw(), "chat", "responses", "client-alias", on_terminal=terminal.append)
    first = [await anext(translated) for _ in range(5)]
    assert pulls == [] and terminal == []
    assert _chunk(first[-1])["delta"] == "first"
    output = first + [await anext(translated) for _ in range(4)]
    assert _chunk(output[-1])["type"] == "response.output_item.done"
    assert terminal == []
    output.append(await anext(translated))
    assert terminal == [True] and pulls == ["text continuation"]
    assert [frame async for frame in translated] == []
    assert pulls == ["text continuation", "drain"]
    events = [_chunk(frame) for frame in output]
    assert [event["sequence_number"] for event in events] == list(range(len(events)))
    assert all(frame.startswith(f"event: {event['type']}\n".encode()) for frame, event in zip(output, events))
    start = events[0]["response"]
    assert start["id"] == "chatcmpl_native" and start["model"] == "client-alias" and start["output"] == []
    assert start["status"] == "in_progress" and start["usage"] is None and start["created_at"] == 321
    final = events[-1]["response"]
    assert events[-1]["type"] == "response.completed" and final["status"] == "completed"
    assert final["output"] == [events[-2]["item"]]
    assert final["output"][0]["content"][0]["text"] == "first second"
    assert final["usage"] == _USAGE


def _tool(index: int, args: str, *, id: str | None = None, name: str | None = None) -> dict[str, Any]:
    return {"index": index, "type": "function", "id": id, "function": {"name": name, "arguments": args}}


@pytest.mark.parametrize("finish", ["tool_calls", "stop"])
@pytest.mark.asyncio
async def test_parallel_chat_tools_roundtrip_preserves_call_ids_and_separate_item_ids(finish) -> None:
    raw = [
        _chat({"tool_calls": [_tool(1, '{"y":', id="call_b", name="beta")]}),
        _chat({"tool_calls": [_tool(0, '{"x":', id="call_a", name="alpha")]}),
        _chat({"tool_calls": [_tool(1, "2}"), _tool(0, "1}")]}),
        _chat({}, finish), _chat_usage(), _DONE,
    ]
    native = await _translate(raw, "chat")
    events = [_chunk(frame) for frame in native]
    final_tools = events[-1]["response"]["output"]
    assert [(tool["call_id"], tool["name"], tool["arguments"]) for tool in final_tools] == [
        ("call_a", "alpha", '{"x":1}'), ("call_b", "beta", '{"y":2}'),
    ]
    assert len({tool["id"] for tool in final_tools}) == 2
    assert all(tool["id"].startswith("fc_") and tool["id"] != tool["call_id"] for tool in final_tools)
    assert [event["item_id"] for event in events if event["type"] == "response.function_call_arguments.delta"] == [
        final_tools[0]["id"], final_tools[1]["id"], final_tools[1]["id"], final_tools[0]["id"],
    ]
    translated = await _translate(native, "responses", include_chat_usage=True)
    assert translated[-1] == _DONE
    chunks = [_chunk(frame) for frame in translated[:-1]]
    deltas = [choice["delta"] for chunk in chunks for choice in chunk["choices"]]
    calls = [call for delta in deltas for call in delta.get("tool_calls", [])]
    assert [(call["index"], call["id"]) for call in calls if "id" in call] == [(0, "call_a"), (1, "call_b")]
    assert "".join(call["function"]["arguments"] for call in calls if call["index"] == 0) == '{"x":1}'
    assert "".join(call["function"]["arguments"] for call in calls if call["index"] == 1) == '{"y":2}'
    assert chunks[-2]["choices"][0]["finish_reason"] == "tool_calls"
    assert chunks[-1]["usage"] == _CHAT_USAGE


@pytest.mark.asyncio
async def test_chat_length_emits_named_responses_incomplete_terminal() -> None:
    output = await _translate([_chat({"content": "brief"}), _chat({}, "length"), _DONE], "chat")
    terminal = _chunk(output[-1])
    assert terminal["type"] == "response.incomplete"
    assert terminal["response"]["incomplete_details"] == {"reason": "max_output_tokens"}
    assert terminal["response"]["status"] == "incomplete"
    assert terminal["response"]["output"][0]["content"][0]["text"] == "brief"
    assert _DONE not in output


@pytest.mark.parametrize("source, raw", [
    ("chat", [_chat({"content": "partial"}), _chat({}, "stop")]),
    ("chat", [_chat({"content": "partial"}), _DONE]),
    ("chat", [_chat({}, "content_filter"), _DONE]),
    ("chat", [_chat({"reasoning_content": "hidden"}), _chat({}, "stop"), _DONE]),
    ("chat", [_chat({"tool_calls": [_tool(0, "{", id="c", name="f")]}), _chat({}, "tool_calls"), _DONE]),
    ("chat", [_chat({"tool_calls": [_tool(1, "{}", id="c", name="f")]}), _chat({}, "tool_calls"), _DONE]),
    ("chat", [_chat({"content": "valid", "tool_calls": [_tool(0, "{}", id="c", name="f"), _tool(1, "{}", id="c", name="other")]})]),
    ("responses", _native_text()[:-1]),
    ("responses", _native_text()[:-2] + _native_text()[-1:]),
    ("responses", _native_text()[:-1] + [_DONE]),
    ("responses", _native_text(status="incomplete", reason="content_filter")),
    ("responses", [_response("response.created", response=_START), _response("response.failed", response={"error": "private"})]),
    ("responses", [_response("response.created", response=_START), _response("response.output_item.added", output_index=0, item={"type": "reasoning", "id": "rs_1"})]),
    ("responses", [b"event: response.created\ndata: \xff\n\n"]),
])
@pytest.mark.asyncio
async def test_invalid_or_unsupported_stream_never_reports_success(source: str, raw: list[bytes]) -> None:
    terminal: list[bool] = []
    output = await _translate(raw, source, on_terminal=terminal.append)
    assert terminal == [False]
    assert _DONE not in output and b"private" not in b"".join(output)
    payloads = [_chunk(frame) for frame in output]
    if source == "chat":
        assert payloads[-1]["type"] == "error"
        assert {"response.completed", "response.incomplete"}.isdisjoint(event["type"] for event in payloads)
        assert [event["sequence_number"] for event in payloads] == list(range(len(payloads)))
    else:
        assert payloads[-1]["error"]["code"] == "stream_translation_error"
        assert not any(choice["finish_reason"] for event in payloads for choice in event.get("choices", []))


@pytest.mark.asyncio
async def test_bounded_retained_state_breaks_without_draining(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter, "_MAX_BYTES", 4)
    pulls: list[str] = []

    async def raw() -> AsyncIterator[bytes]:
        yield _chat({"content": "abcd"})
        yield _chat({"content": "e"})
        pulls.append("never read")
        yield _DONE

    upstream = raw()
    try:
        output = [frame async for frame in translate_stream(upstream, "chat", "responses", "alias")]
    finally:
        await upstream.aclose()
    assert pulls == []
    assert "exceeds its limit" in _chunk(output[-1])["message"]


@pytest.mark.asyncio
async def test_chat_length_roundtrip_preserves_partial_tool_arguments() -> None:
    native = await _translate([
        _chat({"tool_calls": [_tool(0, '{"unfinished":', id="call_a", name="run")]}),
        _chat({}, "length"), _DONE,
    ], "chat")
    final = _chunk(native[-1])["response"]
    assert final["status"] == "incomplete"
    assert final["output"][0]["arguments"] == '{"unfinished":'
    reverse = await _translate(native, "responses")
    assert reverse[-1] == _DONE and _chunk(reverse[-2])["choices"][0]["finish_reason"] == "length"


@pytest.mark.asyncio
async def test_responses_envelope_echo_is_allowlisted_and_empty_success_has_message() -> None:
    native = await _translate([_chat({}, "stop"), _DONE], "chat", request_echo={
        "model": "should-not-replace", "status": "should-not-replace", "output": ["should-not-replace"],
        "input": "should-not-echo", "store": True, "max_output_tokens": 64,
        "parallel_tool_calls": False, "tool_choice": "required", "tools": [],
    })
    for event in (_chunk(native[0]), _chunk(native[-1])):
        response = event["response"]
        assert response["model"] == "client-alias" and response["store"] is False
        assert "input" not in response and b"should-not" not in b"".join(native)
        assert response["max_output_tokens"] == 64 and response["parallel_tool_calls"] is False
        assert response["tool_choice"] == "required"
    assert _chunk(native[-1])["response"]["output"][0]["content"][0]["text"] == ""
    assert (await _translate(native, "responses"))[-1] == _DONE
