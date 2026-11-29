"""Stateless codecs for Gemini GenerateContent and Chat Completions."""

from __future__ import annotations

import json
from copy import deepcopy
from hashlib import sha256
from math import isfinite
from time import time
from typing import Any
from uuid import uuid4

from .messages_chat import UnsupportedProtocolFeature, _expect, _fail, _number, _object, _string


SYNTHETIC_CALL_ID_PREFIX = "gemini_bridge_"


def synthetic_call_id(scope: str, index: int) -> str:
    """Build a replayable Chat ID for an ID-less Gemini call, by call ordinal."""
    return SYNTHETIC_CALL_ID_PREFIX + sha256(f"{scope}:{index}".encode("utf-8", "surrogatepass")).hexdigest()[:32]


def _native_id(value: Any, field: str) -> str | None:
    if value is None:
        return None
    call_id = _string(value, field, nonempty=True)
    if call_id.startswith(SYNTHETIC_CALL_ID_PREFIX):
        _fail(field, "native Gemini ID uses the reserved synthetic ID prefix")
    return call_id


def _replay_id(call_id: str, field: str) -> str | None:
    if not call_id.startswith(SYNTHETIC_CALL_ID_PREFIX):
        return call_id
    suffix = call_id[len(SYNTHETIC_CALL_ID_PREFIX):]
    if len(suffix) != 32 or any(char not in "0123456789abcdef" for char in suffix):
        _fail(field, "invalid reserved synthetic Gemini call ID")
    return None


def _json(value: Any, field: str) -> str:
    try:
        return json.dumps(_object(value, field), ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        _fail(field, "expected a JSON object with valid numbers")


def _load_argument(value: Any, field: str) -> dict:
    try:
        obj = json.loads(_string(value, field))
    except (ValueError, RecursionError):
        _fail(field, "expected valid JSON object arguments")
    _json(obj, field)
    return obj


def _chat_text(value: Any, field: str) -> list[dict]:
    if isinstance(value, str):
        return [{"text": value}]
    text = []
    for i, raw in enumerate(_expect(value, list, field)):
        path = f"{field}[{i}]"
        part = _object(raw, path, "type", "text")
        if part.get("type") != "text":
            _fail(path, "only Chat text parts are supported")
        text.append({"text": _string(part.get("text"), f"{path}.text")})
    return text


def _gemini_part(value: Any, field: str) -> tuple[str, Any]:
    part = _object(value, field)
    if any(key in part for key in ("thoughtSignature", "thought_signature", "thought")):
        _fail(field, "Gemini thoughts and thought signatures require native routing")
    if len(part) != 1:
        _fail(field, "expected exactly one supported Gemini part")
    kind, body = next(iter(part.items()))
    if kind not in ("text", "functionCall", "functionResponse"):
        _fail(field, "only text and ordinary function parts are supported")
    return kind, body


def _gemini_call(value: Any, field: str) -> tuple[str | None, str, str]:
    call = _object(value, field, "id", "name", "args")
    return (
        _native_id(call.get("id"), f"{field}.id"),
        _string(call.get("name"), f"{field}.name", nonempty=True),
        _json(call["args"] if "args" in call else {}, f"{field}.args"),
    )


def _chat_call(value: Any, field: str) -> tuple[str, str | None, str, dict]:
    call = _object(value, field, "type", "id", "function")
    if call.get("type") != "function":
        _fail(field, "only ordinary function calls are supported")
    call_id = _string(call.get("id"), f"{field}.id", nonempty=True)
    function = _object(call.get("function"), f"{field}.function", "name", "arguments")
    return (
        call_id, _replay_id(call_id, f"{field}.id"),
        _string(function.get("name"), f"{field}.function.name", nonempty=True),
        _load_argument(function.get("arguments"), f"{field}.function.arguments"),
    )


def _gemini_tool_result(value: str, field: str) -> dict:
    try:
        obj = json.loads(value)
        if isinstance(obj, dict):
            _json(obj, field)
            return obj
    except (ValueError, RecursionError):
        pass
    return {"result": value}


def _chat_call_payload(call_id: str, name: str, arguments: str) -> dict:
    return {"type": "function", "id": call_id, "function": {"name": name, "arguments": arguments}}


def _chat_history(value: Any) -> dict:
    contents, systems = [], []
    pending: dict[str, tuple[str | None, str]] = {}
    results: dict[str, dict] = {}
    seen: set[str] = set()
    for i, raw in enumerate(_expect(value, list, "messages")):
        field = f"messages[{i}]"
        message = _object(raw, field)
        role = message.get("role")
        if role == "tool":
            _object(message, field, "role", "tool_call_id", "content")
            call_id = _string(message.get("tool_call_id"), f"{field}.tool_call_id", nonempty=True)
            if call_id not in pending or call_id in results:
                _fail(field, "orphan or duplicate tool result")
            native_id, name = pending[call_id]
            text = "".join(part["text"] for part in _chat_text(message.get("content"), f"{field}.content"))
            part = {"name": name, "response": _gemini_tool_result(text, f"{field}.content")}
            if native_id is not None:
                part["id"] = native_id
            results[call_id] = {"functionResponse": part}
            if len(results) == len(pending):
                # Gemini matches ID-less parallel results in the original call order.
                contents.append({"role": "user", "parts": [results[key] for key in pending]})
                pending.clear()
                results.clear()
            continue
        if pending:
            _fail(field, "unanswered tool calls from the previous assistant turn")
        if role not in ("system", "developer", "user", "assistant"):
            _fail(f"{field}.role", "unsupported Chat role")
        allowed = ("role", "content", "tool_calls") if role == "assistant" else ("role", "content")
        _object(message, field, *allowed)
        value = message.get("content")
        parts = [] if value is None and role == "assistant" else _chat_text(value, f"{field}.content")
        if role in ("system", "developer"):
            if contents:
                _fail(field, "Gemini system instructions must precede the conversation")
            systems.extend((role, part) for part in parts)
            continue
        if message.get("tool_calls") is not None:
            for j, raw_call in enumerate(_expect(message["tool_calls"], list, f"{field}.tool_calls")):
                path = f"{field}.tool_calls[{j}]"
                call_id, native_id, name, args = _chat_call(raw_call, path)
                if call_id in seen:
                    _fail(path, "duplicate tool call ID")
                seen.add(call_id)
                pending[call_id] = (native_id, name)
                call = {"name": name, "args": args}
                if native_id is not None:
                    call["id"] = native_id
                parts.append({"functionCall": call})
        if not parts:
            _fail(field, "expected text or assistant tool calls")
        contents.append({"role": "model" if role == "assistant" else "user", "parts": parts})
    if pending:
        _fail("messages", "unanswered tool calls from the final assistant turn")
    if not contents:
        _fail("messages", "expected conversation history")
    if len({role for role, _ in systems}) > 1:
        _fail("messages", "Gemini cannot distinguish system and developer instruction roles")
    output = {"contents": contents}
    if systems:
        output["systemInstruction"] = {"parts": [part for _, part in systems]}
    return output


def _content(value: Any, field: str) -> tuple[str | None, list[tuple[str, Any]]]:
    value = _object(value, field, "role", "parts")
    role = value.get("role")
    parts = _expect(value.get("parts"), list, f"{field}.parts")
    if not parts:
        _fail(f"{field}.parts", "expected nonempty content")
    return role, [_gemini_part(part, f"{field}.parts[{j}]") for j, part in enumerate(parts)]


def _gemini_history(value: Any, instructions: Any) -> list[dict]:
    messages = []
    if instructions is not None:
        role, parts = _content(instructions, "systemInstruction")
        if role not in (None, "", "user", "system") or any(kind != "text" for kind, _ in parts):
            _fail("systemInstruction", "only text instructions are supported")
        for _, text in parts:
            messages.append({"role": "system", "content": _string(text, "systemInstruction.parts.text")})
    entries = _expect(value, list, "contents")
    if not entries:
        _fail("contents", "expected conversation history")
    # call_id -> (provider/native ID, function name) in original call order.
    pending: dict[str, tuple[str | None, str]] = {}
    seen: set[str] = set()
    for i, entry in enumerate(entries):
        field = f"contents[{i}]"
        role, parts = _content(entry, field)
        if role in (None, "") and len(entries) == 1:
            role = "user"
        if role == "model":
            if pending:
                _fail(field, "unanswered tool calls from the previous model turn")
            text, calls = [], []
            for j, (kind, part) in enumerate(parts):
                path = f"{field}.parts[{j}]"
                if kind == "text":
                    text.append(_string(part, f"{path}.text"))
                elif kind == "functionCall":
                    native_id, name, args = _gemini_call(part, f"{path}.functionCall")
                    call_id = native_id or synthetic_call_id(f"history:{i}", len(calls))
                    if call_id in seen:
                        _fail(path, "duplicate tool call ID")
                    seen.add(call_id)
                    pending[call_id] = (native_id, name)
                    calls.append(_chat_call_payload(call_id, name, args))
                else:
                    _fail(path, "function responses must occur in a user turn")
            message = {"role": "assistant", "content": "".join(text) if text else None}
            if calls:
                message["tool_calls"] = calls
            messages.append(message)
        elif role in ("user", "function"):
            text = []
            for j, (kind, part) in enumerate(parts):
                path = f"{field}.parts[{j}]"
                if kind == "text" and role == "user":
                    if pending:
                        _fail(path, "function responses must complete before user text")
                    text.append(_string(part, f"{path}.text"))
                    continue
                if kind != "functionResponse" or text:
                    _fail(path, "expected user text after any ordinary function responses")
                output = _object(part, f"{path}.functionResponse", "id", "name", "response")
                native_id = _native_id(output.get("id"), f"{path}.functionResponse.id")
                name = _string(output.get("name"), f"{path}.functionResponse.name", nonempty=True)
                if native_id is not None:
                    call_id = native_id
                else:
                    call_id = next((key for key, (native, _) in pending.items() if native is None), None)
                if call_id is None or call_id not in pending or pending[call_id] != (native_id, name):
                    _fail(path, "orphan, duplicate or out-of-order function response")
                del pending[call_id]
                messages.append({
                    "role": "tool", "tool_call_id": call_id,
                    "content": _json(output.get("response"), f"{path}.functionResponse.response"),
                })
            if text:
                messages.append({"role": "user", "content": "".join(text)})
        else:
            _fail(f"{field}.role", "expected a user or model role")
    if pending:
        _fail("contents", "unanswered tool calls from the final model turn")
    return messages


_SCHEMA_TYPES = ("object", "array", "string", "boolean", "integer", "number", "null")
_SCHEMA_KEYS = (
    "type", "properties", "required", "items", "enum", "format", "title", "description",
    "minimum", "maximum", "minItems", "maxItems", "additionalProperties", "anyOf",
    "minProperties", "maxProperties", "minLength", "maxLength", "pattern", "default",
)


def _schema(value: Any, field: str, *, legacy: bool = False, depth: int = 0) -> dict:
    if depth >= 32:
        _fail(field, "function schema nesting is too deep")
    keys = (*_SCHEMA_KEYS, "nullable") if legacy else _SCHEMA_KEYS
    schema = _object(value, field, *keys)
    normalized = {}
    kind = schema.get("type")
    if legacy and isinstance(kind, str):
        kind = kind.lower()
    if kind is not None:
        alternatives = kind if isinstance(kind, list) and not legacy else [kind]
        if not alternatives or any(item not in _SCHEMA_TYPES for item in alternatives):
            _fail(f"{field}.type", "unsupported function schema type")
        normalized["type"] = kind
    if legacy and "nullable" in schema:
        if _expect(schema["nullable"], bool, f"{field}.nullable"):
            if kind is None:
                _fail(f"{field}.nullable", "nullable requires an explicit type")
            normalized["type"] = [kind, "null"] if kind != "null" else kind
    for key, data in schema.items():
        path = f"{field}.{key}"
        if key in ("type", "nullable"):
            continue
        if key == "properties":
            # Never include caller-defined property names in errors.
            normalized[key] = {name: _schema(child, path, legacy=legacy, depth=depth + 1) for name, child in _object(data, path).items()}
        elif key == "items" or (key == "additionalProperties" and isinstance(data, dict)):
            normalized[key] = _schema(data, path, legacy=legacy, depth=depth + 1)
        elif key == "additionalProperties":
            normalized[key] = _expect(data, bool, path)
        elif key == "anyOf":
            normalized[key] = [_schema(child, path, legacy=legacy, depth=depth + 1) for child in _expect(data, list, path)]
        elif key == "required":
            normalized[key] = [_string(item, path) for item in _expect(data, list, path)]
        elif key == "enum":
            normalized[key] = deepcopy(_expect(data, list, path))
        elif key in ("minItems", "maxItems", "minProperties", "maxProperties", "minLength", "maxLength"):
            if legacy and isinstance(data, str) and data.isascii() and data.isdecimal() and len(data) < 20:
                data = int(data)
            normalized[key] = _number(data, path)
        elif key in ("format", "title", "description", "pattern"):
            normalized[key] = _string(data, path)
        elif key in ("minimum", "maximum"):
            if type(data) not in (int, float) or (type(data) is float and not isfinite(data)):
                _fail(path, "expected a finite number")
            normalized[key] = data
        else:
            normalized[key] = deepcopy(data)
    return normalized


def _tool_schema(value: Any, field: str, *, legacy: bool = False) -> dict:
    schema = _schema(value, field, legacy=legacy)
    if schema.get("type") != "object":
        _fail(f"{field}.type", "function parameters must describe an object")
    _json(schema, field)
    return schema


def _tools_to_gemini(value: Any) -> list[dict]:
    declarations = []
    seen: set[str] = set()
    for i, raw in enumerate(_expect(value, list, "tools")):
        field = f"tools[{i}]"
        tool = _object(raw, field, "type", "function")
        if tool.get("type") != "function":
            _fail(field, "only ordinary function tools are supported")
        field += ".function"
        function = _object(tool.get("function"), field, "name", "description", "parameters", "strict")
        if function.get("strict") is not None and _expect(function["strict"], bool, f"{field}.strict"):
            _fail(f"{field}.strict", "Gemini does not provide equivalent strict tool enforcement")
        name = _string(function.get("name"), f"{field}.name", nonempty=True)
        if name in seen:
            _fail(f"{field}.name", "duplicate function tool name")
        seen.add(name)
        description = function.get("description")
        declaration = {"name": name, "description": _string(description, f"{field}.description") if description is not None else ""}
        if function.get("parameters") is not None:
            declaration["parametersJsonSchema"] = _tool_schema(function["parameters"], f"{field}.parameters")
        declarations.append(declaration)
    return [{"functionDeclarations": declarations}] if declarations else []


def _tools_to_chat(value: Any) -> list[dict]:
    tools = []
    seen: set[str] = set()
    for i, raw in enumerate(_expect(value, list, "tools")):
        field = f"tools[{i}]"
        tool = _object(raw, field, "functionDeclarations")
        for j, raw_decl in enumerate(_expect(tool.get("functionDeclarations"), list, f"{field}.functionDeclarations")):
            path = f"{field}.functionDeclarations[{j}]"
            decl = _object(raw_decl, path, "name", "description", "parameters", "parametersJsonSchema", "behavior")
            if decl.get("behavior") not in (None, "UNSPECIFIED", "BLOCKING"):
                _fail(f"{path}.behavior", "only blocking functions are supported")
            name = _string(decl.get("name"), f"{path}.name", nonempty=True)
            if name in seen:
                _fail(f"{path}.name", "duplicate function tool name")
            seen.add(name)
            converted = {"name": name}
            if decl.get("description") is not None:
                converted["description"] = _string(decl["description"], f"{path}.description")
            keys = [key for key in ("parameters", "parametersJsonSchema") if decl.get(key) is not None]
            if len(keys) > 1:
                _fail(path, "multiple function parameter schemas")
            if keys:
                key = keys[0]
                converted["parameters"] = _tool_schema(decl[key], f"{path}.{key}", legacy=key == "parameters")
            tools.append({"type": "function", "function": converted})
    return tools


def _choice_to_gemini(value: Any) -> dict:
    if isinstance(value, str):
        if value not in ("auto", "none", "required"):
            _fail("tool_choice", "unsupported function tool choice")
        choice = {"mode": "ANY" if value == "required" else value.upper()}
    else:
        value = _object(value, "tool_choice", "type", "function")
        if value.get("type") != "function":
            _fail("tool_choice", "only ordinary function tools can be selected")
        tool = _object(value.get("function"), "tool_choice.function", "name")
        choice = {"mode": "ANY", "allowedFunctionNames": [_string(tool.get("name"), "tool_choice.function.name", nonempty=True)]}
    return {"functionCallingConfig": choice}


def _choice_to_chat(value: Any) -> str | dict | None:
    tool = _object(value, "toolConfig", "functionCallingConfig")
    if tool.get("functionCallingConfig") is None:
        return None
    field = "toolConfig.functionCallingConfig"
    tool = _object(tool["functionCallingConfig"], field, "mode", "allowedFunctionNames")
    mode = tool.get("mode", "AUTO")
    names = tool.get("allowedFunctionNames", [])
    names = [_string(name, f"{field}.allowedFunctionNames", nonempty=True) for name in _expect(names, list, f"{field}.allowedFunctionNames")]
    if mode in ("AUTO", "MODE_UNSPECIFIED", "NONE") and not names:
        return "none" if mode == "NONE" else "auto"
    if mode == "ANY":
        if not names:
            return "required"
        if len(names) == 1:
            return {"type": "function", "function": {"name": names[0]}}
    _fail(field, "tool selection has no equivalent Chat choice")


_SAMPLERS = {
    "temperature": ("temperature", 0, 2), "top_p": ("topP", 0, 1),
    "frequency_penalty": ("frequencyPenalty", -2, 2), "presence_penalty": ("presencePenalty", -2, 2),
}
_CHAT_REQUEST = (
    "model", "messages", "tools", "tool_choice", "stream", "stream_options", "parallel_tool_calls",
    "max_tokens", "max_completion_tokens", "n", "stop", "seed", *_SAMPLERS,
)
_GEMINI_REQUEST = ("model", "contents", "systemInstruction", "generationConfig", "tools", "toolConfig")
_GEMINI_CONFIG = (
    "maxOutputTokens", "candidateCount", "stopSequences", "seed", "responseMimeType", "responseModalities",
    *(item[0] for item in _SAMPLERS.values()),
)


def _bounded(value: Any, lower: int, upper: int, path: str) -> int | float:
    if type(value) not in (int, float) or not lower <= value <= upper:
        _fail(path, f"expected a number between {lower} and {upper}")
    return value


def _config(payload: dict, from_chat: bool) -> dict:
    result: dict[str, Any] = {}
    for chat, (gemini, lower, upper) in _SAMPLERS.items():
        key, target = (chat, gemini) if from_chat else (gemini, chat)
        if payload.get(key) is not None:
            result[target] = _bounded(payload[key], lower, upper, key)
    if payload.get("seed") is not None:
        result["seed"] = _bounded(_expect(payload["seed"], int, "seed"), -(2**31), 2**31 - 1, "seed")
    count_key, target_count = ("n", "candidateCount") if from_chat else ("candidateCount", "n")
    if payload.get(count_key) is not None:
        if _number(payload[count_key], count_key, 1) != 1:
            _fail(count_key, "only one candidate is supported")
        result[target_count] = 1
    limits = ("max_tokens", "max_completion_tokens") if from_chat else ("maxOutputTokens",)
    limits = [key for key in limits if payload.get(key) is not None]
    if len(limits) > 1:
        _fail("max_completion_tokens", "supply only one completion token limit")
    if limits:
        limit = _number(payload[limits[0]], limits[0], 1)
        if limit > 2**31 - 1:
            _fail(limits[0], "limit cannot exceed the Gemini int32 range")
        result["maxOutputTokens" if from_chat else "max_completion_tokens"] = limit
    key, target = ("stop", "stopSequences") if from_chat else ("stopSequences", "stop")
    raw = payload.get(key)
    if raw is not None:
        stops = [raw] if from_chat and isinstance(raw, str) else _expect(raw, list, key)
        if len(stops) > 4:
            _fail(key, "the Chat-compatible limit is four stop sequences")
        if stops:
            result[target] = [_string(item, key, nonempty=True) for item in stops]
    if not from_chat:
        if payload.get("responseMimeType") not in (None, "text/plain"):
            _fail("responseMimeType", "only plain text output is supported")
        if payload.get("responseModalities") not in (None, [], ["TEXT"]):
            _fail("responseModalities", "only plain text output is supported")
    return result


def _direction(source: str, target: str, model: str) -> bool:
    if (source, target) not in (("chat", "gemini"), ("gemini", "chat")):
        _fail("protocol", "expected distinct chat and gemini protocols")
    _string(model, "model", nonempty=True)
    return source == "chat"


def convert_request(payload: dict, source: str, target: str, model: str) -> dict:
    """Translate a stateless request; the HTTP layer owns Gemini model and transport."""
    from_chat = _direction(source, target, model)
    payload = _object(payload, "request", *(_CHAT_REQUEST if from_chat else _GEMINI_REQUEST))
    if from_chat:
        if payload.get("stream") is not None:
            _expect(payload["stream"], bool, "stream")
        if payload.get("stream_options") is not None:
            options = _object(payload["stream_options"], "stream_options", "include_usage")
            if "include_usage" in options:
                _expect(options["include_usage"], bool, "stream_options.include_usage")
            if payload.get("stream") is not True:
                _fail("stream_options", "requires stream=true")
        if payload.get("parallel_tool_calls") is not None:
            if not _expect(payload["parallel_tool_calls"], bool, "parallel_tool_calls"):
                _fail("parallel_tool_calls", "Gemini cannot enforce disabling parallel calls")
        result = _chat_history(payload.get("messages"))
        params = _config(payload, True)
        if params:
            result["generationConfig"] = params
        if payload.get("tools") is not None:
            result["tools"] = _tools_to_gemini(payload["tools"])
        if payload.get("tool_choice") is not None:
            result["toolConfig"] = _choice_to_gemini(payload["tool_choice"])
        return result
    result = {"model": model, "messages": _gemini_history(payload.get("contents"), payload.get("systemInstruction"))}
    if payload.get("generationConfig") is not None:
        params = _object(payload["generationConfig"], "generationConfig", *_GEMINI_CONFIG)
        result.update(_config(params, False))
    if payload.get("tools") is not None:
        result["tools"] = _tools_to_chat(payload["tools"])
    if payload.get("toolConfig") is not None:
        choice = _choice_to_chat(payload["toolConfig"])
        if choice is not None:
            result["tool_choice"] = choice
    return result


def usage_to_chat(value: Any) -> dict:
    """Map Gemini token usage to Chat without double counting cached input."""
    usage = _object(value, "usageMetadata")
    def count(key: str) -> int:
        return _number(usage.get(key, 0), f"usageMetadata.{key}")

    prompt = count("promptTokenCount")
    tool_prompt = count("toolUsePromptTokenCount")
    candidates = count("candidatesTokenCount")
    thoughts = count("thoughtsTokenCount")
    total = count("totalTokenCount")
    if total != prompt + tool_prompt + candidates + thoughts:
        _fail("usageMetadata.totalTokenCount", "does not match the sum of input and output token counts")
    result = {"prompt_tokens": prompt + tool_prompt, "completion_tokens": candidates + thoughts, "total_tokens": total}
    if "cachedContentTokenCount" in usage:
        cached = count("cachedContentTokenCount")
        if cached > prompt:
            _fail("usageMetadata.cachedContentTokenCount", "cannot exceed prompt token count")
        result["prompt_tokens_details"] = {"cached_tokens": cached}
    if "thoughtsTokenCount" in usage:
        result["completion_tokens_details"] = {"reasoning_tokens": thoughts}
    return result


def usage_to_gemini(value: Any) -> dict:
    """Map Chat token usage to Gemini, splitting separately counted thoughts."""
    usage = _object(value, "usage")
    prompt = _number(usage.get("prompt_tokens"), "usage.prompt_tokens")
    completion = _number(usage.get("completion_tokens"), "usage.completion_tokens")
    total = _number(usage.get("total_tokens"), "usage.total_tokens")
    if total != prompt + completion:
        _fail("usage.total_tokens", "does not match the sum of input and output token counts")
    result = {"promptTokenCount": prompt, "candidatesTokenCount": completion, "totalTokenCount": total}
    for key, subkey, target, bound in (
        ("prompt_tokens_details", "cached_tokens", "cachedContentTokenCount", prompt),
        ("completion_tokens_details", "reasoning_tokens", "thoughtsTokenCount", completion),
    ):
        if usage.get(key) is not None:
            details = _object(usage[key], f"usage.{key}")
            if details.get(subkey) is not None:
                count = _number(details[subkey], f"usage.{key}.{subkey}")
                if count > bound:
                    _fail(f"usage.{key}.{subkey}", "cannot exceed the corresponding token count")
                result[target] = count
    result["candidatesTokenCount"] -= result.get("thoughtsTokenCount", 0)
    return result


def _one(value: Any, field: str) -> dict:
    entries = _expect(value, list, field)
    if len(entries) != 1:
        _fail(field, "expected exactly one completion candidate")
    entry = _object(entries[0], f"{field}[0]")
    if "index" in entry and _number(entry["index"], f"{field}[0].index") != 0:
        _fail(f"{field}[0].index", "expected index zero for a single candidate")
    return entry


def _response_to_gemini(payload: dict, model: str) -> dict:
    if payload.get("object") not in (None, "chat.completion"):
        _fail("object", "expected buffered Chat completion")
    choice = _one(payload.get("choices"), "choices")
    if choice.get("logprobs") is not None:
        _fail("choices[0].logprobs", "Gemini cannot preserve Chat log probabilities")
    reason = choice.get("finish_reason")
    if reason not in ("stop", "tool_calls", "length"):
        _fail("choices[0].finish_reason", "unsupported or incomplete completion")
    field = "choices[0].message"
    message = _object(choice.get("message"), field)
    significant = {k: v for k, v in message.items() if v is not None and (k != "annotations" or v != [])}
    _object(significant, field, "content", "role", "tool_calls")
    if message.get("role") != "assistant":
        _fail(f"{field}.role", "expected an assistant message")
    parts = _chat_text(message["content"], f"{field}.content") if message.get("content") is not None else []
    calls = []
    seen: set[str] = set()
    if message.get("tool_calls") is not None:
        for i, value in enumerate(_expect(message["tool_calls"], list, f"{field}.tool_calls")):
            path = f"{field}.tool_calls[{i}]"
            call_id, native, name, args = _chat_call(value, path)
            if native is None:
                _fail(f"{path}.id", "new tool call ID uses the reserved synthetic ID prefix")
            if call_id in seen:
                _fail(f"{path}.id", "duplicate tool call ID")
            seen.add(call_id)
            calls.append({"functionCall": {"name": name, "args": args, "id": native}})
    # Named tool choice can return `stop` alongside complete function calls.
    if (reason == "tool_calls" and not calls) or (reason == "length" and calls):
        _fail("choices[0].finish_reason", "completion reason disagrees with function call output")
    output = {
        "responseId": _string(payload.get("id"), "id", nonempty=True),
        "modelVersion": model,
        "candidates": [{
            "index": 0, "finishReason": "MAX_TOKENS" if reason == "length" else "STOP",
            "content": {"role": "model", "parts": [*parts, *calls] or [{"text": ""}]},
        }],
    }
    if payload.get("usage") is not None:
        output["usageMetadata"] = usage_to_gemini(payload["usage"])
    return output


def _response_to_chat(payload: dict, model: str) -> dict:
    if payload.get("promptFeedback") is not None:
        feedback = _object(payload["promptFeedback"], "promptFeedback", "blockReason", "blockReasonMessage", "safetyRatings")
        if feedback.get("blockReason") not in (None, "BLOCK_REASON_UNSPECIFIED"):
            _fail("promptFeedback.blockReason", "Gemini blocked the prompt")
    candidate = _one(payload.get("candidates"), "candidates")
    for key in ("groundingMetadata", "citationMetadata", "urlContextMetadata", "logprobsResult", "avgLogprobs"):
        if candidate.get(key) is not None:
            _fail(f"candidates[0].{key}", "not supported by the text and function bridge")
    reason = candidate.get("finishReason")
    if reason not in ("STOP", "MAX_TOKENS"):
        _fail("candidates[0].finishReason", "unsupported or incomplete completion")
    response_id = payload.get("responseId")
    # URL-only compatible backends may omit the response ID; allocate a unique
    # scope for this response so identical calls in unrelated turns do not collide.
    response_id = _string(response_id, "responseId", nonempty=True) if response_id is not None else f"chatcmpl-{uuid4().hex}"
    text, calls = [], []
    seen: set[str] = set()
    if candidate.get("content") is not None:
        field = "candidates[0].content"
        content = _object(candidate["content"], field, "parts", "role")
        if content.get("role") not in (None, "model"):
            _fail(f"{field}.role", "expected model content")
        for i, value in enumerate(_expect(content.get("parts", []), list, f"{field}.parts")):
            path = f"{field}.parts[{i}]"
            kind, body = _gemini_part(value, path)
            if kind == "text":
                text.append(_string(body, f"{path}.text"))
            elif kind == "functionCall":
                if reason != "STOP":
                    _fail(path, "truncated Gemini function arguments cannot be translated")
                native, name, arguments = _gemini_call(body, f"{path}.functionCall")
                call_id = native or synthetic_call_id(response_id, len(calls))
                if call_id in seen:
                    _fail(path, "duplicate tool call ID")
                seen.add(call_id)
                calls.append(_chat_call_payload(call_id, name, arguments))
            else:
                _fail(path, "function response cannot appear in generated content")
    message = {"role": "assistant", "content": "".join(text) if text or not calls else None}
    if calls:
        message["tool_calls"] = calls
    finish = "length" if reason == "MAX_TOKENS" else ("tool_calls" if calls else "stop")
    output = {
        "id": response_id, "model": model, "object": "chat.completion", "created": int(time()),
        "choices": [{"index": 0, "message": message, "finish_reason": finish, "logprobs": None}],
    }
    if payload.get("usageMetadata") is not None:
        output["usage"] = usage_to_chat(payload["usageMetadata"])
    return output


def convert_response(payload: dict, source: str, target: str, model: str) -> dict:
    """Translate a successful buffered completion without replaying any state."""
    from_chat = _direction(source, target, model)
    payload = _object(payload, "response")
    if payload.get("error") is not None:
        _fail("response.error", "expected a successful completion")
    return _response_to_gemini(payload, model) if from_chat else _response_to_chat(payload, model)


__all__ = [
    "SYNTHETIC_CALL_ID_PREFIX", "UnsupportedProtocolFeature", "convert_request", "convert_response",
    "synthetic_call_id", "usage_to_chat", "usage_to_gemini",
]
