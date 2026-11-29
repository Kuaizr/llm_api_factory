import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

from app.services.protocol_adapters.messages_interactions_stream import translate_stream

_I_USAGE = {"total_input_tokens": 10, "total_tool_use_tokens": 2, "total_output_tokens": 5,
            "total_thought_tokens": 1, "total_cached_tokens": 3, "total_tokens": 18}
_M_USAGE = {"input_tokens": 7, "cache_read_input_tokens": 3, "cache_creation_input_tokens": 2, "output_tokens": 6}


def _wire(kind: str, discriminator: str, **fields: Any) -> bytes:
    return f"event: {kind}\ndata: {json.dumps({discriminator: kind, **fields}, ensure_ascii=False)}\n\n".encode()


def _i(kind: str, **fields: Any) -> bytes:
    return _wire(kind, "event_type", **fields)


def _m(kind: str, **fields: Any) -> bytes:
    return _wire(kind, "type", **fields)


def _istart(**fields: Any) -> bytes:
    return _i("interaction.created", interaction={"id": "interaction-native", "status": "in_progress", "object": "interaction", **fields})


def _iend(status: str = "completed", **fields: Any) -> bytes:
    return _i("interaction.completed", interaction={"id": "interaction-native", "status": status, "object": "interaction", **fields})


def _mstart(**fields: Any) -> bytes:
    return _m("message_start", message={"id": "message-native", "type": "message", "role": "assistant", "content": [], **fields})


def _mend(reason: str = "end_turn", **fields: Any) -> list[bytes]:
    return [_m("message_delta", delta={"stop_reason": reason, "stop_sequence": None}, **fields), _m("message_stop")]


def _payload(frame: bytes) -> dict[str, Any]:
    return json.loads(next(line[6:] for line in frame.splitlines() if line.startswith(b"data: ")))


async def _pieces(parts: list[bytes | str]) -> AsyncIterator[bytes | str]:
    for part in parts:
        yield part


async def _translate(parts: list[bytes | str], source: str, **kwargs: Any) -> list[bytes]:
    target = "message" if source == "interactions" else "interactions"
    return [frame async for frame in translate_stream(_pieces(parts), source, target, "client-alias", **kwargs)]


@pytest.mark.asyncio
async def test_interactions_text_and_sparse_cumulative_usage() -> None:
    text = "你好🙂"
    raw = b"\xef\xbb\xbf: heartbeat\r\n\r\n" + b"".join([
        _istart(usage={"total_input_tokens": 10, "total_cached_tokens": 3}),
        _i("step.start", index=0, step={"type": "model_output", "content": []}),
        _i("step.delta", index=0, delta={"type": "text", "text": text}, metadata={"total_usage": {"total_tool_use_tokens": 2}}),
        _i("step.stop", index=0, step_usage={"total_input_tokens": 999}, usage={"total_output_tokens": 5}),
        _i("interaction.status_update", interaction_id="interaction-native", status="completed", usage={"total_thought_tokens": 1}),
        _iend(steps=[{"type": "model_output", "content": [{"type": "text", "text": text}]}], usage={"total_tokens": 18}),
    ]).replace(b"\n", b"\r\n")
    callbacks: list[tuple[str, Any]] = []
    output = [_payload(frame) for frame in await _translate([bytes((o,)) for o in raw], "interactions",
        on_terminal=lambda result: callbacks.append(("terminal", result)),
        on_native_usage=lambda usage: callbacks.append(("usage", usage)))]
    assert [event["type"] for event in output] == ["message_start", "content_block_start", "content_block_delta", "content_block_stop", "message_delta", "message_stop"]
    assert output[0]["message"]["id"] == "interaction-native" and output[0]["message"]["model"] == "client-alias"
    assert output[2]["delta"]["text"] == text
    assert output[-2]["usage"] == {"input_tokens": 9, "cache_read_input_tokens": 3, "output_tokens": 6}
    assert callbacks == [("usage", {"usage": _I_USAGE}), ("terminal", True)]


@pytest.mark.asyncio
async def test_interleaved_same_name_interactions_steps_serialize_in_native_order() -> None:
    tool_a = {"type": "function_call", "id": "call_A", "name": "lookup", "arguments": {}}
    tool_b = {**tool_a, "id": "call_B"}
    pulls: list[str] = []

    async def raw() -> AsyncIterator[bytes]:
        yield _istart()
        yield _i("step.start", index=0, step=tool_a)
        yield _i("step.start", index=1, step=tool_b)
        yield _i("step.delta", index=1, delta={"type": "arguments_delta", "arguments": '{"a":2}'})
        yield _i("step.stop", index=1)
        yield _i("step.delta", index=0, delta={"type": "arguments_delta", "arguments": '{"a":'})
        pulls.append("first closes")
        yield _i("step.delta", index=0, delta={"type": "arguments_delta", "arguments": "1}"})
        yield _i("step.stop", index=0)
        yield _iend("requires_action", steps=[{**tool_a, "arguments": {"a": 1}}, {**tool_b, "arguments": {"a": 2}}], usage=_I_USAGE)
        pulls.append("raw eof")

    terminal: list[bool] = []
    stream = translate_stream(raw(), "interactions", "message", "client", on_terminal=terminal.append)
    first = [_payload(await anext(stream)) for _ in range(3)]
    assert first[-1]["delta"]["partial_json"] == '{"a":' and pulls == []
    rest = [_payload(frame) async for frame in stream]
    assert pulls == ["first closes", "raw eof"] and terminal == [True]
    assert [event["content_block"]["id"] for event in [*first, *rest] if event["type"] == "content_block_start"] == ["call_A", "call_B"]
    assert [event["index"] for event in rest[:-2]] == [0, 0, 1, 1, 1]
    assert rest[-2]["delta"]["stop_reason"] == "tool_use"


@pytest.mark.asyncio
async def test_messages_incremental_tool_arguments_and_native_interactions_snapshot() -> None:
    reads: list[str] = []
    callbacks: list[tuple[str, Any]] = []

    async def raw() -> AsyncIterator[bytes]:
        yield _mstart(usage={**_M_USAGE, "output_tokens": 0})
        yield _m("content_block_start", index=0, content_block={"type": "tool_use", "id": "tool-native", "name": "lookup", "input": {}})
        yield _m("content_block_delta", index=0, delta={"type": "input_json_delta", "partial_json": '{"q":'})
        reads.append("tail")
        yield _m("content_block_delta", index=0, delta={"type": "input_json_delta", "partial_json": "42}"})
        yield _m("content_block_stop", index=0)
        for frame in _mend("tool_use", usage={"output_tokens": 6}):
            yield frame
        yield b": permitted heartbeat\n\n"
        reads.append("eof")

    stream = translate_stream(raw(), "message", "interactions", "client-alias",
        on_terminal=lambda result: callbacks.append(("terminal", result)),
        on_native_usage=lambda usage: callbacks.append(("usage", usage)))
    first = [_payload(await anext(stream)) for _ in range(3)]
    assert reads == [] and callbacks == []
    assert first[0]["interaction"]["id"] == "message-native"
    assert first[2]["delta"] == {"type": "arguments_delta", "arguments": '{"q":'}
    rest = [_payload(frame) async for frame in stream]
    assert [event["event_type"] for event in rest] == ["step.delta", "step.stop", "interaction.completed"]
    assert reads == ["tail", "eof"] and callbacks == [("usage", {"usage": _M_USAGE}), ("terminal", True)]
    final = rest[-1]["interaction"]
    assert final["status"] == "requires_action" and final["model"] == "client-alias"
    assert final["steps"] == [{"type": "function_call", "id": "tool-native", "name": "lookup", "arguments": {"q": 42}}]
    assert final["usage"] == {"total_input_tokens": 12, "total_output_tokens": 6, "total_cached_tokens": 3, "total_tokens": 18}


@pytest.mark.parametrize("source, parts", [
    ("message", [_mstart(usage=_M_USAGE)]),
    ("message", [_mstart(), *_mend()]),
    ("message", [_mstart(usage=_M_USAGE), *_mend("max_tokens")]),
    ("message", [_mstart(usage=_M_USAGE), *_mend(), _m("ping")]),
    ("message", [_mstart(usage=_M_USAGE), *_mend(), b"data: partial\n"]),
    ("interactions", [_istart()]),
    ("interactions", [_istart(), _iend()]),
    ("interactions", [_istart(), _iend("incomplete", usage=_I_USAGE)]),
    ("interactions", [_istart(), _iend("requires_action", usage=_I_USAGE)]),
    ("interactions", [_istart(agent="confidential"), _iend(usage=_I_USAGE)]),
    ("interactions", [_istart(), _iend(usage=_I_USAGE), b"data: [DONE]\n\ndata: [DONE]\n\n"]),
    ("interactions", [_istart(), _iend(usage={**_I_USAGE, "total_tokens": 22})]),
    ("interactions", [_istart(), _i("step.start", index=0, step={"type": "thought", "content": "confidential"})]),
    ("interactions", [_istart(), _i("step.start", index=0, step={"type": "model_output", "content": []}), _iend(usage=_I_USAGE)]),
    ("interactions", [_istart(), _i("error", error={"message": "confidential"})]),
])
@pytest.mark.asyncio
async def test_strict_native_lifecycle_never_acks_invalid_event_sequence(source: str, parts: list[bytes]) -> None:
    outcomes: list[bool] = []
    usage: list[dict[str, Any]] = []
    frames = await _translate(parts, source, on_terminal=outcomes.append, on_native_usage=usage.append)
    events = [_payload(frame) for frame in frames]
    key = "type" if source == "interactions" else "event_type"
    assert events[-1][key] == "error" and outcomes == [False] and usage == []
    assert b"confidential" not in b"".join(frames)
    assert {"message_stop", "interaction.completed"}.isdisjoint(event[key] for event in events)


@pytest.mark.parametrize("fault", ["bad-json", "late-delta", "snapshot", "duplicate-id"])
@pytest.mark.asyncio
async def test_invalid_tool_lifecycle(fault: str) -> None:
    tool = {"type": "function_call", "id": "call", "name": "lookup", "arguments": {}}
    parts = [_istart(), _i("step.start", index=0, step=tool)]
    if fault == "duplicate-id":
        parts += [_i("step.start", index=1, step=tool)]
    else:
        args = '{"q":' if fault == "bad-json" else '{"q":1}'
        parts += [_i("step.delta", index=0, delta={"type": "arguments_delta", "arguments": args}), _i("step.stop", index=0)]
        if fault == "late-delta":
            parts += [_i("step.delta", index=0, delta={"type": "arguments_delta", "arguments": "late"})]
        parts += [_iend("requires_action", usage=_I_USAGE, steps=[{**tool, "arguments": {"q": True}}])]
    outcomes: list[bool] = []
    frames = await _translate(parts, "interactions", on_terminal=outcomes.append)
    assert _payload(frames[-1])["type"] == "error" and outcomes == [False]


@pytest.mark.parametrize("source", ["message", "interactions"])
@pytest.mark.asyncio
async def test_postmarker_raw_failure_does_not_send_success_in_either_direction(source: str) -> None:
    outcomes: list[bool] = []

    async def raw() -> AsyncIterator[bytes]:
        if source == "message":
            yield _mstart(usage=_M_USAGE)
            for frame in _mend():
                yield frame
        else:
            yield _istart()
            yield _iend(usage=_I_USAGE)
        raise ConnectionError("confidential")

    target = "message" if source == "interactions" else "interactions"
    events = [_payload(frame) async for frame in translate_stream(raw(), source, target, "client", on_terminal=outcomes.append)]
    assert outcomes == [False] and events[-1]["error"]["message"] == "Reading the upstream stream failed."
