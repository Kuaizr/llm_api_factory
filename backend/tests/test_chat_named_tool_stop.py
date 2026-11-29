"""Official Chat named tools may return full tool data with finish_reason=stop."""

import json

import pytest

from app.services.protocol_adapters import gemini_chat, gemini_stream, messages_chat, stream

CALL = {"id": "call_named", "type": "function", "function": {
    "name": "lookup", "arguments": '{"city":"Oslo"}',
}}
BASE = {"id": "chatcmpl-named", "created": 100, "model": "gpt-4.1-mini"}
USAGE = {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
ALIAS = "test-alias"


@pytest.mark.parametrize("target,codec", [("gemini", gemini_chat), ("message", messages_chat)])
@pytest.mark.parametrize("finish", ["stop", "tool_calls"])
def test_named_tool_stop_buffered(target, codec, finish):
    payload = {**BASE, "object": "chat.completion", "choices": [{"index": 0, "finish_reason": finish,
        "message": {"role": "assistant", "content": None, "tool_calls": [CALL]}}], "usage": USAGE}
    result = codec.convert_response(payload, "chat", target, ALIAS)
    if target == "message":
        assert result["stop_reason"] == "tool_use"
        assert result["content"][0] == {"type": "tool_use", "id": "call_named", "name": "lookup", "input": {"city": "Oslo"}}
    else:
        candidate, = result["candidates"]
        assert candidate["finishReason"] == "STOP"
        assert candidate["content"]["parts"] == [{"functionCall": {"id": "call_named", "name": "lookup", "args": {"city": "Oslo"}}}]


def chunk(delta, finish=None):
    return {**BASE, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


@pytest.mark.parametrize("target,codec", [("gemini", gemini_stream), ("message", stream)])
@pytest.mark.parametrize("finish", ["stop", "tool_calls"])
@pytest.mark.asyncio
async def test_named_tool_stop_sse(target, codec, finish):
    async def upstream():
        for payload in [chunk({"role": "assistant", "tool_calls": [{**CALL, "index": 0,
                "function": {"name": "lookup", "arguments": '{"city":'}}]}),
                chunk({"tool_calls": [{"index": 0, "function": {"arguments": '"Oslo"}'}}]}),
                chunk({}, finish), {**BASE, "object": "chat.completion.chunk", "choices": [], "usage": USAGE}]:
            yield f"data: {json.dumps(payload)}\n\n".encode()
        yield b"data: [DONE]\n\n"

    events = [json.loads(line[6:]) async for frame in codec.translate_stream(upstream(), "chat", target, ALIAS)
              for line in frame.splitlines() if line.startswith(b"data: ")]
    if target == "message":
        assert events[-1]["type"] == "message_stop"
        assert events[-2]["delta"]["stop_reason"] == "tool_use"
        raw = "".join(e["delta"]["partial_json"] for e in events if e["type"] == "content_block_delta")
        assert json.loads(raw) == {"city": "Oslo"}
    else:
        calls = [part["functionCall"] for e in events for c in e["candidates"]
                 for part in c.get("content", {}).get("parts", []) if "functionCall" in part]
        assert calls == [{"id": "call_named", "name": "lookup", "args": {"city": "Oslo"}}]
        assert events[-1]["candidates"][0]["finishReason"] == "STOP"
