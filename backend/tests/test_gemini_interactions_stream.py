import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

from app.services.protocol_adapters.gemini_chat import SYNTHETIC_CALL_ID_PREFIX, synthetic_call_id
from app.services.protocol_adapters.gemini_interactions_stream import translate_stream

_G_USAGE = {"promptTokenCount": 10, "toolUsePromptTokenCount": 2, "candidatesTokenCount": 5,
            "thoughtsTokenCount": 1, "cachedContentTokenCount": 3, "totalTokenCount": 18}
_I_USAGE = {"total_input_tokens": 10, "total_tool_use_tokens": 2, "total_output_tokens": 5,
            "total_thought_tokens": 1, "total_cached_tokens": 3, "total_tokens": 18}


def _sse(payload: dict[str, Any], event: str | None = None) -> bytes:
    name = f"event: {event}\n" if event is not None else ""
    return f"{name}data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


def _g(*parts: dict[str, Any], finish: str | None = None, id: str | None = "generate-native") -> bytes:
    candidate: dict[str, Any] = {"index": 0}
    if parts:
        candidate["content"] = {"role": "model", "parts": parts}
    if finish is not None:
        candidate["finishReason"] = finish
    return _sse({"responseId": id, "candidates": [candidate]})


def _i(kind: str, **fields: Any) -> bytes:
    return _sse({"event_type": kind, **fields}, kind)


def _istart(**fields: Any) -> bytes:
    return _i("interaction.created", interaction={"id": "interaction-native", "status": "in_progress", "object": "interaction", **fields})


def _iend(status: str = "completed", **fields: Any) -> bytes:
    return _i("interaction.completed", interaction={"id": "interaction-native", "status": status, "object": "interaction", **fields})


def _itool(id: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"type": "function_call", "id": id, "name": "lookup", "arguments": arguments or {}}


def _itool_delta(index: int, arguments: str, **fields: Any) -> bytes:
    return _i("step.delta", index=index, delta={"type": "arguments_delta", "arguments": arguments}, **fields)


def _payload(frame: bytes) -> dict[str, Any]:
    return json.loads(next(line[6:] for line in frame.splitlines() if line.startswith(b"data: ")))


def _gemini_parts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return payload["candidates"][0].get("content", {}).get("parts", [])


async def _parts(parts: list[bytes | str]) -> AsyncIterator[bytes | str]:
    for part in parts:
        yield part


async def _translate(parts: list[bytes | str], source: str, **kwargs: Any) -> list[bytes]:
    target = "gemini" if source == "interactions" else "interactions"
    return [frame async for frame in translate_stream(_parts(parts), source, target, "client-alias", **kwargs)]


@pytest.mark.asyncio
async def test_gemini_fragmented_text_and_late_usage_stream_without_read_ahead() -> None:
    chunks = b"\xef\xbb\xbf: heartbeat\r\n\r\n" + b"".join([
        _sse({"usageMetadata": {"promptTokenCount": 10, "cachedContentTokenCount": 3}}),
        _g({"text": "你好🙂"}),
    ]).replace(b"\n", b"\r\n")
    reads: list[str] = []
    callbacks: list[tuple[str, Any]] = []

    async def raw() -> AsyncIterator[bytes]:
        for char in chunks:
            yield bytes((char,))
        reads.append("finish")
        yield _g({"text": " tail"}, finish="STOP")
        yield _sse({"usageMetadata": {k: v for k, v in _G_USAGE.items() if k not in {"promptTokenCount", "cachedContentTokenCount"}}})
        reads.append("raw eof")

    stream = translate_stream(raw(), "gemini", "interactions", "client-alias",
        on_native_usage=lambda usage: callbacks.append(("usage", usage)),
        on_terminal=lambda success: callbacks.append(("terminal", success)))
    initial = [_payload(await anext(stream)) for _ in range(3)]
    assert initial[0]["interaction"]["id"] == "generate-native"
    assert initial[-1]["delta"] == {"type": "text", "text": "你好🙂"}
    assert reads == [] and callbacks == []
    rest = [_payload(frame) async for frame in stream]
    assert reads == ["finish", "raw eof"] and callbacks == [("usage", {"usageMetadata": _G_USAGE}), ("terminal", True)]
    final = rest[-1]["interaction"]
    assert final["model"] == "client-alias" and final["status"] == "completed"
    assert final["steps"] == [{"type": "model_output", "content": [{"type": "text", "text": "你好🙂 tail"}]}]
    assert final["usage"] == {"total_input_tokens": 12, "total_output_tokens": 5, "total_thought_tokens": 1,
                              "total_cached_tokens": 3, "total_tokens": 18}


@pytest.mark.asyncio
async def test_interleaved_interactions_tools_commit_in_original_gemini_order() -> None:
    a, b = _itool("call-a"), _itool("call-b")
    reads: list[str] = []
    callbacks: list[tuple[str, Any]] = []

    async def raw() -> AsyncIterator[bytes]:
        yield _istart(usage={"total_input_tokens": 10, "total_cached_tokens": 3})
        yield _i("step.start", index=0, step={"type": "model_output", "content": []})
        yield _i("step.delta", index=0, delta={"type": "text", "text": "first"})
        reads.append("emit calls")
        yield _i("step.start", index=1, step=a)
        yield _i("step.start", index=2, step=b)
        yield _itool_delta(2, '{"q":2}', metadata={"total_usage": {"total_tool_use_tokens": 2}})
        yield _i("step.stop", index=2, usage={"total_output_tokens": 5})
        yield _itool_delta(1, '{"q":')
        yield _itool_delta(1, "1}")
        yield _i("step.stop", index=1)
        yield _i("step.stop", index=0, step_usage={"total_input_tokens": 999})
        reads.append("emit terminal")
        yield _iend("requires_action", steps=[{"type": "model_output", "content": [{"type": "text", "text": "first"}]},
                                              _itool("call-a", {"q": 1}), _itool("call-b", {"q": 2})],
                    usage={"total_thought_tokens": 1, "total_tokens": 18})
        yield b": clean tail\n\n"
        reads.append("raw eof")

    stream = translate_stream(raw(), "interactions", "gemini", "client-alias",
        on_native_usage=lambda usage: callbacks.append(("usage", usage)),
        on_terminal=lambda success: callbacks.append(("terminal", success)))
    first = _payload(await anext(stream))
    assert _gemini_parts(first) == [{"text": "first"}] and reads == []
    calls = [_gemini_parts(_payload(await anext(stream)))[0]["functionCall"] for _ in range(2)]
    assert reads == ["emit calls"] and callbacks == []
    assert calls == [{"name": "lookup", "id": "call-a", "args": {"q": 1}}, {"name": "lookup", "id": "call-b", "args": {"q": 2}}]
    final = _payload(await anext(stream))
    assert reads == ["emit calls", "emit terminal", "raw eof"]
    assert callbacks == [("usage", {"usage": _I_USAGE}), ("terminal", True)]
    assert final["responseId"] == "interaction-native" and final["modelVersion"] == "client-alias"
    assert final["candidates"] == [{"index": 0, "finishReason": "STOP"}]
    assert final["usageMetadata"] == {"promptTokenCount": 12, "candidatesTokenCount": 5, "cachedContentTokenCount": 3,
                                      "thoughtsTokenCount": 1, "totalTokenCount": 18}
    assert [frame async for frame in stream] == []


@pytest.mark.parametrize("root", ["generate-native", None])
@pytest.mark.asyncio
async def test_gemini_native_and_idless_same_name_calls_preserve_stable_correlation(root: str | None) -> None:
    output = [_payload(frame) for frame in await _translate([
        _g({"functionCall": {"name": "lookup", "args": {"q": 1}}}, id=root),
        _g({"functionCall": {"id": "call-native", "name": "lookup", "args": {"q": 2}}},
           {"functionCall": {"name": "lookup", "args": {"q": 3}}}, finish="STOP", id=root),
        _sse({"usageMetadata": _G_USAGE}),
    ], "gemini")]
    identity = output[0]["interaction"]["id"]
    assert identity == root if root else identity.startswith("msg_")
    terminal = output[-1]["interaction"]
    assert terminal["id"] == identity and terminal["status"] == "requires_action"
    assert terminal["steps"] == [_itool(synthetic_call_id(identity, 0), {"q": 1}), _itool("call-native", {"q": 2}),
                                 _itool(synthetic_call_id(identity, 2), {"q": 3})]


@pytest.mark.parametrize("source, parts", [
    ("gemini", [_g({"text": "confidential"}, finish="SAFETY")]),
    ("gemini", [_g(finish="MAX_TOKENS"), _sse({"usageMetadata": _G_USAGE})]),
    ("gemini", [_g({"text": "partial"}), _sse({"usageMetadata": _G_USAGE})]),
    ("gemini", [_g(finish="STOP")]),
    ("gemini", [_g(finish="STOP"), _sse({"usageMetadata": {**_G_USAGE, "totalTokenCount": 33}})]),
    ("gemini", [_g(finish="STOP"), _sse({"usageMetadata": _G_USAGE}), b"data: partial\n"]),
    ("gemini", [_g(finish="STOP"), _g({"text": "confidential"})]),
    ("gemini", [_g({"functionCall": {"id": SYNTHETIC_CALL_ID_PREFIX + "spoof", "name": "lookup", "args": {}}}, finish="STOP")]),
    ("interactions", [_istart(), _iend()]),
    ("interactions", [_istart(), _iend(usage={**_I_USAGE, "total_tokens": 33})]),
    ("interactions", [_istart(), _iend("requires_action", usage=_I_USAGE)]),
    ("interactions", [_istart(), _iend(usage=_I_USAGE), _i("error", error={"message": "confidential"})]),
    ("interactions", [_istart(), _iend(usage=_I_USAGE), b"data: [DONE]\n\ndata: [DONE]\n\n"]),
    ("interactions", [_istart(), _i("step.start", index=0, step=_itool("call-unclosed")), _iend("requires_action", usage=_I_USAGE)]),
    ("interactions", [_istart(), _i("step.start", index=0, step=_itool(SYNTHETIC_CALL_ID_PREFIX + "spoof"))]),
])
@pytest.mark.asyncio
async def test_unsupported_or_malformed_lifecycle_does_not_commit_terminal(source: str, parts: list[bytes]) -> None:
    terminal: list[bool] = []
    usage: list[dict[str, Any]] = []
    result = await _translate(parts, source, on_terminal=terminal.append, on_native_usage=usage.append)
    events = [_payload(frame) for frame in result]
    assert terminal == [False] and usage == [] and b"confidential" not in b"".join(result)
    if source == "gemini":
        assert events[-1]["event_type"] == "error"
        assert all(event["event_type"] != "interaction.completed" for event in events)
    else:
        assert events[-1]["error"]["status"] == "UNAVAILABLE"
        assert all("finishReason" not in candidate for event in events for candidate in event.get("candidates", []))


@pytest.mark.parametrize("source", ["gemini", "interactions"])
@pytest.mark.asyncio
async def test_postmarker_transport_failure_is_not_semantic_success(source: str) -> None:
    terminal: list[bool] = []
    usage: list[dict[str, Any]] = []

    async def raw() -> AsyncIterator[bytes]:
        if source == "gemini":
            yield _g(finish="STOP")
            yield _sse({"usageMetadata": _G_USAGE})
        else:
            yield _istart()
            yield _iend(usage=_I_USAGE)
        raise ConnectionError("confidential")

    target = "interactions" if source == "gemini" else "gemini"
    events = [_payload(frame) async for frame in translate_stream(raw(), source, target, "client-alias",
                      on_terminal=terminal.append, on_native_usage=usage.append)]
    assert terminal == [False] and usage == []
    assert events[-1]["error"]["message"] == "Reading the upstream stream failed."
