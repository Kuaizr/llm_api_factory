"""OpenAI Responses JSON codec for the common typed turn model."""

from hashlib import sha256
from math import isfinite
import time
from typing import Any

from .messages_chat import _expect, _fail, _number, _object, _string
from .turn import Finish, Text, ToolCall, ToolChoice, ToolResult, Turn, TurnReply, TurnRequest, Usage, validate_history
from .turn_codec import COMMON_REQUEST_FIELDS, _dump_object, _number_option, _optional, _optional_count, _tool_definitions, _tools
from .turn_codec import _load_object

_RESPONSES_REQUEST = (
    *COMMON_REQUEST_FIELDS, "input", "instructions", "max_output_tokens", "parallel_tool_calls", "store",
    "background", "previous_response_id", "conversation",
)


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


def _direct_caller(item: dict, field: str) -> None:
    caller = item.get("caller")
    if caller is not None:
        caller = _object(caller, f"{field}.caller", "type")
        if caller.get("type") != "direct":
            _fail(f"{field}.caller", "only direct function calls are supported")


def decode_call(item: dict, field: str) -> ToolCall:
    _object(item, field, "type", "id", "call_id", "name", "arguments", "status", "async", "async_", "caller", "namespace")
    if any(_optional(item, key, bool, field) for key in ("async", "async_")) or item.get("namespace") is not None:
        _fail(field, "async or namespaced function calls are unsupported")
    _direct_caller(item, field)
    return ToolCall(
        _string(item.get("call_id"), f"{field}.call_id", nonempty=True),
        _string(item.get("name"), f"{field}.name", nonempty=True),
        _load_object(item.get("arguments"), f"{field}.arguments"),
    )


def check_item_id(item: dict, field: str, ids: set[str], *, required: bool = False) -> None:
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
        check_item_id(item, path, item_ids)
        if item.get("status") not in (None, "completed"):
            _fail(f"{path}.status", "only complete input items can be replayed")
        if kind == "function_call":
            add("assistant", (decode_call(item, path),))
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


def _responses_function(block: ToolCall) -> dict:
    return {
        "type": "function_call", "call_id": block.call_id, "name": block.name,
        "arguments": _dump_object(block.arguments, "function_call.arguments"),
    }


def encode_turn(turn: Turn) -> list[dict]:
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


def decode_reply(value: dict) -> TurnReply:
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
        check_item_id(item, path, item_ids, required=kind == "message")
        if item.get("status") not in (None, "completed", status):
            _fail(f"{path}.status", "item status is incompatible with the response")
        if kind == "function_call":
            if status == "incomplete":
                _fail(path, "token-truncated function calls cannot be translated")
            blocks.append(decode_call(item, path))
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


def encode_reply(reply: TurnReply, model: str) -> dict:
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


def decode_request(payload: dict) -> TurnRequest:
    payload = _object(payload, "request", *_RESPONSES_REQUEST)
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
        turns=turns, instructions=instructions, tools=_tools(payload.get("tools"), False),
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
        result["tools"] = _tool_definitions(request.tools, False)
    choice = request.tool_choice
    parallel = request.parallel_tool_calls
    result["store"] = False
    result["input"] = [item for turn in request.turns for item in encode_turn(turn)]
    if request.instructions:
        result["instructions"] = "\n\n".join(block.text for block in request.instructions)
    if request.max_tokens is not None:
        result["max_output_tokens"] = request.max_tokens
    if choice is not None:
        result["tool_choice"] = {"type": "function", "name": choice.name} if choice.mode == "named" else choice.mode
    if parallel is not None:
        result["parallel_tool_calls"] = parallel
    return result
