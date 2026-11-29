import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

from app.services.protocol_adapters import messages_responses_stream as adapter
from app.services.protocol_adapters.messages_responses_stream import translate_stream

_MSG_USAGE = {"input_tokens": 3, "output_tokens": 8, "cache_read_input_tokens": 4, "cache_creation_input_tokens": 5}
_RESP_USAGE = {"input_tokens": 12, "input_tokens_details": {"cached_tokens": 4, "cache_write_tokens": 5}, "output_tokens": 8,
               "output_tokens_details": {"reasoning_tokens": 2}, "total_tokens": 20}


def _wire(event: str, **payload: Any) -> bytes:
    return f"event: {event}\ndata: {json.dumps({'type': event, **payload}, ensure_ascii=False)}\n\n".encode()


def _message_start(**message: Any) -> bytes:
    return _wire("message_start", message={"id": "msg_native", "type": "message", "role": "assistant",
                                           "stop_reason": None, "stop_sequence": None, "content": [], **message})


def _text(index: int, text: str) -> list[bytes]:
    return [
        _wire("content_block_start", index=index, content_block={"type": "text", "text": ""}),
        _wire("content_block_delta", index=index, delta={"type": "text_delta", "text": text}),
        _wire("content_block_stop", index=index),
    ]


def _tool_start(index: int, id: str, name: str = "lookup", **kwargs: Any) -> bytes:
    return _wire("content_block_start", index=index, content_block={"type": "tool_use", "id": id, "name": name, "input": {}, **kwargs})


def _tool_delta(index: int, fragment: str) -> bytes:
    return _wire("content_block_delta", index=index, delta={"type": "input_json_delta", "partial_json": fragment})


def _message_finish(reason: str, sequence: str | None = None, **kwargs: Any) -> list[bytes]:
    return [_wire("message_delta", delta={"stop_reason": reason, "stop_sequence": sequence}, **kwargs), _wire("message_stop")]


def _response_created(**kwargs: Any) -> bytes:
    return _wire("response.created", response={"id": "resp_native", "object": "response", "status": "in_progress",
                                               "output": [], "created_at": 100, **kwargs})


def _response_terminal(output: list[dict[str, Any]], status: str = "completed", **kwargs: Any) -> bytes:
    return _wire(f"response.{status}", response={"id": "resp_native", "object": "response", "status": status, "output": output, **kwargs})


def _r_tool(index: int, id: str, call: str, arguments: str) -> tuple[bytes, dict[str, Any]]:
    item = {"type": "function_call", "id": id, "call_id": call, "name": "lookup", "arguments": arguments, "status": "completed"}
    initial = {**item, "status": "in_progress", "arguments": ""}
    return _wire("response.output_item.added", output_index=index, item=initial), item


def _r_args(index: int, id: str, fragment: str) -> bytes:
    return _wire("response.function_call_arguments.delta", output_index=index, item_id=id, delta=fragment)


def _r_done(index: int, item: dict[str, Any]) -> list[bytes]:
    return [
        _wire("response.function_call_arguments.done", output_index=index, item_id=item["id"], name=item["name"], arguments=item["arguments"]),
        _wire("response.output_item.done", output_index=index, item=item),
    ]


def _responses_text(text: str, status: str = "completed") -> tuple[list[bytes], dict[str, Any]]:
    part = {"type": "output_text", "text": text, "annotations": [], "logprobs": []}
    item = {"type": "message", "id": "msg_output", "role": "assistant", "content": [part], "status": status}
    indices = {"output_index": 0, "content_index": 0, "item_id": item["id"]}
    return [
        _wire("response.output_item.added", output_index=0, item={**item, "status": "in_progress", "content": []}),
        _wire("response.content_part.added", **indices, part={**part, "text": ""}),
        _wire("response.output_text.delta", **indices, delta=text, logprobs=[]),
        _wire("response.output_text.done", **indices, text=text, logprobs=[]),
        _wire("response.content_part.done", **indices, part=part),
        _wire("response.output_item.done", output_index=0, item=item),
    ], item


def _read(frame: bytes) -> dict[str, Any]:
    return json.loads(next(line[6:] for line in frame.splitlines() if line.startswith(b"data: ")))


async def _chunks(parts: list[bytes | str]) -> AsyncIterator[bytes | str]:
    for part in parts:
        yield part


async def _translate(parts: list[bytes | str], source: str, **kwargs: Any) -> list[bytes]:
    target = "responses" if source == "message" else "message"
    return [item async for item in translate_stream(_chunks(parts), source, target, "client-alias", **kwargs)]


@pytest.mark.asyncio
async def test_messages_group_text_parts_and_map_observed_stop_with_fragmented_usage() -> None:
    callbacks: list[tuple[str, Any]] = []
    raw = b"\xef\xbb\xbf: heartbeat\r\n\r\n" + b"".join([
        _message_start(usage={**_MSG_USAGE, "output_tokens": 0}),
        _wire("ping"), *_text(0, "你好🙂"), *_text(1, " more"),
        *_message_finish("stop_sequence", "observed delimiter", usage={"output_tokens": 8}),
    ]).replace(b"\n", b"\r\n")
    translated = await _translate([bytes((char,)) for char in raw], "message",
                                  on_native_usage=lambda usage: callbacks.append(("usage", usage)),
                                  on_terminal=lambda success: callbacks.append(("terminal", success)),
                                  request_echo={"tool_choice": "required", "max_output_tokens": 100, "input": "not echoed"})
    assert callbacks == [("usage", {"usage": _MSG_USAGE}), ("terminal", True)]
    events = [_read(frame) for frame in translated]
    assert all(frame.startswith(f"event: {event['type']}\n".encode()) for frame, event in zip(translated, events))
    assert [event["sequence_number"] for event in events] == list(range(len(events)))
    assert events[0]["response"]["id"] == "msg_native" and events[0]["response"]["model"] == "client-alias"
    assert [(event["output_index"], event["content_index"], event["delta"]) for event in events if event["type"] == "response.output_text.delta"] == [
        (0, 0, "你好🙂"), (0, 1, " more"),
    ]
    final = events[-1]["response"]
    assert events[-1]["type"] == "response.completed" and final["status"] == "completed"
    assert final["output"] == [events[-2]["item"]]
    assert [part["text"] for part in final["output"][0]["content"]] == ["你好🙂", " more"]
    assert final["usage"] == {**_RESP_USAGE, "output_tokens_details": {"reasoning_tokens": 0}}
    assert final["tool_choice"] == "required" and final["max_output_tokens"] == 100
    assert b"observed delimiter" not in b"".join(translated) and b"not echoed" not in b"".join(translated)


@pytest.mark.asyncio
async def test_messages_tool_delta_is_incremental_and_native_call_id_is_not_item_id() -> None:
    pulls: list[str] = []
    results: list[bool] = []

    async def source() -> AsyncIterator[bytes]:
        yield _message_start()
        yield _tool_start(0, "toolu_first")
        yield _tool_delta(0, '{"q":')
        pulls.append("continuation")
        yield _tool_delta(0, "1}")
        yield _wire("content_block_stop", index=0)
        yield _tool_start(1, "toolu_second")
        yield _tool_delta(1, '{"q":2}')
        yield _wire("content_block_stop", index=1)
        for frame in _message_finish("tool_use"):
            yield frame
        pulls.append("transport drain")
        raise ConnectionError("confidential detail after terminal")

    stream = translate_stream(source(), "message", "responses", "client-alias", on_terminal=results.append)
    first_frames = [await anext(stream) for _ in range(4)]
    first = [_read(frame) for frame in first_frames]
    assert pulls == [] and results == []
    assert first[-1]["delta"] == '{"q":'
    rest = [_read(frame) async for frame in stream]
    assert pulls == ["continuation", "transport drain"] and results == [True]
    final = rest[-1]["response"]
    assert final["status"] == "completed"
    assert [(item["call_id"], item["name"], json.loads(item["arguments"])) for item in final["output"]] == [
        ("toolu_first", "lookup", {"q": 1}), ("toolu_second", "lookup", {"q": 2}),
    ]
    assert len({item["id"] for item in final["output"]}) == 2
    assert all(item["id"].startswith("fc_") and item["id"] != item["call_id"] for item in final["output"])


@pytest.mark.asyncio
async def test_responses_parallel_tools_are_serialized_without_buffering_active_deltas() -> None:
    a, item_a = _r_tool(0, "fc_first", "call_first", '{"x":1}')
    b, item_b = _r_tool(1, "fc_second", "call_second", '{"y":2}')
    pulls: list[str] = []

    async def source() -> AsyncIterator[bytes]:
        yield _response_created()
        yield a
        yield b
        yield _r_args(1, item_b["id"], '{"y":')
        yield _r_args(0, item_a["id"], '{"x":')
        pulls.append("remaining")
        yield _r_args(1, item_b["id"], "2}")
        for frame in _r_done(1, item_b):
            yield frame
        yield _r_args(0, item_a["id"], "1}")
        for frame in _r_done(0, item_a):
            yield frame
        yield _response_terminal([item_a, item_b], usage=_RESP_USAGE)

    callbacks: list[tuple[str, Any]] = []
    stream = translate_stream(source(), "responses", "message", "client-alias",
                              on_native_usage=lambda usage: callbacks.append(("usage", usage)),
                              on_terminal=lambda result: callbacks.append(("terminal", result)))
    first = [_read(await anext(stream)) for _ in range(3)]
    assert pulls == [] and callbacks == []
    assert first[0]["message"]["id"] == "resp_native" and first[0]["message"]["model"] == "client-alias"
    assert first[1]["content_block"] == {"type": "tool_use", "id": "call_first", "name": "lookup", "input": {}}
    assert first[2]["delta"]["partial_json"] == '{"x":'
    rest = [_read(frame) async for frame in stream]
    assert [item["type"] for item in rest] == [
        "content_block_delta", "content_block_stop", "content_block_start", "content_block_delta", "content_block_delta",
        "content_block_stop", "message_delta", "message_stop",
    ]
    assert rest[2]["content_block"]["id"] == "call_second"
    assert [item["index"] for item in rest[:-2]] == [0, 0, 1, 1, 1, 1]
    assert [rest[i]["delta"]["partial_json"] for i in (3, 4)] == ['{"y":', "2}"]
    assert rest[-2]["delta"]["stop_reason"] == "tool_use"
    assert rest[-2]["usage"] == _MSG_USAGE
    assert callbacks == [("usage", {"usage": _RESP_USAGE}), ("terminal", True)]


@pytest.mark.asyncio
async def test_responses_partial_nested_cache_usage_merges_at_terminal() -> None:
    text, item = _responses_text("ok")
    opened = _response_created(usage={"input_tokens": 12, "input_tokens_details": {"cached_tokens": 4}})
    closed = _response_terminal([item], usage={
        "input_tokens_details": {"cache_write_tokens": 5}, "output_tokens": 8,
        "output_tokens_details": {"reasoning_tokens": 2}, "total_tokens": 20,
    })
    observations: list[dict[str, Any]] = []
    output = await _translate([opened, *text, closed], "responses", on_native_usage=observations.append)
    assert _read(output[0])["message"]["usage"] == {"input_tokens": 0, "output_tokens": 0}
    assert _read(output[-2])["usage"] == _MSG_USAGE
    assert observations == [{"usage": _RESP_USAGE}]


@pytest.mark.asyncio
async def test_max_tokens_maps_in_both_directions_without_inventing_normal_completion() -> None:
    output = await _translate([_message_start(), *_text(0, "short"), *_message_finish("max_tokens")], "message")
    terminal = _read(output[-1])
    assert terminal["type"] == "response.incomplete"
    assert terminal["response"]["status"] == "incomplete"
    assert terminal["response"]["output"][0]["status"] == "incomplete"
    assert terminal["response"]["incomplete_details"] == {"reason": "max_output_tokens"}
    frames, item = _responses_text("partial", "incomplete")
    native = [_response_created(), *frames, _response_terminal([item], "incomplete", incomplete_details={"reason": "max_output_tokens"})]
    output = await _translate(native, "responses")
    assert _read(output[-2])["delta"]["stop_reason"] == "max_tokens"
    assert _read(output[-1])["type"] == "message_stop"


def _unsupported_response_frames() -> list[tuple[str, list[bytes]]]:
    text, item = _responses_text("safe")
    opened, func = _r_tool(0, "fc_tool", "call_tool", "{}")
    return [
        ("responses", [_response_created(), *text]),
        ("responses", [_response_created(), *text[:-1], _response_terminal([item])]),
        ("responses", [_response_created(), *text, _response_terminal([item])[:-1]]),
        ("responses", [_response_created(), *text, _response_terminal([])]),
        ("responses", [_response_created(), *text, _response_terminal([item], "incomplete", incomplete_details={"reason": "content_filter"})]),
        ("responses", [_response_created(previous_response_id="confidential"), *text, _response_terminal([item])]),
        ("responses", [_response_created(), _wire("response.output_item.added", output_index=0, item={"type": "reasoning", "id": "rs_1"})]),
        ("responses", [_response_created(), _wire("response.failed", response={"error": {"message": "confidential"}})]),
        ("responses", [_response_created(), opened, _r_args(0, func["id"], "{"), *_r_done(0, func), _response_terminal([func])]),
        ("responses", [_response_created(), opened, _r_args(0, func["id"], "{}"), *_r_done(0, func),
                       _response_terminal([func], "incomplete", incomplete_details={"reason": "max_output_tokens"})]),
        ("responses", [_response_created(), *text, _response_terminal([item], usage={"input_tokens": 1, "output_tokens": 2, "total_tokens": 4})]),
    ]


@pytest.mark.parametrize("source, pieces", [
    ("message", [_message_start(), *_text(0, "safe")]),
    ("message", [_message_start(), *_text(0, "safe"), *_message_finish("end_turn")[:1]]),
    ("message", [_message_start(), *_text(0, "safe"), *_message_finish("refusal")]),
    ("message", [_message_start(), _wire("content_block_start", index=0, content_block={"type": "thinking", "thinking": "confidential"})]),
    ("message", [_message_start(), _tool_start(0, "call"), _tool_delta(0, "{"), _wire("content_block_stop", index=0), *_message_finish("tool_use")]),
    ("message", [_message_start(), _tool_start(0, "call"), _tool_delta(0, '{"x":1,"x":2}'), _wire("content_block_stop", index=0), *_message_finish("tool_use")]),
    ("message", [_message_start(), _tool_start(0, "call"), _wire("content_block_stop", index=0), *_message_finish("max_tokens")]),
    ("message", [_message_start(), _wire("error", error={"type": "overloaded_error", "message": "confidential"})]),
    *_unsupported_response_frames(),
])
@pytest.mark.asyncio
async def test_malformed_and_unrepresentable_stream_has_error_not_terminal(source: str, pieces: list[bytes]) -> None:
    outcomes: list[bool] = []
    usage: list[dict[str, Any]] = []
    output = await _translate(pieces, source, on_terminal=outcomes.append, on_native_usage=usage.append)
    events = [_read(frame) for frame in output]
    assert outcomes == [False] and usage == []
    assert b"confidential" not in b"".join(output)
    assert events[-1]["type"] == "error"
    assert {"response.completed", "response.incomplete", "message_stop"}.isdisjoint(event["type"] for event in events)
    if source == "message":
        assert [event["sequence_number"] for event in events] == list(range(len(events)))
        assert events[-1]["code"] == "stream_translation_error"
    else:
        assert events[-1]["error"]["type"] == "api_error"


@pytest.mark.asyncio
async def test_fragment_budget_fails_without_read_ahead(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter, "_MAX_RETAINED_BYTES", 4)
    reads: list[str] = []

    async def source() -> AsyncIterator[bytes]:
        yield _message_start()
        yield _wire("content_block_start", index=0, content_block={"type": "text", "text": ""})
        yield _wire("content_block_delta", index=0, delta={"type": "text_delta", "text": "too long"})
        reads.append("unexpected read")
        yield _wire("content_block_stop", index=0)

    iterator = source()
    try:
        output = [frame async for frame in translate_stream(iterator, "message", "responses", "client")]
    finally:
        await iterator.aclose()
    assert reads == [] and "exceeds its limit" in _read(output[-1])["message"]
