import json
from copy import deepcopy

import pytest

from app.services.protocol_adapters.gemini_turn import SYNTHETIC_CALL_ID_PREFIX, synthetic_call_id
from app.services.protocol_adapters.messages_gemini import UnsupportedProtocolFeature, convert_request, convert_response


def anth_text(text):
    return {"type": "text", "text": text}


def anth_call(call_id="native", **extra):
    return {"type": "tool_use", "id": call_id, "name": "lookup", "input": {"place": "杭州"}, **extra}


def anth_result(call_id="native", content="sunny", **extra):
    return {"type": "tool_result", "tool_use_id": call_id, "content": content, **extra}


def anth_turn(role, content):
    return {"role": role, "content": content}


def gem_call(call_id=None, name="lookup", **extra):
    value = {"name": name, "args": {"place": "杭州"}, **extra}
    if call_id is not None:
        value["id"] = call_id
    return {"functionCall": value}


def gem_result(call_id=None, name="lookup", result=None, **extra):
    value = {"name": name, "response": {"forecast": "sunny"} if result is None else result, **extra}
    if call_id is not None:
        value["id"] = call_id
    return {"functionResponse": value}


def gem_turn(role, *parts):
    return {"role": role, "parts": list(parts)}


def anth_request(messages=None, **extra):
    return {"model": "alias", "messages": [anth_turn("user", "question")] if messages is None else messages, "max_tokens": 36, **extra}


def gem_request(contents=None, **extra):
    return {"contents": [gem_turn("user", {"text": "question"})] if contents is None else contents, **extra}


def anth_response(content=None, stop="end_turn", **extra):
    return {
        "id": "root", "model": "upstream", "type": "message", "role": "assistant",
        "content": [anth_text("answer")] if content is None else content, "stop_reason": stop, "stop_sequence": None,
        "usage": {"input_tokens": 6, "output_tokens": 4, "cache_read_input_tokens": 3, "cache_creation_input_tokens": 2},
        **extra,
    }


def gem_response(*parts, finish="STOP", **extra):
    return {
        "responseId": "root", "modelVersion": "upstream",
        "candidates": [{"index": 0, "finishReason": finish, "content": gem_turn("model", *(parts or ({"text": "answer"},)))}],
        "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 4, "cachedContentTokenCount": 3, "totalTokenCount": 13},
        **extra,
    }


def test_request_settings_and_schema_no_gemini_model_or_stream():
    schema = {"type": "object", "properties": {"place": {"type": "string"}}, "required": ["place"], "additionalProperties": False}
    tool = {"name": "lookup", "description": "forecast", "input_schema": schema}
    source = anth_request(system=[anth_text("Be brief"), anth_text("Include location")], stream=True, temperature=0.5, top_p=0.8,
                          stop_sequences=["a", "b", "c", "d", "e"], tools=[tool], tool_choice={"type": "tool", "name": "lookup"})
    original = deepcopy(source)
    gem = convert_request(source, "message", "gemini", "models/raw")
    assert gem == {
        "contents": [gem_turn("user", {"text": "question"})],
        "systemInstruction": {"parts": [{"text": "Be brief"}, {"text": "Include location"}]},
        "generationConfig": {"maxOutputTokens": 36, "temperature": 0.5, "topP": 0.8, "stopSequences": ["a", "b", "c", "d", "e"]},
        "tools": [{"functionDeclarations": [{"name": "lookup", "description": "forecast", "parametersJsonSchema": schema}]}],
        "toolConfig": {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["lookup"]}},
    }
    assert source == original and gem["tools"][0]["functionDeclarations"][0]["parametersJsonSchema"] is not schema
    reverse = convert_request(gem, "gemini", "message", "anth-target")
    assert reverse == {**{key: value for key, value in source.items() if key != "stream"}, "model": "anth-target", "messages": [anth_turn("user", [anth_text("question")])]}
    assert convert_request(gem_request(), "gemini", "message", "m")["max_tokens"] == 4096


@pytest.mark.parametrize("anth,gem", [("auto", "AUTO"), ("any", "ANY"), ("none", "NONE")])
def test_choices(anth, gem):
    result = convert_request(anth_request(tool_choice={"type": anth}), "message", "gemini", "m")
    assert result["toolConfig"] == {"functionCallingConfig": {"mode": gem}}
    assert convert_request(result, "gemini", "message", "m")["tool_choice"] == {"type": anth}


def test_reply_can_replay_same_name_native_and_idless_parallel_calls():
    upstream = gem_response({"text": "First"}, gem_call(), {"text": "Second"}, gem_call("native"), gem_call(), {"text": "last"})
    result = convert_response(upstream, "gemini", "message", "public")
    again = convert_response(upstream, "gemini", "message", "public")
    assert result == again
    first, native, third = synthetic_call_id("root", 0), "native", synthetic_call_id("root", 2)
    assert result["content"] == [anth_text("First"), anth_call(first), anth_text("Second"), anth_call(native), anth_call(third), anth_text("last")]
    assert result["id"] == "root" and result["model"] == "public" and result["stop_reason"] == "tool_use"
    messages = [
        anth_turn("user", "question"), anth_turn("assistant", result["content"]),
        anth_turn("user", [anth_result(third, '{"forecast":"cloudy"}')]),
        anth_turn("user", [anth_result(first, "sunny"), anth_result(native, '{"ok":true}'), anth_text("thanks")]),
    ]
    replay = convert_request(anth_request(messages), "message", "gemini", "m")
    assert replay["contents"][1] == gem_turn("model", *upstream["candidates"][0]["content"]["parts"])
    assert replay["contents"][2] == gem_turn("user", gem_result(result={"result": "sunny"}), gem_result(native, result={"ok": True}), gem_result(result={"forecast": "cloudy"}), {"text": "thanks"})
    reverse = convert_request(replay, "gemini", "message", "m")
    ids = [synthetic_call_id("history:1", 0), "native", synthetic_call_id("history:1", 2)]
    call_ids = [block["id"] for block in reverse["messages"][1]["content"] if block["type"] == "tool_use"]
    tool_results = reverse["messages"][2]["content"][:3]
    assert call_ids == ids == [block["tool_use_id"] for block in tool_results]
    assert [json.loads(block["content"]) for block in tool_results] == [{"result": "sunny"}, {"ok": True}, {"forecast": "cloudy"}]


def test_merge_gemini_parallel_results_and_preserve_explicit_out_of_order_ids():
    request = gem_request([
        gem_turn("model", gem_call("first"), gem_call("second")), gem_turn("function", gem_result("second")),
        gem_turn("user", gem_result("first"), {"text": "next"}),
    ])
    converted = convert_request(request, "gemini", "message", "m")
    assert converted["messages"][1] == anth_turn("user", [anth_result("second", '{"forecast":"sunny"}'), anth_result("first", '{"forecast":"sunny"}'), anth_text("next")])


def test_legacy_function_schema_nesting_and_omitted_empty_args():
    tool = {"name": "lookup", "parameters": {"type": "OBJECT", "properties": {"name": {"type": "STRING", "nullable": True}}}}
    source = gem_request(tools=[{"functionDeclarations": [tool]}])
    converted = convert_request(source, "gemini", "message", "m")
    assert converted["tools"] == [{"name": "lookup", "input_schema": {"type": "object", "properties": {"name": {"type": ["string", "null"]}}}}]
    native = gem_response({"functionCall": {"id": "native", "name": "lookup"}})
    assert convert_response(native, "gemini", "message", "m")["content"] == [anth_call(input={})]


@pytest.mark.parametrize("anth,gem", [("end_turn", "STOP"), ("max_tokens", "MAX_TOKENS"), ("stop_sequence", "STOP")])
def test_terminal_stop_mapping_and_usage(anth, gem):
    source = anth_response(stop=anth, stop_sequence="END" if anth == "stop_sequence" else None)
    output = convert_response(source, "message", "gemini", "alias")
    assert output["candidates"][0]["finishReason"] == gem
    assert output["modelVersion"] == "alias" and output["responseId"] == "root"
    assert output["usageMetadata"] == {"promptTokenCount": 11, "candidatesTokenCount": 4, "totalTokenCount": 15, "cachedContentTokenCount": 3}
    reverse = convert_response(output, "gemini", "message", "alias")
    assert reverse["stop_reason"] == ("end_turn" if gem == "STOP" else "max_tokens")
    assert reverse["stop_sequence"] is None
    assert reverse["usage"] == {"input_tokens": 8, "output_tokens": 4, "cache_read_input_tokens": 3}


def test_reasoning_counter_rolls_into_output_and_tool_prompt_into_input():
    source = gem_response(usageMetadata={"promptTokenCount": 5, "toolUsePromptTokenCount": 2, "thoughtsTokenCount": 4, "totalTokenCount": 11})
    assert convert_response(source, "gemini", "message", "m")["usage"] == {"input_tokens": 7, "output_tokens": 4}


@pytest.mark.parametrize("source,payload,detail", [
    ("message", anth_request(stop_sequences=["x"] * 6), "up to five"),
    ("message", anth_request(stop_sequences=[""]), "must not be empty"),
    ("message", anth_request(max_tokens=2**31), "int32"),
    ("message", anth_request(stream="true"), "expected bool"),
    ("message", anth_request(tool_choice={"type": "auto", "disable_parallel_tool_use": True}), "disabling parallel"),
    ("message", anth_request(tools=[{"name": "lookup", "input_schema": {"type": "object"}, "strict": True}]), "strict tool"),
    ("message", anth_request([anth_turn("user", [anth_result()])]), "orphan"),
    ("message", anth_request([anth_turn("assistant", [anth_call()])]), "unanswered"),
    ("message", anth_request([anth_turn("assistant", [anth_call()]), anth_turn("user", [anth_result(is_error=True)])]), "is_error"),
    ("message", anth_request([anth_turn("assistant", [anth_call(SYNTHETIC_CALL_ID_PREFIX + 'bad')]), anth_turn("user", [anth_result(SYNTHETIC_CALL_ID_PREFIX + 'bad')])]), "invalid reserved"),
    ("gemini", gem_request([gem_turn("model", gem_call("native")), gem_turn("user", gem_result())]), "orphan"),
    ("gemini", gem_request([gem_turn("model", gem_call(), gem_call(name="different")), gem_turn("user", gem_result(name="different"), gem_result())]), "out-of-order"),
    ("gemini", gem_request([gem_turn("model", gem_call(), gem_call("native")), gem_turn("user", gem_result("native"), {"text": "later"})]), "must precede"),
    ("gemini", gem_request([gem_turn("model", gem_call(), gem_call()), gem_turn("user", gem_result(), gem_result(), gem_result())]), "duplicate"),
    ("gemini", gem_request([gem_turn("model", gem_call("native"), gem_call("native"))]), "duplicate tool call ID"),
    ("gemini", gem_request([gem_turn("model", gem_call()), gem_turn("user", gem_result(willContinue=True))]), "unsupported fields"),
    ("gemini", gem_request([gem_turn("user", {"text": "question", "thoughtSignature": "private-sentinel"})]), "signatures"),
    ("gemini", gem_request(cachedContent="private-sentinel"), "unsupported fields"),
    ("gemini", gem_request(generationConfig={"candidateCount": 2}), "one candidate"),
    ("gemini", gem_request(generationConfig={"temperature": 2}), "0–1"),
    ("gemini", gem_request(generationConfig={"stopSequences": "end"}), "expected list"),
    ("gemini", gem_request(generationConfig={"responseMimeType": "application/json"}), "plain text"),
    ("gemini", gem_request(generationConfig={"thinkingConfig": {}}), "unsupported fields"),
    ("gemini", gem_request(tools=[{"googleSearch": {}}]), "unsupported fields"),
    ("gemini", gem_request(tools=[{"functionDeclarations": [{"name": "lookup", "behavior": "NON_BLOCKING"}]}]), "blocking"),
    ("gemini", gem_request(toolConfig={"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["x", "y"]}}), "no equivalent"),
])
def test_unsupported_requests_fail_closed(source, payload, detail):
    target = "gemini" if source == "message" else "message"
    with pytest.raises(UnsupportedProtocolFeature, match=detail) as ex:
        convert_request(payload, source, target, "m")
    assert "private-sentinel" not in str(ex.value)


@pytest.mark.parametrize("source,payload,detail", [
    ("message", anth_response(stop="pause_turn"), "stop_reason"),
    ("message", anth_response([anth_call()], stop="max_tokens"), "token-truncated"),
    ("message", anth_response([anth_call(synthetic_call_id("root", 0))], stop="tool_use"), "reserved synthetic"),
    ("message", anth_response([anth_call(), anth_call()], stop="tool_use"), "duplicate"),
    ("message", anth_response(stop="tool_use"), "inconsistent"),
    ("gemini", gem_response(finish="SAFETY"), "finishReason"),
    ("gemini", gem_response(promptFeedback={"blockReason": "BLOCKLIST"}), "blocked"),
    ("gemini", gem_response(gem_call(), finish="MAX_TOKENS"), "token-truncated"),
    ("gemini", gem_response(gem_call(synthetic_call_id("root", 0))), "reserved synthetic"),
    ("gemini", gem_response(gem_call("duplicate"), gem_call("duplicate")), "duplicate"),
    ("gemini", gem_response({"functionCall": {"name": "lookup", "args": "partial"}}), "expected dict"),
    ("gemini", gem_response({"functionCall": {"name": "lookup", "args": {"bad": float("nan")}}}), "valid numbers"),
    ("gemini", gem_response({"text": "answer", "thought": False}), "signatures"),
    ("gemini", gem_response({"inlineData": {"data": "private-sentinel"}}), "only text"),
    ("gemini", gem_response(usageMetadata=None), "usageMetadata"),
    ("gemini", gem_response(usageMetadata={}), "totalTokenCount"),
    ("gemini", gem_response(usageMetadata={"promptTokenCount": 3, "totalTokenCount": 2}), "totalTokenCount"),
    ("gemini", gem_response(usageMetadata={"promptTokenCount": 3, "totalTokenCount": 3, "cachedContentTokenCount": 5}), "cachedContentTokenCount"),
])
def test_unsupported_replies_fail_closed(source, payload, detail):
    target = "gemini" if source == "message" else "message"
    with pytest.raises(UnsupportedProtocolFeature, match=detail) as ex:
        convert_response(payload, source, target, "m")
    assert "private-sentinel" not in str(ex.value)


def test_missing_response_id_allocates_noncolliding_replay_scopes():
    source = gem_response(gem_call())
    del source["responseId"]
    first = convert_response(source, "gemini", "message", "m")
    second = convert_response(source, "gemini", "message", "m")
    assert first["id"] != second["id"]
    for reply in (first, second):
        assert reply["content"][0]["id"] == synthetic_call_id(reply["id"], 0)
