"""Stateless Google Gen AI Interactions and Chat Completions codecs."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from .gemini_chat import _bounded, _chat_text, _json, _load_argument, _tool_schema
from .messages_chat import UnsupportedProtocolFeature, _expect, _fail, _number, _object, _string


def usage_to_chat(value: Any) -> dict:
    """Translate Interactions token categories to Chat counts and details."""
    usage = _object(value, "usage")

    def count(key: str) -> int:
        return _number(usage.get(key, 0), f"usage.{key}")

    input_tokens = count("total_input_tokens")
    tool_tokens = count("total_tool_use_tokens")
    output_tokens = count("total_output_tokens")
    thought_tokens = count("total_thought_tokens")
    total = count("total_tokens")
    if total != input_tokens + output_tokens + tool_tokens + thought_tokens:
        _fail("usage.total_tokens", "does not match the sum of input and output token counts")
    result = {"prompt_tokens": input_tokens + tool_tokens, "completion_tokens": output_tokens + thought_tokens, "total_tokens": total}
    if "total_cached_tokens" in usage:
        cached = count("total_cached_tokens")
        if cached > input_tokens:
            _fail("usage.total_cached_tokens", "cannot exceed input token count")
        result["prompt_tokens_details"] = {"cached_tokens": cached}
    if "total_thought_tokens" in usage:
        result["completion_tokens_details"] = {"reasoning_tokens": thought_tokens}
    return result


def usage_to_interactions(value: Any) -> dict:
    """Translate Chat tokens, separating reasoning from visible output tokens."""
    usage = _object(value, "usage")
    prompt = _number(usage.get("prompt_tokens"), "usage.prompt_tokens")
    completion = _number(usage.get("completion_tokens"), "usage.completion_tokens")
    total = _number(usage.get("total_tokens"), "usage.total_tokens")
    if total != prompt + completion:
        _fail("usage.total_tokens", "does not match the sum of input and output token counts")
    result = {"total_input_tokens": prompt, "total_output_tokens": completion, "total_tokens": total}
    for key, detail, target, limit in (
        ("prompt_tokens_details", "cached_tokens", "total_cached_tokens", prompt),
        ("completion_tokens_details", "reasoning_tokens", "total_thought_tokens", completion),
    ):
        if usage.get(key) is not None:
            metadata = _object(usage[key], f"usage.{key}")
            if metadata.get(detail) is not None:
                count = _number(metadata[detail], f"usage.{key}.{detail}")
                if count > limit:
                    _fail(f"usage.{key}.{detail}", "cannot exceed corresponding token count")
                result[target] = count
    result["total_output_tokens"] -= result.get("total_thought_tokens", 0)
    return result


def created_to_chat(value: Any) -> int:
    """Parse the timezone-aware ISO creation time used by Interactions."""
    value = _string(value, "created", nonempty=True)
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp.timestamp() < 0:
            _fail("created", "expected a nonnegative timezone-aware ISO date-time")
        return int(stamp.timestamp())
    except (OverflowError, OSError, ValueError):
        _fail("created", "expected a nonnegative timezone-aware ISO date-time")


def created_to_interactions(value: Any) -> str:
    """Format the integer Chat creation time in the Interactions wire format."""
    stamp = _number(value, "created")
    try:
        return datetime.fromtimestamp(stamp, timezone.utc).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        _fail("created", "timestamp is outside the Interactions date range")


def finish_to_chat(status: Any, has_calls: bool) -> str:
    """Translate only terminal statuses with a matching, unambiguous output."""
    if status == "completed" and not has_calls:
        return "stop"
    if status == "requires_action" and has_calls:
        return "tool_calls"
    _fail("status", "unsupported interaction status or inconsistent function-call output")


def finish_to_interactions(reason: Any, has_calls: bool) -> str:
    if reason == "stop" and not has_calls:
        return "completed"
    # A forced named function can end with Chat's `stop`; complete calls
    # still require a result before an Interaction can continue.
    if reason in ("tool_calls", "stop") and has_calls:
        return "requires_action"
    _fail("finish_reason", "unsupported Chat completion reason or inconsistent function-call output")


def _text_block(value: Any, field: str) -> str:
    part = _object(value, field)
    if part.get("type") != "text":
        _fail(field, "only text content blocks are supported")
    _object(part, field, "type", "text", "annotations")
    if part.get("annotations") not in (None, []):
        _fail(f"{field}.annotations", "Chat cannot preserve Interactions citations")
    return _string(part.get("text"), f"{field}.text")


def _step_text(value: Any, field: str) -> str:
    return "".join(_text_block(part, f"{field}[{i}]") for i, part in enumerate(_expect(value, list, field)))


def _output_text(step: dict, field: str) -> str:
    _object(step, field, "type", "content", "error")
    if step.get("error") is not None:
        _fail(f"{field}.error", "expected successful model output")
    return _step_text(step.get("content", []), f"{field}.content")


def _chat_content(value: Any, field: str) -> list[dict]:
    return [{"type": "text", **part} for part in _chat_text(value, field)]


def _chat_call(value: Any, field: str) -> dict:
    call = _object(value, field, "id", "type", "function")
    if call.get("type") != "function":
        _fail(field, "only ordinary function calls are supported")
    function = _object(call.get("function"), f"{field}.function", "name", "arguments")
    return {
        "type": "function_call",
        "id": _string(call.get("id"), f"{field}.id", nonempty=True),
        "name": _string(function.get("name"), f"{field}.function.name", nonempty=True),
        "arguments": _load_argument(function.get("arguments"), f"{field}.function.arguments"),
    }


def _interaction_call(step: dict, field: str) -> dict:
    _object(step, field, "type", "id", "name", "arguments")
    return {
        "type": "function",
        "id": _string(step.get("id"), f"{field}.id", nonempty=True),
        "function": {
            "name": _string(step.get("name"), f"{field}.name", nonempty=True),
            "arguments": _json(step.get("arguments"), f"{field}.arguments"),
        },
    }


def _result_to_interactions(text: str, field: str) -> str | dict:
    try:
        result = json.loads(text)
        if isinstance(result, dict):
            _json(result, field)
            return result
    except (ValueError, RecursionError):
        pass
    return text


def _result_to_chat(value: Any, field: str) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return _json(value, field)
    return _step_text(value, field)


class _History:
    def __init__(self) -> None:
        self.pending: dict[str, str] = {}
        self.ids: set[str] = set()

    def add(self, call_id: str, name: str, field: str) -> None:
        if call_id in self.ids:
            _fail(field, "duplicate tool call ID")
        self.ids.add(call_id)
        self.pending[call_id] = name

    def close(self, call_id: str, field: str) -> str:
        if call_id not in self.pending:
            _fail(field, "orphan or duplicate tool result")
        return self.pending.pop(call_id)

    def boundary(self, field: str) -> None:
        if self.pending:
            _fail(field, "unanswered tool calls; supply the full correlated tool history")


def _chat_history(value: Any) -> dict:
    messages = _expect(value, list, "messages")
    history = _History()
    steps, instructions = [], []
    instruction_role = None
    for i, raw in enumerate(messages):
        field = f"messages[{i}]"
        message = _object(raw, field)
        role = message.get("role")
        if role == "tool":
            _object(message, field, "role", "tool_call_id", "content")
            call_id = _string(message.get("tool_call_id"), f"{field}.tool_call_id", nonempty=True)
            name = history.close(call_id, field)
            text = "".join(part["text"] for part in _chat_content(message.get("content"), f"{field}.content"))
            steps.append({"type": "function_result", "call_id": call_id, "name": name, "result": _result_to_interactions(text, f"{field}.content")})
            continue
        history.boundary(field)
        if role not in ("user", "assistant", "system", "developer"):
            _fail(f"{field}.role", "unsupported Chat role")
        allowed = ("role", "content", "tool_calls") if role == "assistant" else ("role", "content")
        _object(message, field, *allowed)
        content = message.get("content")
        if role in ("system", "developer"):
            if steps or instruction_role not in (None, role):
                _fail(field, "system/developer instructions cannot be interleaved or mixed")
            instruction_role = role
            instructions.extend(part["text"] for part in _chat_content(content, f"{field}.content"))
            continue
        if content is not None:
            steps.append({"type": "user_input" if role == "user" else "model_output", "content": _chat_content(content, f"{field}.content")})
        elif role != "assistant" or not message.get("tool_calls"):
            _fail(f"{field}.content", "expected text or assistant function calls")
        if message.get("tool_calls") is not None:
            for j, raw_call in enumerate(_expect(message["tool_calls"], list, f"{field}.tool_calls")):
                path = f"{field}.tool_calls[{j}]"
                call = _chat_call(raw_call, path)
                history.add(call["id"], call["name"], path)
                steps.append(call)
    history.boundary("messages")
    if not steps:
        _fail("messages", "expected nonempty history")
    output = {"input": steps}
    if instructions:
        output["system_instruction"] = "\n\n".join(instructions)
    return output


def _steps_to_chat(entries: list, field: str) -> list[dict]:
    messages = []
    history = _History()
    for i, raw in enumerate(entries):
        path = f"{field}[{i}]"
        step = _object(raw, path)
        kind = step.get("type")
        if kind == "user_input":
            history.boundary(path)
            _object(step, path, "type", "content")
            messages.append({"role": "user", "content": _step_text(step.get("content", []), f"{path}.content")})
        elif kind == "model_output":
            text = _output_text(step, path)
            if history.pending:
                if messages[-1]["role"] != "assistant":
                    _fail(path, "model text cannot interrupt function results")
                messages[-1]["content"] = (messages[-1]["content"] or "") + text
            else:
                messages.append({"role": "assistant", "content": text})
        elif kind == "function_call":
            if not messages or messages[-1]["role"] != "assistant":
                history.boundary(path)
                messages.append({"role": "assistant", "content": None})
            call = _interaction_call(step, path)
            history.add(call["id"], call["function"]["name"], path)
            messages[-1].setdefault("tool_calls", []).append(call)
        elif kind == "function_result":
            _object(step, path, "type", "call_id", "name", "result", "is_error")
            call_id = _string(step.get("call_id"), f"{path}.call_id", nonempty=True)
            name = history.close(call_id, path)
            if step.get("name") is not None and step["name"] != name:
                _fail(f"{path}.name", "does not match the corresponding function call")
            if step.get("is_error") is not None and _expect(step["is_error"], bool, f"{path}.is_error"):
                _fail(f"{path}.is_error", "Chat cannot preserve the structured tool error flag")
            messages.append({
                "role": "tool", "tool_call_id": call_id,
                "content": _result_to_chat(step.get("result"), f"{path}.result"),
            })
        else:
            _fail(path, "only user_input, model_output and ordinary function steps are supported")
    history.boundary(field)
    return messages


def _interaction_history(value: Any, instructions: Any) -> list[dict]:
    messages = []
    if instructions is not None:
        messages.append({"role": "system", "content": _string(instructions, "system_instruction")})
    if isinstance(value, str):
        return [*messages, {"role": "user", "content": value}]
    if isinstance(value, dict):
        return [*messages, {"role": "user", "content": _text_block(value, "input")}]
    entries = _expect(value, list, "input")
    if not entries:
        _fail("input", "expected nonempty stateless input")
    if all(isinstance(entry, dict) and entry.get("type") == "text" for entry in entries):
        return [*messages, {"role": "user", "content": _step_text(entries, "input")}]
    return [*messages, *_steps_to_chat(entries, "input")]


def response_steps(value: Any) -> list[dict]:
    """Validate a terminal steps list and return only this turn's output steps."""
    steps = [_object(step, f"steps[{i}]") for i, step in enumerate(_expect(value, list, "steps"))]
    boundary = 0
    for i, step in enumerate(steps):
        if step.get("type") in ("user_input", "function_result"):
            boundary = i + 1
    seen: set[str] = set()
    if boundary:
        _steps_to_chat(steps[:boundary], "steps")
        seen.update(step["id"] for step in steps[:boundary] if step["type"] == "function_call")
    output = steps[boundary:]
    if not output:
        _fail("steps", "expected model output or function calls")
    for i, step in enumerate(output, boundary):
        if step.get("type") == "model_output":
            _output_text(step, f"steps[{i}]")
        elif step.get("type") == "function_call":
            call_id = _interaction_call(step, f"steps[{i}]")["id"]
            if call_id in seen:
                _fail(f"steps[{i}]", "duplicate tool call ID")
            seen.add(call_id)
        else:
            _fail(f"steps[{i}]", "unsupported output step")
    return output


_CHAT_REQUEST = (
    "model", "messages", "stream", "stream_options", "store", "tools", "tool_choice", "parallel_tool_calls",
    "n", "max_tokens", "max_completion_tokens", "temperature", "top_p", "seed", "stop",
)
_INTERACTION_REQUEST = (
    "model", "input", "stream", "store", "tools", "system_instruction", "generation_config", "background",
    "response_mime_type", "response_modalities", "previous_interaction_id", "continuation_token",
)
_CONFIG = ("temperature", "top_p", "seed", "max_output_tokens", "stop_sequences", "tool_choice")


def _direction(source: str, target: str, model: str) -> bool:
    if (source, target) not in (("chat", "interactions"), ("interactions", "chat")):
        _fail("protocol", "expected distinct chat and interactions protocols")
    _string(model, "model", nonempty=True)
    return source == "chat"


def _choice(value: Any, from_chat: bool) -> str | dict:
    field = "tool_choice" if from_chat else "generation_config.tool_choice"
    if isinstance(value, str):
        if value in ("auto", "none"):
            return value
        if value == ("required" if from_chat else "any"):
            return "any" if from_chat else "required"
        _fail(field, "unsupported tool choice")
    value = _object(value, field)
    if from_chat:
        _object(value, field, "type", "function")
        if value.get("type") != "function":
            _fail(field, "only ordinary function tools can be selected")
        function = _object(value.get("function"), f"{field}.function", "name")
        name = _string(function.get("name"), f"{field}.function.name", nonempty=True)
        return {"allowed_tools": {"mode": "any", "tools": [name]}}
    _object(value, field, "allowed_tools")
    field += ".allowed_tools"
    allowed = _object(value.get("allowed_tools"), field, "mode", "tools")
    names = _expect(allowed.get("tools", []), list, f"{field}.tools")
    mode = _string(allowed.get("mode", "auto"), f"{field}.mode")
    if not names:
        return _choice(mode, False)
    if mode != "any" or len(names) != 1:
        _fail(field, "only one forced named tool has an equivalent Chat choice")
    return {"type": "function", "function": {"name": _string(names[0], f"{field}.tools[0]", nonempty=True)}}


def _check_enforced_schema(schema: dict, field: str) -> None:
    ignored = {"minLength", "maxLength", "minProperties", "maxProperties", "uniqueItems", "contains", "minContains", "maxContains"}
    if schema.keys() & ignored:
        _fail(field, "Interactions does not enforce one or more schema constraints")
    for child in schema.get("properties", {}).values():
        _check_enforced_schema(child, field)
    for child in schema.get("anyOf", []):
        _check_enforced_schema(child, field)
    for key in ("items", "additionalProperties"):
        if isinstance(schema.get(key), dict):
            _check_enforced_schema(schema[key], field)


def _tools(value: Any, from_chat: bool) -> list[dict]:
    result = []
    seen: set[str] = set()
    for i, raw in enumerate(_expect(value, list, "tools")):
        field = f"tools[{i}]"
        tool = _object(raw, field)
        if tool.get("type") != "function":
            _fail(field, "only ordinary function tools are supported")
        if from_chat:
            _object(tool, field, "type", "function")
            field += ".function"
            tool = _object(tool.get("function"), field, "name", "description", "parameters", "strict")
            if tool.get("strict") is not None and _expect(tool["strict"], bool, f"{field}.strict"):
                _fail(f"{field}.strict", "Interactions does not provide equivalent strict tool enforcement")
        else:
            _object(tool, field, "type", "name", "description", "parameters", "defer_loading", "short_description")
            if tool.get("short_description") is not None or (tool.get("defer_loading") is not None and _expect(tool["defer_loading"], bool, f"{field}.defer_loading")):
                _fail(field, "deferred tools are not supported")
        name = _string(tool.get("name"), f"{field}.name", nonempty=True)
        if name in seen:
            _fail(f"{field}.name", "duplicate tool name")
        seen.add(name)
        output = {"name": name}
        if tool.get("description") is not None:
            output["description"] = _string(tool["description"], f"{field}.description")
        if tool.get("parameters") is not None:
            parameter_field = f"{field}.parameters"
            output["parameters"] = _tool_schema(tool["parameters"], parameter_field)
            _check_enforced_schema(output["parameters"], parameter_field)
        result.append({"type": "function", **output} if from_chat else {"type": "function", "function": output})
    return result


def _config(value: dict, from_chat: bool) -> dict:
    result = {}
    for key, maximum in (("temperature", 2), ("top_p", 1)):
        if value.get(key) is not None:
            result[key] = _bounded(value[key], 0, maximum, key)
    if value.get("seed") is not None:
        result["seed"] = _bounded(_expect(value["seed"], int, "seed"), -(2**31), 2**31 - 1, "seed")
    keys = ("max_tokens", "max_completion_tokens") if from_chat else ("max_output_tokens",)
    keys = [key for key in keys if value.get(key) is not None]
    if len(keys) > 1:
        _fail("max_completion_tokens", "supply only one completion token limit")
    if keys:
        result["max_output_tokens" if from_chat else "max_completion_tokens"] = _number(value[keys[0]], keys[0], 1)
    key, target = ("stop", "stop_sequences") if from_chat else ("stop_sequences", "stop")
    stop = value.get(key)
    if stop is not None:
        stops = [stop] if from_chat and isinstance(stop, str) else _expect(stop, list, key)
        if len(stops) > 4:
            _fail(key, "the Chat-compatible limit is four stop sequences")
        if stops:
            result[target] = [_string(part, key, nonempty=True) for part in stops]
    if value.get("tool_choice") is not None:
        result["tool_choice"] = _choice(value["tool_choice"], from_chat)
    return result


def _false_only(payload: dict, field: str) -> None:
    if payload.get(field) is not None and _expect(payload[field], bool, field):
        _fail(field, "not supported by the stateless bridge")


def convert_request(payload: dict, source: str, target: str, model: str) -> dict:
    """Translate a stateless inline request without using server-side history."""
    from_chat = _direction(source, target, model)
    payload = _object(payload, "request", *(_CHAT_REQUEST if from_chat else _INTERACTION_REQUEST))
    _false_only(payload, "store")
    result = {"model": model, "store": False}
    if payload.get("stream") is not None:
        result["stream"] = _expect(payload["stream"], bool, "stream")
    if payload.get("tools") is not None:
        result["tools"] = _tools(payload["tools"], from_chat)
    if from_chat:
        if payload.get("n") is not None and _number(payload["n"], "n", 1) != 1:
            _fail("n", "only one completion is supported")
        if payload.get("parallel_tool_calls") is not None and not _expect(payload["parallel_tool_calls"], bool, "parallel_tool_calls"):
            _fail("parallel_tool_calls", "Interactions cannot enforce disabling parallel calls")
        if payload.get("stream_options") is not None:
            options = _object(payload["stream_options"], "stream_options", "include_usage")
            if "include_usage" in options:
                _expect(options["include_usage"], bool, "stream_options.include_usage")
            if not result.get("stream"):
                _fail("stream_options", "requires stream=true")
        result.update(_chat_history(payload.get("messages")))
        config = _config(payload, True)
        if config:
            result["generation_config"] = config
        return result
    _false_only(payload, "background")
    for field in ("previous_interaction_id", "continuation_token"):
        if payload.get(field) is not None:
            _fail(field, "server-side continuation is unsupported; supply complete inline history")
    if payload.get("response_mime_type") not in (None, "text/plain") or payload.get("response_modalities") not in (None, [], ["text"]):
        _fail("response", "only plain text output is supported")
    if payload.get("generation_config") is not None:
        result.update(_config(_object(payload["generation_config"], "generation_config", *_CONFIG), False))
    result["messages"] = _interaction_history(payload.get("input"), payload.get("system_instruction"))
    if result.get("stream"):
        result["stream_options"] = {"include_usage": True}
    return result


def _response_to_interactions(payload: dict, model: str) -> dict:
    if payload.get("object") not in (None, "chat.completion"):
        _fail("object", "expected a buffered Chat completion")
    choices = _expect(payload.get("choices"), list, "choices")
    if len(choices) != 1:
        _fail("choices", "expected exactly one completion")
    choice = _object(choices[0], "choices[0]", "index", "message", "finish_reason", "logprobs")
    if "index" in choice and _number(choice["index"], "choices[0].index") != 0:
        _fail("choices[0].index", "expected index zero for a single completion")
    if choice.get("logprobs") is not None:
        _fail("choices[0].logprobs", "Interactions cannot preserve Chat log probabilities")
    field = "choices[0].message"
    message = _object(choice.get("message"), field)
    significant = {key: value for key, value in message.items() if value is not None and (key != "annotations" or value != [])}
    _object(significant, field, "role", "content", "tool_calls")
    if message.get("role") != "assistant":
        _fail(f"{field}.role", "expected assistant output")
    calls = []
    seen: set[str] = set()
    if message.get("tool_calls") is not None:
        for i, value in enumerate(_expect(message["tool_calls"], list, f"{field}.tool_calls")):
            path = f"{field}.tool_calls[{i}]"
            call = _chat_call(value, path)
            if call["id"] in seen:
                _fail(path, "duplicate tool call ID")
            seen.add(call["id"])
            calls.append(call)
    status = finish_to_interactions(choice.get("finish_reason"), bool(calls))
    content = message.get("content")
    steps = []
    if content is not None or not calls:
        steps.append({"type": "model_output", "content": _chat_content(content if content is not None else "", f"{field}.content")})
    steps.extend(calls)
    created = created_to_interactions(payload.get("created"))
    result = {
        "id": _string(payload.get("id"), "id", nonempty=True), "model": model,
        "created": created, "updated": created, "status": status, "steps": steps,
    }
    if payload.get("usage") is not None:
        result["usage"] = usage_to_interactions(payload["usage"])
    return result


def _response_to_chat(payload: dict, model: str) -> dict:
    for key in ("agent", "agent_config", "environment", "environment_id", "cached_content", "continuation_token", "previous_interaction_id", "webhook_config", "response_format", "output_audio", "output_image", "output_video", "outputs"):
        if payload.get(key) is not None:
            _fail(key, "not supported by the stateless text and function bridge")
    for key in ("errors", "continuation_ids"):
        if payload.get(key) not in ([], None):
            _fail(key, "expected a successful stateless interaction")
    parts, calls = [], []
    for i, value in enumerate(response_steps(payload.get("steps"))):
        field = f"steps[{i}]"
        if value["type"] == "model_output":
            parts.append(_output_text(value, field))
        else:
            calls.append(_interaction_call(value, field))
    finish = finish_to_chat(payload.get("status"), bool(calls))
    message = {"role": "assistant", "content": "".join(parts) if parts or not calls else None}
    if calls:
        message["tool_calls"] = calls
    result = {
        "id": _string(payload.get("id"), "id", nonempty=True), "model": model,
        "object": "chat.completion", "created": created_to_chat(payload.get("created")),
        "choices": [{"index": 0, "message": message, "finish_reason": finish, "logprobs": None}],
    }
    if payload.get("usage") is not None:
        result["usage"] = usage_to_chat(payload["usage"])
    return result


def convert_response(payload: dict, source: str, target: str, model: str) -> dict:
    """Translate one successful buffered completion without storing it."""
    from_chat = _direction(source, target, model)
    payload = _object(payload, "response")
    if payload.get("error") is not None:
        _fail("error", "expected a successful buffered response")
    return _response_to_interactions(payload, model) if from_chat else _response_to_chat(payload, model)


__all__ = [
    "UnsupportedProtocolFeature", "convert_request", "convert_response", "created_to_chat", "created_to_interactions",
    "finish_to_chat", "finish_to_interactions", "response_steps", "usage_to_chat", "usage_to_interactions",
]
