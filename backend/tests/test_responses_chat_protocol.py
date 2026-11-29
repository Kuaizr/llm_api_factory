from copy import deepcopy

import pytest

from app.services.protocol_adapters.messages_chat import UnsupportedProtocolFeature
from app.services.protocol_adapters.responses_chat import convert_request, convert_response


def msg(role, content):
    return {"role": role, "content": content}


def response_call(call_id="call_x", item_id="fc_item", arguments='{"city": "杭州"}'):
    return {"type": "function_call", "id": item_id, "call_id": call_id, "name": "weather", "arguments": arguments, "status": "completed"}


def chat_call(call_id="call_x", arguments='{"city": "杭州"}'):
    return {"type": "function", "id": call_id, "function": {"name": "weather", "arguments": arguments}}


def result(call_id="call_x", output="sunny"):
    return {"type": "function_call_output", "call_id": call_id, "output": output}


def tool_msg(call_id="call_x", output="sunny"):
    return {"role": "tool", "tool_call_id": call_id, "content": output}


def response_message(text="answer", **fields):
    return {
        "type": "message", "role": "assistant", "id": "msg_item", "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": [], "logprobs": []}], **fields,
    }


def response_payload(output=None, **fields):
    return {
        "id": "resp_root", "object": "response", "model": "upstream", "created_at": 1777777777,
        "status": "completed", "incomplete_details": None, "error": None,
        "output": [response_message()] if output is None else output,
        "usage": {"input_tokens": 8, "output_tokens": 4, "total_tokens": 12, "input_tokens_details": {"cached_tokens": 5}, "output_tokens_details": {"reasoning_tokens": 1}},
        **fields,
    }


def chat_payload(message=None, finish="stop", **fields):
    return {
        "id": "chatcmpl_root", "object": "chat.completion", "model": "upstream", "created": 1777777777,
        "choices": [{"index": 0, "message": msg("assistant", "answer") if message is None else message, "finish_reason": finish, "logprobs": None}],
        "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12, "prompt_tokens_details": {"cached_tokens": 5}, "completion_tokens_details": {"reasoning_tokens": 1}},
        **fields,
    }


def test_responses_string_and_instructions():
    payload = {"input": "question", "instructions": "Be brief", "model": "route", "max_output_tokens": 32, "store": False}
    converted = convert_request(payload, "responses", "chat", "upstream")
    assert converted == {
        "model": "upstream", "messages": [msg("developer", "Be brief"), msg("user", "question")],
        "max_completion_tokens": 32, "store": False,
    }
    assert payload["model"] == "route"


def test_streaming_requests_preserve_transport_and_request_chat_usage():
    chat = convert_request({"input": "question", "stream": True}, "responses", "chat", "m")
    assert chat == {"model": "m", "messages": [msg("user", "question")], "stream": True, "stream_options": {"include_usage": True}, "store": False}
    responses = convert_request({"messages": [msg("user", "question")], "stream": True, "stream_options": {"include_usage": False}}, "chat", "responses", "m")
    assert responses == {"model": "m", "input": [{"type": "message", **msg("user", "question")}], "stream": True, "store": False}


def test_parallel_history_with_distinct_item_and_call_ids_and_reversed_results():
    items = [
        msg("user", [{"type": "input_text", "text": "question"}]),
        response_message("checking"), response_call("call_x", "fc_a"), response_call("call_y", "fc_b"),
        result("call_y"), result("call_x", [{"type": "input_text", "text": "cloudy"}]),
        msg("user", "thanks"),
    ]
    schema = {"type": "object", "properties": {"city": {"type": "string"}}, "additionalProperties": False}
    payload = {
        "input": items, "temperature": 0.5, "top_p": 0.9, "parallel_tool_calls": True,
        "tools": [{"type": "function", "name": "weather", "parameters": schema, "strict": True}],
        "tool_choice": {"type": "function", "name": "weather"},
    }
    original = deepcopy(payload)
    chat = convert_request(payload, "responses", "chat", "chat-model")
    assert chat["messages"] == [
        msg("user", "question"), {**msg("assistant", "checking"), "tool_calls": [chat_call(), chat_call("call_y")]},
        tool_msg("call_y"), tool_msg("call_x", "cloudy"), msg("user", "thanks"),
    ]
    assert chat["tool_choice"] == {"type": "function", "function": {"name": "weather"}}
    assert chat["tools"][0]["function"]["parameters"] is not schema
    assert payload == original
    reverse = convert_request({**chat, "max_tokens": 40}, "chat", "responses", "responses-model")
    assert reverse["model"] == "responses-model"
    assert reverse["store"] is False
    assert reverse["max_output_tokens"] == 40
    assert reverse["parallel_tool_calls"] is True
    assert reverse["tools"] == payload["tools"]
    assert reverse["tool_choice"] == payload["tool_choice"]
    calls = [item for item in reverse["input"] if item["type"] == "function_call"]
    assert [call["call_id"] for call in calls] == ["call_x", "call_y"]
    assert all("id" not in call for call in calls)
    assert [item["call_id"] for item in reverse["input"] if item["type"] == "function_call_output"] == ["call_y", "call_x"]


@pytest.mark.parametrize("source,target,extra,err", [
    ("responses", "chat", {"store": True}, "store"),
    ("chat", "responses", {"store": True}, "store"),
    ("responses", "chat", {"stream": "true"}, "stream"),
    ("chat", "responses", {"stream_options": {"include_usage": True}}, "requires stream=true"),
    ("chat", "responses", {"stream": True, "stream_options": {"include_usage": 1}}, "include_usage"),
    ("responses", "chat", {"background": True}, "background"),
    ("responses", "chat", {"previous_response_id": "resp_private"}, "previous_response_id"),
    ("responses", "chat", {"conversation": {"id": "conv_private"}}, "conversation"),
    ("responses", "chat", {"reasoning": {"effort": "low"}}, "unsupported fields"),
    ("responses", "chat", {"tools": [{"type": "web_search"}]}, "ordinary function tools"),
    ("responses", "chat", {"tools": [{"type": "function", "name": "lookup"}]}, "automatic strict"),
    ("responses", "chat", {"tools": [{"type": "function", "name": "lookup", "strict": None}]}, "automatic strict"),
    ("responses", "chat", {"input": [{"type": "item_reference", "id": "msg_private"}]}, "inline text"),
    ("responses", "chat", {"input": [msg("user", [{"type": "input_image"}])]}, "only text"),
    ("chat", "responses", {"n": 2}, "only one completion"),
    ("chat", "responses", {"stop": ["end"]}, "stop-sequence"),
    ("chat", "responses", {"max_tokens": 30, "max_completion_tokens": 30}, "only one completion limit"),
])
def test_rejects_out_of_scope_requests(source, target, extra, err):
    payload = {"input": "question"} if source == "responses" else {"messages": [msg("user", "question")]}
    with pytest.raises(UnsupportedProtocolFeature, match=err) as failure:
        convert_request({**payload, **extra}, source, target, "model")
    assert "_private" not in str(failure.value)


@pytest.mark.parametrize("items,err", [
    ([result()], "orphan"),
    ([response_call(), result("fc_item")], "orphan"),
    ([response_call(), response_call(item_id="fc_second"), result()], "duplicate function call"),
    ([response_call(), result(), result()], "orphan or duplicate"),
    ([response_call(), msg("user", "question")], "unanswered"),
    ([response_call(), response_call("call_y", "fc_b"), result()], "unanswered"),
    ([response_call(), response_call("call_y"), result(), result("call_y")], "duplicate item ID"),
    ([response_call(), result(), response_call("call_y", "fc_b"), result("call_y")], None),
])
def test_responses_full_history_is_validated(items, err):
    if err:
        with pytest.raises(UnsupportedProtocolFeature, match=err):
            convert_request({"input": items}, "responses", "chat", "m")
    else:
        messages = convert_request({"input": items}, "responses", "chat", "m")["messages"]
        assert [message["role"] for message in messages] == ["assistant", "tool", "assistant", "tool"]


@pytest.mark.parametrize("history,err", [
    ([tool_msg()], "orphan"),
    ([{**msg("assistant", None), "tool_calls": [chat_call()]}, msg("user", "question")], "unanswered"),
    ([{**msg("assistant", None), "tool_calls": [chat_call(), chat_call()]}, tool_msg()], "duplicate function call"),
])
def test_chat_full_history_is_validated(history, err):
    with pytest.raises(UnsupportedProtocolFeature, match=err):
        convert_request({"messages": history}, "chat", "responses", "m")


@pytest.mark.parametrize("finish", ["tool_calls", "stop"])
def test_buffered_tool_roundtrip_preserves_correlation_ids_and_usage(finish):
    source = chat_payload({**msg("assistant", "checking"), "tool_calls": [chat_call(), chat_call("call_y")]}, finish)
    result = convert_response(source, "chat", "responses", "alias")
    assert result["id"] == source["id"]
    assert result["model"] == "alias"
    assert result["store"] is False
    assert result["status"] == "completed"
    assert result["created_at"] == source["created"]
    assert result["usage"] == response_payload()["usage"]
    text, one, two = result["output"]
    assert text["id"].startswith("msg_")
    assert one["id"].startswith("fc_")
    assert {text["id"], one["id"], two["id"]}.isdisjoint({source["id"], "call_x", "call_y"})
    assert [one["call_id"], two["call_id"]] == ["call_x", "call_y"]
    converted = convert_response(result, "responses", "chat", "chat-alias")
    assert converted["id"] == source["id"]
    assert converted["model"] == "chat-alias"
    assert converted["choices"][0]["finish_reason"] == "tool_calls"
    assert converted["choices"][0]["message"] == source["choices"][0]["message"]
    assert converted["usage"] == source["usage"]


def test_token_limit_and_normal_stop():
    response = convert_response(chat_payload(finish="length"), "chat", "responses", "alias")
    assert response["status"] == "incomplete"
    assert response["incomplete_details"] == {"reason": "max_output_tokens"}
    assert response["output"][0]["status"] == "incomplete"
    chat = convert_response(response, "responses", "chat", "alias")
    assert chat["choices"][0]["finish_reason"] == "length"
    chat = convert_response(response_payload(), "responses", "chat", "alias")
    assert chat["choices"][0]["finish_reason"] == "stop"


@pytest.mark.parametrize("source,target,payload,err", [
    ("chat", "responses", chat_payload(finish="content_filter"), "finish_reason"),
    ("chat", "responses", chat_payload(finish="tool_calls"), "does not match"),
    ("chat", "responses", chat_payload(choices=[]), "exactly one"),
    ("chat", "responses", chat_payload(usage={"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 5}), "total_tokens"),
    ("responses", "chat", response_payload(output=[{"type": "reasoning", "id": "rs_hidden"}]), "only text output"),
    ("responses", "chat", response_payload(output=[response_message(content=[{"type": "refusal", "refusal": "declined"}])]), "only text content"),
    ("responses", "chat", response_payload(output=[response_message(), response_message(id="msg_second")]), "single assistant"),
    ("responses", "chat", response_payload(output=[response_message(status="in_progress")]), "incompatible"),
    ("responses", "chat", response_payload(status="in_progress"), "status"),
    ("responses", "chat", response_payload(status="failed", error={"message": "bad"}), "error"),
    ("responses", "chat", response_payload(status="incomplete", incomplete_details={"reason": "content_filter"}), "max_output_tokens|token-limited"),
    ("responses", "chat", response_payload(usage={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2, "input_tokens_details": {"cached_tokens": 2}}), "cached_tokens"),
])
def test_rejects_invalid_buffered_responses(source, target, payload, err):
    with pytest.raises(UnsupportedProtocolFeature, match=err):
        convert_response(payload, source, target, "model")
