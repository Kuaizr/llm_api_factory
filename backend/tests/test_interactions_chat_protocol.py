import json
from copy import deepcopy

import pytest

from app.services.protocol_adapters.interactions_chat import (
    UnsupportedProtocolFeature,
    convert_request,
    convert_response,
    response_steps,
)


STAMP = 1700000000
ISO_STAMP = "2023-11-14T22:13:20Z"


def text(value):
    return {"type": "text", "text": value}


def message(role="user", content="question", **extra):
    return {"role": role, "content": content, **extra}


def step(kind, content):
    return {"type": kind, "content": [text(content)]}


def call(call_id="native-id", **extra):
    return {"type": "function_call", "id": call_id, "name": "lookup", "arguments": {"place": "杭州"}, **extra}


def chat_call(call_id="native-id", arguments='{"place":"杭州"}'):
    return {"type": "function", "id": call_id, "function": {"name": "lookup", "arguments": arguments}}


def result(call_id="native-id", output="sunny", **extra):
    return {"type": "function_result", "call_id": call_id, "result": output, **extra}


def chat_result(call_id="native-id", output="sunny"):
    return {"role": "tool", "tool_call_id": call_id, "content": output}


def chat_request(messages=None, **extra):
    return {"model": "alias", "messages": [message()] if messages is None else messages, **extra}


def interaction_request(input="question", **extra):
    return {"model": "alias", "input": input, **extra}


def chat_response(msg=None, finish="stop", **extra):
    return {
        "id": "root", "object": "chat.completion", "model": "upstream", "created": STAMP,
        "choices": [{"index": 0, "message": message("assistant", "answer") if msg is None else msg, "finish_reason": finish, "logprobs": None}],
        **extra,
    }


def interaction_response(steps=None, status="completed", **extra):
    return {
        "id": "root", "model": "upstream", "created": ISO_STAMP, "updated": ISO_STAMP,
        "status": status, "steps": [step("model_output", "answer")] if steps is None else steps,
        **extra,
    }


@pytest.mark.parametrize("value", ["question", {"type": "text", "text": "question"}, [text("ques"), text("tion")]])
def test_text_shorthand_controls_and_no_storage(value):
    source = interaction_request(value, stream=True, response_modalities=["text"], system_instruction="Be brief", generation_config={
        "max_output_tokens": 30, "temperature": 0.7, "top_p": 0.9, "seed": 8, "stop_sequences": ["END"],
    })
    result = convert_request(source, "interactions", "chat", "chat-target")
    assert result == {
        "model": "chat-target", "store": False, "stream": True, "stream_options": {"include_usage": True},
        "messages": [message("system", "Be brief"), message()], "max_completion_tokens": 30,
        "temperature": 0.7, "top_p": 0.9, "seed": 8, "stop": ["END"],
    }
    reverse = convert_request(result, "chat", "interactions", "interaction-target")
    assert reverse == {
        "model": "interaction-target", "store": False, "stream": True,
        "generation_config": source["generation_config"], "system_instruction": "Be brief",
        "input": [step("user_input", "question")],
    }
    assert source["input"] == value


def test_stateless_history_roundtrip_parallel_native_ids_result_types_and_tool_choice():
    schema = {"type": "object", "properties": {"place": {"type": "string"}}, "required": ["place"]}
    tool = {"type": "function", "name": "lookup", "parameters": schema}
    source = interaction_request([
        step("user_input", "question"), step("model_output", "Checking "),
        call("one"), call("two"), step("model_output", "weather"),
        result("two", {"city": "杭州"}), result("one", [text("sun"), text("ny")], name="lookup"),
        step("model_output", "done"),
    ], tools=[tool], generation_config={"tool_choice": {"allowed_tools": {"mode": "any", "tools": ["lookup"]}}})
    original = deepcopy(source)
    chat = convert_request(source, "interactions", "chat", "chat")
    assert source == original
    assert chat["messages"][1]["content"] == "Checking weather"
    assert [item["id"] for item in chat["messages"][1]["tool_calls"]] == ["one", "two"]
    assert [item["tool_call_id"] for item in chat["messages"][2:4]] == ["two", "one"]
    assert json.loads(chat["messages"][2]["content"]) == {"city": "杭州"}
    assert chat["messages"][3]["content"] == "sunny"
    assert chat["tools"] == [{"type": "function", "function": {"name": "lookup", "parameters": schema}}]
    assert chat["tools"][0]["function"]["parameters"] is not schema
    assert chat["tool_choice"] == {"type": "function", "function": {"name": "lookup"}}
    replay = convert_request(chat, "chat", "interactions", "m")
    assert replay["tools"] == source["tools"]
    assert replay["generation_config"] == source["generation_config"]
    assert replay["input"][1] == step("model_output", "Checking weather")
    assert replay["input"][2:] == [call("one"), call("two"), result("two", {"city": "杭州"}, name="lookup"), result("one", name="lookup"), step("model_output", "done")]


@pytest.mark.parametrize("chat,native", [("auto", "auto"), ("none", "none"), ("required", "any")])
def test_simple_tool_choice(chat, native):
    outbound = convert_request(chat_request(tool_choice=chat), "chat", "interactions", "m")
    assert outbound["generation_config"]["tool_choice"] == native
    assert convert_request(outbound, "interactions", "chat", "m")["tool_choice"] == chat


@pytest.mark.parametrize("finish", ["tool_calls", "stop"])
def test_buffered_tool_response_roundtrip_preserves_ids_time_and_usage(finish):
    usage = {"prompt_tokens": 7, "completion_tokens": 5, "total_tokens": 12, "prompt_tokens_details": {"cached_tokens": 3}, "completion_tokens_details": {"reasoning_tokens": 1}}
    src = chat_response(message("assistant", "Checking", tool_calls=[chat_call("one"), chat_call("two")]), finish=finish, usage=usage)
    interaction = convert_response(src, "chat", "interactions", "native-model")
    assert interaction == {
        "id": "root", "model": "native-model", "created": ISO_STAMP, "updated": ISO_STAMP, "status": "requires_action",
        "steps": [step("model_output", "Checking"), call("one"), call("two")],
        "usage": {"total_input_tokens": 7, "total_output_tokens": 4, "total_tokens": 12, "total_cached_tokens": 3, "total_thought_tokens": 1},
    }
    chat = convert_response(interaction, "interactions", "chat", "alias")
    assert chat["model"] == "alias"
    assert chat["id"] == "root"
    assert chat["created"] == STAMP
    assert chat["choices"][0]["finish_reason"] == "tool_calls"
    assert chat["choices"][0]["message"]["content"] == "Checking"
    assert [item["id"] for item in chat["choices"][0]["message"]["tool_calls"]] == ["one", "two"]
    assert json.loads(chat["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]) == {"place": "杭州"}
    assert chat["usage"] == usage


def test_extracts_echoed_history_and_appends_usage_other_categories():
    history = [step("user_input", "plan"), step("model_output", "echo"), call(), result()]
    outputs = [step("model_output", "part "), step("model_output", "done")]
    source = interaction_response(history + outputs, usage={
        "total_input_tokens": 6, "total_output_tokens": 3, "total_thought_tokens": 1,
        "total_tool_use_tokens": 2, "total_tokens": 12,
    })
    assert response_steps(source["steps"]) == outputs
    chat = convert_response(source, "interactions", "chat", "alias")
    assert chat["choices"][0]["message"] == message("assistant", "part done")
    assert chat["choices"][0]["finish_reason"] == "stop"
    assert chat["usage"] == {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12, "completion_tokens_details": {"reasoning_tokens": 1}}


@pytest.mark.parametrize("source,payload,detail", [
    ("interactions", interaction_request(continuation_token="opaque-secret"), "continuation_token"),
    ("interactions", interaction_request(previous_interaction_id="opaque-secret"), "previous_interaction_id"),
    ("interactions", interaction_request(background=True), "background"),
    ("interactions", interaction_request(store=True), "store"),
    ("interactions", interaction_request(agent="agent"), "unsupported fields"),
    ("interactions", interaction_request(cached_content="opaque-secret"), "unsupported fields"),
    ("interactions", interaction_request(response_modalities=["image"]), "expected|plain text"),
    ("interactions", interaction_request([text("a"), step("user_input", "b")]), "only user_input"),
    ("interactions", interaction_request([{"type": "thought", "signature": "opaque-secret"}]), "ordinary function steps"),
    ("interactions", interaction_request([call(), result("missing")]), "orphan"),
    ("interactions", interaction_request([call(), result(), result()]), "duplicate tool result"),
    ("interactions", interaction_request([call(), call(), result()]), "duplicate tool call"),
    ("interactions", interaction_request([call(), step("user_input", "early")]), "unanswered"),
    ("interactions", interaction_request([call(), result(name="other")]), "does not match"),
    ("interactions", interaction_request([call(), result(is_error=True)]), "structured tool error"),
    ("interactions", interaction_request([call(), result(output=[{"type": "image"}])]), "only text content"),
    ("interactions", interaction_request([call(arguments="broken"), result()]), "JSON object"),
    ("interactions", interaction_request(tools=[{"type": "google_search"}]), "ordinary function tools"),
    ("interactions", interaction_request(tools=[{"type": "function", "name": "lookup", "defer_loading": True}]), "deferred"),
    ("interactions", interaction_request(generation_config={"thinking_level": "low"}), "unsupported fields"),
    ("interactions", interaction_request(generation_config={"tool_choice": "validated"}), "unsupported tool choice"),
    ("interactions", interaction_request(generation_config={"tool_choice": {"allowed_tools": {"mode": "any", "tools": ["x", "y"]}}}), "named tool"),
    ("chat", chat_request(store=True), "store"),
    ("chat", chat_request([chat_result()]), "orphan"),
    ("chat", chat_request([message("assistant", None, tool_calls=[chat_call()])]), "unanswered"),
    ("chat", chat_request([message("assistant", None, tool_calls=[chat_call(arguments='[]')])]), "JSON object"),
    ("chat", chat_request([message("assistant", None, tool_calls=[chat_call(arguments='{"x":')])]), "JSON object"),
    ("chat", chat_request([message(), message("system", "late")]), "cannot be interleaved"),
    ("chat", chat_request([message("system", "a"), message("developer", "b"), message()]), "or mixed"),
    ("chat", chat_request(stream_options={"include_usage": True}), "requires stream=true"),
    ("chat", chat_request(stream=True, stream_options={"include_usage": 1}), "include_usage"),
    ("chat", chat_request(parallel_tool_calls=False), "disabling parallel"),
    ("chat", chat_request(tools=[{"type": "function", "function": {"name": "x", "strict": True}}]), "strict tool"),
    ("chat", chat_request(tools=[{"type": "function", "function": {"name": "x", "parameters": {"type": "object", "properties": {"x": {"type": "string", "maxLength": 3}}}}}]), "does not enforce"),
])
def test_invalid_requests_fail_closed(source, payload, detail):
    target = "chat" if source == "interactions" else "interactions"
    with pytest.raises(UnsupportedProtocolFeature, match=detail) as error:
        convert_request(payload, source, target, "m")
    assert "opaque-secret" not in str(error.value)


@pytest.mark.parametrize("source,payload,detail", [
    ("chat", chat_response(finish="length"), "finish_reason"),
    ("chat", chat_response(finish="content_filter"), "finish_reason"),
    ("chat", chat_response(finish="tool_calls"), "inconsistent"),
    ("chat", chat_response(message("assistant", None, tool_calls=[chat_call(), chat_call()]), "tool_calls"), "duplicate tool call"),
    ("chat", chat_response(message("assistant", None, refusal="refused")), "unsupported fields"),
    ("chat", chat_response(message("assistant", None, tool_calls=[chat_call(arguments='{"bad":')]), "tool_calls"), "JSON object"),
    ("chat", chat_response(usage={"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 0}), "total_tokens"),
    ("chat", chat_response(created=-1), "created"),
    ("interactions", interaction_response(status="incomplete"), "status"),
    ("interactions", interaction_response(status="requires_action"), "inconsistent"),
    ("interactions", interaction_response([call()], status="completed"), "inconsistent"),
    ("interactions", interaction_response(status="requires_continuation", continuation_token="secret"), "continuation_token"),
    ("interactions", interaction_response([call(), call()], status="requires_action"), "duplicate tool call"),
    ("interactions", interaction_response([call(), result(), call()], status="requires_action"), "duplicate tool call"),
    ("interactions", interaction_response([call(), result(), {"type": "thought"}]), "unsupported output"),
    ("interactions", interaction_response([step("user_input", "question"), {"type": "model_output", "content": [{"type": "text", "text": "a", "annotations": [{}]}]}]), "citations"),
    ("interactions", interaction_response([call(), step("user_input", "early"), step("model_output", "answer")]), "unanswered"),
    ("interactions", interaction_response([step("user_input", "echo only")]), "expected model output"),
    ("interactions", interaction_response(usage={"total_input_tokens": 2, "total_output_tokens": 0, "total_cached_tokens": 4, "total_tokens": 2}), "total_cached_tokens"),
    ("interactions", interaction_response(created="2023-11-14T22:13:20"), "timezone-aware"),
])
def test_invalid_buffered_responses_fail_closed(source, payload, detail):
    target = "chat" if source == "interactions" else "interactions"
    with pytest.raises(UnsupportedProtocolFeature, match=detail):
        convert_response(payload, source, target, "m")
