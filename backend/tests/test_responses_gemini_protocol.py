import json
from copy import deepcopy

import pytest

from app.services.protocol_adapters.gemini_turn import synthetic_call_id
from app.services.protocol_adapters.responses_gemini import UnsupportedProtocolFeature, convert_request, convert_response


def gem_turn(role, *parts):
    return {"role": role, "parts": list(parts)}


def gem_call(call_id=None, **fields):
    call = {"name": "lookup", "args": {"place": "杭州"}, **fields}
    if call_id is not None:
        call["id"] = call_id
    return {"functionCall": call}


def gem_result(call_id=None, output=None):
    result = {"name": "lookup", "response": {"forecast": "sunny"} if output is None else output}
    if call_id is not None:
        result["id"] = call_id
    return {"functionResponse": result}


def input_text(value):
    return {"type": "input_text", "text": value}


def output_text(value):
    return {"type": "output_text", "text": value, "annotations": [], "logprobs": []}


def msg(role, content, **extra):
    return {"type": "message", "role": role, "content": content, **extra}


def function(call_id="native", **fields):
    return {"type": "function_call", "call_id": call_id, "name": "lookup", "arguments": '{"place":"杭州"}', **fields}


def result(call_id="native", output="sunny"):
    return {"type": "function_call_output", "call_id": call_id, "output": output}


def gem_request(contents=None, **extra):
    return {"contents": [gem_turn("user", {"text": "query"})] if contents is None else contents, **extra}


def resp_request(input="query", **extra):
    return {"model": "alias", "input": input, **extra}


def gem_reply(*parts, finish="STOP", **extra):
    return {
        "responseId": "root", "modelVersion": "upstream",
        "candidates": [{"index": 0, "finishReason": finish, "content": gem_turn("model", *(parts or ({"text": "answer"},)))}],
        "usageMetadata": {"promptTokenCount": 8, "toolUsePromptTokenCount": 2, "candidatesTokenCount": 4, "thoughtsTokenCount": 1, "cachedContentTokenCount": 3, "totalTokenCount": 15},
        **extra,
    }


def resp_reply(output=None, status="completed", **extra):
    return {
        "id": "root", "object": "response", "created_at": 1700000000, "model": "upstream", "status": status,
        "error": None, "incomplete_details": None,
        "output": [msg("assistant", [output_text("answer")], id="msg_one", status="completed")] if output is None else output,
        "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15, "input_tokens_details": {"cached_tokens": 3, "cache_write_tokens": 1}, "output_tokens_details": {"reasoning_tokens": 1}},
        **extra,
    }


def test_text_controls_and_tool_schema_roundtrip():
    schema = {"type": "object", "properties": {"place": {"type": "string"}}, "required": ["place"]}
    declared = {"type": "function", "name": "lookup", "description": "Forecast", "parameters": schema, "strict": False}
    source = resp_request([msg("user", [input_text("query")])], stream=True, instructions="Be brief", store=False,
                          max_output_tokens=33, temperature=0.5, top_p=0.8, tools=[declared], tool_choice={"type": "function", "name": "lookup"})
    original = deepcopy(source)
    gem = convert_request(source, "responses", "gemini", "models/gemini")
    assert gem == {
        "contents": [gem_turn("user", {"text": "query"})], "systemInstruction": {"parts": [{"text": "Be brief"}]},
        "generationConfig": {"maxOutputTokens": 33, "temperature": 0.5, "topP": 0.8},
        "tools": [{"functionDeclarations": [{"name": "lookup", "description": "Forecast", "parametersJsonSchema": schema}]}],
        "toolConfig": {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["lookup"]}},
    }
    assert source == original
    assert gem["tools"][0]["functionDeclarations"][0]["parametersJsonSchema"] is not schema
    reverse = convert_request(gem, "gemini", "responses", "target")
    assert reverse == {**{key: value for key, value in source.items() if key != "stream"}, "model": "target"}
    assert "max_output_tokens" not in convert_request(gem_request(), "gemini", "responses", "target")


@pytest.mark.parametrize("responses,gemini", [("auto", "AUTO"), ("none", "NONE"), ("required", "ANY")])
def test_simple_tool_choice(responses, gemini):
    converted = convert_request(resp_request(tool_choice=responses), "responses", "gemini", "m")
    assert converted["toolConfig"] == {"functionCallingConfig": {"mode": gemini}}
    reverse = convert_request(converted, "gemini", "responses", "m")
    assert reverse["tool_choice"] == responses and reverse["store"] is False


def test_interleaved_tools_roundtrip_with_separate_item_ids_and_replayed_idless_calls():
    upstream = gem_reply({"text": "first"}, gem_call(), {"text": "middle"}, gem_call("native"), gem_call(), {"text": "last"})
    out = convert_response(upstream, "gemini", "responses", "public")
    assert out["object"] == "response" and out["id"] == "root" and out["model"] == "public"
    assert out["status"] == "completed" and out["store"] is False
    assert [item["type"] for item in out["output"]] == ["message", "function_call", "message", "function_call", "function_call", "message"]
    ids = [synthetic_call_id("root", 0), "native", synthetic_call_id("root", 2)]
    calls = [item for item in out["output"] if item["type"] == "function_call"]
    assert [call["call_id"] for call in calls] == ids
    assert {item["id"] for item in out["output"]}.isdisjoint({"root", *ids})
    assert out["output"] == convert_response(upstream, "gemini", "responses", "public")["output"]
    replay = resp_request([msg("user", "question"), *out["output"], result(ids[2], '{"x":3}'), result(ids[0], "plain"), result(ids[1], '{"native":true}'), msg("user", "thanks")])
    converted = convert_request(replay, "responses", "gemini", "m")
    assert converted["contents"][1] == upstream["candidates"][0]["content"]
    assert converted["contents"][2] == gem_turn("user", gem_result(output={"result": "plain"}), gem_result("native", output={"native": True}), gem_result(output={"x": 3}), {"text": "thanks"})
    reverse = convert_request(converted, "gemini", "responses", "m")
    results = [item for item in reverse["input"] if item["type"] == "function_call_output"]
    assert [item["call_id"] for item in results] == [synthetic_call_id("history:1", 0), "native", synthetic_call_id("history:1", 2)]
    assert [json.loads(item["output"]) for item in results] == [{"result": "plain"}, {"native": True}, {"x": 3}]


def test_responses_calls_preserve_native_id_and_exclude_item_id_from_gemini_wire():
    source = resp_reply([
        msg("assistant", [output_text("checking")], id="msg_text", status="completed"),
        function(id="fc_one", status="completed"),
        msg("assistant", [output_text("done")], id="msg_more", status="completed"),
    ])
    gem = convert_response(source, "responses", "gemini", "public")
    assert gem == {
        "responseId": "root", "modelVersion": "public", "candidates": [{
            "index": 0, "finishReason": "STOP", "content": gem_turn("model", {"text": "checking"}, gem_call("native"), {"text": "done"}),
        }],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 4, "thoughtsTokenCount": 1, "cachedContentTokenCount": 3, "totalTokenCount": 15},
    }
    response = convert_response(gem, "gemini", "responses", "public")
    assert response["usage"] == {**source["usage"], "input_tokens_details": {"cached_tokens": 3, "cache_write_tokens": 0}}


@pytest.mark.parametrize("native_reason,status", [("STOP", "completed"), ("MAX_TOKENS", "incomplete")])
def test_valid_final_status_and_usage(native_reason, status):
    source = gem_reply(finish=native_reason)
    responses = convert_response(source, "gemini", "responses", "m")
    assert responses["status"] == status and responses["output"][0]["status"] == status
    assert responses["incomplete_details"] == ({"reason": "max_output_tokens"} if status == "incomplete" else None)
    assert responses["usage"] == {
        "input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
        "input_tokens_details": {"cached_tokens": 3, "cache_write_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 1},
    }
    assert convert_response(responses, "responses", "gemini", "m")["candidates"][0]["finishReason"] == native_reason


@pytest.mark.parametrize("source,payload,detail", [
    ("responses", resp_request(previous_response_id="sensitive-sentinel"), "previous_response_id"),
    ("responses", resp_request(conversation="sensitive-sentinel"), "conversation"),
    ("responses", resp_request(store=True), "store"),
    ("responses", resp_request(background=True), "background"),
    ("responses", resp_request(stream="true"), "stream"),
    ("responses", resp_request(reasoning={"effort": "low"}), "unsupported fields"),
    ("responses", resp_request(temperature=-1), "0–1"),
    ("responses", resp_request(parallel_tool_calls=False), "disabling parallel"),
    ("responses", resp_request(tools=[{"type": "function", "name": "lookup", "strict": True, "parameters": {"type": "object"}}]), "no equivalent strict"),
    ("responses", resp_request(tools=[{"type": "function", "name": "lookup", "parameters": {"type": "object"}}]), "automatic strict"),
    ("responses", resp_request(tools=[{"type": "function", "name": "lookup", "strict": None, "parameters": {"type": "object"}}]), "automatic strict"),
    ("responses", resp_request([function(id="fc_only"), result("fc_only")]), "orphan"),
    ("responses", resp_request([function(), result(), result()]), "duplicate tool result"),
    ("responses", resp_request([function(), function("second"), result()]), "unanswered calls"),
    ("responses", resp_request([function(arguments='{"partial":'), result()]), "valid JSON object"),
    ("responses", resp_request([{"type": "item_reference", "id": "sensitive-sentinel"}]), "only inline text"),
    ("gemini", gem_request(generationConfig={"stopSequences": ["sensitive-sentinel"]}), "stopSequences"),
    ("gemini", gem_request(generationConfig={"candidateCount": 2}), "one candidate"),
    ("gemini", gem_request(generationConfig={"topP": 2}), "topP"),
    ("gemini", gem_request(generationConfig={"responseModalities": ["IMAGE"]}), "plain text"),
    ("gemini", gem_request(generationConfig={"topK": 20}), "unsupported fields"),
    ("gemini", gem_request(cachedContent="sensitive-sentinel"), "unsupported fields"),
    ("gemini", gem_request([gem_turn("user", {"text": "query", "thoughtSignature": "sensitive-sentinel"})]), "thought signatures"),
    ("gemini", gem_request([gem_turn("model", gem_call("a")), gem_turn("user", gem_result())]), "out-of-order"),
    ("gemini", gem_request(toolConfig={"functionCallingConfig": {"mode": "VALIDATED"}}), "no equivalent"),
])
def test_unsupported_request_features_rejected(source, payload, detail):
    target = "gemini" if source == "responses" else "responses"
    with pytest.raises(UnsupportedProtocolFeature, match=detail) as ex:
        convert_request(payload, source, target, "m")
    assert "sensitive-sentinel" not in str(ex.value)


@pytest.mark.parametrize("source,payload,detail", [
    ("responses", resp_reply(status="in_progress"), "status"),
    ("responses", resp_reply(status="incomplete", incomplete_details={"reason": "content_filter"}), "token-limited"),
    ("responses", resp_reply([function(id="fc_one")], status="incomplete", incomplete_details={"reason": "max_output_tokens"}), "token-truncated"),
    ("responses", resp_reply([function(id="fc_one", arguments='{"partial":')]), "valid JSON object"),
    ("responses", resp_reply([function(id="fc_one", caller={"type": "program"})]), "direct function"),
    ("responses", resp_reply([function(synthetic_call_id("root", 0), id="fc_one")]), "reserved synthetic"),
    ("responses", resp_reply([{"type": "reasoning", "id": "rs_one"}]), "only text output"),
    ("responses", resp_reply([msg("assistant", [{"type": "refusal", "refusal": "sensitive-sentinel"}], id="msg_one")]), "only text parts"),
    ("responses", resp_reply(usage=None), "usage"),
    ("gemini", gem_reply(usageMetadata={}), "totalTokenCount"),
    ("gemini", gem_reply(usageMetadata={"promptTokenCount": 5, "totalTokenCount": 6}), "totalTokenCount"),
    ("gemini", gem_reply(finish="SAFETY"), "finishReason"),
    ("gemini", gem_reply(gem_call(), finish="MAX_TOKENS"), "token-truncated"),
    ("gemini", gem_reply({"text": "query", "thoughtSignature": "sensitive-sentinel"}), "thought signatures"),
    ("gemini", gem_reply(gem_call(synthetic_call_id("root", 0))), "reserved synthetic"),
    ("gemini", gem_reply(gem_call("one"), gem_call("one")), "duplicate tool"),
])
def test_unsupported_or_malformed_reply_features_rejected(source, payload, detail):
    target = "gemini" if source == "responses" else "responses"
    with pytest.raises(UnsupportedProtocolFeature, match=detail) as ex:
        convert_response(payload, source, target, "m")
    assert "sensitive-sentinel" not in str(ex.value)


def test_rejects_non_bridge_labels():
    with pytest.raises(UnsupportedProtocolFeature, match="protocol"):
        convert_request(gem_request(), "gemini", "chat", "m")
    with pytest.raises(UnsupportedProtocolFeature, match="protocol"):
        convert_response(gem_reply(), "gemini", "gemini", "m")
