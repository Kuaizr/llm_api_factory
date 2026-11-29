"""Native GenerateContent wire coding for shared text/function turn values."""

from __future__ import annotations

from copy import deepcopy
from typing import Any
from uuid import uuid4

from .gemini_chat import (
    SYNTHETIC_CALL_ID_PREFIX, _gemini_part, _gemini_tool_result, _json, _native_id,
    _replay_id, _tool_schema, synthetic_call_id,
)
from .messages_chat import _expect, _fail, _number, _object, _string
from .turn import Finish, Text, Tool, ToolCall, ToolChoice, ToolResult, Turn, TurnReply, TurnRequest, Usage, validate_history, validate_reply


def usage_from_gemini(value: Any) -> Usage:
    """Decode final Gemini usage; cache reads are included in the prompt total."""
    usage = _object(value, "usageMetadata")

    def count(key: str) -> int:
        return _number(usage.get(key, 0), f"usageMetadata.{key}")

    prompt = count("promptTokenCount")
    tool_prompt = count("toolUsePromptTokenCount")
    candidate = count("candidatesTokenCount")
    thoughts = count("thoughtsTokenCount")
    total = _number(usage.get("totalTokenCount"), "usageMetadata.totalTokenCount")
    if total != prompt + tool_prompt + candidate + thoughts:
        _fail("usageMetadata.totalTokenCount", "does not match input and output token counts")
    cached = count("cachedContentTokenCount") if "cachedContentTokenCount" in usage else None
    if cached is not None and cached > prompt:
        _fail("usageMetadata.cachedContentTokenCount", "cannot exceed the prompt token count")
    return Usage(prompt + tool_prompt, candidate + thoughts, cached, reasoning_tokens=thoughts if "thoughtsTokenCount" in usage else None)


def usage_to_gemini(usage: Usage) -> dict:
    """Encode representable Gemini counters; cache writes remain inside input."""
    result = {
        "promptTokenCount": usage.input_tokens,
        "candidatesTokenCount": usage.output_tokens - (usage.reasoning_tokens or 0),
        "totalTokenCount": usage.input_tokens + usage.output_tokens,
    }
    if usage.cached_tokens is not None:
        result["cachedContentTokenCount"] = usage.cached_tokens
    if usage.reasoning_tokens is not None:
        result["thoughtsTokenCount"] = usage.reasoning_tokens
    return result


def _call(value: Any, field: str) -> tuple[str | None, str, dict]:
    call = _object(value, field, "id", "name", "args")
    args = _object(call.get("args", {}), f"{field}.args")
    _json(args, f"{field}.args")
    return _native_id(call.get("id"), f"{field}.id"), _string(call.get("name"), f"{field}.name", nonempty=True), deepcopy(args)


def _call_part(block: ToolCall, *, replay: bool) -> dict:
    call_id = _replay_id(block.call_id, "tool_use.id") if replay else _native_id(block.call_id, "tool_use.id")
    call = {"name": block.name, "args": block.arguments}
    if call_id is not None:
        call["id"] = call_id
    return {"functionCall": call}


def _part(kind: str, part: Any, field: str) -> Text:
    if kind != "text":
        _fail(field, "only text is supported in this content")
    return Text(_string(part, f"{field}.text"))


def _content(value: Any, field: str) -> tuple[Any, list[tuple[str, Any]]]:
    body = _object(value, field, "role", "parts")
    parts = _expect(body.get("parts"), list, f"{field}.parts")
    if not parts:
        _fail(f"{field}.parts", "expected nonempty content")
    return body.get("role"), [_gemini_part(raw, f"{field}.parts[{i}]") for i, raw in enumerate(parts)]


def _decode_history(value: Any) -> tuple[Turn, ...]:
    contents = _expect(value, list, "contents")
    turns: list[Turn] = []
    # Match results with IDs when present. Match ID-less calls by original
    # ordinal and then verify the result's name; do not guess from name alone.
    pending: dict[str, tuple[str | None, str]] = {}
    for i, raw in enumerate(contents):
        field = f"contents[{i}]"
        role, parts = _content(raw, field)
        if role in (None, "") and len(contents) == 1:
            role = "user"
        blocks: list[Text | ToolCall | ToolResult] = []
        if role == "model":
            if pending:
                _fail(field, "unanswered calls before next model turn")
            for j, (kind, part) in enumerate(parts):
                path = f"{field}.parts[{j}]"
                if kind == "functionCall":
                    native, name, args = _call(part, f"{path}.functionCall")
                    call_id = native or synthetic_call_id(f"history:{i}", len(pending))
                    if call_id in pending:
                        _fail(path, "duplicate tool call ID")
                    pending[call_id] = (native, name)
                    blocks.append(ToolCall(call_id, name, args))
                else:
                    blocks.append(_part(kind, part, path))
            turns.append(Turn("assistant", tuple(blocks)))
        elif role in ("user", "function"):
            had_text = False
            for j, (kind, part) in enumerate(parts):
                path = f"{field}.parts[{j}]"
                if kind == "text" and role == "user":
                    if pending:
                        _fail(path, "function responses must precede subsequent user text")
                    blocks.append(_part(kind, part, path))
                    had_text = True
                    continue
                if kind != "functionResponse" or had_text:
                    _fail(path, "expected ordinary function responses followed by user text")
                response = _object(part, f"{path}.functionResponse", "name", "id", "response")
                native = _native_id(response.get("id"), f"{path}.functionResponse.id")
                name = _string(response.get("name"), f"{path}.functionResponse.name", nonempty=True)
                call_id = native or next((key for key, (call_native, _) in pending.items() if call_native is None), None)
                if call_id is None or call_id not in pending or pending[call_id] != (native, name):
                    _fail(path, "orphan, duplicate or out-of-order tool result")
                del pending[call_id]
                output = _json(response.get("response"), f"{path}.functionResponse.response")
                blocks.append(ToolResult(call_id, output))
            # Multiple consecutive function result Content entries form one
            # user turn, which is required by Messages tool history.
            if turns and turns[-1].role == "user":
                turns[-1] = Turn("user", (*turns[-1].blocks, *blocks))
            else:
                turns.append(Turn("user", tuple(blocks)))
        else:
            _fail(f"{field}.role", "expected user or model role")
    validated = tuple(turns)
    validate_history(validated)
    return validated


def _encode_history(turns: tuple[Turn, ...]) -> list[dict]:
    contents, user_text = [], []
    pending: dict[str, tuple[str | None, str]] = {}
    results: dict[str, dict] = {}
    for turn in turns:
        if turn.role == "assistant":
            parts = []
            for block in turn.blocks:
                if isinstance(block, ToolCall):
                    part = _call_part(block, replay=True)
                    pending[block.call_id] = (part["functionCall"].get("id"), block.name)
                    parts.append(part)
                else:
                    parts.append({"text": block.text})
            contents.append({"role": "model", "parts": parts})
            continue
        user_text.clear()
        completed = []
        for block in turn.blocks:
            if isinstance(block, ToolResult):
                native_id, name = pending[block.call_id]
                result = {"name": name, "response": _gemini_tool_result(block.text, "tool_result.content")}
                if native_id is not None:
                    result["id"] = native_id
                results[block.call_id] = {"functionResponse": result}
                if len(results) == len(pending):
                    completed = [results[call_id] for call_id in pending]
                    pending.clear()
                    results.clear()
            else:
                user_text.append({"text": block.text})
        if completed or user_text:
            contents.append({"role": "user", "parts": [*completed, *user_text]})
    return contents


_GEMINI_REQUEST = ("model", "contents", "systemInstruction", "generationConfig", "tools", "toolConfig")
_GEMINI_CONFIG = (
    "maxOutputTokens", "candidateCount", "stopSequences", "temperature", "topP", "responseMimeType", "responseModalities",
)
MAX_GEMINI_STOP_SEQUENCES = 5


def read_stop_sequences(value: Any, field: str) -> tuple[str, ...]:
    if value is None:
        return ()
    stops = _expect(value, list, field)
    if len(stops) > MAX_GEMINI_STOP_SEQUENCES:
        _fail(field, "Gemini supports up to five stop sequences")
    return tuple(_string(stop, field, nonempty=True) for stop in stops)


def _number_option(value: Any, field: str) -> int | float | None:
    if value is not None and (type(value) not in (int, float) or not 0 <= value <= 1):
        _fail(field, "the supported Messages-compatible range is 0–1")
    return value


def _tools_from_gemini(value: Any) -> tuple[Tool, ...] | None:
    if value is None:
        return None
    tools = []
    names: set[str] = set()
    for i, raw in enumerate(_expect(value, list, "tools")):
        field = f"tools[{i}]"
        tool = _object(raw, field, "functionDeclarations")
        declarations = _expect(tool.get("functionDeclarations"), list, f"{field}.functionDeclarations")
        for j, value in enumerate(declarations):
            path = f"{field}.functionDeclarations[{j}]"
            decl = _object(value, path, "name", "description", "parameters", "parametersJsonSchema", "behavior")
            if decl.get("behavior") not in (None, "UNSPECIFIED", "BLOCKING"):
                _fail(f"{path}.behavior", "only blocking functions are supported")
            name = _string(decl.get("name"), f"{path}.name", nonempty=True)
            if name in names:
                _fail(f"{path}.name", "duplicate tool name")
            names.add(name)
            keys = [key for key in ("parameters", "parametersJsonSchema") if decl.get(key) is not None]
            if len(keys) > 1:
                _fail(path, "multiple function parameter schemas")
            if keys:
                key = keys[0]
                schema = _tool_schema(decl[key], f"{path}.{key}", legacy=key == "parameters")
            else:
                schema = {"type": "object", "properties": {}}
            description = decl.get("description")
            if description is not None:
                description = _string(description, f"{path}.description")
            tools.append(Tool(name, schema, description))
    return tuple(tools)


def _tools_to_gemini(tools: tuple[Tool, ...]) -> list[dict]:
    declarations = []
    for i, tool in enumerate(tools):
        if tool.strict:
            _fail(f"tools[{i}].strict", "Gemini has no equivalent strict tool constraint")
        value = {
            "name": tool.name, "description": tool.description or "",
            "parametersJsonSchema": _tool_schema(tool.parameters, f"tools[{i}].input_schema"),
        }
        declarations.append(value)
    return [{"functionDeclarations": declarations}] if declarations else []


def _choice_from_gemini(value: Any) -> ToolChoice | None:
    if value is None:
        return None
    config = _object(value, "toolConfig", "functionCallingConfig")
    if config.get("functionCallingConfig") is None:
        return None
    field = "toolConfig.functionCallingConfig"
    choice = _object(config["functionCallingConfig"], field, "mode", "allowedFunctionNames")
    names = _expect(choice.get("allowedFunctionNames", []), list, f"{field}.allowedFunctionNames")
    mode = choice.get("mode", "AUTO")
    if not names and mode in ("AUTO", "MODE_UNSPECIFIED", "NONE", "ANY"):
        return ToolChoice("required" if mode == "ANY" else ("none" if mode == "NONE" else "auto"))
    if mode == "ANY" and len(names) == 1:
        return ToolChoice("named", _string(names[0], f"{field}.allowedFunctionNames[0]", nonempty=True))
    _fail(field, "tool selection has no equivalent Messages choice")


def decode_gemini_request(payload: dict) -> TurnRequest:
    payload = _object(payload, "request", *_GEMINI_REQUEST)
    instructions = ()
    if payload.get("systemInstruction") is not None:
        role, parts = _content(payload["systemInstruction"], "systemInstruction")
        if role not in (None, "", "user", "system"):
            _fail("systemInstruction.role", "expected system instruction content")
        instructions = tuple(_part(kind, part, "systemInstruction.parts") for kind, part in parts)
    config = payload.get("generationConfig")
    config = _object(config, "generationConfig", *_GEMINI_CONFIG) if config is not None else {}
    if config.get("candidateCount") is not None and _number(config["candidateCount"], "candidateCount", 1) != 1:
        _fail("candidateCount", "Messages supports only one candidate")
    if config.get("responseMimeType") not in (None, "text/plain") or config.get("responseModalities") not in (None, [], ["TEXT"]):
        _fail("generationConfig", "only plain text output is supported")
    max_tokens = config.get("maxOutputTokens")
    if max_tokens is not None:
        max_tokens = _number(max_tokens, "maxOutputTokens", 1)
    return TurnRequest(
        turns=_decode_history(payload.get("contents")), instructions=instructions,
        tools=_tools_from_gemini(payload.get("tools")), tool_choice=_choice_from_gemini(payload.get("toolConfig")),
        max_tokens=max_tokens, temperature=_number_option(config.get("temperature"), "temperature"),
        top_p=_number_option(config.get("topP"), "topP"), stop_sequences=read_stop_sequences(config.get("stopSequences"), "stopSequences"),
    )


def encode_gemini_request(request: TurnRequest) -> dict:
    validate_history(request.turns)
    result = {"contents": _encode_history(request.turns)}
    if request.instructions:
        result["systemInstruction"] = {"parts": [{"text": part.text} for part in request.instructions]}
    config = {}
    if request.max_tokens is not None:
        if request.max_tokens >= 2**31:
            _fail("max_tokens", "limit cannot exceed the Gemini int32 range")
        config["maxOutputTokens"] = request.max_tokens
    if request.temperature is not None:
        config["temperature"] = request.temperature
    if request.top_p is not None:
        config["topP"] = request.top_p
    if request.stop_sequences:
        config["stopSequences"] = list(request.stop_sequences)
    if config:
        result["generationConfig"] = config
    if request.tools is not None:
        result["tools"] = _tools_to_gemini(request.tools)
    choice = request.tool_choice
    if request.parallel_tool_calls is False and (choice is None or choice.mode != "none"):
        _fail("tool_choice.disable_parallel_tool_use", "Gemini cannot enforce disabling parallel tool calls")
    if choice is not None:
        mode = {"auto": "AUTO", "none": "NONE", "required": "ANY", "named": "ANY"}[choice.mode]
        native_choice = {"mode": mode}
        if choice.name is not None:
            native_choice["allowedFunctionNames"] = [choice.name]
        result["toolConfig"] = {"functionCallingConfig": native_choice}
    return result


def decode_gemini_reply(payload: dict) -> TurnReply:
    if payload.get("promptFeedback") is not None:
        feedback = _object(payload["promptFeedback"], "promptFeedback", "blockReason", "blockReasonMessage", "safetyRatings")
        if feedback.get("blockReason") not in (None, "BLOCK_REASON_UNSPECIFIED"):
            _fail("promptFeedback.blockReason", "Gemini blocked the prompt")
    candidates = _expect(payload.get("candidates"), list, "candidates")
    if len(candidates) != 1:
        _fail("candidates", "expected exactly one completion candidate")
    field = "candidates[0]"
    candidate = _object(candidates[0], field)
    if "index" in candidate and _number(candidate["index"], f"{field}.index") != 0:
        _fail(f"{field}.index", "expected index zero for a single candidate")
    for key in ("groundingMetadata", "citationMetadata", "urlContextMetadata", "logprobsResult", "avgLogprobs"):
        if candidate.get(key) is not None:
            _fail(f"{field}.{key}", "not supported by the text and function bridge")
    reason = candidate.get("finishReason")
    if reason not in ("STOP", "MAX_TOKENS"):
        _fail(f"{field}.finishReason", "unsupported or incomplete completion")
    raw_id = payload.get("responseId")
    response_id = _string(raw_id, "responseId", nonempty=True) if raw_id is not None else f"msg_{uuid4().hex}"
    blocks = []
    calls = 0
    if candidate.get("content") is not None:
        path = f"{field}.content"
        content = _object(candidate["content"], path, "role", "parts")
        if content.get("role") not in (None, "model"):
            _fail(f"{path}.role", "expected model output")
        for i, raw in enumerate(_expect(content.get("parts", []), list, f"{path}.parts")):
            part_field = f"{path}.parts[{i}]"
            kind, part = _gemini_part(raw, part_field)
            if kind == "functionCall":
                native, name, args = _call(part, f"{part_field}.functionCall")
                call_id = native or synthetic_call_id(response_id, calls)
                blocks.append(ToolCall(call_id, name, args))
                calls += 1
            else:
                blocks.append(_part(kind, part, part_field))
    finish = Finish.LENGTH if reason == "MAX_TOKENS" else (Finish.TOOL_CALLS if calls else Finish.STOP)
    reply = TurnReply(response_id, tuple(blocks), finish, usage_from_gemini(payload.get("usageMetadata")))
    validate_reply(reply.blocks, reply.finish)
    return reply


def encode_gemini_reply(reply: TurnReply, model: str) -> dict:
    validate_reply(reply.blocks, reply.finish)
    parts = [_call_part(block, replay=False) if isinstance(block, ToolCall) else {"text": block.text} for block in reply.blocks]
    return {
        "responseId": reply.response_id, "modelVersion": model,
        "candidates": [{
            "index": 0, "finishReason": "MAX_TOKENS" if reply.finish == Finish.LENGTH else "STOP",
            "content": {"role": "model", "parts": parts},
        }],
        "usageMetadata": usage_to_gemini(reply.usage),
    }


__all__ = [
    "SYNTHETIC_CALL_ID_PREFIX", "synthetic_call_id", "usage_from_gemini", "usage_to_gemini",
    "decode_gemini_request", "encode_gemini_request", "decode_gemini_reply", "encode_gemini_reply", "read_stop_sequences",
]
