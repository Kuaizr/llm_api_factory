import json
from copy import deepcopy

import pytest

from app.services.protocol_adapters.messages_interactions import UnsupportedProtocolFeature, convert_request, convert_response


def text(value, **extra):
    return {"type": "text", "text": value, **extra}


def anth_call(call_id="native", **extra):
    return {"type": "tool_use", "id": call_id, "name": "lookup", "input": {"place": "杭州"}, **extra}


def native_call(call_id="native", **extra):
    return {"type": "function_call", "id": call_id, "name": "lookup", "arguments": {"place": "杭州"}, **extra}


def anth_result(call_id="native", value="sunny", **extra):
    return {"type": "tool_result", "tool_use_id": call_id, "content": value, **extra}


def native_result(call_id="native", value="sunny", **extra):
    return {"type": "function_result", "call_id": call_id, "result": value, **extra}


def msg(role, content):
    return {"role": role, "content": content}


def step(kind, *blocks):
    return {"type": kind, "content": list(blocks)}


def anth_request(messages=None, **extra):
    return {"model": "alias", "messages": [msg("user", "query")] if messages is None else messages, "max_tokens": 64, **extra}


def native_request(input="query", **extra):
    return {"model": "alias", "input": input, **extra}


def anth_reply(content=None, reason="end_turn", **extra):
    return {
        "id": "root", "type": "message", "role": "assistant", "model": "upstream", "stop_reason": reason,
        "stop_sequence": None, "content": [text("answer")] if content is None else content,
        "usage": {"input_tokens": 6, "output_tokens": 4, "cache_read_input_tokens": 3, "cache_creation_input_tokens": 2}, **extra,
    }


def native_reply(steps=None, status="completed", **extra):
    return {
        "id": "root", "model": "upstream", "status": status, "created": "2023-11-14T22:13:20Z", "updated": "2023-11-14T22:13:20Z",
        "steps": [step("model_output", text("answer"))] if steps is None else steps,
        "usage": {"total_input_tokens": 8, "total_tool_use_tokens": 2, "total_output_tokens": 3, "total_thought_tokens": 1, "total_cached_tokens": 3, "total_tokens": 14}, **extra,
    }


@pytest.mark.parametrize("value", ["query", text("query"), [text("query")], [step("user_input", text("query"))]])
def test_text_sampling_and_stop_controls_are_stateless(value):
    incoming = native_request(value, stream=True, system_instruction="Be brief", response_modalities=["text"], generation_config={
        "max_output_tokens": 31, "temperature": 0.5, "top_p": 0.6, "stop_sequences": ["END"],
    })
    messages = convert_request(incoming, "interactions", "message", "target")
    assert messages == {
        "model": "target", "messages": [msg("user", [text("query")])], "system": [text("Be brief")],
        "stream": True, "max_tokens": 31, "temperature": 0.5, "top_p": 0.6, "stop_sequences": ["END"],
    }
    assert convert_request(messages, "message", "interactions", "target") == {
        "model": "target", "store": False, "input": [step("user_input", text("query"))],
        "system_instruction": "Be brief", "stream": True, "generation_config": incoming["generation_config"],
    }
    assert convert_request(native_request(), "interactions", "message", "target")["max_tokens"] == 4096


def test_replays_ordered_text_tool_calls_results_and_tool_schema():
    schema = {"type": "object", "properties": {"place": {"type": "string"}}, "required": ["place"]}
    native_tool = {"type": "function", "name": "lookup", "description": "Weather", "parameters": schema}
    source = native_request([
        step("user_input", text("query")), step("model_output", text("First "), text("look")), native_call("a"),
        step("model_output", text("then")), native_call("b"),
        native_result("b", {"place": "杭州"}), native_result("a", [text("sun"), text("ny")], name="lookup"),
        step("user_input", text("thanks")),
    ], tools=[native_tool], generation_config={"tool_choice": {"allowed_tools": {"mode": "any", "tools": ["lookup"]}}})
    original = deepcopy(source)
    anth = convert_request(source, "interactions", "message", "target")
    assert source == original
    assert anth["messages"] == [
        msg("user", [text("query")]), msg("assistant", [text("First "), text("look"), anth_call("a"), text("then"), anth_call("b")]),
        msg("user", [anth_result("b", '{"place":"\\u676d\\u5dde"}'), anth_result("a"), text("thanks")]),
    ]
    assert json.loads(anth["messages"][2]["content"][0]["content"]) == {"place": "杭州"}
    assert anth["tools"] == [{"name": "lookup", "description": "Weather", "input_schema": schema}]
    assert anth["tools"][0]["input_schema"] is not schema
    assert anth["tool_choice"] == {"type": "tool", "name": "lookup"}
    replay = convert_request(anth, "message", "interactions", "target")
    assert replay["input"][0:5] == source["input"][0:5]
    assert replay["input"][5:8] == [native_result("b", {"place": "杭州"}, name="lookup"), native_result("a", name="lookup"), step("user_input", text("thanks"))]
    assert replay["tools"] == [native_tool]
    assert replay["generation_config"]["tool_choice"] == source["generation_config"]["tool_choice"]


@pytest.mark.parametrize("anth,interaction", [("auto", "auto"), ("any", "any"), ("none", "none")])
def test_simple_tool_choice(anth, interaction):
    native = convert_request(anth_request(tool_choice={"type": anth}), "message", "interactions", "m")
    assert native["generation_config"]["tool_choice"] == interaction
    assert convert_request(native, "interactions", "message", "m")["tool_choice"] == {"type": anth}


def test_buffered_reply_roundtrip_with_ordered_blocks_and_cache_usage():
    source = anth_reply([text("First", citations=None), anth_call("a"), text("then"), anth_call("b"), text("done")], reason="tool_use")
    native = convert_response(source, "message", "interactions", "public")
    assert native["model"] == "public" and native["id"] == "root" and native["status"] == "requires_action"
    assert native["created"] == native["updated"] and native["created"].endswith("Z")
    assert native["steps"] == [step("model_output", text("First")), native_call("a"), step("model_output", text("then")), native_call("b"), step("model_output", text("done"))]
    assert native["usage"] == {"total_input_tokens": 11, "total_output_tokens": 4, "total_cached_tokens": 3, "total_tokens": 15}
    reverse = convert_response(native, "interactions", "message", "alias")
    assert reverse["model"] == "alias" and reverse["id"] == "root" and reverse["stop_reason"] == "tool_use"
    assert reverse["content"] == [text("First"), anth_call("a"), text("then"), anth_call("b"), text("done")]
    assert reverse["usage"] == {"input_tokens": 8, "output_tokens": 4, "cache_read_input_tokens": 3}


def test_native_echo_validation_and_usage_breakdown():
    source = native_reply([step("user_input", text("query")), native_call("first"), native_result("first"), step("model_output", text("answer"))])
    reply = convert_response(source, "interactions", "message", "m")
    assert reply["content"] == [text("answer")]
    assert reply["stop_reason"] == "end_turn"
    assert reply["usage"] == {"input_tokens": 7, "output_tokens": 4, "cache_read_input_tokens": 3}


def test_observed_matched_stop_has_no_interactions_equivalent_detail():
    native = convert_response(anth_reply(reason="stop_sequence", stop_sequence="END"), "message", "interactions", "m")
    assert native["status"] == "completed"
    assert "stop_sequence" not in native
    assert convert_response(native, "interactions", "message", "m")["stop_reason"] == "end_turn"


@pytest.mark.parametrize("source,body,match", [
    ("interactions", native_request(store=True), "store"),
    ("interactions", native_request(previous_interaction_id="private-sentinel"), "previous_interaction_id"),
    ("interactions", native_request(background=True), "background"),
    ("interactions", native_request(agent="private-sentinel"), "unsupported fields"),
    ("interactions", native_request(response_mime_type="application/json"), "plain text"),
    ("interactions", native_request(generation_config={"top_p": 1.1}), "shared sampler range"),
    ("interactions", native_request(generation_config={"stop_sequences": "end"}), "expected list"),
    ("interactions", native_request([native_call(), native_result(is_error=True)]), "structured tool error"),
    ("interactions", native_request([native_call(), native_result(name="wrong")]), "corresponding function"),
    ("interactions", native_request([native_result()]), "orphan"),
    ("interactions", native_request([native_call(), native_result(), native_result()]), "duplicate tool result"),
    ("interactions", native_request([native_call()]), "unanswered calls"),
    ("interactions", native_request([{"type": "thought", "signature": "private-sentinel"}]), "ordinary function steps"),
    ("message", anth_request(stop_sequences=[""]), "must not be empty"),
    ("message", anth_request(tool_choice={"type": "auto", "disable_parallel_tool_use": True}), "disabling parallel"),
    ("message", anth_request(tools=[{"name": "lookup", "input_schema": {"type": "object"}, "strict": True}]), "strict tool"),
])
def test_unsupported_requests_fail_closed(source, body, match):
    with pytest.raises(UnsupportedProtocolFeature, match=match) as ex:
        convert_request(body, source, "message" if source == "interactions" else "interactions", "m")
    assert "private-sentinel" not in str(ex.value)


@pytest.mark.parametrize("source,body,match", [
    ("message", anth_reply(reason="max_tokens"), "no equivalent token-limit"),
    ("message", anth_reply(reason="pause_turn"), "stop_reason"),
    ("interactions", native_reply(status="incomplete"), "status"),
    ("interactions", native_reply(status="requires_action"), "inconsistent"),
    ("interactions", native_reply([native_call()]), "inconsistent"),
    ("interactions", native_reply([native_call(), native_call()], "requires_action"), "duplicate tool call ID"),
    ("interactions", native_reply([native_call(), native_result(), native_call()], "requires_action"), "duplicate tool call ID"),
    ("interactions", native_reply([step("model_output", text("answer", annotations=[{}]))]), "citations"),
    ("interactions", native_reply([step("model_output", {"type": "image", "data": "private-sentinel"})]), "only text"),
    ("interactions", native_reply(usage={}), "total_tokens"),
    ("interactions", native_reply(usage={"total_input_tokens": 1, "total_tokens": 2}), "does not match"),
    ("interactions", native_reply(usage={"total_input_tokens": 1, "total_cached_tokens": 2, "total_tokens": 1}), "cannot exceed"),
])
def test_unsupported_replies_fail_closed(source, body, match):
    with pytest.raises(UnsupportedProtocolFeature, match=match) as ex:
        convert_response(body, source, "message" if source == "interactions" else "interactions", "m")
    assert "private-sentinel" not in str(ex.value)
