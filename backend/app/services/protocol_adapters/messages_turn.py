"""Anthropic Messages JSON codec for the common typed turn model."""

from copy import deepcopy
from typing import Any

from .messages_chat import _expect, _fail, _number, _object, _string
from .turn import Finish, Text, ToolCall, ToolChoice, ToolResult, Turn, TurnReply, TurnRequest, Usage, validate_history
from .turn_codec import COMMON_REQUEST_FIELDS, _dump_object, _number_option, _optional, _optional_count, _tool_definitions, _tools

_DEFAULT_MAX_TOKENS = 4096
_MESSAGE_REQUEST = (*COMMON_REQUEST_FIELDS, "messages", "max_tokens", "system", "stop_sequences", "metadata")


def usage_from_message(value: Any) -> Usage:
    usage = _object(value, "usage")
    base = _number(usage.get("input_tokens"), "usage.input_tokens")
    output = _number(usage.get("output_tokens"), "usage.output_tokens")
    cached = _optional_count(usage, "cache_read_input_tokens")
    creation = _optional_count(usage, "cache_creation_input_tokens")
    return Usage(base + (cached or 0) + (creation or 0), output, cached, creation)


def usage_to_message(usage: Usage) -> dict:
    result = {
        "input_tokens": usage.input_tokens - (usage.cached_tokens or 0) - (usage.cache_creation_tokens or 0),
        "output_tokens": usage.output_tokens,
    }
    if usage.cached_tokens is not None:
        result["cache_read_input_tokens"] = usage.cached_tokens
    if usage.cache_creation_tokens is not None:
        result["cache_creation_input_tokens"] = usage.cache_creation_tokens
    return result


def decode_text(value: Any, field: str) -> tuple[Text, ...]:
    if isinstance(value, str):
        return (Text(value),)
    parts = []
    for i, raw in enumerate(_expect(value, list, field)):
        path = f"{field}[{i}]"
        block = _object(raw, path, "type", "text")
        if block.get("type") != "text":
            _fail(path, "only text blocks are supported here")
        parts.append(Text(_string(block.get("text"), f"{path}.text")))
    return tuple(parts)


def _message_call(block: dict, field: str) -> ToolCall:
    _object(block, field, "type", "id", "name", "input")
    value = _object(block.get("input"), f"{field}.input")
    _dump_object(value, f"{field}.input")
    return ToolCall(_string(block.get("id"), f"{field}.id", nonempty=True), _string(block.get("name"), f"{field}.name", nonempty=True), deepcopy(value))


def _message_history(value: Any) -> tuple[Turn, ...]:
    turns = []
    for i, raw in enumerate(_expect(value, list, "messages")):
        field = f"messages[{i}]"
        entry = _object(raw, field, "role", "content")
        role = entry.get("role")
        if role not in ("user", "assistant"):
            _fail(f"{field}.role", "only user and assistant roles are supported")
        raw_content = entry.get("content")
        if isinstance(raw_content, str):
            turns.append(Turn(role, (Text(raw_content),)))
            continue
        blocks = []
        for j, raw_block in enumerate(_expect(raw_content, list, f"{field}.content")):
            path = f"{field}.content[{j}]"
            block = _object(raw_block, path)
            kind = block.get("type")
            if kind == "text":
                _object(block, path, "type", "text")
                blocks.append(Text(_string(block.get("text"), f"{path}.text")))
            elif kind == "tool_use" and role == "assistant":
                blocks.append(_message_call(block, path))
            elif kind == "tool_result" and role == "user":
                _object(block, path, "type", "tool_use_id", "content", "is_error")
                if _optional(block, "is_error", bool, path):
                    _fail(f"{path}.is_error", "Responses cannot preserve the structured tool error flag")
                text = decode_text(block.get("content", ""), f"{path}.content")
                blocks.append(ToolResult(_string(block.get("tool_use_id"), f"{path}.tool_use_id", nonempty=True), "".join(part.text for part in text)))
            else:
                _fail(path, "unsupported content block for the Messages role")
        turns.append(Turn(role, tuple(blocks)))
    return tuple(turns)


def _message_choice(value: Any) -> tuple[ToolChoice | None, bool | None]:
    if value is None:
        return None, None
    field = "tool_choice"
    choice = _object(value, field)
    kind = choice.get("type")
    if kind == "none":
        _object(choice, field, "type")
        return ToolChoice("none"), None
    if kind == "tool":
        _object(choice, field, "type", "name", "disable_parallel_tool_use")
        result = ToolChoice("named", _string(choice.get("name"), f"{field}.name", nonempty=True))
    elif kind in ("auto", "any"):
        _object(choice, field, "type", "disable_parallel_tool_use")
        result = ToolChoice("required" if kind == "any" else "auto")
    else:
        _fail(field, "unsupported Messages tool choice")
    disabled = _optional(choice, "disable_parallel_tool_use", bool, field)
    return result, None if disabled is None else not disabled


def encode_block(block: Text | ToolCall | ToolResult) -> dict:
    if isinstance(block, Text):
        return {"type": "text", "text": block.text}
    if isinstance(block, ToolCall):
        return {"type": "tool_use", "id": block.call_id, "name": block.name, "input": block.arguments}
    return {"type": "tool_result", "tool_use_id": block.call_id, "content": block.text}


def decode_reply(value: dict) -> TurnReply:
    if value.get("type") not in (None, "message") or value.get("role") != "assistant":
        _fail("response", "expected an assistant Messages response")
    raw_reason = value.get("stop_reason")
    if raw_reason in ("end_turn", "stop_sequence"):
        # Responses does not expose the sequence that matched a native stop.
        if raw_reason == "stop_sequence":
            _string(value.get("stop_sequence"), "stop_sequence", nonempty=True)
        finish = Finish.STOP
    elif raw_reason == "tool_use":
        finish = Finish.TOOL_CALLS
    elif raw_reason == "max_tokens":
        finish = Finish.LENGTH
    else:
        _fail("stop_reason", "unsupported or incomplete completion")
    if raw_reason != "stop_sequence" and value.get("stop_sequence") is not None:
        _fail("stop_sequence", "does not match the terminal reason")
    blocks = []
    for i, raw in enumerate(_expect(value.get("content"), list, "content")):
        field = f"content[{i}]"
        block = _object(raw, field)
        if block.get("type") == "text":
            _object(block, field, "type", "text", "citations")
            if block.get("citations") not in (None, []):
                _fail(f"{field}.citations", "Responses cannot preserve Messages citations")
            blocks.append(Text(_string(block.get("text"), f"{field}.text")))
        elif block.get("type") == "tool_use":
            blocks.append(_message_call(block, field))
        else:
            _fail(field, "only text output and ordinary function calls are supported")
    return TurnReply(
        _string(value.get("id"), "id", nonempty=True), tuple(blocks), finish,
        usage_from_message(value.get("usage")),
    )


def encode_reply(reply: TurnReply, model: str) -> dict:
    reasons = {Finish.STOP: "end_turn", Finish.TOOL_CALLS: "tool_use", Finish.LENGTH: "max_tokens"}
    return {
        "id": reply.response_id, "model": model, "type": "message", "role": "assistant",
        "content": [encode_block(block) for block in reply.blocks],
        "stop_reason": reasons[reply.finish], "stop_sequence": None, "usage": usage_to_message(reply.usage),
    }


def decode_request(payload: dict) -> TurnRequest:
    payload = _object(payload, "request", *_MESSAGE_REQUEST)
    if payload.get("metadata") is not None:
        metadata = _object(payload["metadata"], "metadata", "user_id")
        if metadata.get("user_id") is not None:
            _string(metadata["user_id"], "metadata.user_id")
        # This client attribution identifier has no generation semantics.
    turns = _message_history(payload.get("messages"))
    instructions = decode_text(payload["system"], "system") if payload.get("system") is not None else ()
    max_tokens = _number(payload.get("max_tokens"), "max_tokens", 1)
    if payload.get("stop_sequences") not in (None, []):
        _fail("stop_sequences", "Responses does not expose equivalent stop sequences")
    choice, parallel = _message_choice(payload.get("tool_choice"))
    validate_history(turns)
    return TurnRequest(
        turns=turns, instructions=instructions, tools=_tools(payload.get("tools"), True),
        tool_choice=choice, parallel_tool_calls=parallel, max_tokens=max_tokens,
        temperature=_number_option(payload, "temperature"), top_p=_number_option(payload, "top_p"),
        stream=_optional(payload, "stream", bool, "request"),
    )


def encode_request(request: TurnRequest, model: str) -> dict:
    result = {"model": model}
    for key, value in (("stream", request.stream), ("temperature", request.temperature), ("top_p", request.top_p)):
        if value is not None:
            result[key] = value
    if request.tools is not None:
        result["tools"] = _tool_definitions(request.tools, True)
    choice = request.tool_choice
    parallel = request.parallel_tool_calls
    result["max_tokens"] = request.max_tokens if request.max_tokens is not None else _DEFAULT_MAX_TOKENS
    result["messages"] = [{"role": turn.role, "content": [encode_block(block) for block in turn.blocks]} for turn in request.turns]
    if request.instructions:
        result["system"] = [encode_block(block) for block in request.instructions]
    if choice is None and parallel is False and request.tools:
        choice = ToolChoice("auto")
    if choice is not None:
        encoded = {"type": {"auto": "auto", "none": "none", "required": "any", "named": "tool"}[choice.mode]}
        if choice.name is not None:
            encoded["name"] = choice.name
        if choice.mode != "none" and parallel is not None:
            encoded["disable_parallel_tool_use"] = not parallel
        result["tool_choice"] = encoded
    return result
