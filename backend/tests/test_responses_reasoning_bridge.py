import copy

import pytest
from starlette.responses import StreamingResponse

from app.api.v1.route_modules.proxy_protocol import translate_proxy_response
from app.api.v1.route_modules.proxy_stream_state import AdapterStreamState
from test_responses_reasoning_stream import _chunks, _events, _wire

from app.core.config import ProtocolAdapterRuleBinding
from app.services.protocol_adapters import responses_reasoning_bridge as bridge
from app.services.protocol_adapters.messages_chat import UnsupportedProtocolFeature
from app.services.protocol_adapters.responses_reasoning_carrier import ResponsesReasoningCarrier


_MODEL = "gpt-6.2-sol"
_BASE = {"model": _MODEL, "stream": True, "max_tokens": 1024,
         "messages": [{"role": "user", "content": "Run both tools."}]}


def carrier(caller="owner"):
    return ResponsesReasoningCarrier.for_scope(b"fixture", scope=(caller, "rule", "endpoint", "key"))


def native(response_id="resp_1", prefix="a", *, with_tools=True):
    items = [{"type": "reasoning", "id": f"rs_{prefix}", "summary": [], "encrypted_content": f"fixture-{prefix}"},
             {"id": f"msg_{prefix}", "type": "message", "role": "assistant", "phase": "commentary" if with_tools else "final_answer",
              "content": [{"type": "output_text", "text": "OK", "annotations": []}]}]
    if with_tools:
        items.extend({"type": "function_call", "id": f"fc_{prefix}{i}", "call_id": f"call_{prefix}{i}",
                      "arguments": '{"q":1}', "name": name, "status": "completed"}
                     for i, name in enumerate(("read", "write")))
    return {"id": response_id, "status": "completed", "output": items,
            "usage": {"input_tokens": 5, "output_tokens": 3, "total_tokens": 8}}


def reply(request, output, target=None):
    target = target or carrier()
    prior = bridge.encode_request(request, _MODEL, target)["input"]
    return bridge.encode_reply(output, _MODEL, target, bridge.input_fingerprint(prior))


def append_turn(request, response):
    ids = [block["id"] for block in response["content"] if block["type"] == "tool_use"]
    return {**request, "messages": [*request["messages"], {"role": "assistant", "content": response["content"]},
              {"role": "user", "content": [{"type": "tool_result", "tool_use_id": i, "content": "returned"} for i in reversed(ids)]
               if ids else "Next."}]}


def test_exact_order_kept_with_parallel_results_and_multiple_rounds():
    first = native()
    reply1 = reply(_BASE, first)
    assert reply1["content"][0]["type"] == "redacted_thinking"
    assert "fixture-a" not in str(reply1)
    assert all(i["id"].startswith("toolu_lmfr1_") for i in reply1["content"] if i["type"] == "tool_use")
    second_request = append_turn(_BASE, reply1)
    second = bridge.encode_request(second_request, _MODEL, carrier())
    assert second["store"] is False and second["include"] == ["reasoning.encrypted_content"]
    assert second["input"][1:5] == first["output"]
    assert [i["call_id"] for i in second["input"][-2:]] == ["call_a1", "call_a0"]
    final = native("resp_2", "b", with_tools=False)
    third = bridge.encode_request(append_turn(second_request, reply(second_request, final)), _MODEL, carrier())
    assert third["input"][7:9] == final["output"]


@pytest.mark.parametrize("edit", ["prefix", "arguments", "drop", "caller", "expired"])
def test_invalid_replay_fails_closed(edit, monkeypatch):
    request = copy.deepcopy(append_turn(_BASE, reply(_BASE, native())))
    acl = carrier()
    if edit == "prefix":
        request["messages"][0]["content"] = "Changed prefix."
    elif edit == "arguments":
        request["messages"][1]["content"][2]["input"]["q"] = 7
    elif edit == "drop":
        request["messages"][1]["content"].pop(0)
    elif edit == "caller":
        acl = carrier("foreign")
    else:
        now = bridge.time.time()
        monkeypatch.setattr(bridge.time, "time", lambda: now + 86_401)
    with pytest.raises(UnsupportedProtocolFeature):
        bridge.encode_request(request, _MODEL, acl)


def test_in_band_system_text_preserves_order_and_privilege():
    request = {**_BASE, "messages": [*_BASE["messages"], {"role": "system", "content": "New policy."}]}
    native_input = bridge.encode_request(request, _MODEL, carrier())["input"]
    assert native_input[-1] == {"type": "message", "role": "system",
                                "content": [{"type": "input_text", "text": "New policy."}]}
    result = bridge.encode_request(append_turn(request, reply(request, native())), _MODEL, carrier())
    assert result["input"][1] == native_input[1]
    assert result["input"][2]["type"] == "reasoning"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_tail", [False, True])
async def test_http_stream_never_emits_tool_or_seal_after_invalid_tail(bad_tail):
    wire = _wire(_events())
    if bad_tail:
        wire += b'event: error\ndata: {"type":"error","message":"private"}\n\n'
    state = AdapterStreamState()
    response = translate_proxy_response(StreamingResponse(_chunks(wire), media_type="text/event-stream"),
                                        source="responses", target="message", model=_MODEL, stream_state=state,
                                        reasoning_replay=(carrier(), bridge.input_fingerprint([])))
    actual = b"".join([chunk async for chunk in response.body_iterator])
    assert b"fixed-opaque-fixture-value" not in actual and b"private" not in actual
    if bad_tail:
        assert state.outcome is False
        assert b"event: error" in actual
        assert b"content_block_start" not in actual and b"message_stop" not in actual
    else:
        assert state.outcome is True
        assert b"redacted_thinking" in actual and b"toolu_lmfr1_" in actual and b"message_stop" in actual
        assert state.native_usage == {"usage": {"input_tokens": 3, "output_tokens": 5, "total_tokens": 8}}


def test_config_only_accepts_explicit_messages_to_responses():
    identity = "0c5ecc73-c254-421a-8b3b-8bced86f2c52"
    assert not ProtocolAdapterRuleBinding(direction="chat->message", rule_identity=identity).responses_reasoning_replay
    with pytest.raises(ValueError, match="message->responses"):
        ProtocolAdapterRuleBinding(direction="chat->message", rule_identity=identity, responses_reasoning_replay=True)
