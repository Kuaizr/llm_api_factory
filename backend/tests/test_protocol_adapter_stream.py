import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

from app.services.protocol_adapters import stream as adapter
from app.services.protocol_adapters.stream import translate_stream


def _chat(delta: dict[str, Any], finish: str | None = None) -> bytes:
    payload = {
        "id": "chatcmpl-original",
        "object": "chat.completion.chunk",
        "model": "upstream-model",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


def _msg(kind: str, **fields: Any) -> bytes:
    return f"event: {kind}\ndata: {json.dumps({'type': kind, **fields})}\n\n".encode()


def _tool(index: int, part: str, id: str | None = None, name: str | None = None) -> dict[str, Any]:
    return {"index": index, "id": id, "function": {"name": name, "arguments": part}}


def _payload(output: bytes) -> dict[str, Any]:
    return json.loads(next(line[6:] for line in output.splitlines() if line.startswith(b"data: ")))


async def _iter(parts: list[bytes | str]) -> AsyncIterator[bytes | str]:
    for part in parts:
        yield part


async def _translate(parts: list[bytes | str], source: str) -> list[bytes]:
    return [item async for item in translate_stream(_iter(parts), source, "message" if source == "chat" else "chat", "client-model")]


@pytest.mark.asyncio
async def test_chat_text_fragmented_sse_and_late_usage() -> None:
    raw = (
        b"\xef\xbb\xbf: heartbeat\r\n\r\n"
        b'id: sse-id-is-not-the-completion-id\r\n'
        b'data: {"id":"chat-byte","choices":\r\n'
        + 'data: [{"delta":{"role":"assistant","content":"世界🙂"}}]}\r\n\r\n'.encode()
        + b'data: {"choices":[{"delta":null,"finish_reason":"length"}]}\r\r'
        b'data: {"choices":[],"usage":{"prompt_tokens":8,"completion_tokens":4,"prompt_tokens_details":{"cached_tokens":5}}}\n\n'
        b"data: [DONE]\n\n"
    )
    output = await _translate([bytes((value,)) for value in raw], "chat")
    events = [_payload(event) for event in output]
    assert [event["type"] for event in events] == [
        "message_start", "content_block_start", "content_block_delta", "content_block_stop", "message_delta", "message_stop",
    ]
    assert all(frame.startswith(f"event: {event['type']}\n".encode()) for frame, event in zip(output, events))
    assert events[0]["message"]["id"] == "chat-byte"
    assert events[0]["message"]["model"] == "client-model"
    assert events[2]["delta"] == {"type": "text_delta", "text": "世界🙂"}
    assert events[-2]["delta"] == {"stop_reason": "max_tokens", "stop_sequence": None}
    assert events[-2]["usage"] == {"input_tokens": 3, "output_tokens": 4, "cache_read_input_tokens": 5}


@pytest.mark.asyncio
async def test_chat_parallel_tools_keep_legal_message_block_order_without_delaying_first_tool() -> None:
    pulls: list[str] = []
    terminal: list[bool] = []

    async def upstream() -> AsyncIterator[bytes]:
        yield _chat({"content": "Checking"})
        # Tool one is listed ahead of tool zero and interleaves with its arguments.
        yield _chat({"tool_calls": [_tool(1, '{"y":', "call_second", "second"), _tool(0, '{"x":', "call_first", "first")]})
        pulls.append("continuations")
        yield _chat({"tool_calls": [_tool(1, "2}"), _tool(0, "1}")]})
        yield _chat({}, "tool_calls") + b"data: [DONE]\n\n"
        pulls.append("drain")
        yield b"data: ignored post-terminal bytes\n\n"

    stream = translate_stream(upstream(), "chat", "message", "client-model", on_terminal=terminal.append)
    early = [_payload(await anext(stream)) for _ in range(6)]
    assert pulls == []
    assert early[3] == {"type": "content_block_stop", "index": 0}
    assert early[4]["content_block"] == {"type": "tool_use", "id": "call_first", "name": "first", "input": {}}
    assert early[5] == {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"x":'}}
    rest = [_payload(await anext(stream)) for _ in range(7)]
    assert terminal == []  # The client has not yet received the success marker.
    rest.append(_payload(await anext(stream)))
    assert terminal == [True]
    assert pulls == ["continuations"]
    assert [frame async for frame in stream] == []
    assert pulls == ["continuations", "drain"]
    assert terminal == [True]
    assert [event["type"] for event in rest] == [
        "content_block_delta", "content_block_stop", "content_block_start", "content_block_delta", "content_block_delta", "content_block_stop", "message_delta", "message_stop",
    ]
    assert [event["index"] for event in rest[:-2]] == [1, 1, 2, 2, 2, 2]
    assert rest[2]["content_block"]["id"] == "call_second"
    assert [event["delta"]["partial_json"] for event in (rest[0], rest[3], rest[4])] == ["1}", '{"y":', "2}"]
    assert rest[-2]["delta"]["stop_reason"] == "tool_use"


@pytest.mark.asyncio
async def test_chat_interleaved_text_is_preserved_after_the_tool_block() -> None:
    output = await _translate([
        _chat({"content": "before "}),
        _chat({"tool_calls": [_tool(0, "{", "call_0", "run")]}),
        _chat({"content": "after", "tool_calls": [_tool(0, "}")]}),
        _chat({}, "tool_calls"),
        b"data: [DONE]\n\n",
    ], "chat")
    events = [_payload(frame) for frame in output]
    assert [event["content_block"]["type"] for event in events if event["type"] == "content_block_start"] == [
        "text", "tool_use", "text",
    ]
    assert [event["index"] for event in events if event["type"] == "content_block_stop"] == [0, 1, 2]
    assert [event["delta"]["text"] for event in events if event.get("delta", {}).get("type") == "text_delta"] == [
        "before ", "after",
    ]


@pytest.mark.asyncio
async def test_messages_text_and_multiple_tools_translate_with_independent_tool_indices() -> None:
    frames = [
        _msg("ping"),
        _msg("message_start", message={"id": "msg-original", "role": "assistant", "model": "native", "content": [], "usage": {
            "input_tokens": 3, "output_tokens": 1, "cache_read_input_tokens": 4, "cache_creation_input_tokens": 5,
        }}),
        _msg("content_block_start", index=0, content_block={"type": "text", "text": "Already "}),
        _msg("content_block_delta", index=0, delta={"type": "text_delta", "text": "here"}),
        _msg("content_block_stop", index=0),
        _msg("content_block_start", index=1, content_block={"type": "tool_use", "id": "toolu_one", "name": "query", "input": {}}),
        _msg("content_block_delta", index=1, delta={"type": "input_json_delta", "partial_json": '{"n":'}),
        _msg("ping"),
        _msg("content_block_delta", index=1, delta={"type": "input_json_delta", "partial_json": "2}"}),
        _msg("content_block_stop", index=1),
        _msg("content_block_start", index=2, content_block={"type": "tool_use", "id": "toolu_two", "name": "status", "input": {}}),
        _msg("content_block_stop", index=2),
        _msg("message_delta", delta={"stop_reason": "tool_use", "stop_sequence": None}, usage={"output_tokens": 8}),
        _msg("message_stop"),
    ]
    stream = translate_stream(_iter([frame.decode() for frame in frames]), "message", "chat", "client-model")
    # The first tool fragment is consumable before its second half or block stop.
    first = [_payload(await anext(stream)) for _ in range(5)]
    assert first[-1]["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"] == '{"n":'
    rest = [frame async for frame in stream]
    assert rest[-1] == b"data: [DONE]\n\n"
    chunks = [*first, *(_payload(frame) for frame in rest[:-1])]
    assert {chunk["id"] for chunk in chunks} == {"msg-original"}
    assert {chunk["model"] for chunk in chunks} == {"client-model"}
    assert len({chunk["created"] for chunk in chunks}) == 1
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    assert [chunk["choices"][0]["delta"]["content"] for chunk in chunks[1:3]] == ["Already ", "here"]
    calls = [chunk["choices"][0]["delta"]["tool_calls"][0] for chunk in chunks[3:-2]]
    assert [call["index"] for call in calls] == [0, 0, 0, 1, 1]
    assert [call.get("id") for call in calls] == ["toolu_one", None, None, "toolu_two", None]
    assert [call["function"]["arguments"] for call in calls] == ["", '{"n":', "2}", "", "{}"]
    assert chunks[-2]["choices"][0]["finish_reason"] == "tool_calls"
    assert chunks[-1]["choices"] == []
    assert chunks[-1]["usage"] == {
        "prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20,
        "prompt_tokens_details": {"cached_tokens": 4},
    }


@pytest.mark.parametrize("source, frames", [
    ("chat", [_chat({"content": "partial"}), _chat({}, "stop")]),  # no [DONE]
    ("chat", [_chat({"content": "partial"}), b"data: [DONE]\n\n"]),  # no finish reason
    ("chat", [_chat({}, "stop"), b"data: [DONE]\n"]),  # unterminated frame
    ("chat", [_chat({"refusal": "cannot"}), _chat({}, "stop"), b"data: [DONE]\n\n"]),
    ("chat", [_chat({}, "content_filter"), b"data: [DONE]\n\n"]),
    ("chat", [_chat({"tool_calls": [_tool(0, '{"x":', "call_1", "tool")]}), _chat({}, "tool_calls"), b"data: [DONE]\n\n"]),
    ("chat", [b'data: {"error":{"message":"internal detail"}}\n\n']),
    ("message", [_msg("message_start", message={"id": "msg"}), _msg("message_delta", delta={"stop_reason": "end_turn"})]),
    ("message", [_msg("message_start", message={"id": "msg"}), _msg("message_stop")]),
    ("message", [_msg("message_start", message={"id": "msg"}), _msg("content_block_start", index=0, content_block={"type": "thinking"})]),
    ("message", [b'event: error\ndata: {"type":"error","error":{"message":"internal detail"}}\n\n']),
    ("message", [b'data: \xff\n\n']),
])
@pytest.mark.asyncio
async def test_translation_errors_never_emit_terminal_success(source: str, frames: list[bytes]) -> None:
    output = await _translate(frames, source)
    assert b"data: [DONE]\n\n" not in output
    assert b"internal detail" not in b"".join(output)
    payloads = [_payload(frame) for frame in output]
    assert payloads[-1]["error"]["type"] == "api_error"
    assert sum("error" in payload for payload in payloads) == 1
    if source == "chat":
        assert output[-1].startswith(b"event: error\n")
        assert not {"message_delta", "message_stop"}.intersection(payload["type"] for payload in payloads)
    else:
        assert all(choice["finish_reason"] is None for payload in payloads for choice in payload.get("choices", []))


@pytest.mark.asyncio
async def test_upstream_read_failure_is_translated_without_leaking_details() -> None:
    async def upstream() -> AsyncIterator[bytes]:
        yield _chat({"content": "ok"})
        raise ConnectionError("internal detail")

    output = [item async for item in translate_stream(upstream(), "chat", "message", "client-model")]
    assert _payload(output[-2])["delta"]["text"] == "ok"
    assert _payload(output[-1]) == {
        "type": "error", "error": {"type": "api_error", "message": "Reading the upstream stream failed."},
    }


@pytest.mark.asyncio
async def test_failed_translation_signals_terminal_error_without_draining() -> None:
    terminal: list[bool] = []
    pulls: list[str] = []

    async def upstream() -> AsyncIterator[bytes]:
        yield _msg("message_start", message={"id": "msg"})
        yield _msg("message_delta", delta={"stop_reason": "refusal"})
        pulls.append("unexpected drain")
        yield _msg("message_stop")

    source = upstream()
    try:
        stream = translate_stream(source, "message", "chat", "client-model", on_terminal=terminal.append)
        assert _payload(await anext(stream))["choices"][0]["delta"]["role"] == "assistant"
        assert terminal == []
        assert "error" in _payload(await anext(stream))
        assert terminal == [False]
        assert [frame async for frame in stream] == []
        assert pulls == []
    finally:
        await source.aclose()


@pytest.mark.parametrize("frames", [
    [b"data: abcdefg", b"hijklmnopq"],  # One unterminated line, split across reads.
    [b"data: 1\n", b"data: 2\n", b"data: 3\n\n"],  # Small lines, oversized event.
])
@pytest.mark.asyncio
async def test_overlong_sse_frame_is_rejected(monkeypatch: pytest.MonkeyPatch, frames: list[bytes]) -> None:
    monkeypatch.setattr(adapter, "_MAX_FRAME_BYTES", 19)
    output = await _translate(frames, "chat")
    assert len(output) == 1
    assert "frame exceeds" in _payload(output[0])["error"]["message"]


@pytest.mark.parametrize("source, frames, limit, maximum", [
    ("chat", [
        _chat({"tool_calls": [_tool(0, "{}", "c", "f")]}),
        _chat({"content": "abcde"}),
    ], "_MAX_BUFFERED_BYTES", 8),
    ("chat", [
        _chat({"tool_calls": [_tool(0, "{", "c", "f")]}),
        _chat({"tool_calls": [_tool(0, "}")]}),
    ], "_MAX_BUFFERED_PARTS", 3),
    ("message", [
        _msg("message_start", message={"id": "msg"}),
        _msg("content_block_start", index=0, content_block={"type": "tool_use", "id": "c", "name": "f"}),
        _msg("content_block_delta", index=0, delta={"type": "input_json_delta", "partial_json": "{"}),
        _msg("content_block_delta", index=0, delta={"type": "input_json_delta", "partial_json": "}"}),
    ], "_MAX_BUFFERED_BYTES", 1),
])
@pytest.mark.asyncio
async def test_retained_fragment_budget(
    monkeypatch: pytest.MonkeyPatch, source: str, frames: list[bytes], limit: str, maximum: int,
) -> None:
    monkeypatch.setattr(adapter, limit, maximum)
    output = await _translate(frames, source)
    assert "Buffered stream fragments exceed" in _payload(output[-1])["error"]["message"]


@pytest.mark.asyncio
async def test_sparse_chat_tool_index_hits_tool_limit() -> None:
    output = await _translate([_chat({"tool_calls": [_tool(999_999, "{}", "c", "f")]})], "chat")
    assert "Too many tool calls" in _payload(output[-1])["error"]["message"]
