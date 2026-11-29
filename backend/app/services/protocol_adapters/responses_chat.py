"""Stateless buffered codecs for the Responses and Chat Completions text/tool subset."""

from __future__ import annotations

import json
from copy import deepcopy
from hashlib import sha256
from math import isfinite
from typing import Any

from .messages_chat import UnsupportedProtocolFeature, _expect, _fail, _number, _object, _string


_ROLES = ("system", "developer", "user", "assistant")
_SHARED = {"model", "tools", "tool_choice", "stream", "temperature", "top_p", "parallel_tool_calls"}
_CHAT_REQUEST = _SHARED | {"messages", "max_tokens", "max_completion_tokens", "n", "store", "stop", "stream_options"}
_RESPONSES_REQUEST = _SHARED | {
    "input", "instructions", "max_output_tokens", "store", "previous_response_id", "conversation", "background",
}


def _direction(source: str, target: str, model: str) -> bool:
    if (source, target) not in (("chat", "responses"), ("responses", "chat")):
        _fail("protocol", "expected distinct chat and responses protocols")
    _string(model, "model", nonempty=True)
    return source == "chat"


def _only(value: dict, field: str, *allowed: str) -> dict:
    return _object(value, field, *allowed)


def _text(value: Any, field: str, kinds: tuple[str, ...]) -> str:
    if isinstance(value, str):
        return value
    parts = []
    for i, raw in enumerate(_expect(value, list, field)):
        path = f"{field}[{i}]"
        part = _object(raw, path)
        if part.get("type") not in kinds:
            _fail(path, "only text content is supported")
        _only(part, path, "type", "text", "annotations", "logprobs")
        for key in ("annotations", "logprobs"):
            if key in part and (part.get("type") != "output_text" or part[key] not in ([], None)):
                _fail(f"{path}.{key}", "not representable across protocols")
        parts.append(_string(part.get("text"), f"{path}.text"))
    return "".join(parts)


def _chat_call(value: Any, field: str) -> dict:
    call = _object(value, field, "type", "id", "function")
    if call.get("type") != "function":
        _fail(field, "only ordinary function calls are supported")
    function = _object(call.get("function"), f"{field}.function", "name", "arguments")
    return {
        "type": "function_call",
        "call_id": _string(call.get("id"), f"{field}.id", nonempty=True),
        "name": _string(function.get("name"), f"{field}.function.name", nonempty=True),
        # Both protocols carry the same JSON string, including partial arguments
        # in an incomplete response. Do not parse or change the model's bytes.
        "arguments": _string(function.get("arguments"), f"{field}.function.arguments"),
    }


def _responses_call(value: dict, field: str) -> dict:
    _only(value, field, "type", "id", "call_id", "name", "arguments", "status")
    return {
        "type": "function",
        "id": _string(value.get("call_id"), f"{field}.call_id", nonempty=True),
        "function": {
            "name": _string(value.get("name"), f"{field}.name", nonempty=True),
            "arguments": _string(value.get("arguments"), f"{field}.arguments"),
        },
    }


def _completed_arguments(value: str, field: str) -> None:
    try:
        parsed = json.loads(value)
        if not isinstance(parsed, dict):
            raise ValueError
        json.dumps(parsed, allow_nan=False)
    except (ValueError, RecursionError):
        _fail(field, "completed function arguments must be a JSON object")


class _ToolHistory:
    """One or more associated results must exactly close each assistant tool turn."""

    def __init__(self) -> None:
        self.seen: set[str] = set()
        self.pending: set[str] = set()

    def call(self, call_id: str, field: str) -> None:
        if call_id in self.seen:
            _fail(field, "duplicate function call ID")
        self.seen.add(call_id)
        self.pending.add(call_id)

    def result(self, call_id: str, field: str) -> None:
        if call_id not in self.pending:
            _fail(field, "orphan or duplicate function result; supply complete correlated history")
        self.pending.remove(call_id)

    def boundary(self, field: str) -> None:
        if self.pending:
            _fail(field, "unanswered function calls; supply a result for every call in this turn")


def _chat_history(value: Any) -> list[dict]:
    messages = _expect(value, list, "messages")
    if not messages:
        _fail("messages", "expected nonempty history")
    items = []
    history = _ToolHistory()
    for i, raw in enumerate(messages):
        field = f"messages[{i}]"
        message = _object(raw, field)
        role = message.get("role")
        if role == "tool":
            _only(message, field, "role", "content", "tool_call_id")
            call_id = _string(message.get("tool_call_id"), f"{field}.tool_call_id", nonempty=True)
            history.result(call_id, field)
            items.append({
                "type": "function_call_output", "call_id": call_id,
                "output": _text(message.get("content"), f"{field}.content", ("text",)),
            })
            continue
        history.boundary(field)
        if role not in _ROLES:
            _fail(f"{field}.role", "unsupported Chat role")
        if role == "assistant":
            _only(message, field, "role", "content", "tool_calls")
        else:
            _only(message, field, "role", "content")
        content = message.get("content")
        calls = message.get("tool_calls")
        if content is not None:
            items.append({"type": "message", "role": role, "content": _text(content, f"{field}.content", ("text",))})
        elif role != "assistant" or not calls:
            _fail(f"{field}.content", "expected text or assistant tool calls")
        if calls is not None:
            for j, raw_call in enumerate(_expect(calls, list, f"{field}.tool_calls")):
                path = f"{field}.tool_calls[{j}]"
                call = _chat_call(raw_call, path)
                history.call(call["call_id"], path)
                items.append(call)
    history.boundary("messages")
    return items


def _item_id(value: dict, seen: set[str], field: str, *, required: bool = False) -> None:
    if value.get("id") is None and not required:
        return
    item_id = _string(value.get("id"), f"{field}.id", nonempty=True)
    if item_id in seen:
        _fail(f"{field}.id", "duplicate item ID")
    seen.add(item_id)


def _responses_history(value: Any, instructions: Any) -> list[dict]:
    messages = []
    if instructions is not None:
        messages.append({"role": "developer", "content": _string(instructions, "instructions")})
    if isinstance(value, str):
        return [*messages, {"role": "user", "content": value}]
    items = _expect(value, list, "input")
    if not items:
        _fail("input", "expected nonempty stateless input")
    history = _ToolHistory()
    item_ids: set[str] = set()
    for i, raw in enumerate(items):
        field = f"input[{i}]"
        item = _object(raw, field)
        _item_id(item, item_ids, field)
        status = item.get("status")
        if status not in (None, "completed"):
            _fail(f"{field}.status", "only completed history items are supported")
        kind = item.get("type", "message")
        if kind == "function_call":
            call = _responses_call(item, field)
            if messages and messages[-1]["role"] == "tool":
                history.boundary(field)
            if not messages or messages[-1]["role"] != "assistant":
                messages.append({"role": "assistant", "content": None})
            history.call(call["id"], field)
            messages[-1].setdefault("tool_calls", []).append(call)
        elif kind == "function_call_output":
            _only(item, field, "type", "id", "call_id", "output", "status")
            call_id = _string(item.get("call_id"), f"{field}.call_id", nonempty=True)
            history.result(call_id, field)
            messages.append({
                "role": "tool", "tool_call_id": call_id,
                "content": _text(item.get("output"), f"{field}.output", ("input_text",)),
            })
        elif kind == "message":
            history.boundary(field)
            _only(item, field, "type", "id", "role", "content", "status", "phase")
            if item.get("phase") is not None:
                _fail(f"{field}.phase", "Chat cannot preserve assistant phases")
            role = item.get("role")
            if role not in _ROLES:
                _fail(f"{field}.role", "unsupported Responses message role")
            kinds = ("input_text", "output_text") if role == "assistant" else ("input_text",)
            messages.append({"role": role, "content": _text(item.get("content"), f"{field}.content", kinds)})
        else:
            _fail(field, "only inline text messages, function calls and function outputs are supported")
    history.boundary("input")
    return messages


def _tools(value: Any, from_chat: bool) -> list[dict]:
    tools = []
    names: set[str] = set()
    for i, raw in enumerate(_expect(value, list, "tools")):
        field = f"tools[{i}]"
        tool = _object(raw, field)
        if tool.get("type") != "function":
            _fail(field, "only ordinary function tools are supported")
        if from_chat:
            _only(tool, field, "type", "function")
            field += ".function"
            data = _object(tool.get("function"), field, "name", "description", "parameters", "strict")
        else:
            _only(tool, field, "type", "name", "description", "parameters", "strict")
            data = tool
        name = _string(data.get("name"), f"{field}.name", nonempty=True)
        if name in names:
            _fail(f"{field}.name", "duplicate function tool name")
        names.add(name)
        output: dict[str, Any] = {"name": name}
        if data.get("description") is not None:
            output["description"] = _string(data["description"], f"{field}.description")
        if data.get("parameters") is not None:
            output["parameters"] = deepcopy(_object(data["parameters"], f"{field}.parameters"))
        if data.get("strict") is not None:
            output["strict"] = _expect(data["strict"], bool, f"{field}.strict")
        elif not from_chat:
            _fail(f"{field}.strict", "Responses automatic strict mode has no Chat equivalent; set strict explicitly")
        if from_chat:
            # Responses may enable strict mode automatically; Chat does not.
            output.setdefault("strict", False)
            output.setdefault("parameters", None)
            tools.append({"type": "function", **output})
        else:
            tools.append({"type": "function", "function": output})
    return tools


def _choice(value: Any, from_chat: bool) -> str | dict:
    if isinstance(value, str):
        if value not in ("auto", "none", "required"):
            _fail("tool_choice", "unsupported function tool choice")
        return value
    field = "tool_choice"
    choice = _object(value, field)
    if choice.get("type") != "function":
        _fail(field, "only ordinary function tools can be selected")
    if from_chat:
        _only(choice, field, "type", "function")
        field += ".function"
        choice = _object(choice.get("function"), field, "name")
    else:
        _only(choice, field, "type", "name")
    name = _string(choice.get("name"), f"{field}.name", nonempty=True)
    return {"type": "function", "name": name} if from_chat else {"type": "function", "function": {"name": name}}


def _false_only(payload: dict, field: str) -> None:
    value = payload.get(field)
    if value is not None and _expect(value, bool, field):
        _fail(field, "enabled mode is not supported by this stateless bridge")


def convert_request(payload: dict, source: str, target: str, model: str) -> dict:
    """Convert an inline, stateless request in either transport mode."""
    from_chat = _direction(source, target, model)
    payload = _object(payload, "request", *(_CHAT_REQUEST if from_chat else _RESPONSES_REQUEST))
    _false_only(payload, "store")
    result: dict[str, Any] = {"model": model, "store": False}
    if payload.get("stream") is not None:
        result["stream"] = _expect(payload["stream"], bool, "stream")
    for field, maximum in (("temperature", 2), ("top_p", 1)):
        value = payload.get(field)
        if value is not None:
            if type(value) not in (int, float) or not 0 <= value <= maximum:
                _fail(field, f"expected a number between 0 and {maximum}")
            result[field] = value
    if payload.get("parallel_tool_calls") is not None:
        result["parallel_tool_calls"] = _expect(payload["parallel_tool_calls"], bool, "parallel_tool_calls")
    if payload.get("tools") is not None:
        result["tools"] = _tools(payload["tools"], from_chat)
    if payload.get("tool_choice") is not None:
        result["tool_choice"] = _choice(payload["tool_choice"], from_chat)
    if from_chat:
        if payload.get("n") is not None and _number(payload["n"], "n", 1) != 1:
            _fail("n", "only one completion is supported")
        if payload.get("stop") not in (None, []):
            _fail("stop", "Responses has no corresponding stop-sequence control")
        if payload.get("stream_options") is not None:
            options = _object(payload["stream_options"], "stream_options", "include_usage")
            if "include_usage" in options:
                _expect(options["include_usage"], bool, "stream_options.include_usage")
            if not result.get("stream"):
                _fail("stream_options", "requires stream=true")
        limits = [key for key in ("max_tokens", "max_completion_tokens") if payload.get(key) is not None]
        if len(limits) > 1:
            _fail("max_completion_tokens", "supply only one completion limit")
        if limits:
            result["max_output_tokens"] = _number(payload[limits[0]], limits[0], 1)
        result["input"] = _chat_history(payload.get("messages"))
    else:
        for field in ("previous_response_id", "conversation"):
            if payload.get(field) is not None:
                _fail(field, "server-side history is unsupported; supply complete inline input")
        _false_only(payload, "background")
        if payload.get("max_output_tokens") is not None:
            result["max_completion_tokens"] = _number(payload["max_output_tokens"], "max_output_tokens", 1)
        result["messages"] = _responses_history(payload.get("input"), payload.get("instructions"))
        if result.get("stream"):
            result["stream_options"] = {"include_usage": True}
    return result


def _usage(value: Any, from_chat: bool) -> dict:
    usage = _object(value, "usage")
    input_key, output_key = ("prompt_tokens", "completion_tokens") if from_chat else ("input_tokens", "output_tokens")
    target_input, target_output = ("input_tokens", "output_tokens") if from_chat else ("prompt_tokens", "completion_tokens")
    input_tokens = _number(usage.get(input_key), f"usage.{input_key}")
    output_tokens = _number(usage.get(output_key), f"usage.{output_key}")
    total = _number(usage.get("total_tokens"), "usage.total_tokens")
    if total != input_tokens + output_tokens:
        _fail("usage.total_tokens", "does not equal input plus output tokens")
    output = {target_input: input_tokens, target_output: output_tokens, "total_tokens": total}
    for key, detail, target, limit in (
        (input_key, "cached_tokens", target_input, input_tokens),
        (output_key, "reasoning_tokens", target_output, output_tokens),
    ):
        origin_path = f"usage.{key}_details"
        metadata = usage.get(f"{key}_details")
        count = None
        if metadata is not None:
            metadata = _object(metadata, origin_path)
            if metadata.get(detail) is not None:
                count = _number(metadata[detail], f"{origin_path}.{detail}")
                if count > limit:
                    _fail(f"{origin_path}.{detail}", "cannot exceed corresponding token count")
        if from_chat or count is not None:
            output[f"{target}_details"] = {detail: count if count is not None else 0}
    return output


def _timestamp(payload: dict, field: str) -> int:
    stamp = payload.get(field)
    if type(stamp) not in (int, float) or stamp < 0 or (type(stamp) is float and not isfinite(stamp)):
        _fail(field, "expected a nonnegative Unix timestamp")
    return int(stamp)


def _new_item_id(prefix: str, completion_id: str, index: int, reserved: set[str]) -> str:
    salt = 0
    while True:
        seed = f"{completion_id}:{index}:{salt}".encode("utf-8", errors="surrogatepass")
        item_id = f"{prefix}_{sha256(seed).hexdigest()[:32]}"
        if item_id not in reserved:
            reserved.add(item_id)
            return item_id
        salt += 1


def _chat_response(payload: dict, model: str, response_id: str) -> dict:
    if payload.get("object") not in (None, "chat.completion"):
        _fail("object", "expected a buffered Chat completion")
    choices = _expect(payload.get("choices"), list, "choices")
    if len(choices) != 1:
        _fail("choices", "expected exactly one completion")
    choice = _object(choices[0], "choices[0]", "index", "message", "finish_reason", "logprobs")
    if "index" in choice and _number(choice["index"], "choices[0].index") != 0:
        _fail("choices[0].index", "only index zero is supported")
    if choice.get("logprobs") is not None:
        _fail("choices[0].logprobs", "not supported by this bridge")
    finish = choice.get("finish_reason")
    if finish not in ("stop", "length", "tool_calls"):
        _fail("choices[0].finish_reason", "unsupported completion reason")
    field = "choices[0].message"
    message = _object(choice.get("message"), field)
    _only({k: v for k, v in message.items() if v is not None and (k != "annotations" or v != [])}, field, "role", "content", "tool_calls")
    if message.get("role") != "assistant":
        _fail(f"{field}.role", "expected an assistant message")
    calls = []
    reserved = {response_id}
    call_ids: set[str] = set()
    if message.get("tool_calls") is not None:
        for i, raw in enumerate(_expect(message["tool_calls"], list, f"{field}.tool_calls")):
            path = f"{field}.tool_calls[{i}]"
            call = _chat_call(raw, path)
            if finish != "length":
                _completed_arguments(call["arguments"], f"{path}.function.arguments")
            if call["call_id"] in call_ids:
                _fail(path, "duplicate call ID")
            call_ids.add(call["call_id"])
            calls.append(call)
    reserved.update(call_ids)
    # Official Chat can finish with `stop` for a named tool choice. The
    # validated function calls, not the reason alias, drive Responses output.
    if finish == "tool_calls" and not calls:
        _fail("choices[0].finish_reason", "does not match function call output")
    status = "incomplete" if finish == "length" else "completed"
    output = []
    content = message.get("content")
    if content is not None or (not calls and status == "completed"):
        text = _text(content, f"{field}.content", ("text",)) if content is not None else ""
        output.append({
            "type": "message", "id": _new_item_id("msg", response_id, 0, reserved), "role": "assistant",
            "status": status, "content": [{"type": "output_text", "text": text, "annotations": [], "logprobs": []}],
        })
    for call in calls:
        output.append({**call, "id": _new_item_id("fc", response_id, len(output), reserved), "status": status})
    return {
        "id": response_id, "object": "response", "model": model, "created_at": _timestamp(payload, "created"),
        "status": status, "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None,
        "output": output, "error": None, "store": False, "usage": _usage(payload.get("usage"), True),
        # These required response fields are not echoed by Chat; the gateway
        # can replace these defaults if it retains the original request.
        "tool_choice": "auto", "tools": [], "parallel_tool_calls": True,
    }


def _responses_response(payload: dict, model: str, response_id: str) -> dict:
    if payload.get("object") not in (None, "response"):
        _fail("object", "expected a buffered Responses object")
    status = payload.get("status")
    if status not in ("completed", "incomplete"):
        _fail("status", "expected completed or token-limited output")
    details = payload.get("incomplete_details")
    if status == "incomplete":
        details = _object(details, "incomplete_details", "reason")
        if details.get("reason") != "max_output_tokens":
            _fail("incomplete_details.reason", "only token-limited completion is supported")
    elif details is not None:
        _fail("incomplete_details", "completed response cannot be marked incomplete")
    content = None
    seen_message = False
    calls = []
    call_ids: set[str] = set()
    item_ids: set[str] = set()
    for i, raw in enumerate(_expect(payload.get("output"), list, "output")):
        field = f"output[{i}]"
        item = _object(raw, field)
        kind = item.get("type")
        _item_id(item, item_ids, field, required=kind == "message")
        if item.get("status") not in (None, "completed", status):
            _fail(f"{field}.status", "item status is incompatible with the response")
        if kind == "function_call":
            call = _responses_call(item, field)
            if status == "completed":
                _completed_arguments(call["function"]["arguments"], f"{field}.arguments")
            if call["id"] in call_ids:
                _fail(field, "duplicate call ID")
            call_ids.add(call["id"])
            calls.append(call)
        elif kind == "message":
            _only(item, field, "type", "role", "id", "status", "content", "phase")
            if item.get("role") != "assistant" or seen_message:
                _fail(field, "only a single assistant message is supported")
            if item.get("phase") is not None:
                _fail(f"{field}.phase", "Chat cannot preserve assistant phases")
            seen_message = True
            content = _text(_expect(item.get("content"), list, f"{field}.content"), f"{field}.content", ("output_text",))
        else:
            _fail(field, "only text output and ordinary function calls are supported")
    if not seen_message and not calls and status == "completed":
        _fail("output", "expected text output or function calls")
    message = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = calls
    return {
        "id": response_id, "object": "chat.completion", "created": _timestamp(payload, "created_at"), "model": model,
        "choices": [{
            "index": 0, "message": message, "logprobs": None,
            "finish_reason": "length" if status == "incomplete" else ("tool_calls" if calls else "stop"),
        }],
        "usage": _usage(payload.get("usage"), False),
    }


def convert_response(payload: dict, source: str, target: str, model: str) -> dict:
    """Convert a successful buffered response and keep response and call IDs distinct."""
    from_chat = _direction(source, target, model)
    payload = _object(payload, "response")
    if payload.get("error") is not None:
        _fail("error", "expected a successful response")
    response_id = _string(payload.get("id"), "id", nonempty=True)
    return _chat_response(payload, model, response_id) if from_chat else _responses_response(payload, model, response_id)


__all__ = ["UnsupportedProtocolFeature", "convert_request", "convert_response"]
