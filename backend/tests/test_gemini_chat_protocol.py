import json
from copy import deepcopy

import pytest

from app.services.protocol_adapters.gemini_chat import (
    SYNTHETIC_CALL_ID_PREFIX,
    UnsupportedProtocolFeature,
    convert_request,
    convert_response,
    synthetic_call_id,
)


def chat_message(role="user", content="question", **extra):
    return {"role": role, "content": content, **extra}


def chat_call(call_id="call_native", arguments='{"city":"杭州"}'):
    return {"id": call_id, "type": "function", "function": {"name": "lookup", "arguments": arguments}}


def chat_result(call_id="call_native", content="sunny"):
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def gemini_call(call_id=None, name="lookup", **extra):
    call = {"name": name, "args": {"city": "杭州"}, **extra}
    if call_id is not None:
        call["id"] = call_id
    return {"functionCall": call}


def gemini_result(call_id=None, name="lookup", response=None, **extra):
    result = {"name": name, "response": {"ok": True} if response is None else response, **extra}
    if call_id is not None:
        result["id"] = call_id
    return {"functionResponse": result}


def turn(role, *parts):
    return {"role": role, "parts": list(parts)}


def chat_request(messages=None, **extra):
    return {"model": "alias", "messages": [chat_message()] if messages is None else messages, **extra}


def gemini_request(contents=None, **extra):
    return {"contents": [turn("user", {"text": "question"})] if contents is None else contents, **extra}


def gemini_response(*parts, finish="STOP", **extra):
    return {
        "responseId": "response_xyz", "modelVersion": "upstream",
        "candidates": [{"index": 0, "finishReason": finish, "content": turn("model", *(parts or ({"text": "answer"},)))}],
        **extra,
    }


def chat_response(message=None, finish="stop", **extra):
    return {
        "id": "chatcmpl_xyz", "object": "chat.completion", "created": 1700000000, "model": "upstream",
        "choices": [{"index": 0, "message": chat_message("assistant", "answer") if message is None else message, "finish_reason": finish, "logprobs": None}],
        **extra,
    }


def test_text_request_config_and_tools_roundtrip_without_gemini_model_or_stream():
    schema = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"], "additionalProperties": False}
    tool = {"type": "function", "function": {"name": "lookup", "description": "Weather", "parameters": schema}}
    choice = {"type": "function", "function": {"name": "lookup"}}
    source = chat_request(
        [chat_message("system", "Be brief"), chat_message("user", [{"type": "text", "text": "question"}])],
        stream=True, stream_options={"include_usage": True}, max_completion_tokens=36, n=1,
        top_p=0.8, temperature=1.5, frequency_penalty=-1, presence_penalty=0.5, seed=-123, stop="end",
        tools=[tool], tool_choice=choice,
    )
    original = deepcopy(source)
    gemini = convert_request(source, "chat", "gemini", "models/gemini")
    assert source == original
    assert "model" not in gemini and "stream" not in gemini and "stream_options" not in gemini
    assert gemini["systemInstruction"] == {"parts": [{"text": "Be brief"}]}
    assert gemini["contents"] == [turn("user", {"text": "question"})]
    assert gemini["generationConfig"] == {
        "maxOutputTokens": 36, "candidateCount": 1, "topP": 0.8, "temperature": 1.5,
        "seed": -123, "stopSequences": ["end"], "frequencyPenalty": -1, "presencePenalty": 0.5,
    }
    declarations = gemini["tools"][0]["functionDeclarations"]
    assert declarations == [{"name": "lookup", "description": "Weather", "parametersJsonSchema": schema}]
    assert declarations[0]["parametersJsonSchema"] is not schema
    assert gemini["toolConfig"] == {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["lookup"]}}
    chat = convert_request(gemini, "gemini", "chat", "upstream-chat")
    assert chat == {
        "model": "upstream-chat", "messages": [chat_message("system", "Be brief"), chat_message()],
        "max_completion_tokens": 36, "n": 1, "top_p": 0.8, "temperature": 1.5, "seed": -123, "stop": ["end"],
        "frequency_penalty": -1, "presence_penalty": 0.5, "tools": [tool], "tool_choice": choice,
    }


def test_native_proto_schema_is_normalized_to_chat_schema():
    schema = {"type": "OBJECT", "properties": {"city": {"type": "STRING", "nullable": True, "minLength": "1"}, "nums": {"type": "ARRAY", "items": {"type": "INTEGER"}}}}
    request = gemini_request(tools=[{"functionDeclarations": [{"name": "lookup", "parameters": schema, "behavior": "BLOCKING"}]}])
    chat = convert_request(request, "gemini", "chat", "m")
    assert chat["tools"][0]["function"]["parameters"] == {
        "type": "object", "properties": {"city": {"type": ["string", "null"], "minLength": 1}, "nums": {"type": "array", "items": {"type": "integer"}}},
    }


@pytest.mark.parametrize("chat,gemini", [("auto", "AUTO"), ("required", "ANY"), ("none", "NONE")])
def test_function_choice_strings(chat, gemini):
    converted = convert_request(chat_request(tool_choice=chat), "chat", "gemini", "m")
    assert converted["toolConfig"] == {"functionCallingConfig": {"mode": gemini}}
    assert convert_request(converted, "gemini", "chat", "m")["tool_choice"] == chat


def test_stateless_replay_preserves_mix_of_native_and_idless_parallel_tool_calls():
    buffered = gemini_response({"text": "Checking "}, gemini_call(), gemini_call("native"), gemini_call(), {"text": "weather"})
    first = convert_response(buffered, "gemini", "chat", "alias")
    second = convert_response(buffered, "gemini", "chat", "alias")
    message = first["choices"][0]["message"]
    assert message == second["choices"][0]["message"]
    ids = [call["id"] for call in message["tool_calls"]]
    assert ids == [synthetic_call_id("response_xyz", 0), "native", synthetic_call_id("response_xyz", 2)]
    assert len(set(ids)) == 3
    assert message["content"] == "Checking weather"
    assert first["id"] == "response_xyz"
    assert first["choices"][0]["finish_reason"] == "tool_calls"
    replay = chat_request([
        chat_message(), message,
        chat_result(ids[2], '{"ok":true,"city":"杭州"}'),
        chat_result(ids[0], "plain result"), chat_result(ids[1], '{"error":"offline"}'),
    ])
    generated = convert_request(replay, "chat", "gemini", "models/gemini")
    assert generated["contents"][1]["parts"][1:] == [gemini_call(), gemini_call("native"), gemini_call()]
    assert generated["contents"][2] == turn(
        "user", gemini_result(response={"result": "plain result"}),
        gemini_result("native", response={"error": "offline"}), gemini_result(response={"ok": True, "city": "杭州"}),
    )
    chat = convert_request(generated, "gemini", "chat", "m")
    replay_ids = [call["id"] for call in chat["messages"][1]["tool_calls"]]
    assert replay_ids == [synthetic_call_id("history:1", 0), "native", synthetic_call_id("history:1", 2)]
    assert [item["tool_call_id"] for item in chat["messages"][2:]] == replay_ids
    assert [json.loads(item["content"]) for item in chat["messages"][2:]] == [{"result": "plain result"}, {"error": "offline"}, {"ok": True, "city": "杭州"}]


def test_gemini_can_correlate_out_of_order_explicit_ids():
    source = gemini_request([
        turn("model", gemini_call("a"), gemini_call("b")),
        turn("user", gemini_result("b"), gemini_result("a"), {"text": "next"}),
    ])
    converted = convert_request(source, "gemini", "chat", "m")
    assert [entry.get("tool_call_id") for entry in converted["messages"]] == [None, "b", "a", None]


def test_response_to_gemini_and_reverse_with_usage_and_reasoning_counts():
    usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "prompt_tokens_details": {"cached_tokens": 6}, "completion_tokens_details": {"reasoning_tokens": 2}}
    upstream = chat_response(chat_message("assistant", "Checking", tool_calls=[chat_call()]), finish="tool_calls", usage=usage)
    result = convert_response(upstream, "chat", "gemini", "alias")
    assert result == {
        "responseId": "chatcmpl_xyz", "modelVersion": "alias",
        "candidates": [{"index": 0, "finishReason": "STOP", "content": turn("model", {"text": "Checking"}, gemini_call("call_native"))}],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 3, "totalTokenCount": 15, "cachedContentTokenCount": 6, "thoughtsTokenCount": 2},
    }
    reverse = convert_response(result, "gemini", "chat", "chat-alias")
    assert reverse["usage"] == usage
    assert reverse["id"] == "chatcmpl_xyz"
    assert reverse["model"] == "chat-alias"
    assert reverse["choices"][0]["finish_reason"] == "tool_calls"
    assert json.loads(reverse["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]) == {"city": "杭州"}


@pytest.mark.parametrize("chat,gemini", [("stop", "STOP"), ("length", "MAX_TOKENS")])
def test_buffered_finish_reasons(chat, gemini):
    converted = convert_response(chat_response(finish=chat), "chat", "gemini", "m")
    assert converted["candidates"][0]["finishReason"] == gemini
    assert convert_response(converted, "gemini", "chat", "m")["choices"][0]["finish_reason"] == chat


def test_usage_with_tool_prompt_tokens_and_default_zero_candidate_count():
    response = gemini_response(usageMetadata={"promptTokenCount": 8, "toolUsePromptTokenCount": 2, "thoughtsTokenCount": 4, "totalTokenCount": 14})
    converted = convert_response(response, "gemini", "chat", "m")
    assert converted["usage"] == {
        "prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14, "completion_tokens_details": {"reasoning_tokens": 4},
    }


@pytest.mark.parametrize("source,payload,error", [
    ("chat", chat_request([chat_result()]), "orphan"),
    ("chat", chat_request([chat_message("assistant", None, tool_calls=[chat_call()])]), "unanswered"),
    ("chat", chat_request([chat_message("assistant", None, tool_calls=[chat_call(), chat_call()])]), "duplicate"),
    ("chat", chat_request([chat_message("assistant", None, tool_calls=[chat_call(SYNTHETIC_CALL_ID_PREFIX + 'bad')])]), "invalid reserved"),
    ("chat", chat_request([chat_message("assistant", None, tool_calls=[chat_call(arguments='{"broken":')])]), "JSON object arguments"),
    ("chat", chat_request([chat_message("assistant", None, tool_calls=[chat_call(arguments='{"x":NaN}')])]), "valid numbers"),
    ("chat", chat_request([chat_message("assistant", None, tool_calls=[chat_call(arguments='[]')])]), "JSON object"),
    ("chat", chat_request([chat_message(), chat_message("system", "late")]), "must precede"),
    ("chat", chat_request(stream_options={"include_usage": True}), "requires stream=true"),
    ("chat", chat_request(n=2), "only one"),
    ("chat", chat_request(parallel_tool_calls=False), "disabling parallel"),
    ("chat", chat_request(tools=[{"type": "function", "function": {"name": "lookup", "strict": True}}]), "strict tool"),
    ("gemini", gemini_request([turn("model", gemini_call(), gemini_call(name="other")), turn("user", gemini_result(name="other"), gemini_result())]), "out-of-order"),
    ("gemini", gemini_request([turn("model", gemini_call("a")), turn("user", gemini_result())]), "orphan"),
    ("gemini", gemini_request([turn("model", gemini_call()), turn("user", gemini_result("invented"))]), "orphan"),
    ("gemini", gemini_request([turn("model", gemini_call()), turn("user", gemini_result(), gemini_result())]), "duplicate"),
    ("gemini", gemini_request([turn("model", gemini_call()), turn("user", gemini_result(willContinue=True))]), "unsupported fields"),
    ("gemini", gemini_request([turn("model", gemini_call()), turn("user", {"text": "too early"})]), "before user text"),
    ("gemini", gemini_request([turn("user", {"text": "secret", "thoughtSignature": "opaque-secret"})]), "thought signatures"),
    ("gemini", gemini_request([turn("user", {"inlineData": {"data": "opaque-secret"}})]), "only text"),
    ("gemini", gemini_request(generationConfig={"thinkingConfig": {}}), "unsupported fields"),
    ("gemini", gemini_request(generationConfig={"responseModalities": ["IMAGE"]}), "plain text"),
    ("gemini", gemini_request(generationConfig={"stopSequences": ["1", "2", "3", "4", "5"]}), "limit is four"),
    ("gemini", gemini_request(toolConfig={"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["a", "b"]}}), "no equivalent"),
    ("gemini", gemini_request(tools=[{"googleSearch": {}}]), "unsupported fields"),
    ("gemini", gemini_request(tools=[{"functionDeclarations": [{"name": "lookup", "behavior": "NON_BLOCKING"}]}]), "blocking functions"),
])
def test_rejects_unsupported_requests(source, payload, error):
    target = "gemini" if source == "chat" else "chat"
    with pytest.raises(UnsupportedProtocolFeature, match=error) as failure:
        convert_request(payload, source, target, "m")
    assert "opaque-secret" not in str(failure.value)


@pytest.mark.parametrize("source,payload,error", [
    ("chat", chat_response(finish="content_filter"), "completion"),
    ("chat", chat_response(finish="tool_calls"), "completion reason disagrees"),
    ("chat", chat_response(chat_message("assistant", None, tool_calls=[chat_call()]), finish="length"), "completion reason disagrees"),
    ("chat", chat_response(chat_message("assistant", None, tool_calls=[chat_call(synthetic_call_id("other", 0))]), finish="tool_calls"), "new tool call ID"),
    ("chat", chat_response(usage={"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6, "completion_tokens_details": {"reasoning_tokens": 9}}), "reasoning_tokens"),
    ("gemini", gemini_response(gemini_call(synthetic_call_id("other", 0))), "reserved synthetic"),
    ("gemini", gemini_response(gemini_call("native"), gemini_call("native")), "duplicate tool"),
    ("gemini", gemini_response(gemini_call(), finish="MAX_TOKENS"), "truncated"),
    ("gemini", gemini_response(gemini_call(willContinue=True)), "unsupported fields"),
    ("gemini", gemini_response({"text": "private", "thought": True}), "thought signatures"),
    ("gemini", gemini_response({"functionCall": {"name": "lookup", "args": "partial"}}), "JSON object"),
    ("gemini", gemini_response(finish="SAFETY"), "unsupported or incomplete"),
    ("gemini", gemini_response(usageMetadata={"promptTokenCount": 5, "candidatesTokenCount": 1, "totalTokenCount": 1}), "totalTokenCount"),
    ("gemini", gemini_response(usageMetadata={"promptTokenCount": 5, "candidatesTokenCount": 1, "totalTokenCount": 6, "cachedContentTokenCount": 7}), "cachedContentTokenCount"),
    ("gemini", gemini_response(candidates=[]), "exactly one"),
])
def test_rejects_unsupported_responses(source, payload, error):
    target = "gemini" if source == "chat" else "chat"
    with pytest.raises(UnsupportedProtocolFeature, match=error):
        convert_response(payload, source, target, "m")


def test_no_response_id_does_not_alias_identical_tools_in_later_turns():
    payload = gemini_response(gemini_call())
    del payload["responseId"]
    first, second = [convert_response(payload, "gemini", "chat", "m") for _ in range(2)]
    assert first["id"] != second["id"]
    for result in (first, second):
        assert result["choices"][0]["message"]["tool_calls"][0]["id"] == synthetic_call_id(result["id"], 0)
