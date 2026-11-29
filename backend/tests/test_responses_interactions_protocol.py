import json

import pytest

from app.services.protocol_adapters.responses_interactions import UnsupportedProtocolFeature, convert_request, convert_response


def text(value):
    return {"type": "text", "text": value}


def step(kind, *content):
    return {"type": kind, "content": list(content)}


def call(call_id="call_native", **overrides):
    return {"type": "function_call", "id": call_id, "name": "lookup", "arguments": {"city": "杭州"}, **overrides}


def result(call_id="call_native", value="sunny", **fields):
    return {"type": "function_result", "call_id": call_id, "result": value, **fields}


def interaction_input(input="query", **fields):
    return {"model": "alias", "input": input, **fields}


def responses_input(input="query", **fields):
    return {"model": "alias", "input": input, **fields}


def interaction_reply(steps=None, **fields):
    return {
        "id": "interaction_root", "status": "completed", "model": "upstream", "created": "2023-11-14T22:13:20Z",
        "steps": [step("model_output", text("answer"))] if steps is None else steps,
        "usage": {"total_input_tokens": 8, "total_tool_use_tokens": 2, "total_output_tokens": 3, "total_thought_tokens": 1, "total_cached_tokens": 3, "total_tokens": 14},
        **fields,
    }


def responses_reply(output=None, **fields):
    return {
        "id": "resp_root", "object": "response", "status": "completed", "model": "upstream", "created_at": 1700000000,
        "output": [{"type": "message", "id": "msg_one", "role": "assistant", "content": [{"type": "output_text", "text": "answer"}]}] if output is None else output,
        "usage": {"input_tokens": 10, "output_tokens": 4, "total_tokens": 14, "input_tokens_details": {"cached_tokens": 3, "cache_write_tokens": 2},
                  "output_tokens_details": {"reasoning_tokens": 1}},
        **fields,
    }


def test_requests_retain_model_stream_options_and_non_strict_tool():
    schema = {"type": "object", "properties": {"city": {"type": "string"}}}
    tool = {"type": "function", "name": "lookup", "description": "forecast", "parameters": schema}
    source = interaction_input(stream=True, store=False, system_instruction="Be brief", tools=[tool], generation_config={
        "temperature": 0.5, "top_p": 0.8, "max_output_tokens": 40, "tool_choice": {"allowed_tools": {"mode": "any", "tools": ["lookup"]}},
    })
    converted = convert_request(source, "interactions", "responses", "oa-target")
    assert converted == {
        "model": "oa-target", "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "query"}]}],
        "stream": True, "store": False, "instructions": "Be brief", "tools": [{**tool, "strict": False}],
        "temperature": 0.5, "top_p": 0.8, "max_output_tokens": 40, "tool_choice": {"type": "function", "name": "lookup"},
    }
    reverse = convert_request(converted, "responses", "interactions", "google-target")
    assert reverse == {**source, "model": "google-target", "input": [step("user_input", text("query"))]}
    assert reverse["tools"][0]["parameters"] is not schema
    assert "max_output_tokens" not in convert_request(interaction_input(), "interactions", "responses", "m")


@pytest.mark.parametrize("native,neutral", [("none", "none"), ("any", "required"), ("auto", "auto")])
def test_tool_choice_and_false_stream(native, neutral):
    converted = convert_request(interaction_input(stream=False, generation_config={"tool_choice": native, "stop_sequences": []}), "interactions", "responses", "public")
    assert converted["tool_choice"] == neutral and converted["stream"] is False
    assert convert_request(converted, "responses", "interactions", "m")["generation_config"] == {"tool_choice": native}


def test_interleaved_tool_reply_and_full_replay_keep_distinct_ids():
    root = interaction_reply([step("model_output", text("before")), call("a"), step("model_output", text("between")), call("b"), step("model_output", text("after"))], status="requires_action")
    reply = convert_response(root, "interactions", "responses", "public")
    assert reply["status"] == "completed" and reply["store"] is False
    assert reply["id"] == "interaction_root" and reply["created_at"] == 1700000000
    assert [item["type"] for item in reply["output"]] == ["message", "function_call", "message", "function_call", "message"]
    calls = [item for item in reply["output"] if item["type"] == "function_call"]
    assert [item["call_id"] for item in calls] == ["a", "b"]
    assert len({item["id"] for item in reply["output"]}) == 5
    assert all(item["id"].startswith("fc_") and item["id"] != item["call_id"] for item in calls)
    assert reply["output"] == convert_response(root, "interactions", "responses", "public")["output"]
    replay = responses_input([
        {"type": "message", "role": "user", "content": "question"}, *reply["output"],
        {"type": "function_call_output", "call_id": "b", "output": '{"forecast":"snow"}'},
        {"type": "function_call_output", "call_id": "a", "output": "sunny"},
        {"type": "message", "role": "user", "content": "next"},
    ])
    history = convert_request(replay, "responses", "interactions", "m")["input"]
    assert history == [step("user_input", text("question")), *root["steps"], result("b", {"forecast": "snow"}, name="lookup"), result("a", name="lookup"), step("user_input", text("next"))]
    encoded = convert_request(interaction_input(history), "interactions", "responses", "m")["input"]
    outputs = [item for item in encoded if item["type"] == "function_call_output"]
    assert [item["call_id"] for item in outputs] == ["b", "a"]
    assert json.loads(outputs[0]["output"]) == {"forecast": "snow"} and outputs[1]["output"] == "sunny"
    reverse = convert_response(reply, "responses", "interactions", "public")
    assert reverse["steps"] == root["steps"] and reverse["status"] == "requires_action"


def test_text_reply_keeps_inclusive_usage_and_reasoning():
    source = responses_reply()
    destination = convert_response(source, "responses", "interactions", "public")
    assert destination == {
        "id": "resp_root", "model": "public", "created": "2023-11-14T22:13:20Z", "updated": "2023-11-14T22:13:20Z",
        "status": "completed", "steps": [step("model_output", text("answer"))],
        "usage": {"total_input_tokens": 10, "total_cached_tokens": 3, "total_output_tokens": 3, "total_thought_tokens": 1, "total_tokens": 14},
    }
    reverse = convert_response(destination, "interactions", "responses", "public")
    assert reverse["usage"] == {**source["usage"], "input_tokens_details": {"cached_tokens": 3, "cache_write_tokens": 0}}


@pytest.mark.parametrize("source,body,match", [
    ("interactions", interaction_input(generation_config={"stop_sequences": ["private-sentinel"]}), "stop_sequences"),
    ("interactions", interaction_input(previous_interaction_id="private-sentinel"), "previous_interaction_id"),
    ("interactions", interaction_input(store=True), "store"),
    ("interactions", interaction_input(agent="private-sentinel"), "unsupported fields"),
    ("interactions", interaction_input([call(), result(is_error=True)]), "structured tool error"),
    ("interactions", interaction_input([call(), result(name="wrong")]), "corresponding function call"),
    ("interactions", interaction_input([call()]), "unanswered"),
    ("responses", responses_input(previous_response_id="private-sentinel"), "previous_response_id"),
    ("responses", responses_input(store=True), "store"),
    ("responses", responses_input(background=True), "background"),
    ("responses", responses_input(parallel_tool_calls=False), "cannot enforce"),
    ("responses", responses_input(tools=[{"type": "function", "name": "lookup", "parameters": {"type": "object"}}]), "automatic strict"),
    ("responses", responses_input(tools=[{"type": "function", "name": "lookup", "strict": True, "parameters": {"type": "object"}}]), "no equivalent strict"),
])
def test_unsupported_requests_fail_closed(source, body, match):
    with pytest.raises(UnsupportedProtocolFeature, match=match) as exc:
        convert_request(body, source, "responses" if source == "interactions" else "interactions", "m")
    assert "private-sentinel" not in str(exc.value)


@pytest.mark.parametrize("source,body,match", [
    ("interactions", interaction_reply(status="incomplete"), "status"),
    ("interactions", interaction_reply(status="requires_action"), "inconsistent"),
    ("interactions", interaction_reply([call(), call()], status="requires_action"), "duplicate tool call ID"),
    ("interactions", interaction_reply(usage={}), "total_tokens"),
    ("interactions", interaction_reply(usage={"total_tokens": 1}), "does not match"),
    ("responses", responses_reply(status="incomplete", incomplete_details={"reason": "max_output_tokens"}), "no equivalent token-limit"),
    ("responses", responses_reply(status="incomplete", incomplete_details={"reason": "content_filter"}), "token-limited"),
    ("responses", responses_reply(usage=None), "usage"),
    ("responses", responses_reply([{"type": "function_call", "id": "fc_one", "call_id": "call_a", "name": "lookup", "arguments": "{}", "caller": {"type": "program"}}]), "only direct"),
])
def test_unsupported_replies_fail_closed(source, body, match):
    with pytest.raises(UnsupportedProtocolFeature, match=match):
        convert_response(body, source, "responses" if source == "interactions" else "interactions", "m")


def test_rejects_nonbridge_labels():
    with pytest.raises(UnsupportedProtocolFeature, match="protocol"):
        convert_request(responses_input(), "responses", "chat", "m")
    with pytest.raises(UnsupportedProtocolFeature, match="protocol"):
        convert_response(responses_reply(), "responses", "responses", "m")
