"""Shared JSON and ordinary function validation for typed turn codecs."""

import json
from copy import deepcopy
from typing import Any

from .messages_chat import _expect, _fail, _number, _object, _string
from .turn import Tool

COMMON_REQUEST_FIELDS = ("model", "tools", "tool_choice", "stream", "temperature", "top_p")


def _optional_count(usage: dict, key: str, path: str = "usage") -> int | None:
    return _number(usage[key], f"{path}.{key}") if usage.get(key) is not None else None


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
