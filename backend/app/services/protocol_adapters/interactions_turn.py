"""Google Gen AI 3.6.1 Interactions wire coding for stateless typed turns."""

from __future__ import annotations

import time
from copy import deepcopy
from typing import Any

from .gemini_chat import _json, _tool_schema
from .interactions_chat import _check_enforced_schema, _result_to_interactions, created_to_chat, created_to_interactions
from .messages_chat import _expect, _fail, _number, _object, _string
from .turn import Finish, Text, Tool, ToolCall, ToolChoice, ToolResult, Turn, TurnReply, TurnRequest, Usage, validate_history, validate_reply


def usage_from_interactions(value: Any) -> Usage:
    usage = _object(value, "usage")

    def count(key: str) -> int:
        return _number(usage.get(key, 0), f"usage.{key}")

    base_input = count("total_input_tokens")
    input_tokens = base_input + count("total_tool_use_tokens")
    thoughts = count("total_thought_tokens")
    output_tokens = count("total_output_tokens") + thoughts
    if _number(usage.get("total_tokens"), "usage.total_tokens") != input_tokens + output_tokens:
        _fail("usage.total_tokens", "does not match input and output token counts")
    cached = count("total_cached_tokens") if "total_cached_tokens" in usage else None
    if cached is not None and cached > base_input:
        _fail("usage.total_cached_tokens", "cannot exceed the base input token count")
    return Usage(input_tokens, output_tokens, cached, reasoning_tokens=thoughts if "total_thought_tokens" in usage else None)


def usage_to_interactions(usage: Usage) -> dict:
    result = {
        "total_input_tokens": usage.input_tokens,
        "total_output_tokens": usage.output_tokens - (usage.reasoning_tokens or 0),
        "total_tokens": usage.input_tokens + usage.output_tokens,
    }
    if usage.cached_tokens is not None:
        result["total_cached_tokens"] = usage.cached_tokens
    if usage.reasoning_tokens is not None:
        result["total_thought_tokens"] = usage.reasoning_tokens
    return result


def finish_from_interactions(status: Any, has_calls: bool) -> Finish:
    if status == "completed" and not has_calls:
        return Finish.STOP
    if status == "requires_action" and has_calls:
        return Finish.TOOL_CALLS
    _fail("status", "unsupported interaction status or inconsistent function-call output")


def finish_to_interactions(finish: Finish) -> str:
    if finish == Finish.STOP:
        return "completed"
    if finish == Finish.TOOL_CALLS:
        return "requires_action"
    _fail("stop_reason", "Interactions has no equivalent token-limit completion status")


def _native_text(value: Any, field: str) -> Text:
    block = _object(value, field)
    if block.get("type") != "text":
        _fail(field, "only text content blocks are supported")
    _object(block, field, "type", "text", "annotations")
    if block.get("annotations") not in (None, []):
        _fail(f"{field}.annotations", "cannot preserve Interactions citations")
    return Text(_string(block.get("text"), f"{field}.text"))


def _native_content(value: Any, field: str) -> tuple[Text, ...]:
    return tuple(_native_text(block, f"{field}[{i}]") for i, block in enumerate(_expect(value, list, field)))


def _render_text(block: Text) -> dict:
    return {"type": "text", "text": block.text}


def _native_call(value: dict, field: str) -> ToolCall:
    _object(value, field, "type", "id", "name", "arguments")
    arguments = _object(value.get("arguments"), f"{field}.arguments")
    _json(arguments, f"{field}.arguments")
    return ToolCall(
        _string(value.get("id"), f"{field}.id", nonempty=True),
        _string(value.get("name"), f"{field}.name", nonempty=True), deepcopy(arguments),
    )


def _render_call(block: ToolCall) -> dict:
    return {"type": "function_call", "id": block.call_id, "name": block.name, "arguments": block.arguments}


def _result_text(value: Any, field: str) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return _json(value, field)
    return "".join(block.text for block in _native_content(value, field))


def _native_output(step: dict, field: str) -> tuple[Text, ...]:
    _object(step, field, "type", "content", "error")
    if step.get("error") is not None:
        _fail(f"{field}.error", "expected successful model output")
    return _native_content(step.get("content", []), f"{field}.content")


def _steps_to_turns(steps: list, field: str) -> tuple[Turn, ...]:
    groups = []
    call_names: dict[str, str] = {}

    def group(role: str, *blocks: Text | ToolCall | ToolResult) -> None:
        if groups and role == groups[-1][0]:
            groups[-1][1].extend(blocks)
        else:
            groups.append((role, list(blocks)))

    for i, value in enumerate(steps):
        path = f"{field}[{i}]"
        step = _object(value, path)
        kind = step.get("type")
        if kind == "user_input":
            _object(step, path, "type", "content")
            blocks = _native_content(step.get("content", []), f"{path}.content")
            group("user", *(blocks or (Text(""),)))
        elif kind == "model_output":
            blocks = _native_output(step, path)
            group("assistant", *(blocks or (Text(""),)))
        elif kind == "function_call":
            call = _native_call(step, path)
            if call.call_id in call_names:
                _fail(f"{path}.id", "duplicate tool call ID")
            call_names[call.call_id] = call.name
            group("assistant", call)
        elif kind == "function_result":
            _object(step, path, "type", "call_id", "result", "name", "is_error")
            if step.get("is_error") is not None and _expect(step["is_error"], bool, f"{path}.is_error"):
                _fail(f"{path}.is_error", "cannot preserve the structured tool error flag")
            call_id = _string(step.get("call_id"), f"{path}.call_id", nonempty=True)
            if call_id not in call_names:
                _fail(f"{path}.call_id", "orphan tool result")
            if step.get("name") is not None and step["name"] != call_names[call_id]:
                _fail(f"{path}.name", "does not match the corresponding function call")
            group("user", ToolResult(call_id, _result_text(step.get("result"), f"{path}.result")))
        else:
            _fail(path, "only inline text and ordinary function steps are supported")
    turns = tuple(Turn(role, tuple(blocks)) for role, blocks in groups)
    validate_history(turns)
    return turns


def _input_to_turns(value: Any) -> tuple[Turn, ...]:
    if isinstance(value, str):
        return (Turn("user", (Text(value),)),)
    if isinstance(value, dict):
        return (Turn("user", (_native_text(value, "input"),)),)
    steps = _expect(value, list, "input")
    if steps and all(isinstance(step, dict) and step.get("type") == "text" for step in steps):
        return (Turn("user", _native_content(steps, "input")),)
    return _steps_to_turns(steps, "input")


def _turns_to_steps(turns: tuple[Turn, ...]) -> list[dict]:
    validate_history(turns)
    steps = []
    call_names: dict[str, str] = {}
    for turn in turns:
        content_type = "user_input" if turn.role == "user" else "model_output"
        content: list[dict] = []
        for block in turn.blocks:
            if isinstance(block, Text):
                content.append(_render_text(block))
                continue
            if content:
                steps.append({"type": content_type, "content": content})
                content = []
            if isinstance(block, ToolCall):
                call_names[block.call_id] = block.name
                steps.append(_render_call(block))
            else:
                steps.append({
                    "type": "function_result", "call_id": block.call_id, "name": call_names[block.call_id],
                    "result": _result_to_interactions(block.text, "tool_result.content"),
                })
        if content:
            steps.append({"type": content_type, "content": content})
    return steps


_REQUEST_FIELDS = (
    "model", "input", "stream", "store", "tools", "system_instruction", "generation_config", "background",
    "response_mime_type", "response_modalities", "previous_interaction_id", "continuation_token",
)
_CONFIG_FIELDS = ("temperature", "top_p", "max_output_tokens", "stop_sequences", "tool_choice")


def _optional(value: dict, key: str, kind: type, field: str) -> Any:
    return _expect(value[key], kind, f"{field}.{key}") if value.get(key) is not None else None


def _signal(value: dict, key: str) -> int | float | None:
    signal = value.get(key)
    if signal is not None and (type(signal) not in (int, float) or not 0 <= signal <= 1):
        _fail(f"generation_config.{key}", "the supported shared sampler range is 0–1")
    return signal


def read_stop_sequences(value: Any, field: str) -> tuple[str, ...]:
    if value is None:
        return ()
    return tuple(_string(part, field, nonempty=True) for part in _expect(value, list, field))


def _tool_choice(value: Any) -> ToolChoice | None:
    if value is None:
        return None
    field = "generation_config.tool_choice"
    if isinstance(value, str):
        if value in ("auto", "none", "any"):
            return ToolChoice("required" if value == "any" else value)
        _fail(field, "unsupported tool selection mode")
    value = _object(value, field, "allowed_tools")
    field += ".allowed_tools"
    allowed = _object(value.get("allowed_tools"), field, "mode", "tools")
    mode = _string(allowed.get("mode", "auto"), f"{field}.mode")
    names = _expect(allowed.get("tools", []), list, f"{field}.tools")
    if not names:
        return _tool_choice(mode)
    if mode != "any" or len(names) != 1:
        _fail(field, "only one forced named tool has equivalent selection")
    return ToolChoice("named", _string(names[0], f"{field}.tools[0]", nonempty=True))


def _tools(value: Any) -> tuple[Tool, ...] | None:
    if value is None:
        return None
    names: set[str] = set()
    tools = []
    for i, raw in enumerate(_expect(value, list, "tools")):
        field = f"tools[{i}]"
        tool = _object(raw, field)
        if tool.get("type") != "function":
            _fail(field, "only ordinary function tools are supported")
        _object(tool, field, "type", "name", "description", "parameters", "defer_loading", "short_description")
        if _optional(tool, "defer_loading", bool, field) or tool.get("short_description") is not None:
            _fail(field, "deferred tools are unsupported")
        name = _string(tool.get("name"), f"{field}.name", nonempty=True)
        if name in names:
            _fail(f"{field}.name", "duplicate tool name")
        names.add(name)
        parameters = {"type": "object", "properties": {}} if tool.get("parameters") is None else _tool_schema(tool["parameters"], f"{field}.parameters")
        _check_enforced_schema(parameters, f"{field}.parameters")
        tools.append(Tool(name, parameters, _optional(tool, "description", str, field)))
    return tuple(tools)


def decode_interactions_request(payload: dict) -> TurnRequest:
    payload = _object(payload, "request", *_REQUEST_FIELDS)
    for key in ("background", "store"):
        if _optional(payload, key, bool, "request"):
            _fail(key, "enabled state is unsupported by the stateless bridge")
    for key in ("previous_interaction_id", "continuation_token"):
        if payload.get(key) is not None:
            _fail(key, "server-side continuation is unsupported; supply complete inline history")
    if payload.get("response_mime_type") not in (None, "text/plain") or payload.get("response_modalities") not in (None, [], ["text"]):
        _fail("response", "only plain text output is supported")
    config = payload.get("generation_config")
    config = _object(config, "generation_config", *_CONFIG_FIELDS) if config is not None else {}
    maximum = _number(config["max_output_tokens"], "generation_config.max_output_tokens", 1) if config.get("max_output_tokens") is not None else None
    instruction = _optional(payload, "system_instruction", str, "request")
    return TurnRequest(
        turns=_input_to_turns(payload.get("input")), instructions=(Text(instruction),) if instruction is not None else (),
        tools=_tools(payload.get("tools")), tool_choice=_tool_choice(config.get("tool_choice")), max_tokens=maximum,
        temperature=_signal(config, "temperature"), top_p=_signal(config, "top_p"), stream=_optional(payload, "stream", bool, "request"),
        stop_sequences=read_stop_sequences(config.get("stop_sequences"), "generation_config.stop_sequences"),
    )


def encode_interactions_request(request: TurnRequest, model: str) -> dict:
    result = {"model": model, "store": False, "input": _turns_to_steps(request.turns)}
    if request.instructions:
        result["system_instruction"] = "\n\n".join(block.text for block in request.instructions)
    if request.stream is not None:
        result["stream"] = request.stream
    if request.tools is not None:
        declarations = []
        for i, tool in enumerate(request.tools):
            path = f"tools[{i}]"
            if tool.strict:
                _fail(f"{path}.strict", "Interactions has no equivalent strict tool constraint")
            schema = _tool_schema(tool.parameters, f"{path}.parameters")
            _check_enforced_schema(schema, f"{path}.parameters")
            declaration = {"type": "function", "name": tool.name, "parameters": schema}
            if tool.description is not None:
                declaration["description"] = tool.description
            declarations.append(declaration)
        result["tools"] = declarations
    choice = request.tool_choice
    if request.parallel_tool_calls is False and (choice is None or choice.mode != "none"):
        _fail("tool_choice.disable_parallel_tool_use", "Interactions cannot enforce disabling parallel tool calls")
    config = {}
    for key, value in (("max_output_tokens", request.max_tokens), ("temperature", request.temperature), ("top_p", request.top_p)):
        if value is not None:
            config[key] = value
    if request.stop_sequences:
        config["stop_sequences"] = list(request.stop_sequences)
    if choice is not None:
        if choice.mode == "named":
            config["tool_choice"] = {"allowed_tools": {"mode": "any", "tools": [choice.name]}}
        else:
            config["tool_choice"] = "any" if choice.mode == "required" else choice.mode
    if config:
        result["generation_config"] = config
    return result


def decode_interactions_reply(payload: dict) -> TurnReply:
    for key in (
        "agent", "agent_config", "environment", "environment_id", "cached_content", "continuation_token",
        "previous_interaction_id", "webhook_config", "response_format", "output_audio", "output_image", "output_video", "outputs",
    ):
        if payload.get(key) is not None:
            _fail(key, "not supported by the stateless text and function bridge")
    for key in ("errors", "continuation_ids"):
        if payload.get(key) not in ([], None):
            _fail(key, "expected a successful stateless interaction")
    steps = [_object(raw, f"steps[{i}]") for i, raw in enumerate(_expect(payload.get("steps"), list, "steps"))]
    # The SDK permits an echoed inline history prefix. Validate it, then
    # expose only new output after the latest user input or tool result.
    boundary = max((i + 1 for i, step in enumerate(steps) if step.get("type") in ("user_input", "function_result")), default=0)
    previous_ids: set[str] = set()
    if boundary:
        history = _steps_to_turns(steps[:boundary], "steps")
        previous_ids = {block.call_id for turn in history for block in turn.blocks if isinstance(block, ToolCall)}
    if boundary == len(steps):
        _fail("steps", "expected model output or function calls")
    blocks: list[Text | ToolCall] = []
    has_calls = False
    for i, step in enumerate(steps[boundary:], boundary):
        field = f"steps[{i}]"
        kind = step.get("type")
        if kind == "model_output":
            blocks.extend(_native_output(step, field))
        elif kind == "function_call":
            call = _native_call(step, field)
            if call.call_id in previous_ids:
                _fail(field, "duplicate tool call ID")
            has_calls = True
            blocks.append(call)
        else:
            _fail(field, "unsupported output step")
    finish = finish_from_interactions(payload.get("status"), has_calls)
    reply = TurnReply(
        _string(payload.get("id"), "id", nonempty=True), tuple(blocks), finish,
        usage_from_interactions(payload.get("usage")), created_to_chat(payload.get("created")),
    )
    validate_reply(reply.blocks, reply.finish)
    return reply


def encode_interactions_reply(reply: TurnReply, model: str) -> dict:
    validate_reply(reply.blocks, reply.finish)
    status = finish_to_interactions(reply.finish)
    steps, text = [], []
    for block in reply.blocks:
        if isinstance(block, Text):
            text.append(_render_text(block))
        else:
            if text:
                steps.append({"type": "model_output", "content": text})
                text = []
            steps.append(_render_call(block))
    if text or not steps:
        steps.append({"type": "model_output", "content": text})
    created = created_to_interactions(reply.created_at if reply.created_at is not None else int(time.time()))
    return {
        "id": reply.response_id, "model": model, "status": status, "created": created, "updated": created,
        "steps": steps, "usage": usage_to_interactions(reply.usage),
    }


__all__ = [
    "decode_interactions_request", "encode_interactions_request", "decode_interactions_reply", "encode_interactions_reply",
    "finish_from_interactions", "finish_to_interactions", "usage_from_interactions", "usage_to_interactions", "read_stop_sequences",
]
