"""Translate the common text and function-tool subset of Chat and Messages."""

from __future__ import annotations

import json
import time
from copy import deepcopy
from typing import Any, NoReturn


class UnsupportedProtocolFeature(ValueError):
    """The source payload is malformed or has no supported target representation."""


_COMMON = {"model", "messages", "tools", "tool_choice", "stream", "temperature", "top_p", "max_tokens"}
_CHAT = _COMMON | {"max_completion_tokens", "stop", "n", "parallel_tool_calls", "stream_options"}
_MESSAGE = _COMMON | {"system", "stop_sequences", "metadata"}
_DEFAULT_MAX_TOKENS = 4096
_CHAT_FINISH = {"stop": "end_turn", "length": "max_tokens", "tool_calls": "tool_use"}
_MESSAGE_FINISH = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length", "tool_use": "tool_calls"}


def _fail(field: str, reason: str) -> NoReturn:
    raise UnsupportedProtocolFeature(f"{field}: {reason}")


def _expect(value: Any, kind: type, field: str) -> Any:
    if type(value) is not kind:
        _fail(field, f"expected {kind.__name__}")
    return value


def _object(value: Any, field: str, *allowed: str) -> dict:
    value = _expect(value, dict, field)
    if allowed and value.keys() - set(allowed):
        _fail(field, "contains unsupported fields")
    return value


def _string(value: Any, field: str, *, nonempty: bool = False) -> str:
    value = _expect(value, str, field)
    if nonempty and not value:
        _fail(field, "must not be empty")
    return value


def _number(value: Any, field: str, minimum: int = 0) -> int:
    value = _expect(value, int, field)
    if value < minimum:
        _fail(field, f"must be at least {minimum}")
    return value


def _text(text: str) -> dict:
    return {"type": "text", "text": text}


def _parts(value: Any, field: str) -> list[dict]:
    if isinstance(value, str):
        return [_text(value)]
    parts = []
    for item in _expect(value, list, field):
        item = _object(item, field, "type", "text")
        if item.get("type") != "text":
            _fail(field, "only text blocks are supported here")
        parts.append(_text(_string(item.get("text"), field)))
    return parts


def _join(parts: list[dict]) -> str:
    return "".join(item["text"] for item in parts)


def _dump_argument(value: Any, field: str) -> str:
    try:
        return json.dumps(_object(value, field), ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        _fail(field, "expected valid JSON object arguments")


def _chat_call(value: Any, field: str) -> dict:
    call = _object(value, field, "id", "type", "function")
    if call.get("type") != "function":
        _fail(field, "only function calls are supported")
    function = _object(call.get("function"), f"{field}.function", "name", "arguments")
    argument_field = f"{field}.function.arguments"
    try:
        args = json.loads(_string(function.get("arguments"), argument_field))
    except (ValueError, RecursionError):
        _fail(argument_field, "expected valid JSON object arguments")
    _dump_argument(args, argument_field)
    return {
        "type": "tool_use",
        "id": _string(call.get("id"), f"{field}.id", nonempty=True),
        "name": _string(function.get("name"), f"{field}.function.name", nonempty=True),
        "input": args,
    }


def _message_call(value: Any, field: str) -> dict:
    value = _object(value, field, "type", "id", "name", "input")
    return {
        "type": "function",
        "id": _string(value.get("id"), f"{field}.id", nonempty=True),
        "function": {
            "name": _string(value.get("name"), f"{field}.name", nonempty=True),
            "arguments": _dump_argument(value.get("input"), f"{field}.input"),
        },
    }


def _unique_call_ids(calls: list[dict], field: str) -> None:
    if len({call["id"] for call in calls}) != len(calls):
        _fail(field, "duplicate tool call IDs")


def _chat_assistant(message: dict, field: str) -> list[dict]:
    content = [] if message.get("content") is None else _parts(message["content"], f"{field}.content")
    if message.get("tool_calls") is not None:
        calls = _expect(message["tool_calls"], list, f"{field}.tool_calls")
        calls = [_chat_call(call, f"{field}.tool_calls[{i}]") for i, call in enumerate(calls)]
        _unique_call_ids(calls, f"{field}.tool_calls")
        content.extend(calls)
    return content


def _message_assistant(content: Any, field: str, *, history: bool) -> dict:
    content = [_text(content)] if history and isinstance(content, str) else _expect(content, list, field)
    parts, calls = [], []
    for i, item in enumerate(content):
        part_field = f"{field}[{i}]"
        item = _object(item, part_field)
        if item.get("type") == "tool_use":
            calls.append(_message_call(item, part_field))
        else:
            # Chat stores text and tool calls separately; preserve the relative
            # ordering within each, including text streamed after a tool block.
            parts.extend(_parts([item], part_field))
    response = {"role": "assistant", "content": _join(parts) if parts or not calls else None}
    if calls:
        _unique_call_ids(calls, field)
        response["tool_calls"] = calls
    return response


def _chat_history(value: list) -> dict:
    system, messages = [], []
    previous = None
    for i, item in enumerate(value):
        field = f"messages[{i}]"
        item = _object(item, field)
        role = item.get("role")
        if role == "system":
            if messages:
                _fail(field, "system instructions must precede conversation history")
            _object(item, field, "role", "content")
            system.extend(_parts(item.get("content"), f"{field}.content"))
        elif role == "assistant":
            _object(item, field, "role", "content", "tool_calls")
            parts = _chat_assistant(item, field)
            if not parts:
                _fail(field, "expected assistant text or tool calls")
            messages.append({"role": "assistant", "content": parts})
        elif role in ("tool", "user"):
            if role == "tool":
                _object(item, field, "role", "content", "tool_call_id")
                parts = [{
                    "type": "tool_result",
                    "tool_use_id": _string(item.get("tool_call_id"), f"{field}.tool_call_id", nonempty=True),
                    "content": _join(_parts(item.get("content"), f"{field}.content")),
                }]
            else:
                _object(item, field, "role", "content")
                parts = _parts(item.get("content"), f"{field}.content")
            if previous == "tool":
                messages[-1]["content"].extend(parts)
            else:
                messages.append({"role": "user", "content": parts})
        else:
            _fail(f"{field}.role", "unsupported Chat role")
        previous = role
    if not messages:
        _fail("messages", "expected conversation history")
    return {"messages": messages, "system": system} if system else {"messages": messages}


def _message_history(value: list, system: Any) -> list[dict]:
    messages = []
    if system is not None:
        messages.extend({"role": "system", "content": part["text"]} for part in _parts(system, "system"))
    for i, item in enumerate(value):
        field = f"messages[{i}]"
        item = _object(item, field, "role", "content")
        role, content = item.get("role"), item.get("content")
        if role == "assistant":
            messages.append(_message_assistant(content, f"{field}.content", history=True))
        elif role == "user":
            content = [_text(content)] if isinstance(content, str) else _expect(content, list, f"{field}.content")
            parts = []
            for j, block in enumerate(content):
                path = f"{field}.content[{j}]"
                block = _object(block, path)
                if block.get("type") != "tool_result":
                    parts.extend(_parts([block], path))
                    continue
                _object(block, path, "type", "content", "tool_use_id", "is_error")
                if _expect(block.get("is_error", False), bool, f"{path}.is_error"):
                    _fail(f"{path}.is_error", "Chat cannot represent failed tool result status")
                if parts:
                    _fail(path, "tool results must precede user text")
                messages.append({
                    "role": "tool",
                    "tool_call_id": _string(block.get("tool_use_id"), f"{path}.tool_use_id", nonempty=True),
                    "content": _join(_parts(block.get("content", ""), f"{path}.content")),
                })
            if parts or not content:
                messages.append({"role": "user", "content": _join(parts)})
        else:
            _fail(f"{field}.role", "unsupported Messages role")
    return messages


def _tools(value: Any, from_chat: bool) -> list[dict]:
    tools = []
    for i, tool in enumerate(_expect(value, list, "tools")):
        field = f"tools[{i}]"
        tool = _object(tool, field)
        if from_chat:
            _object(tool, field, "type", "function")
            if tool.get("type") != "function":
                _fail(field, "only function tools are supported")
            field += ".function"
            tool = _object(tool.get("function"), field)
        source, target = ("parameters", "input_schema") if from_chat else ("input_schema", "parameters")
        _object(tool, field, "name", "description", "strict", source)
        schema = tool.get(source)
        if schema is None and from_chat:
            schema = {"type": "object", "properties": {}}
        schema = _object(schema, f"{field}.{source}")
        if schema.get("type") != "object":
            _fail(f"{field}.{source}", "expected a schema describing an object")
        output = {"name": _string(tool.get("name"), f"{field}.name", nonempty=True), target: deepcopy(schema)}
        for key, kind in (("description", str), ("strict", bool)):
            if tool.get(key) is not None:
                output[key] = _expect(tool[key], kind, f"{field}.{key}")
        tools.append(output if from_chat else {"type": "function", "function": output})
    return tools


def _chat_choice(value: Any, parallel: Any, has_tools: bool) -> dict:
    if parallel is not None:
        parallel = _expect(parallel, bool, "parallel_tool_calls")
    if value is None:
        choice = {"type": "auto"} if has_tools and parallel is False else None
    elif isinstance(value, str):
        if value not in ("auto", "none", "required"):
            _fail("tool_choice", "unsupported Chat tool choice")
        choice = {"type": "any" if value == "required" else value}
    else:
        value = _object(value, "tool_choice", "type", "function")
        if value.get("type") != "function":
            _fail("tool_choice", "only function tools can be selected")
        function = _object(value.get("function"), "tool_choice.function", "name")
        choice = {"type": "tool", "name": _string(function.get("name"), "tool_choice.function.name", nonempty=True)}
    if choice is None:
        return {}
    if choice["type"] != "none" and parallel is False:
        choice["disable_parallel_tool_use"] = True
    return {"tool_choice": choice}


def _message_choice(value: Any) -> dict:
    if value is None:
        return {}
    value = _object(value, "tool_choice")
    kind = value.get("type")
    if kind == "tool":
        _object(value, "tool_choice", "type", "name", "disable_parallel_tool_use")
        name = _string(value.get("name"), "tool_choice.name", nonempty=True)
        choice = {"type": "function", "function": {"name": name}}
    elif kind in ("auto", "none", "any"):
        allowed = ("type",) if kind == "none" else ("type", "disable_parallel_tool_use")
        _object(value, "tool_choice", *allowed)
        choice = "required" if kind == "any" else kind
    else:
        _fail("tool_choice", "unsupported Messages tool choice")
    result = {"tool_choice": choice}
    if "disable_parallel_tool_use" in value:
        result["parallel_tool_calls"] = not _expect(value["disable_parallel_tool_use"], bool, "tool_choice.disable_parallel_tool_use")
    return result


def _protocol(source: str, target: str, model: str) -> bool:
    if (source, target) not in (("chat", "message"), ("message", "chat")):
        _fail("protocol", "expected distinct chat and message protocols")
    _string(model, "model", nonempty=True)
    return source == "chat"


def convert_request(payload: dict, source: str, target: str, model: str) -> dict:
    """Build a target-protocol request using the provided upstream model name."""
    from_chat = _protocol(source, target, model)
    payload = _object(payload, "request", *(_CHAT if from_chat else _MESSAGE))
    messages = _expect(payload.get("messages"), list, "messages")
    if not messages:
        _fail("messages", "expected conversation history")
    result = {"model": model}
    if payload.get("stream") is not None:
        result["stream"] = _expect(payload["stream"], bool, "stream")
    for key in ("temperature", "top_p"):
        value = payload.get(key)
        if value is not None:
            if type(value) not in (float, int) or not 0 <= value <= 1:
                _fail(key, "only values between 0 and 1 are supported")
            result[key] = value
    if payload.get("tools") is not None:
        result["tools"] = _tools(payload["tools"], from_chat)
    limit = payload.get("max_tokens")
    if from_chat:
        alternate = payload.get("max_completion_tokens")
        if limit is not None and alternate is not None:
            _fail("max_tokens", "supply only one completion token limit")
        key = "max_completion_tokens" if alternate is not None else "max_tokens"
        result["max_tokens"] = _number(payload.get(key) if payload.get(key) is not None else _DEFAULT_MAX_TOKENS, key, 1)
        if payload.get("n") is not None and _number(payload["n"], "n", 1) != 1:
            _fail("n", "Messages supports one completion")
        if payload.get("stream_options") is not None:
            options = _object(payload["stream_options"], "stream_options", "include_usage")
            if "include_usage" in options:
                _expect(options["include_usage"], bool, "stream_options.include_usage")
            if not result.get("stream"):
                _fail("stream_options", "requires stream=true")
        result.update(_chat_choice(payload.get("tool_choice"), payload.get("parallel_tool_calls"), bool(result.get("tools"))))
        result.update(_chat_history(messages))
        stop_key, target_stop = "stop", "stop_sequences"
    else:
        if payload.get("metadata") is not None:
            metadata = _object(payload["metadata"], "metadata", "user_id")
            if metadata.get("user_id") is not None:
                _string(metadata["user_id"], "metadata.user_id")
            # Client identifier has no generation semantics and must not cross providers.
        # Modern OpenAI Chat models reject the deprecated max_tokens field.
        result["max_completion_tokens"] = _number(limit, "max_tokens", 1)
        result.update(_message_choice(payload.get("tool_choice")))
        result["messages"] = _message_history(messages, payload.get("system"))
        if result.get("stream"):
            result["stream_options"] = {"include_usage": True}
        stop_key, target_stop = "stop_sequences", "stop"
    stop = payload.get(stop_key)
    if stop is not None:
        entries = [stop] if from_chat and isinstance(stop, str) else _expect(stop, list, stop_key)
        if not from_chat and len(entries) > 4:
            _fail(stop_key, "Chat accepts at most four stop sequences")
        result[target_stop] = [_string(item, stop_key, nonempty=True) for item in entries]
    return result


def _usage(value: Any, from_chat: bool) -> dict:
    value = _object(value, "usage")
    if from_chat:
        prompt = _number(value.get("prompt_tokens"), "usage.prompt_tokens")
        completion = _number(value.get("completion_tokens"), "usage.completion_tokens")
        if value.get("total_tokens") is not None and _number(value["total_tokens"], "usage.total_tokens") != prompt + completion:
            _fail("usage.total_tokens", "does not equal prompt plus completion tokens")
        result = {"input_tokens": prompt, "output_tokens": completion}
        if value.get("prompt_tokens_details") is not None:
            details = _object(value["prompt_tokens_details"], "usage.prompt_tokens_details")
            if details.get("cached_tokens") is not None:
                cache = _number(details["cached_tokens"], "usage.prompt_tokens_details.cached_tokens")
                if cache > prompt:
                    _fail("usage.prompt_tokens_details.cached_tokens", "cannot exceed prompt tokens")
                result.update(input_tokens=prompt - cache, cache_read_input_tokens=cache)
        return result
    prompt = _number(value.get("input_tokens"), "usage.input_tokens")
    completion = _number(value.get("output_tokens"), "usage.output_tokens")
    result = {"completion_tokens": completion}
    if value.get("cache_read_input_tokens") is not None:
        cache = _number(value["cache_read_input_tokens"], "usage.cache_read_input_tokens")
        prompt += cache
        result["prompt_tokens_details"] = {"cached_tokens": cache}
    if value.get("cache_creation_input_tokens") is not None:
        prompt += _number(value["cache_creation_input_tokens"], "usage.cache_creation_input_tokens")
    result.update(prompt_tokens=prompt, total_tokens=prompt + completion)
    return result


def _finish(value: Any, from_chat: bool) -> str:
    mapping, path = (_CHAT_FINISH, "choices[0].finish_reason") if from_chat else (_MESSAGE_FINISH, "stop_reason")
    if not isinstance(value, str) or value not in mapping:
        _fail(path, "unsupported or incomplete completion")
    return mapping[value]


def convert_response(payload: dict, source: str, target: str, model: str) -> dict:
    """Translate a successful non-streaming response, preserving opaque IDs."""
    from_chat = _protocol(source, target, model)
    payload = _object(payload, "response")
    if "error" in payload:
        _fail("response", "expected a successful response")
    response_id = _string(payload.get("id"), "id", nonempty=True)
    if from_chat:
        if payload.get("object") not in (None, "chat.completion"):
            _fail("object", "expected a Chat completion")
        choices = _expect(payload.get("choices"), list, "choices")
        if len(choices) != 1:
            _fail("choices", "expected exactly one completion")
        choice = _object(choices[0], "choices[0]")
        finish = _finish(choice.get("finish_reason"), from_chat)
        if choice.get("logprobs") is not None:
            _fail("choices[0].logprobs", "not representable in Messages")
        field = "choices[0].message"
        message = _object(choice.get("message"), field)
        if message.get("role") != "assistant":
            _fail(f"{field}.role", "expected an assistant message")
        significant = {k: v for k, v in message.items() if v is not None and (k != "annotations" or v != [])}
        _object(significant, field, "role", "content", "tool_calls")
        content = _chat_assistant(message, field)
        has_calls = any(block["type"] == "tool_use" for block in content)
        if finish == "tool_use" and not has_calls:
            _fail(f"{field}.tool_calls", "tool finish reason requires a tool call")
        if finish == "end_turn" and has_calls:
            # Complete named Chat tool calls may end with native `stop`.
            finish = "tool_use"
        return {
            "id": response_id, "type": "message", "role": "assistant", "model": model,
            "content": content, "stop_reason": finish,
            "stop_sequence": None, "usage": _usage(payload.get("usage"), from_chat),
        }
    if payload.get("type") not in (None, "message") or payload.get("role") != "assistant":
        _fail("response", "expected an assistant Messages response")
    message = _message_assistant(payload.get("content"), "content", history=False)
    finish = _finish(payload.get("stop_reason"), from_chat)
    if finish == "tool_calls" and "tool_calls" not in message:
        _fail("content", "tool finish reason requires a tool call")
    return {
        "id": response_id, "object": "chat.completion", "created": int(time.time()), "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": _usage(payload.get("usage"), from_chat),
    }
