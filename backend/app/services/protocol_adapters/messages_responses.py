"""Direct stateless Messages ↔ Responses codecs; no intermediate Chat payload."""

from __future__ import annotations

import json
import time
from copy import deepcopy
from hashlib import sha256
from math import isfinite
from typing import Any

from .messages_chat import UnsupportedProtocolFeature, _expect, _fail, _number, _object, _string
from .turn import Finish, Text, Tool, ToolCall, ToolChoice, ToolResult, Turn, TurnReply, TurnRequest, Usage, validate_history, validate_reply


_DEFAULT_MAX_TOKENS = 4096


def response_item_id(prefix: str, response_id: str, index: int, reserved: set[str]) -> str:
    """Allocate a deterministic Responses item ID distinct from opaque call IDs."""
    salt = 0
    while True:
        raw = f"{response_id}:{index}:{salt}".encode("utf-8", "surrogatepass")
        item_id = f"{prefix}_{sha256(raw).hexdigest()[:32]}"
        if item_id not in reserved:
            reserved.add(item_id)
            return item_id
        salt += 1


def _optional_count(usage: dict, key: str, path: str = "usage") -> int | None:
    return _number(usage[key], f"{path}.{key}") if usage.get(key) is not None else None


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


def usage_from_responses(value: Any) -> Usage:
    usage = _object(value, "usage")
    input_tokens = _number(usage.get("input_tokens"), "usage.input_tokens")
    output_tokens = _number(usage.get("output_tokens"), "usage.output_tokens")
    total = _number(usage.get("total_tokens"), "usage.total_tokens")
    if total != input_tokens + output_tokens:
        _fail("usage.total_tokens", "does not equal input plus output tokens")
    counts = {}
    for key, field, limit in (
        ("input_tokens_details", "cached_tokens", input_tokens),
        ("input_tokens_details", "cache_write_tokens", input_tokens),
        ("output_tokens_details", "reasoning_tokens", output_tokens),
    ):
        if usage.get(key) is not None:
            detail = _object(usage[key], f"usage.{key}")
            count = _optional_count(detail, field, f"usage.{key}")
            if count is not None and count > limit:
                _fail(f"usage.{key}.{field}", "cannot exceed its corresponding token count")
            counts[field] = count
    cached = counts.get("cached_tokens")
    written = counts.get("cache_write_tokens")
    if (cached or 0) + (written or 0) > input_tokens:
        _fail("usage.input_tokens_details", "cache reads and writes together exceed input tokens")
    return Usage(input_tokens, output_tokens, cached, written, counts.get("reasoning_tokens"))


def usage_to_responses(usage: Usage) -> dict:
    return {
        "input_tokens": usage.input_tokens,
        "input_tokens_details": {
            "cached_tokens": usage.cached_tokens or 0,
            "cache_write_tokens": usage.cache_creation_tokens or 0,
        },
        "output_tokens": usage.output_tokens,
        "output_tokens_details": {"reasoning_tokens": usage.reasoning_tokens or 0},
        "total_tokens": usage.input_tokens + usage.output_tokens,
    }


def _dump_object(value: Any, field: str) -> str:
    try:
        return json.dumps(_object(value, field), ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        _fail(field, "expected a valid JSON object")


def _load_object(value: Any, field: str) -> dict:
    try:
        arguments = json.loads(_string(value, field))
    except (ValueError, RecursionError):
        _fail(field, "expected a valid JSON object")
    _dump_object(arguments, field)
    return arguments


def _optional(value: dict, key: str, kind: type, field: str) -> Any:
    return _expect(value[key], kind, f"{field}.{key}") if value.get(key) is not None else None


def _number_option(payload: dict, key: str) -> int | float | None:
    value = payload.get(key)
    if value is not None and (type(value) not in (int, float) or not 0 <= value <= 1):
        _fail(key, "the supported Messages-compatible range is 0–1")
    return value


def _message_text(value: Any, field: str) -> tuple[Text, ...]:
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


def _responses_text(value: Any, field: str, types: tuple[str, ...]) -> tuple[Text, ...]:
    if isinstance(value, str):
        return (Text(value),)
    parts = []
    for i, raw in enumerate(_expect(value, list, field)):
        path = f"{field}[{i}]"
        block = _object(raw, path)
        kind = block.get("type")
        if kind not in types:
            _fail(path, "only text parts are supported here")
        allowed = ("annotations", "logprobs") if kind == "output_text" else ()
        _object(block, path, "type", "text", *allowed)
        for key in allowed:
            if block.get(key) not in (None, []):
                _fail(f"{path}.{key}", "not representable in Messages")
        parts.append(Text(_string(block.get("text"), f"{path}.text")))
    return tuple(parts)


def _message_call(block: dict, field: str) -> ToolCall:
    _object(block, field, "type", "id", "name", "input")
    value = _object(block.get("input"), f"{field}.input")
    _dump_object(value, f"{field}.input")
    return ToolCall(_string(block.get("id"), f"{field}.id", nonempty=True), _string(block.get("name"), f"{field}.name", nonempty=True), deepcopy(value))


def _direct_caller(item: dict, field: str) -> None:
    caller = item.get("caller")
    if caller is not None:
        caller = _object(caller, f"{field}.caller", "type")
        if caller.get("type") != "direct":
            _fail(f"{field}.caller", "only direct function calls are supported")


def _responses_call(item: dict, field: str) -> ToolCall:
    _object(item, field, "type", "id", "call_id", "name", "arguments", "status", "async", "async_", "caller", "namespace")
    if any(_optional(item, key, bool, field) for key in ("async", "async_")) or item.get("namespace") is not None:
        _fail(field, "async or namespaced function calls are unsupported")
    _direct_caller(item, field)
    return ToolCall(
        _string(item.get("call_id"), f"{field}.call_id", nonempty=True),
        _string(item.get("name"), f"{field}.name", nonempty=True),
        _load_object(item.get("arguments"), f"{field}.arguments"),
    )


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
                text = _message_text(block.get("content", ""), f"{path}.content")
                blocks.append(ToolResult(_string(block.get("tool_use_id"), f"{path}.tool_use_id", nonempty=True), "".join(part.text for part in text)))
            else:
                _fail(path, "unsupported content block for the Messages role")
        turns.append(Turn(role, tuple(blocks)))
    return tuple(turns)


def _item_id(item: dict, field: str, ids: set[str], *, required: bool = False) -> None:
    if item.get("id") is None and not required:
        return
    item_id = _string(item.get("id"), f"{field}.id", nonempty=True)
    if item_id in ids:
        _fail(f"{field}.id", "duplicate Responses item ID")
    ids.add(item_id)


def _responses_history(value: Any, instructions: Any) -> tuple[tuple[Turn, ...], tuple[Text, ...]]:
    instruction_blocks = [Text(_string(instructions, "instructions"))] if instructions is not None else []
    if isinstance(value, str):
        return (Turn("user", (Text(value),)),), tuple(instruction_blocks)
    # Group contiguous same-role blocks, since Messages already merges these
    # consecutive turns and requires tool calls/results to stay in one group.
    groups: list[tuple[str, list]] = []
    item_ids: set[str] = set()
    instruction_role = None

    def add(role: str, blocks: tuple) -> None:
        if groups and groups[-1][0] == role:
            groups[-1][1].extend(blocks)
        else:
            groups.append((role, list(blocks)))

    for i, raw in enumerate(_expect(value, list, "input")):
        path = f"input[{i}]"
        item = _object(raw, path)
        kind = item.get("type", "message")
        _item_id(item, path, item_ids)
        if item.get("status") not in (None, "completed"):
            _fail(f"{path}.status", "only complete input items can be replayed")
        if kind == "function_call":
            add("assistant", (_responses_call(item, path),))
        elif kind == "function_call_output":
            _object(item, path, "type", "id", "call_id", "output", "status", "caller", "namespace", "created_by", "name")
            _direct_caller(item, path)
            if item.get("namespace") is not None or item.get("created_by") is not None:
                _fail(path, "namespaced and external tool results are unsupported")
            if item.get("name") is not None:
                _fail(f"{path}.name", "omit the tool name; correlation uses call_id")
            text = _responses_text(item.get("output"), f"{path}.output", ("input_text",))
            add("user", (ToolResult(_string(item.get("call_id"), f"{path}.call_id", nonempty=True), "".join(part.text for part in text)),))
        elif kind == "message":
            _object(item, path, "type", "id", "role", "content", "status", "phase")
            if item.get("phase") is not None:
                _fail(f"{path}.phase", "Messages cannot preserve assistant phases")
            role = item.get("role")
            if role not in ("assistant", "user", "system", "developer"):
                _fail(f"{path}.role", "unsupported Responses message role")
            types = ("input_text", "output_text") if role == "assistant" else ("input_text",)
            text = _responses_text(item.get("content"), f"{path}.content", types)
            if not text:
                _fail(f"{path}.content", "expected text content")
            if role in ("system", "developer"):
                if groups or instruction_role not in (None, role):
                    _fail(path, "system/developer instructions cannot be interleaved or mixed")
                instruction_role = role
                instruction_blocks.extend(text)
            else:
                add(role, text)
        else:
            _fail(path, "only inline text messages and ordinary function items are supported")
    return tuple(Turn(role, tuple(blocks)) for role, blocks in groups), tuple(instruction_blocks)


def _tools(value: Any, from_message: bool) -> tuple[Tool, ...] | None:
    if value is None:
        return None
    tools = []
    names: set[str] = set()
    schema_key = "input_schema" if from_message else "parameters"
    for i, raw in enumerate(_expect(value, list, "tools")):
        path = f"tools[{i}]"
        tool = _object(raw, path, "type", "name", "description", "strict", schema_key)
        if (from_message and tool.get("type") not in (None, "custom")) or (
            not from_message and tool.get("type") != "function"
        ):
            _fail(path, "only ordinary function definitions are supported")
        name = _string(tool.get("name"), f"{path}.name", nonempty=True)
        if name in names:
            _fail(f"{path}.name", "duplicate function name")
        names.add(name)
        parameters = tool.get(schema_key)
        if parameters is None and not from_message:
            parameters = {"type": "object", "properties": {}}
        parameters = _object(parameters, f"{path}.{schema_key}")
        if parameters.get("type") != "object":
            _fail(f"{path}.{schema_key}", "function parameters must describe an object")
        _dump_object(parameters, f"{path}.{schema_key}")
        strict = _optional(tool, "strict", bool, path)
        if not from_message and strict is None:
            _fail(f"{path}.strict", "Responses automatic strict mode cannot be preserved; specify strict true or false")
        tools.append(Tool(name, deepcopy(parameters), _optional(tool, "description", str, path), strict))
    return tuple(tools)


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


def _responses_choice(value: Any) -> ToolChoice | None:
    if value is None:
        return None
    if isinstance(value, str):
        if value not in ("auto", "none", "required"):
            _fail("tool_choice", "unsupported Responses tool choice")
        return ToolChoice(value)
    choice = _object(value, "tool_choice", "type", "name")
    if choice.get("type") != "function":
        _fail("tool_choice", "only named function choices are supported")
    return ToolChoice("named", _string(choice.get("name"), "tool_choice.name", nonempty=True))


_COMMON_REQUEST = ("model", "tools", "tool_choice", "stream", "temperature", "top_p")
_MESSAGE_REQUEST = (*_COMMON_REQUEST, "messages", "max_tokens", "system", "stop_sequences", "metadata")
_RESPONSES_REQUEST = (
    *_COMMON_REQUEST, "input", "instructions", "max_output_tokens", "parallel_tool_calls", "store",
    "background", "previous_response_id", "conversation",
)


def _decode_request(payload: dict, from_message: bool) -> TurnRequest:
    payload = _object(payload, "request", *(_MESSAGE_REQUEST if from_message else _RESPONSES_REQUEST))
    if from_message:
        if payload.get("metadata") is not None:
            metadata = _object(payload["metadata"], "metadata", "user_id")
            if metadata.get("user_id") is not None:
                _string(metadata["user_id"], "metadata.user_id")
            # This client attribution identifier has no generation semantics.
        turns = _message_history(payload.get("messages"))
        instructions = _message_text(payload["system"], "system") if payload.get("system") is not None else ()
        max_tokens = _number(payload.get("max_tokens"), "max_tokens", 1)
        if payload.get("stop_sequences") not in (None, []):
            _fail("stop_sequences", "Responses does not expose equivalent stop sequences")
        choice, parallel = _message_choice(payload.get("tool_choice"))
    else:
        for field in ("previous_response_id", "conversation"):
            if payload.get(field) is not None:
                _fail(field, "server-side history is unsupported; supply complete inline input")
        for field in ("background", "store"):
            if _optional(payload, field, bool, "request"):
                _fail(field, "enabled mode is unsupported by the stateless bridge")
        turns, instructions = _responses_history(payload.get("input"), payload.get("instructions"))
        max_tokens = _number(payload["max_output_tokens"], "max_output_tokens", 1) if payload.get("max_output_tokens") is not None else None
        choice = _responses_choice(payload.get("tool_choice"))
        parallel = _optional(payload, "parallel_tool_calls", bool, "request")
    validate_history(turns)
    return TurnRequest(
        turns=turns, instructions=instructions, tools=_tools(payload.get("tools"), from_message),
        tool_choice=choice, parallel_tool_calls=parallel, max_tokens=max_tokens,
        temperature=_number_option(payload, "temperature"), top_p=_number_option(payload, "top_p"),
        stream=_optional(payload, "stream", bool, "request"),
    )


def _message_block(block: Text | ToolCall | ToolResult) -> dict:
    if isinstance(block, Text):
        return {"type": "text", "text": block.text}
    if isinstance(block, ToolCall):
        return {"type": "tool_use", "id": block.call_id, "name": block.name, "input": block.arguments}
    return {"type": "tool_result", "tool_use_id": block.call_id, "content": block.text}


def _responses_function(block: ToolCall) -> dict:
    return {
        "type": "function_call", "call_id": block.call_id, "name": block.name,
        "arguments": _dump_object(block.arguments, "function_call.arguments"),
    }


def _responses_turn(turn: Turn) -> list[dict]:
    items, text = [], []

    def flush() -> None:
        if text:
            items.append({"type": "message", "role": turn.role, "content": list(text)})
            text.clear()

    for block in turn.blocks:
        if isinstance(block, Text):
            text.append({"type": "input_text", "text": block.text})
        else:
            flush()
            if isinstance(block, ToolCall):
                items.append(_responses_function(block))
            else:
                items.append({"type": "function_call_output", "call_id": block.call_id, "output": block.text})
    flush()
    return items


def _tool_definitions(tools: tuple[Tool, ...], to_message: bool) -> list[dict]:
    definitions = []
    schema_key = "input_schema" if to_message else "parameters"
    for tool in tools:
        value = {"name": tool.name, schema_key: tool.parameters}
        if tool.description is not None:
            value["description"] = tool.description
        if tool.strict is not None:
            value["strict"] = tool.strict
        elif not to_message:
            # Responses may enable strict automatically where compatible;
            # Messages tool definitions are not strict by default.
            value["strict"] = False
        if not to_message:
            value["type"] = "function"
        definitions.append(value)
    return definitions


def _encode_request(request: TurnRequest, model: str, to_message: bool) -> dict:
    result = {"model": model}
    for key, value in (("stream", request.stream), ("temperature", request.temperature), ("top_p", request.top_p)):
        if value is not None:
            result[key] = value
    if request.tools is not None:
        result["tools"] = _tool_definitions(request.tools, to_message)
    choice = request.tool_choice
    parallel = request.parallel_tool_calls
    if to_message:
        result["max_tokens"] = request.max_tokens if request.max_tokens is not None else _DEFAULT_MAX_TOKENS
        result["messages"] = [{"role": turn.role, "content": [_message_block(block) for block in turn.blocks]} for turn in request.turns]
        if request.instructions:
            result["system"] = [_message_block(block) for block in request.instructions]
        if choice is None and parallel is False and request.tools:
            choice = ToolChoice("auto")
        if choice is not None:
            encoded = {"type": {"auto": "auto", "none": "none", "required": "any", "named": "tool"}[choice.mode]}
            if choice.name is not None:
                encoded["name"] = choice.name
            if choice.mode != "none" and parallel is not None:
                encoded["disable_parallel_tool_use"] = not parallel
            result["tool_choice"] = encoded
    else:
        result["store"] = False
        result["input"] = [item for turn in request.turns for item in _responses_turn(turn)]
        if request.instructions:
            result["instructions"] = "\n\n".join(block.text for block in request.instructions)
        if request.max_tokens is not None:
            result["max_output_tokens"] = request.max_tokens
        if choice is not None:
            result["tool_choice"] = {"type": "function", "name": choice.name} if choice.mode == "named" else choice.mode
        if parallel is not None:
            result["parallel_tool_calls"] = parallel
    return result


def _direction(source: str, target: str, model: str) -> bool:
    if (source, target) not in (("message", "responses"), ("responses", "message")):
        _fail("protocol", "expected distinct message and responses protocols")
    _string(model, "model", nonempty=True)
    return source == "message"


def convert_request(payload: dict, source: str, target: str, model: str) -> dict:
    """Convert complete stateless history and request controls without Chat wire data."""
    from_message = _direction(source, target, model)
    return _encode_request(_decode_request(payload, from_message), model, not from_message)


def _decode_message_reply(value: dict) -> TurnReply:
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


def _decode_responses_reply(value: dict) -> TurnReply:
    if value.get("object") not in (None, "response"):
        _fail("object", "expected a buffered Responses object")
    for key in ("previous_response_id", "conversation"):
        if value.get(key) is not None:
            _fail(key, "server-side state is unsupported")
    if value.get("background") is True:
        _fail("background", "background responses are unsupported")
    status = value.get("status")
    if status not in ("completed", "incomplete"):
        _fail("status", "expected completed or token-limited output")
    details = value.get("incomplete_details")
    if status == "incomplete":
        details = _object(details, "incomplete_details", "reason")
        if details.get("reason") != "max_output_tokens":
            _fail("incomplete_details.reason", "only token-limited completion is supported")
    elif details is not None:
        _fail("incomplete_details", "completed response cannot be marked incomplete")
    items = _expect(value.get("output"), list, "output")
    item_ids: set[str] = set()
    blocks = []
    for i, raw in enumerate(items):
        path = f"output[{i}]"
        item = _object(raw, path)
        kind = item.get("type")
        _item_id(item, path, item_ids, required=kind == "message")
        if item.get("status") not in (None, "completed", status):
            _fail(f"{path}.status", "item status is incompatible with the response")
        if kind == "function_call":
            if status == "incomplete":
                _fail(path, "token-truncated function calls cannot be translated")
            blocks.append(_responses_call(item, path))
        elif kind == "message":
            _object(item, path, "type", "id", "role", "status", "phase", "content")
            if item.get("role") != "assistant":
                _fail(f"{path}.role", "expected an assistant output item")
            if item.get("phase") is not None:
                _fail(f"{path}.phase", "Messages cannot preserve assistant phases")
            parts = _expect(item.get("content"), list, f"{path}.content")
            blocks.extend(_responses_text(parts, f"{path}.content", ("output_text",)))
        else:
            _fail(path, "only text output and ordinary function calls are supported")
    finish = Finish.LENGTH if status == "incomplete" else (Finish.TOOL_CALLS if any(isinstance(block, ToolCall) for block in blocks) else Finish.STOP)
    created = value.get("created_at")
    if created is not None:
        if type(created) not in (int, float) or created < 0 or (type(created) is float and not isfinite(created)):
            _fail("created_at", "expected a nonnegative Unix timestamp")
        created = int(created)
    return TurnReply(
        _string(value.get("id"), "id", nonempty=True), tuple(blocks), finish,
        usage_from_responses(value.get("usage")), created,
    )


def _encode_message_reply(reply: TurnReply, model: str) -> dict:
    reasons = {Finish.STOP: "end_turn", Finish.TOOL_CALLS: "tool_use", Finish.LENGTH: "max_tokens"}
    return {
        "id": reply.response_id, "model": model, "type": "message", "role": "assistant",
        "content": [_message_block(block) for block in reply.blocks],
        "stop_reason": reasons[reply.finish], "stop_sequence": None, "usage": usage_to_message(reply.usage),
    }


def _encode_responses_reply(reply: TurnReply, model: str) -> dict:
    status = "incomplete" if reply.finish == Finish.LENGTH else "completed"
    reserved = {reply.response_id, *(block.call_id for block in reply.blocks if isinstance(block, ToolCall))}
    output, text = [], []

    def append_text_item() -> None:
        if text:
            output.append({
                "type": "message", "id": response_item_id("msg", reply.response_id, len(output), reserved),
                "role": "assistant", "status": status, "content": list(text),
            })
            text.clear()

    for block in reply.blocks:
        if isinstance(block, Text):
            text.append({"type": "output_text", "text": block.text, "annotations": [], "logprobs": []})
        else:
            append_text_item()
            output.append({
                **_responses_function(block), "id": response_item_id("fc", reply.response_id, len(output), reserved),
                "status": status,
            })
    append_text_item()
    return {
        "id": reply.response_id, "model": model, "object": "response",
        "created_at": reply.created_at if reply.created_at is not None else int(time.time()),
        "status": status, "output": output, "error": None,
        "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None,
        "store": False, "tool_choice": "auto", "tools": [], "parallel_tool_calls": True,
        "usage": usage_to_responses(reply.usage),
    }


def convert_response(payload: dict, source: str, target: str, model: str) -> dict:
    """Translate one successful buffered response directly between protocols."""
    from_message = _direction(source, target, model)
    payload = _object(payload, "response")
    if payload.get("error") is not None:
        _fail("error", "expected a successful buffered response")
    reply = _decode_message_reply(payload) if from_message else _decode_responses_reply(payload)
    validate_reply(reply.blocks, reply.finish)
    return _encode_responses_reply(reply, model) if from_message else _encode_message_reply(reply, model)


__all__ = [
    "UnsupportedProtocolFeature", "convert_request", "convert_response", "response_item_id",
    "usage_from_message", "usage_to_message", "usage_from_responses", "usage_to_responses",
]
