import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

from app.services.protocol_adapters import interactions_stream as adapter
from app.services.protocol_adapters.interactions_stream import translate_stream

_DONE = b"data: [DONE]\n\n"
_INITIAL = {"id": "interaction_native", "status": "in_progress", "created": "1970-01-01T00:02:03Z", "model": "upstream-model"}
_USAGE = {"total_input_tokens": 10, "total_output_tokens": 3, "total_cached_tokens": 2,
          "total_thought_tokens": 1, "total_tool_use_tokens": 2, "total_tokens": 16}
_CHAT_USAGE = {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16,
               "prompt_tokens_details": {"cached_tokens": 2}, "completion_tokens_details": {"reasoning_tokens": 1}}


def _sse(payload: dict[str, Any], event: str | None = None) -> bytes:
    prefix = f"event: {event}\n" if event is not None else ""
    return f"{prefix}data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


def _event(event: str, **payload: Any) -> bytes:
    return _sse({"event_type": event, **payload}, event)


def _created() -> bytes:
    return _event("interaction.created", interaction=_INITIAL)


def _completed(status: str = "completed", **kwargs: Any) -> bytes:
    return _event("interaction.completed", interaction={**_INITIAL, "status": status, **kwargs})


def _start(index: int = 0, **step: Any) -> bytes:
    return _event("step.start", index=index, step=step or {"type": "model_output", "content": []})


def _delta(index: int = 0, text: str = "hello", **kwargs: Any) -> bytes:
    return _event("step.delta", index=index, delta={"type": "text", "text": text}, **kwargs)


def _stop(index: int = 0, **kwargs: Any) -> bytes:
    return _event("step.stop", index=index, **kwargs)


def _model(text: str) -> dict[str, Any]:
    return {"type": "model_output", "content": [{"type": "text", "text": text}]}


def _chat(delta: dict[str, Any] | None, finish: str | None = None, index: int = 0) -> bytes:
    return _sse({"id": "chatcmpl_native", "object": "chat.completion.chunk", "created": 456,
                 "choices": [{"index": index, "delta": delta, "finish_reason": finish}]})


def _tool(index: int, argument: str, *, id: str | None = None, name: str | None = None) -> dict[str, Any]:
    return {"type": "function", "index": index, "id": id, "function": {"name": name, "arguments": argument}}


def _payload(frame: bytes) -> dict[str, Any]:
    return json.loads(next(line[6:] for line in frame.splitlines() if line.startswith(b"data: ")))


async def _source(parts: list[bytes | str]) -> AsyncIterator[bytes | str]:
    for part in parts:
        yield part


async def _translate(parts: list[bytes | str], source: str, **kwargs: Any) -> list[bytes]:
    target = "chat" if source == "interactions" else "interactions"
    return [frame async for frame in translate_stream(_source(parts), source, target, "client-alias", **kwargs)]


@pytest.mark.asyncio
async def test_interactions_fragmented_text_merged_usage_and_authoritative_terminal() -> None:
    raw = b"\xef\xbb\xbf: heartbeat\r\n\r\n" + b"".join([
        _created(), _start(),
        _delta(text="你好🙂", metadata={"total_usage": {"total_input_tokens": 10, "total_cached_tokens": 2}}),
        _delta(text=" more"),
        _stop(usage={"total_output_tokens": 3, "total_thought_tokens": 1}, step_usage={"total_input_tokens": 100}),
        _event("interaction.status_update", interaction_id=_INITIAL["id"], status="completed", usage={"total_tool_use_tokens": 2}),
        _completed(steps=[_model("你好🙂 more")], usage={"total_tokens": 16}),
    ]).replace(b"\n", b"\r\n")
    callbacks: list[tuple[str, Any]] = []
    output = await _translate([bytes((byte,)) for byte in raw], "interactions", include_chat_usage=True,
                              on_native_usage=lambda value: callbacks.append(("usage", value)),
                              on_terminal=lambda value: callbacks.append(("terminal", value)))
    assert output[-1] == _DONE
    assert callbacks == [("usage", {"usage": _USAGE}), ("terminal", True)]
    chunks = [_payload(frame) for frame in output[:-1]]
    assert {chunk["id"] for chunk in chunks} == {_INITIAL["id"]}
    assert {chunk["model"] for chunk in chunks} == {"client-alias"}
    assert {chunk["created"] for chunk in chunks} == {123}
    choices = [chunk["choices"][0] for chunk in chunks[:-1]]
    assert [choice["delta"].get("content") for choice in choices] == ["", "你好🙂", " more", None]
    assert choices[-1]["finish_reason"] == "stop"
    assert all(chunk["usage"] is None for chunk in chunks[:-1])
    assert chunks[-1]["choices"] == [] and chunks[-1]["usage"] == _CHAT_USAGE


@pytest.mark.asyncio
async def test_interactions_accepts_valid_echoed_prefix_without_emitting_input_text() -> None:
    inputs = {"type": "user_input", "content": [{"type": "text", "text": "private prompt"}]}
    raw = [_created(), _start(1), _delta(1), _stop(1), _completed(steps=[inputs, _model("hello")])]
    output = await _translate(raw, "interactions")
    assert output[-1] == _DONE and b"private prompt" not in b"".join(output)
    assert _payload(output[1])["choices"][0]["delta"]["content"] == "hello"
    assert all("usage" not in _payload(frame) for frame in output[:-1])


@pytest.mark.asyncio
async def test_chat_text_streams_before_finish_and_drain_for_native_clients() -> None:
    observations: list[str] = []
    terminal: list[bool] = []

    async def upstream() -> AsyncIterator[bytes]:
        yield _chat({"role": "assistant", "content": "first"})
        observations.append("more text")
        yield _chat({"content": " second"})
        yield _chat(None, "stop")
        yield _sse({"choices": [], "usage": _CHAT_USAGE})
        yield _DONE
        observations.append("drain")
        yield b"data: nonforwarded tail\n\n"

    stream = translate_stream(upstream(), "chat", "interactions", "client-alias", on_terminal=terminal.append)
    frames = [await anext(stream) for _ in range(3)]
    assert observations == [] and terminal == []
    assert _payload(frames[-1])["delta"] == {"type": "text", "text": "first"}
    frames.extend([await anext(stream), await anext(stream)])
    assert _payload(frames[-1])["event_type"] == "step.stop" and terminal == []
    frames.append(await anext(stream))
    assert terminal == [True] and observations == ["more text"]
    assert [frame async for frame in stream] == []
    assert observations == ["more text", "drain"]
    public = [_payload(frame) for frame in frames]
    assert all(frame.startswith(f"event: {body['event_type']}\n".encode()) for frame, body in zip(frames, public))
    assert [event["event_type"] for event in public] == [
        "interaction.created", "step.start", "step.delta", "step.delta", "step.stop", "interaction.completed",
    ]
    start, final = public[0]["interaction"], public[-1]["interaction"]
    assert start == {"id": "chatcmpl_native", "status": "in_progress", "object": "interaction", "model": "client-alias", "created": "1970-01-01T00:07:36Z"}
    assert final["id"] == start["id"] and final["status"] == "completed" and final["steps"] == [_model("first second")]
    assert final["usage"] == {"total_input_tokens": 12, "total_output_tokens": 3, "total_tokens": 16,
                              "total_cached_tokens": 2, "total_thought_tokens": 1}


@pytest.mark.parametrize("finish", ["tool_calls", "stop"])
@pytest.mark.asyncio
async def test_chat_parallel_call_argument_fragments_roundtrip_native_ids(finish) -> None:
    raw = [
        _chat({"tool_calls": [_tool(1, '{"y":', id="call_b", name="second")]}),
        _chat({"tool_calls": [_tool(0, '{"x":', id="call_a", name="first")]}),
        _chat({"tool_calls": [_tool(1, "2}"), _tool(0, "1}")]}),
        _chat({}, finish), _DONE,
    ]
    native = await _translate(raw, "chat")
    decoded = [_payload(frame) for frame in native]
    final = decoded[-1]["interaction"]
    assert final["status"] == "requires_action"
    steps = final["steps"]
    assert [(step["type"], step["id"], step["name"], step["arguments"]) for step in steps] == [
        ("function_call", "call_a", "first", {"x": 1}), ("function_call", "call_b", "second", {"y": 2}),
    ]
    assert [(event["index"], event["delta"]) for event in decoded if event["event_type"] == "step.delta"] == [
        (0, {"type": "arguments_delta", "arguments": '{"x":'}), (1, {"type": "arguments_delta", "arguments": '{"y":'}),
        (1, {"type": "arguments_delta", "arguments": "2}"}), (0, {"type": "arguments_delta", "arguments": "1}"}),
    ]
    reverse = await _translate(native, "interactions")
    assert reverse[-1] == _DONE
    assert _payload(reverse[-2])["choices"][0]["finish_reason"] == "tool_calls"
    calls = [call for frame in reverse[:-1] for call in _payload(frame)["choices"][0]["delta"].get("tool_calls", [])]
    assert [(call["index"], call["id"]) for call in calls if "id" in call] == [(0, "call_a"), (1, "call_b")]
    assert ["".join(call["function"]["arguments"] for call in calls if call["index"] == i) for i in range(2)] == ['{"x":1}', '{"y":2}']


@pytest.mark.asyncio
async def test_interactions_tool_step_with_arguments_at_start_and_data_only_events() -> None:
    step = {"type": "function_call", "id": "native-call", "name": "run", "arguments": {"once": True}}
    raw = [_created(), _sse({"event_type": "step.start", "index": 0, "step": step}), _stop(),
           _completed("requires_action", steps=[step])]
    output = await _translate(raw, "interactions")
    assert output[-1] == _DONE
    call = _payload(output[1])["choices"][0]["delta"]["tool_calls"][0]
    assert call["id"] == "native-call" and json.loads(call["function"]["arguments"]) == {"once": True}


@pytest.mark.parametrize("source, parts", [
    ("interactions", [_created(), _start(), _delta(), _stop()]),
    ("interactions", [_created(), _completed()[:-1]]),
    ("chat", [_chat({}, "stop"), _DONE[:-1]]),
    ("interactions", [_created(), _start(), _delta(), _stop(), _event("interaction.status_update", interaction_id=_INITIAL["id"], status="completed"), _DONE]),
    ("interactions", [_created(), _start(), _delta(), _completed()]),
    ("interactions", [_created(), _start(), _delta(), _stop(), _completed(steps=[_model("different")])]),
    ("interactions", [_created(), _start(1), _delta(1), _stop(1), _completed()]),
    ("interactions", [_created(), _start(), _delta(1), _stop(), _completed()]),
    ("interactions", [_created(), _start(type="thought", summary=[]), _completed()]),
    ("interactions", [_created(), _start(type="user_input", content=[]), _completed()]),
    ("interactions", [_created(), _start(), _event("step.delta", index=0, delta={"type": "thought_signature", "signature": "private"}), _completed()]),
    ("interactions", [_created(), _completed("failed")]),
    ("interactions", [_created(), _completed("requires_action")]),
    ("interactions", [_created(), _completed("incomplete", continuation_token="private")]),
    ("interactions", [_created(), _event("interaction.status_update", interaction_id=_INITIAL["id"], status="in_progress", continuation_token="private"), _completed()]),
    ("interactions", [_created(), _start(type="function_call", id="call", name="run", arguments={}), _stop(), _completed()]),
    ("interactions", [_created(), _start(type="function_call", id="call", name="run", arguments={}),
                      _event("step.delta", index=0, delta={"type": "arguments_delta", "arguments": "{"}), _stop(), _completed("requires_action")]),
    ("interactions", [_created(), _completed(usage={"total_input_tokens": 10, "total_tokens": 1})]),
    ("interactions", [_created(), _event("error", error={"code": "urn:test:private", "message": "private"})]),
    ("chat", [_chat({"content": "partial"}), _chat({}, "stop")]),
    ("chat", [_chat({"content": "partial"}), _DONE]),
    ("chat", [_chat({}, "length"), _DONE]),
    ("chat", [_chat({}, "content_filter"), _DONE]),
    ("chat", [_chat({"content": "second"}, index=1), _chat({}, "stop"), _DONE]),
    ("chat", [_chat({"reasoning_content": "private"}), _chat({}, "stop"), _DONE]),
    ("chat", [_chat({"tool_calls": [_tool(0, "{", id="c", name="f")]}), _chat({}, "tool_calls"), _DONE]),
    ("chat", [_chat({"tool_calls": [_tool(0, '{"x":1,"x":2}', id="c", name="f")]}), _chat({}, "tool_calls"), _DONE]),
    ("chat", [_chat({"tool_calls": [_tool(1, "{}", id="c", name="f")]}), _chat({}, "tool_calls"), _DONE]),
])
@pytest.mark.asyncio
async def test_unsupported_or_malformed_stream_never_has_success(source: str, parts: list[bytes]) -> None:
    outcomes: list[bool] = []
    usage: list[dict[str, Any]] = []
    output = await _translate(parts, source, on_terminal=outcomes.append, on_native_usage=usage.append)
    assert outcomes == [False] and usage == [] and _DONE not in output
    assert b"private" not in b"".join(output)
    decoded = [_payload(frame) for frame in output]
    if source == "chat":
        assert decoded[-1]["event_type"] == "error" and output[-1].startswith(b"event: error\n")
        assert decoded[-1]["error"]["code"] == "urn:llm-factory:stream-translation-error"
        assert not any(event["event_type"] == "interaction.completed" for event in decoded)
    else:
        assert decoded[-1]["error"]["code"] == "stream_translation_error"
        assert all(choice["finish_reason"] is None for event in decoded for choice in event.get("choices", []))


@pytest.mark.parametrize("source", ["interactions", "chat"])
@pytest.mark.parametrize("has_terminal", [False, True])
@pytest.mark.asyncio
async def test_transport_failure_respects_explicit_semantic_boundary(source: str, has_terminal: bool) -> None:
    outcomes: list[bool] = []

    async def upstream() -> AsyncIterator[bytes]:
        if source == "interactions":
            yield _created()
            if has_terminal:
                yield _completed()
        else:
            yield _chat({}, "stop")
            if has_terminal:
                yield _DONE
        raise ConnectionError("private transport failure")

    target = "chat" if source == "interactions" else "interactions"
    output = [frame async for frame in translate_stream(upstream(), source, target, "client", on_terminal=outcomes.append)]
    assert outcomes == [has_terminal] and b"private" not in b"".join(output)
    if has_terminal:
        if target == "chat":
            assert output[-1] == _DONE
        else:
            assert _payload(output[-1])["event_type"] == "interaction.completed"
    else:
        assert _DONE not in output
        assert _payload(output[-1])["error"]["message"] == "Reading the upstream stream failed."


@pytest.mark.asyncio
async def test_bounded_fragment_error_stops_reading_immediately(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter, "_MAX_RETAINED_BYTES", 4)
    pulls: list[str] = []

    async def upstream() -> AsyncIterator[bytes]:
        yield _chat({"content": "abcd"})
        yield _chat({"content": "e"})
        pulls.append("must not read")
        yield _DONE

    native = upstream()
    try:
        result = [frame async for frame in translate_stream(native, "chat", "interactions", "client")]
    finally:
        await native.aclose()
    assert pulls == [] and "exceeds its limit" in _payload(result[-1])["error"]["message"]
