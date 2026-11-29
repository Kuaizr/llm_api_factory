import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

from app.services.protocol_adapters.responses_interactions_stream import translate_stream

_I_USAGE = {"total_input_tokens": 10, "total_output_tokens": 4, "total_tool_use_tokens": 2,
            "total_thought_tokens": 1, "total_cached_tokens": 3, "total_tokens": 17}
_R_USAGE = {"input_tokens": 12, "input_tokens_details": {"cached_tokens": 3, "cache_write_tokens": 2},
            "output_tokens": 5, "output_tokens_details": {"reasoning_tokens": 1}, "total_tokens": 17}


def _event(kind: str, discriminator: str, **fields: Any) -> bytes:
    return f"event: {kind}\ndata: {json.dumps({discriminator: kind, **fields}, ensure_ascii=False)}\n\n".encode()


def _i(kind: str, **fields: Any) -> bytes:
    return _event(kind, "event_type", **fields)


def _r(kind: str, **fields: Any) -> bytes:
    return _event(kind, "type", **fields)


def _istart(**fields: Any) -> bytes:
    return _i("interaction.created", interaction={"id": "int-native", "status": "in_progress", "object": "interaction", **fields})


def _iend(status: str = "completed", **fields: Any) -> bytes:
    return _i("interaction.completed", interaction={"id": "int-native", "status": status, "object": "interaction", **fields})


def _rstart(**fields: Any) -> bytes:
    return _r("response.created", response={"id": "resp-native", "status": "in_progress", "object": "response", "output": [], **fields})


def _rend(status: str = "completed", **fields: Any) -> bytes:
    return _r(f"response.{status}", response={"id": "resp-native", "status": status, "object": "response", **{"output": [], **fields}})


def _itool(id: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"type": "function_call", "id": id, "name": "lookup", "arguments": arguments or {}}


def _rtool(index: int, call: str, arguments: str) -> dict[str, Any]:
    return {"type": "function_call", "id": f"fc_{index}", "call_id": call, "name": "lookup", "arguments": arguments, "status": "completed"}


def _rtool_start(index: int, tool: dict[str, Any]) -> bytes:
    return _r("response.output_item.added", output_index=index, item={**tool, "status": "in_progress", "arguments": ""})


def _rtool_done(index: int, tool: dict[str, Any]) -> list[bytes]:
    return [_r("response.function_call_arguments.done", output_index=index, item_id=tool["id"], name=tool["name"], arguments=tool["arguments"]),
            _r("response.output_item.done", output_index=index, item=tool)]


def _ifrag(index: int, arguments: str, **fields: Any) -> bytes:
    return _i("step.delta", index=index, delta={"type": "arguments_delta", "arguments": arguments}, **fields)


def _rfrag(index: int, value: str) -> bytes:
    return _r("response.function_call_arguments.delta", output_index=index, item_id=f"fc_{index}", delta=value)


def _payload(frame: bytes) -> dict[str, Any]:
    return json.loads(next(line[6:] for line in frame.splitlines() if line.startswith(b"data: ")))


async def _parts(frames: list[bytes | str]) -> AsyncIterator[bytes | str]:
    for frame in frames:
        yield frame


async def _translate(frames: list[bytes | str], source: str, **kwargs: Any) -> list[bytes]:
    target = "responses" if source == "interactions" else "interactions"
    return [frame async for frame in translate_stream(_parts(frames), source, target, "client-alias", **kwargs)]


@pytest.mark.asyncio
async def test_interleaved_interaction_function_steps_become_ordered_responses_items() -> None:
    pulls: list[str] = []

    async def raw() -> AsyncIterator[bytes]:
        yield _istart(usage={"total_input_tokens": 10, "total_cached_tokens": 3})
        yield _i("step.start", index=0, step=_itool("call_a"))
        yield _i("step.start", index=1, step=_itool("call_b"))
        yield _ifrag(1, '{"x":2}', metadata={"total_usage": {"total_tool_use_tokens": 2}})
        yield _i("step.stop", index=1, usage={"total_output_tokens": 4})
        yield _ifrag(0, '{"x":')
        pulls.append("first continues")
        yield _ifrag(0, "1}")
        yield _i("step.stop", index=0, step_usage={"total_input_tokens": 999})
        yield _i("interaction.status_update", interaction_id="int-native", status="requires_action")
        yield _iend("requires_action", steps=[_itool("call_a", {"x": 1}), _itool("call_b", {"x": 2})],
                    usage={"total_thought_tokens": 1, "total_tokens": 17})
        yield b": heartbeat\n\n"
        pulls.append("eof")

    callbacks: list[tuple[str, Any]] = []
    stream = translate_stream(raw(), "interactions", "responses", "client-alias",
        on_native_usage=lambda usage: callbacks.append(("usage", usage)),
        on_terminal=lambda terminal: callbacks.append(("terminal", terminal)),
        request_echo={"max_output_tokens": 55, "input": "not echoed"})
    first = [_payload(await anext(stream)) for _ in range(4)]
    assert pulls == [] and callbacks == []
    assert first[-1]["delta"] == '{"x":' and first[-1]["output_index"] == 0
    assert first[0]["response"]["id"] == "int-native"
    rest = [_payload(frame) async for frame in stream]
    assert pulls == ["first continues", "eof"] and callbacks == [("usage", {"usage": _I_USAGE}), ("terminal", True)]
    events = first + rest
    assert [event["sequence_number"] for event in events] == list(range(len(events)))
    assert [event["output_index"] for event in events if event["type"] == "response.function_call_arguments.delta"] == [0, 0, 1]
    final = events[-1]["response"]
    assert final["model"] == "client-alias" and final["max_output_tokens"] == 55 and "input" not in final
    assert [item["call_id"] for item in final["output"]] == ["call_a", "call_b"]
    assert len({item["id"] for item in final["output"]}) == 2 and all(item["id"] != item["call_id"] for item in final["output"])
    assert final["usage"] == {**_R_USAGE, "input_tokens_details": {"cached_tokens": 3, "cache_write_tokens": 0}}


@pytest.mark.asyncio
async def test_responses_interleaving_renders_true_interactions_step_deltas_and_ordered_snapshot() -> None:
    a, b = _rtool(0, "call_a", '{"x":1}'), _rtool(1, "call_b", '{"x":2}')
    source = [
        _rstart(usage={"input_tokens": 12, "input_tokens_details": {"cached_tokens": 3}}),
        _rtool_start(0, a), _rfrag(0, '{"x":'), _rtool_start(1, b), _rfrag(1, '{"x":2}'), *_rtool_done(1, b),
        _rfrag(0, "1}"), *_rtool_done(0, a),
        _rend(output=[a, b], usage={"input_tokens_details": {"cache_write_tokens": 2}, "output_tokens": 5,
                                    "output_tokens_details": {"reasoning_tokens": 1}, "total_tokens": 17}),
    ]
    observed: list[dict[str, Any]] = []
    frames = await _translate(source, "responses", on_native_usage=observed.append)
    events = [_payload(frame) for frame in frames]
    assert all(frame.startswith(f"event: {event['event_type']}\n".encode()) for frame, event in zip(frames, events))
    assert [event["index"] for event in events if event["event_type"] == "step.delta"] == [0, 1, 0]
    assert [event["index"] for event in events if event["event_type"] == "step.stop"] == [1, 0]
    final = events[-1]["interaction"]
    assert final["id"] == "resp-native" and final["status"] == "requires_action"
    assert final["steps"] == [_itool("call_a", {"x": 1}), _itool("call_b", {"x": 2})]
    assert final["usage"] == {"total_input_tokens": 12, "total_output_tokens": 4,
                              "total_cached_tokens": 3, "total_thought_tokens": 1, "total_tokens": 17}
    assert observed == [{"usage": _R_USAGE}]


@pytest.mark.asyncio
async def test_fragmented_visible_text_keeps_native_identity_and_unicode() -> None:
    text = "你好🙂"
    part = {"type": "text", "text": text}
    chunks = [_istart(), _i("step.start", index=0, step={"type": "model_output", "content": []}),
              _i("step.delta", index=0, delta=part), _i("step.stop", index=0),
              _iend(steps=[{"type": "model_output", "content": [part]}], usage=_I_USAGE)]
    raw = b"\xef\xbb\xbf: heartbeat\r\n\r\n" + b"".join(chunks).replace(b"\n", b"\r\n")
    responses = await _translate([bytes((char,)) for char in raw], "interactions")
    final = _payload(responses[-1])["response"]
    assert final["id"] == "int-native" and final["status"] == "completed"
    assert final["output"][0]["content"][0]["text"] == text
    roundtrip = await _translate(responses, "responses")
    recovered = _payload(roundtrip[-1])["interaction"]
    assert recovered["id"] == "int-native" and recovered["steps"][0]["content"] == [part]


@pytest.mark.parametrize("source, parts", [
    ("interactions", [_istart()]),
    ("interactions", [_istart(), _iend()]),
    ("interactions", [_istart(), _iend(usage={**_I_USAGE, "total_tokens": 20})]),
    ("interactions", [_istart(), _iend("requires_action", usage=_I_USAGE)]),
    ("interactions", [_istart(), _iend(usage=_I_USAGE), _i("error", error={"message": "confidential"})]),
    ("interactions", [_istart(), _i("step.start", index=0, step=_itool("tool_unclosed")), _iend("requires_action", usage=_I_USAGE)]),
    ("interactions", [_istart(), _i("step.start", index=0, step=_itool("tool_bad")), _ifrag(0, "{"), _i("step.stop", index=0)]),
    ("responses", [_rstart()]),
    ("responses", [_rstart(), _rend()]),
    ("responses", [_rstart(), _rend(usage={**_R_USAGE, "total_tokens": 20})]),
    ("responses", [_rstart(), _rend(usage=_R_USAGE), b"data: [DONE]\n\n"]),
    ("responses", [_rstart(), _rend(usage=_R_USAGE)[:-1]]),
    ("responses", [_rstart(), _rend("incomplete", incomplete_details={"reason": "max_output_tokens"}, usage=_R_USAGE)]),
    ("responses", [_rstart(), _r("response.failed", response={"error": {"message": "confidential"}})]),
])
@pytest.mark.asyncio
async def test_invalid_lifecycle_and_usage_never_reach_success(source: str, parts: list[bytes]) -> None:
    outcomes: list[bool] = []
    native_usage: list[dict[str, Any]] = []
    frames = await _translate(parts, source, on_terminal=outcomes.append, on_native_usage=native_usage.append)
    key = "type" if source == "interactions" else "event_type"
    events = [_payload(frame) for frame in frames]
    assert events[-1][key] == "error" and outcomes == [False] and native_usage == []
    assert b"confidential" not in b"".join(frames)
    assert {"response.completed", "response.incomplete", "interaction.completed"}.isdisjoint(event[key] for event in events)


@pytest.mark.parametrize("source", ["interactions", "responses"])
@pytest.mark.asyncio
async def test_raw_failure_after_valid_marker_before_eof_rejects_success(source: str) -> None:
    outcomes: list[bool] = []
    usage: list[dict[str, Any]] = []

    async def raw() -> AsyncIterator[bytes]:
        if source == "interactions":
            yield _istart()
            yield _iend(usage=_I_USAGE)
        else:
            yield _rstart()
            yield _rend(usage=_R_USAGE)
        raise ConnectionError("confidential")

    target = "responses" if source == "interactions" else "interactions"
    result = [_payload(frame) async for frame in translate_stream(raw(), source, target, "client",
                                                        on_terminal=outcomes.append, on_native_usage=usage.append)]
    assert outcomes == [False] and usage == []
    reason = result[-1]["message"] if target == "responses" else result[-1]["error"]["message"]
    assert reason == "Reading the upstream stream failed."
