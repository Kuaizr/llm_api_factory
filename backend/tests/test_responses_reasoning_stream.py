import asyncio
import json
from collections.abc import AsyncIterator
from copy import deepcopy

import pytest

from app.services.protocol_adapters import responses_reasoning_stream as adapter
from app.services.protocol_adapters.sse import StreamProtocolError


_SECRET = "fixed-opaque-fixture-value"
_SUMMARY = [{"type": "summary_text", "text": "provider summary"}]
_USAGE = {"input_tokens": 3, "output_tokens": 5, "total_tokens": 8}


def _event(kind: str, **payload) -> dict:
    return {"type": kind, **payload}


def _resource(status: str, output: list[dict]) -> dict:
    return {"id": "resp_1", "object": "response", "status": status, "output": output, "store": False}


def _wire(events: list[dict]) -> bytes:
    return b"".join(
        f"event: {event['type']}\r\ndata: {json.dumps({'sequence_number': i, **event}, ensure_ascii=False)}\r\n\r\n".encode()
        for i, event in enumerate(events)
    )


async def _chunks(*chunks: bytes | str) -> AsyncIterator[bytes | str]:
    for chunk in chunks:
        yield chunk


def _events(*, cipher_at: str = "terminal") -> list[dict]:
    reason = {"type": "reasoning", "id": "rs_1", "summary": _SUMMARY}
    initial_reason = {**reason, "summary": [], "encrypted_content": None}
    done_reason = dict(reason)
    terminal_reason = dict(reason)
    {"added": initial_reason, "done": done_reason, "terminal": terminal_reason}[cipher_at]["encrypted_content"] = _SECRET
    reason_indices = {"output_index": 0, "item_id": "rs_1"}
    text = {"type": "output_text", "text": "你好", "annotations": [], "logprobs": []}
    message = {"type": "message", "id": "msg_1", "content": [text], "role": "assistant", "status": "completed"}
    text_indices = {"output_index": 1, "item_id": "msg_1", "content_index": 0}
    tool = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "lookup", "arguments": '{"x":1}',
            "status": "completed"}
    tool_indices = {"output_index": 2, "item_id": "fc_1"}
    return [
        _event("response.created", response=_resource("in_progress", [])),
        _event("response.in_progress", response=_resource("in_progress", [])),
        _event("response.output_item.added", output_index=0, item=initial_reason),
        _event("response.reasoning_summary_part.added", **reason_indices, summary_index=0, part={"type": "summary_text", "text": ""}),
        _event("response.reasoning_summary_text.delta", **reason_indices, summary_index=0, delta="provider "),
        _event("response.reasoning_summary_text.delta", **reason_indices, summary_index=0, delta="summary"),
        _event("response.reasoning_summary_part.done", **reason_indices, summary_index=0, part=_SUMMARY[0]),
        _event("response.reasoning_text.delta", **reason_indices, content_index=0, delta="unpublished"),
        _event("response.output_item.done", output_index=0, item=done_reason),
        _event("response.output_item.added", output_index=1, item={**message, "status": "in_progress", "content": []}),
        _event("response.content_part.added", **text_indices, part={**text, "text": ""}),
        _event("response.output_text.delta", **text_indices, delta="你", logprobs=[]),
        _event("response.output_text.delta", **text_indices, delta="好", logprobs=[]),
        _event("response.output_text.done", **text_indices, text=text["text"], logprobs=[]),
        _event("response.content_part.done", **text_indices, part=text),
        _event("response.output_item.added", output_index=2, item={**tool, "status": "in_progress", "arguments": ""}),
        _event("response.function_call_arguments.delta", **tool_indices, delta='{"x"'),
        _event("response.output_item.done", output_index=1, item=deepcopy(message)),
        _event("response.function_call_arguments.delta", **tool_indices, delta=":1}"),
        _event("response.function_call_arguments.done", **tool_indices, arguments=tool["arguments"], name="lookup"),
        _event("response.output_item.done", output_index=2, item=deepcopy(tool)),
        _event("response.completed", response={**_resource("completed", [terminal_reason, message, tool]), "usage": _USAGE}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("cipher_at", ["added", "done", "terminal"])
async def test_collects_native_reasoning_text_and_tools(cipher_at: str) -> None:
    events = _events(cipher_at=cipher_at)
    wire = _wire(events)
    chunks = [wire[i:i + 13] for i in range(0, len(wire), 13)]
    result = await adapter.collect_response(_chunks(*chunks, ": keep-alive\n\n"))
    expected = events[-1]["response"]
    expected["output"][0]["encrypted_content"] = _SECRET
    assert result == expected
    assert "unpublished" not in json.dumps(result)


@pytest.mark.asyncio
async def test_prefers_latest_verified_ciphertext_when_provider_reseals_item() -> None:
    events = _events()
    events[2]["item"]["encrypted_content"] = "early-seal-fixture"
    events[8]["item"]["encrypted_content"] = "completed-seal-fixture"
    result = await adapter.collect_response(_chunks(_wire(events)))
    assert result["output"][0]["encrypted_content"] == _SECRET


@pytest.mark.asyncio
async def test_returns_only_when_upstream_reaches_eof() -> None:
    consumed_terminal = asyncio.Event()
    release_eof = asyncio.Event()

    async def chunks() -> AsyncIterator[bytes]:
        yield _wire(_events())
        consumed_terminal.set()
        await release_eof.wait()

    result = asyncio.create_task(adapter.collect_response(chunks()))
    try:
        await asyncio.wait_for(consumed_terminal.wait(), timeout=1)
        assert not result.done()
    finally:
        release_eof.set()
        response = await result
    assert response["output"][-1]["type"] == "function_call"


@pytest.mark.asyncio
async def test_accepts_token_limited_reasoning_with_sparse_metadata() -> None:
    reason = {"type": "reasoning", "id": "rs_1", "status": "incomplete"}
    resource = _resource("incomplete", [{**reason, "encrypted_content": _SECRET}])
    resource["incomplete_details"] = {"reason": "max_output_tokens"}
    result = await adapter.collect_response(_chunks(_wire([
        _event("response.created", response=_resource("in_progress", [])),
        _event("response.output_item.added", output_index=0, item={**reason, "status": "in_progress"}),
        _event("response.reasoning_summary_text.done", output_index=0, item_id="rs_1", summary_index=0, text="partial"),
        _event("response.output_item.done", output_index=0, item=reason),
        _event("response.incomplete", response=resource),
    ])))
    assert result["output"][0] == {**reason, "encrypted_content": _SECRET, "summary": []}


@pytest.mark.asyncio
@pytest.mark.parametrize("corruption", [
    "response-id", "reason-event-id", "terminal-tool-id", "terminal-call-id", "terminal-text", "terminal-arguments",
    "stream-arguments", "duplicate-output-id", "out-of-order", "duplicate-sequence", "missing-done", "missing-terminal",
    "extra-output", "status", "cipher-missing", "reason-summary-conflict", "server-storage",
    "incomplete-with-tool", "bad-function-json", "wrong-reasoning-index",
])
async def test_rejects_inconsistent_lifecycle_before_exposing_output(corruption: str) -> None:
    events = _events()
    terminal = events[-1]["response"]
    match corruption:
        case "response-id": terminal["id"] = "other"
        case "reason-event-id": events[4]["item_id"] = "other"
        case "terminal-tool-id": terminal["output"][2]["id"] = "other"
        case "terminal-call-id": terminal["output"][2]["call_id"] = "other"
        case "terminal-text": terminal["output"][1]["content"] = [{"type": "output_text", "text": "changed"}]
        case "terminal-arguments": terminal["output"][2]["arguments"] = "{}"
        case "stream-arguments": events[16]["delta"] = "substituted"
        case "duplicate-output-id": events[9]["item"]["id"] = "rs_1"
        case "out-of-order": events[9]["output_index"] = 2
        case "duplicate-sequence": events[5]["sequence_number"] = 4
        case "missing-done": del events[-2]
        case "missing-terminal": events.pop()
        case "extra-output": terminal["output"].append(terminal["output"][-1])
        case "status": events[8]["item"]["status"] = "incomplete"
        case "cipher-missing": del terminal["output"][0]["encrypted_content"]
        case "reason-summary-conflict": terminal["output"][0]["summary"] = [{"type": "summary_text", "text": "changed"}]
        case "server-storage": terminal["store"] = True
        case "incomplete-with-tool":
            events[-1]["type"] = "response.incomplete"
            terminal.update(status="incomplete", incomplete_details={"reason": "max_output_tokens"})
        case "bad-function-json":
            events[16]["delta"], events[18]["delta"] = "[", "]"
            events[19]["arguments"] = events[20]["item"]["arguments"] = terminal["output"][2]["arguments"] = "[]"
        case "wrong-reasoning-index": events[4].pop("summary_index")
    with pytest.raises(StreamProtocolError, match="^Invalid or incomplete upstream Responses stream\\.$"):
        await adapter.collect_response(_chunks(_wire(events)))


@pytest.mark.asyncio
@pytest.mark.parametrize("tail", [b"data: partial", b"data: partial\n", b"data: [DONE]\n\n", b"\xff\n\n",
                                 b"event: response.failed\ndata: {}\n\n"])
async def test_rejects_malformed_or_unexpected_trailing_data(tail: bytes) -> None:
    with pytest.raises(StreamProtocolError):
        await adapter.collect_response(_chunks(_wire(_events()), tail))


@pytest.mark.asyncio
async def test_sanitizes_transport_exception_even_after_terminal() -> None:
    async def chunks() -> AsyncIterator[bytes]:
        yield _wire(_events())
        raise RuntimeError(_SECRET)

    with pytest.raises(StreamProtocolError) as failure:
        await adapter.collect_response(chunks())
    assert _SECRET not in str(failure.value)
    assert failure.value.__cause__ is None and failure.value.__context__ is None


@pytest.mark.asyncio
async def test_byte_limit_counts_utf8_and_keepalive_after_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    wire = _wire(_events())
    keepalive = ": 你\n\n"
    monkeypatch.setattr(adapter, "_MAX_BYTES", len(wire) + len(keepalive.encode()) - 1)
    with pytest.raises(StreamProtocolError):
        await adapter.collect_response(_chunks(wire, keepalive))
    monkeypatch.setattr(adapter, "_MAX_BYTES", len(wire) + len(keepalive.encode()))
    assert (await adapter.collect_response(_chunks(wire, keepalive)))["id"] == "resp_1"


@pytest.mark.asyncio
async def test_malformed_json_and_repeated_keys_are_not_accepted() -> None:
    duplicate = b'data: {"type":"response.created","response":{"id":"wrong","id":"resp_1"}}\n\n'
    for first in (duplicate, b"data: {malformed}\n\n"):
        with pytest.raises(StreamProtocolError):
            await adapter.collect_response(_chunks(first, _wire(_events()[1:])))
