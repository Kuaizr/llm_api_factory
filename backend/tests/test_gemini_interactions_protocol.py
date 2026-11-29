import pytest

from app.services.protocol_adapters.gemini_interactions import UnsupportedProtocolFeature, convert_request, convert_response
from app.services.protocol_adapters.gemini_turn import SYNTHETIC_CALL_ID_PREFIX, synthetic_call_id


def content(role, *parts):
    return {"role": role, "parts": list(parts)}


def text(value):
    return {"type": "text", "text": value}


def step(kind, *parts):
    return {"type": kind, "content": list(parts)}


def gem_call(call_id=None):
    function = {"name": "lookup", "args": {"city": "杭州"}}
    if call_id is not None:
        function["id"] = call_id
    return {"functionCall": function}


def gem_result(value, call_id=None):
    function = {"name": "lookup", "response": value}
    if call_id is not None:
        function["id"] = call_id
    return {"functionResponse": function}


def interaction_call(call_id):
    return {"type": "function_call", "id": call_id, "name": "lookup", "arguments": {"city": "杭州"}}


def interaction_result(call_id, value):
    return {"type": "function_result", "call_id": call_id, "name": "lookup", "result": value}


def gem_request(contents=None, **extra):
    return {"contents": [content("user", {"text": "question"})] if contents is None else contents, **extra}


def interaction_request(input="question", **extra):
    return {"model": "alias", "input": input, **extra}


def gem_reply(*parts, finish="STOP", **extra):
    return {
        "responseId": "gem_root", "modelVersion": "upstream",
        "candidates": [{"index": 0, "finishReason": finish, "content": content("model", *(parts or ({"text": "answer"},)))}],
        "usageMetadata": {"promptTokenCount": 7, "toolUsePromptTokenCount": 2, "candidatesTokenCount": 3,
                          "thoughtsTokenCount": 1, "cachedContentTokenCount": 2, "totalTokenCount": 13},
        **extra,
    }


def interaction_reply(*steps, status="completed", **extra):
    return {
        "id": "interaction_root", "model": "upstream", "status": status,
        "created": "2023-11-14T22:13:20Z", "updated": "2023-11-14T22:13:20Z",
        "steps": list(steps or (step("model_output", text("answer")),)),
        "usage": {"total_input_tokens": 7, "total_tool_use_tokens": 2, "total_output_tokens": 3,
                  "total_thought_tokens": 1, "total_cached_tokens": 2, "total_tokens": 13},
        **extra,
    }


def test_request_controls_keep_stops_tools_and_native_target_routing():
    parameters = {"type": "object", "properties": {"city": {"type": "string"}}}
    source = gem_request(
        systemInstruction={"parts": [{"text": "Be brief"}]}, generationConfig={
            "maxOutputTokens": 55, "temperature": 0.4, "topP": 0.9, "stopSequences": ["a", "b", "c", "d", "e"],
        }, tools=[{"functionDeclarations": [{"name": "lookup", "description": "Forecast", "parametersJsonSchema": parameters}]}],
        toolConfig={"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["lookup"]}},
    )
    converted = convert_request(source, "gemini", "interactions", "target")
    assert converted == {
        "model": "target", "store": False, "input": [step("user_input", text("question"))], "system_instruction": "Be brief",
        "generation_config": {"max_output_tokens": 55, "temperature": 0.4, "top_p": 0.9, "stop_sequences": ["a", "b", "c", "d", "e"],
                              "tool_choice": {"allowed_tools": {"mode": "any", "tools": ["lookup"]}}},
        "tools": [{"type": "function", "name": "lookup", "description": "Forecast", "parameters": parameters}],
    }
    assert converted["tools"][0]["parameters"] is not parameters
    assert convert_request({**converted, "stream": True}, "interactions", "gemini", "raw-target") == source
    assert "generation_config" not in convert_request(gem_request(), "gemini", "interactions", "target")
    assert "generationConfig" not in convert_request(interaction_request(), "interactions", "gemini", "target")


@pytest.mark.parametrize("gem,interactions", [("AUTO", "auto"), ("ANY", "any"), ("NONE", "none")])
def test_simple_tool_modes(gem, interactions):
    source = gem_request(toolConfig={"functionCallingConfig": {"mode": gem}})
    converted = convert_request(source, "gemini", "interactions", "m")
    assert converted["generation_config"]["tool_choice"] == interactions
    assert convert_request(converted, "interactions", "gemini", "m") == source


def test_mixed_id_calls_roundtrip_via_interactions_full_replay():
    upstream = gem_reply({"text": "first"}, gem_call(), {"text": "then"}, gem_call("native"), gem_call(), {"text": "last"})
    reply = convert_response(upstream, "gemini", "interactions", "public")
    first, last = synthetic_call_id("gem_root", 0), synthetic_call_id("gem_root", 2)
    assert reply["id"] == "gem_root" and reply["model"] == "public" and reply["status"] == "requires_action"
    assert reply["steps"] == [step("model_output", text("first")), interaction_call(first), step("model_output", text("then")),
                              interaction_call("native"), interaction_call(last), step("model_output", text("last"))]
    assert convert_response(upstream, "gemini", "interactions", "public")["steps"] == reply["steps"]
    request = interaction_request([step("user_input", text("question")), *reply["steps"], interaction_result(last, {"forecast": "rain"}),
                                   interaction_result(first, "sunny"), interaction_result("native", {"weather": "晴"}), step("user_input", text("thanks"))])
    replay = convert_request(request, "interactions", "gemini", "m")
    assert replay["contents"][1] == upstream["candidates"][0]["content"]
    assert replay["contents"][2] == content("user", gem_result({"result": "sunny"}), gem_result({"weather": "晴"}, "native"),
                                            gem_result({"forecast": "rain"}), {"text": "thanks"})
    back = convert_request(replay, "gemini", "interactions", "m")["input"]
    assert [entry["id"] for entry in back if entry["type"] == "function_call"] == [synthetic_call_id("history:1", 0), "native", synthetic_call_id("history:1", 2)]
    assert [entry["result"] for entry in back if entry["type"] == "function_result"] == [{"result": "sunny"}, {"weather": "晴"}, {"forecast": "rain"}]


def test_interactions_native_reply_calls_remain_native_in_gemini():
    src = interaction_reply(step("model_output", text("check")), interaction_call("native"), step("model_output", text("done")), status="requires_action")
    result = convert_response(src, "interactions", "gemini", "public")
    assert result["responseId"] == "interaction_root" and result["modelVersion"] == "public"
    assert result["candidates"] == [{"index": 0, "finishReason": "STOP", "content": content("model", {"text": "check"}, gem_call("native"), {"text": "done"})}]
    assert convert_response(result, "gemini", "interactions", "m")["steps"] == src["steps"]


def test_native_stop_and_usage_are_inclusive():
    result = convert_response(gem_reply(), "gemini", "interactions", "m")
    assert result["status"] == "completed"
    assert result["usage"] == {"total_input_tokens": 9, "total_output_tokens": 3, "total_cached_tokens": 2, "total_thought_tokens": 1, "total_tokens": 13}
    reverse = convert_response(result, "interactions", "gemini", "m")
    assert reverse["candidates"][0]["finishReason"] == "STOP"
    assert reverse["usageMetadata"] == {"promptTokenCount": 9, "candidatesTokenCount": 3, "cachedContentTokenCount": 2, "thoughtsTokenCount": 1, "totalTokenCount": 13}


@pytest.mark.parametrize("source,payload,match", [
    ("interactions", interaction_request(store=True), "store"),
    ("interactions", interaction_request(previous_interaction_id="private-sentinel"), "previous_interaction_id"),
    ("interactions", interaction_request(generation_config={"stop_sequences": ["x"] * 6}), "up to five"),
    ("interactions", interaction_request(generation_config={"max_output_tokens": 2**31}), "int32"),
    ("interactions", interaction_request(tools=[{"type": "function", "name": "lookup", "defer_loading": True}]), "deferred tools"),
    ("interactions", interaction_request([interaction_call(SYNTHETIC_CALL_ID_PREFIX + "not-a-digest"), interaction_result(SYNTHETIC_CALL_ID_PREFIX + "not-a-digest", "text")]), "invalid reserved"),
    ("interactions", interaction_request([interaction_call("id"), interaction_result("missing", "text")]), "orphan"),
    ("gemini", gem_request(cachedContent="private-sentinel"), "unsupported fields"),
    ("gemini", gem_request(generationConfig={"candidateCount": 2}), "one candidate"),
    ("gemini", gem_request([content("user", {"text": "question", "thoughtSignature": "private-sentinel"})]), "thought signatures"),
    ("gemini", gem_request([content("model", gem_call(synthetic_call_id("gem_root", 0)))]), "reserved synthetic"),
])
def test_rejects_unsupported_requests(source, payload, match):
    with pytest.raises(UnsupportedProtocolFeature, match=match) as exc:
        convert_request(payload, source, "interactions" if source == "gemini" else "gemini", "m")
    assert "private-sentinel" not in str(exc.value)


@pytest.mark.parametrize("source,payload,match", [
    ("gemini", gem_reply(finish="MAX_TOKENS"), "no equivalent token-limit"),
    ("gemini", gem_reply(gem_call(), finish="MAX_TOKENS"), "token-truncated"),
    ("gemini", gem_reply(finish="SAFETY"), "finishReason"),
    ("gemini", gem_reply(usageMetadata={}), "totalTokenCount"),
    ("gemini", gem_reply(usageMetadata={"promptTokenCount": 1, "totalTokenCount": 2}), "totalTokenCount"),
    ("interactions", interaction_reply(status="incomplete"), "status"),
    ("interactions", interaction_reply(interaction_call("id"), status="completed"), "inconsistent"),
    ("interactions", interaction_reply(interaction_call(synthetic_call_id("gem_root", 0)), status="requires_action"), "reserved synthetic"),
    ("interactions", interaction_reply(usage={}), "total_tokens"),
])
def test_rejects_unsupported_replies(source, payload, match):
    with pytest.raises(UnsupportedProtocolFeature, match=match):
        convert_response(payload, source, "interactions" if source == "gemini" else "gemini", "m")
