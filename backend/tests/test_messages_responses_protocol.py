import json
from copy import deepcopy

import pytest

from app.services.protocol_adapters.messages_responses import (
    UnsupportedProtocolFeature,
    convert_request,
    convert_response,
)
from app.services.protocol_adapters.responses_turn import response_item_id


def text(value):
    return {"type": "text", "text": value}


def input_text(value):
    return {"type": "input_text", "text": value}


def output_text(value, **extra):
    return {"type": "output_text", "text": value, "annotations": [], "logprobs": [], **extra}


def message(role, content):
    return {"role": role, "content": content}


def response_message(role, content, **extra):
    return {"type": "message", "role": role, "content": content, **extra}


def tool_use(call_id="native-id", **extra):
    return {"type": "tool_use", "id": call_id, "name": "lookup", "input": {"place": "杭州"}, **extra}


def function_call(call_id="native-id", **extra):
    return {"type": "function_call", "call_id": call_id, "name": "lookup", "arguments": '{"place":"杭州"}', **extra}


def tool_result(call_id="native-id", content="sunny", **extra):
    return {"type": "tool_result", "tool_use_id": call_id, "content": content, **extra}


def function_output(call_id="native-id", output="sunny", **extra):
    return {"type": "function_call_output", "call_id": call_id, "output": output, **extra}


def message_request(messages=None, **extra):
    return {"model": "alias", "messages": [message("user", "question")] if messages is None else messages, "max_tokens": 36, **extra}


def response_request(input="question", **extra):
    return {"model": "alias", "input": input, **extra}


def message_reply(content=None, finish="end_turn", **extra):
    return {
        "id": "root", "type": "message", "role": "assistant", "model": "upstream",
        "content": [text("answer")] if content is None else content, "stop_reason": finish, "stop_sequence": None,
        "usage": {"input_tokens": 5, "output_tokens": 4, "cache_read_input_tokens": 3, "cache_creation_input_tokens": 2}, **extra,
    }


def response_reply(output=None, status="completed", **extra):
    return {
        "id": "root", "object": "response", "created_at": 1700000000, "model": "upstream",
        "status": status, "incomplete_details": None, "error": None,
        "output": [response_message("assistant", [output_text("answer")], id="msg_1", status="completed")] if output is None else output,
        "usage": {"input_tokens": 10, "output_tokens": 4, "total_tokens": 14, "input_tokens_details": {"cached_tokens": 3}, "output_tokens_details": {"reasoning_tokens": 1}}, **extra,
    }


def test_request_text_and_controls_both_directions_are_stateless():
    source = message_request(system="Be brief", stream=True, temperature=0.7, top_p=0.9)
    out = convert_request(source, "message", "responses", "model-response")
    assert out == {
        "model": "model-response", "store": False, "stream": True, "temperature": 0.7, "top_p": 0.9,
        "input": [response_message("user", [input_text("question")])], "instructions": "Be brief", "max_output_tokens": 36,
    }
    reverse = convert_request(out, "responses", "message", "model-message")
    assert reverse == {
        "model": "model-message", "stream": True, "temperature": 0.7, "top_p": 0.9, "max_tokens": 36,
        "messages": [message("user", [text("question")])], "system": [text("Be brief")],
    }
    assert source["model"] == "alias"
    assert convert_request(response_request(), "responses", "message", "model-message")["max_tokens"] == 4096


def test_messages_client_metadata_is_validated_but_not_forwarded():
    payload = message_request(metadata={"user_id": "private-client-attribution"})
    assert convert_request(payload, "message", "responses", "m") == convert_request(
        message_request(), "message", "responses", "m"
    )
    for metadata in ({"user_id": 7}, {"unknown": "private-client-attribution"}):
        with pytest.raises(UnsupportedProtocolFeature, match="metadata"):
            convert_request(message_request(metadata=metadata), "message", "responses", "m")


def test_requests_roundtrip_interleaved_text_parallel_calls_and_results():
    schema = {"type": "object", "properties": {"place": {"type": "string"}}, "required": ["place"], "additionalProperties": False}
    tools = [{"name": "lookup", "input_schema": schema, "description": "Forecast", "strict": True}]
    choice = {"type": "tool", "name": "lookup", "disable_parallel_tool_use": True}
    source = message_request([
        message("user", [text("question")]),
        message("assistant", [text("First "), tool_use("a"), text("second "), tool_use("b"), text("done")]),
        message("user", [tool_result("b", [text("sun"), text("ny")]), tool_result("a", "windy"), text("thanks")]),
    ], tools=tools, tool_choice=choice)
    original = deepcopy(source)
    out = convert_request(source, "message", "responses", "model")
    assert source == original
    assert out["tool_choice"] == {"type": "function", "name": "lookup"}
    assert out["parallel_tool_calls"] is False
    assert out["tools"] == [{"type": "function", "name": "lookup", "description": "Forecast", "parameters": schema, "strict": True}]
    assert out["tools"][0]["parameters"] is not schema
    assert [item["type"] for item in out["input"]] == ["message", "message", "function_call", "message", "function_call", "message", "function_call_output", "function_call_output", "message"]
    a, b = [entry for entry in out["input"] if entry["type"] == "function_call"]
    assert (a["call_id"], b["call_id"]) == ("a", "b")
    assert "id" not in a and "id" not in b
    assert json.loads(a["arguments"]) == {"place": "杭州"}
    reverse = convert_request(out, "responses", "message", "model")
    assert reverse["tools"] == tools
    assert reverse["tool_choice"] == choice
    assert reverse["messages"] == [*source["messages"][:2], message("user", [tool_result("b", "sunny"), tool_result("a", "windy"), text("thanks")])]


@pytest.mark.parametrize("anth,openai", [("auto", "auto"), ("any", "required"), ("none", "none")])
def test_simple_tool_choices(anth, openai):
    out = convert_request(message_request(tool_choice={"type": anth}), "message", "responses", "m")
    assert out["tool_choice"] == openai
    assert convert_request(out, "responses", "message", "m")["tool_choice"] == {"type": anth}


def test_replays_client_visible_response_items_and_respects_both_id_namespaces():
    reply = convert_response(message_reply([text("before"), tool_use("native"), text("after")], finish="tool_use"), "message", "responses", "m")
    output = reply["output"]
    assert output[1]["id"].startswith("fc_") and output[1]["id"] != output[1]["call_id"]
    replay = response_request([response_message("user", "question"), *output, function_output("native", [input_text("done")])])
    result = convert_request(replay, "responses", "message", "m")
    assert result["messages"] == [
        message("user", [text("question")]), message("assistant", [text("before"), tool_use("native"), text("after")]),
        message("user", [tool_result("native", "done")]),
    ]
    with pytest.raises(UnsupportedProtocolFeature, match="orphan"):
        convert_request(response_request([*replay["input"][:-1], function_output(output[1]["id"])]), "responses", "message", "m")


def test_buffered_ordered_output_usage_and_deterministic_ids():
    original = message_reply([text("first"), text("more"), tool_use("a"), text("later"), tool_use("b")], finish="tool_use")
    out = convert_response(original, "message", "responses", "alias")
    assert out["status"] == "completed" and out["id"] == "root" and out["model"] == "alias"
    assert out["store"] is False
    assert out["usage"] == {
        "input_tokens": 10, "output_tokens": 4, "input_tokens_details": {"cached_tokens": 3, "cache_write_tokens": 2},
        "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 14,
    }
    assert [item["type"] for item in out["output"]] == ["message", "function_call", "message", "function_call"]
    ids = [item["id"] for item in out["output"]]
    assert len(set(ids)) == 4 and set(ids).isdisjoint({"root", "a", "b"})
    assert ids == [item["id"] for item in convert_response(original, "message", "responses", "alias")["output"]]
    reverse = convert_response(out, "responses", "message", "anth-alias")
    assert reverse["model"] == "anth-alias" and reverse["id"] == "root"
    assert reverse["content"] == original["content"]
    assert reverse["stop_reason"] == "tool_use"
    # Aggregate reads and writes are preserved; protocol-specific TTLs are not.
    assert reverse["usage"] == original["usage"]


def test_item_id_allocator_resolves_reserved_id_collision_and_replays_stably():
    initial = response_item_id("fc", "root", 1, set())
    original = message_reply([text("first"), tool_use(initial)], finish="tool_use")
    reply = convert_response(original, "message", "responses", "model")
    assert reply["output"][1]["id"] != initial
    assert reply["output"][1]["call_id"] == initial
    assert reply["output"] == convert_response(original, "message", "responses", "model")["output"]


def test_terminal_stop_and_truncation_status_and_usage():
    stopped = convert_response(message_reply(finish="stop_sequence", stop_sequence="BANG"), "message", "responses", "m")
    assert stopped["status"] == "completed" and "stop_sequence" not in stopped
    complete = convert_response(response_reply(), "responses", "message", "m")
    assert complete["stop_reason"] == "end_turn" and complete["stop_sequence"] is None
    assert complete["usage"] == {"input_tokens": 7, "output_tokens": 4, "cache_read_input_tokens": 3}
    length = convert_response(message_reply(finish="max_tokens"), "message", "responses", "m")
    assert length["status"] == "incomplete"
    assert length["output"][0]["status"] == "incomplete"
    assert length["incomplete_details"] == {"reason": "max_output_tokens"}
    assert convert_response(length, "responses", "message", "m")["stop_reason"] == "max_tokens"


def test_non_strict_messages_tool_disables_responses_automatic_strictness():
    schema = {"type": "object", "properties": {"free": {"type": "string"}}}
    request = message_request(tools=[{"name": "lookup", "input_schema": schema}])
    result = convert_request(request, "message", "responses", "m")
    assert result["tools"] == [{"type": "function", "name": "lookup", "parameters": schema, "strict": False}]
    reverse = convert_request(result, "responses", "message", "m")
    assert reverse["tools"] == [{"name": "lookup", "input_schema": schema, "strict": False}]


@pytest.mark.parametrize("source,payload,detail", [
    ("message", message_request(stop_sequences=["private-sentinel"]), "stop_sequences"),
    ("message", message_request(thinking={"type": "enabled"}), "unsupported fields"),
    ("message", message_request([message("user", [tool_result()])]), "orphan"),
    ("message", message_request([message("assistant", [tool_use(), tool_use()])]), "duplicate tool call ID"),
    ("message", message_request([message("assistant", [tool_use()]), message("user", [text("too early"), tool_result()])]), "must precede"),
    ("message", message_request([message("assistant", [tool_use()]), message("user", [tool_result(is_error=True)])]), "is_error"),
    ("message", message_request([message("assistant", [tool_use()]), message("user", [tool_result(), tool_result()])]), "duplicate tool result"),
    ("message", message_request([message("assistant", [tool_use()]), message("assistant", "early")]), "unanswered calls"),
    ("message", message_request([message("assistant", [tool_use(input={"bad": float("inf")})])]), "valid JSON"),
    ("message", message_request(max_tokens=0), "max_tokens"),
    ("responses", response_request(previous_response_id="private-sentinel"), "previous_response_id"),
    ("responses", response_request(conversation={"id": "private-sentinel"}), "conversation"),
    ("responses", response_request(store=True), "store"),
    ("responses", response_request(background=True), "background"),
    ("responses", response_request(stream="true"), "stream"),
    ("responses", response_request(reasoning={"effort": "low"}), "unsupported fields"),
    ("responses", response_request(temperature=1.5), "0–1"),
    ("responses", response_request([{"type": "item_reference", "id": "private-sentinel"}]), "only inline text"),
    ("responses", response_request([function_call(id="fc_one"), function_call("two", id="fc_one"), function_output()]), "duplicate Responses item"),
    ("responses", response_request([function_call(), function_output("fc_one")]), "orphan"),
    ("responses", response_request([function_call(), function_output(), function_output()]), "duplicate tool result"),
    ("responses", response_request([function_call()]), "unanswered calls"),
    ("responses", response_request([function_call(arguments='{"x":'), function_output()]), "valid JSON"),
    ("responses", response_request([function_call(arguments='[]'), function_output()]), "JSON object"),
    ("responses", response_request([response_message("user", "text", phase="commentary")]), "assistant phases"),
    ("responses", response_request(tools=[{"type": "function", "name": "lookup", "parameters": {"type": "object"}}]), "automatic strict mode"),
    ("responses", response_request(tools=[{"type": "function", "name": "lookup", "parameters": {"type": "object"}, "strict": None}]), "automatic strict mode"),
])
def test_unsupported_requests_are_rejected_cleanly(source, payload, detail):
    target = "responses" if source == "message" else "message"
    with pytest.raises(UnsupportedProtocolFeature, match=detail) as failure:
        convert_request(payload, source, target, "m")
    assert "private-sentinel" not in str(failure.value)


@pytest.mark.parametrize("source,payload,detail", [
    ("message", message_reply(finish="pause_turn"), "stop_reason"),
    ("message", message_reply(finish="stop_sequence"), "stop_sequence"),
    ("message", message_reply(finish="tool_use"), "inconsistent tool call"),
    ("message", message_reply([tool_use()], finish="max_tokens"), "token-truncated"),
    ("message", message_reply([tool_use(), tool_use()], finish="tool_use"), "duplicate tool call"),
    ("message", message_reply([{"type": "thinking", "signature": "opaque"}]), "only text output"),
    ("message", message_reply([{**text("hello"), "citations": [{"type": "opaque"}]}]), "citations"),
    ("message", message_reply(usage={"input_tokens": 2}), "output_tokens"),
    ("responses", response_reply(status="in_progress"), "status"),
    ("responses", response_reply(status="incomplete", incomplete_details={"reason": "content_filter"}), "token-limited"),
    ("responses", response_reply([function_call(id="fc_x")], status="incomplete", incomplete_details={"reason": "max_output_tokens"}), "token-truncated"),
    ("responses", response_reply([function_call(id="fc_x", arguments='{"x":')]), "valid JSON"),
    ("responses", response_reply([{"type": "reasoning", "id": "rs_item"}]), "only text output"),
    ("responses", response_reply([response_message("assistant", [{"type": "refusal", "refusal": "denied"}], id="m")]), "only text parts"),
    ("responses", response_reply([response_message("assistant", [output_text("text", logprobs=[{}])], id="m")]), "logprobs"),
    ("responses", response_reply([response_message("assistant", [output_text("text")], id="m", status="in_progress")]), "incompatible"),
    ("responses", response_reply(usage={"input_tokens": 2, "output_tokens": 4, "total_tokens": 0}), "total_tokens"),
    ("responses", response_reply(usage={"input_tokens": 2, "output_tokens": 4, "total_tokens": 6, "input_tokens_details": {"cached_tokens": 12}}), "cached_tokens"),
])
def test_unsupported_response_features_are_not_silently_dropped(source, payload, detail):
    target = "responses" if source == "message" else "message"
    with pytest.raises(UnsupportedProtocolFeature, match=detail):
        convert_response(payload, source, target, "m")


def test_native_null_citation_placeholder_is_not_a_citation():
    source = message_reply([{**text("answer"), "citations": None}])
    result = convert_response(source, "message", "responses", "m")
    assert result["output"][0]["content"] == [output_text("answer")]
