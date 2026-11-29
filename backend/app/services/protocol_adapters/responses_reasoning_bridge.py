"""Opt-in Responses continuation for an Anthropic Messages client.

Treat the Messages wire block as a carrier, not as Anthropic-signed thinking.
Bind every envelope to the canonical preceding native input and the current
visible assistant turn. Only this route can restore its native ordered output.
"""
from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
import hmac
import time

from . import messages_turn, responses_turn
from .messages_chat import UnsupportedProtocolFeature, _expect, _object
from .responses_reasoning_carrier import ResponsesReasoningCarrier, _json, validate_reasoning_item
from .turn import ToolCall, ToolResult, validate_reply

_MARKED_ID = "toolu_lmfr1_"
_TTL_SECONDS = 24 * 60 * 60
_MAX_HISTORY = 512
_MAX_INPUT = 2 * 1024 * 1024
_ERROR = "Missing, edited, expired, or out-of-scope Responses continuation; start a new conversation"


def _fail() -> None:
    raise UnsupportedProtocolFeature(_ERROR)


def input_fingerprint(items: list) -> str:
    data = _json(items)
    if len(data) > _MAX_INPUT:
        raise UnsupportedProtocolFeature("Responses continuation history exceeds the translation limit")
    return sha256(data).hexdigest()


def _tool_alias(response_id: str, call_id: str) -> str:
    return _MARKED_ID + sha256(_json((response_id, call_id))).hexdigest()


def _native_parts(items: list) -> tuple[list[dict], dict[str, str]]:
    """Validate vendor-only fields separately from the common text/tool codec."""
    visible = []
    calls = {}
    ids: set[str] = set()
    for raw in items:
        item = _object(raw, "output item")
        kind = item.get("type")
        responses_turn.check_item_id(item, "output item", ids, required=True)
        if kind == "reasoning":
            validate_reasoning_item(item)
            if item.get("status") not in (None, "completed", "incomplete"):
                _fail()
        elif kind == "message":
            if item.get("phase") not in (None, "commentary", "final_answer"):
                raise UnsupportedProtocolFeature("Unsupported Responses assistant phase")
            visible.append({k: v for k, v in item.items() if k != "phase"})
        elif kind == "function_call":
            block = responses_turn.decode_call(item, "output tool call")
            calls[block.call_id] = block.name
            visible.append(item)
        else:
            raise UnsupportedProtocolFeature("Unsupported Responses continuation output item")
    return visible, calls


def _visible_reply(response: dict, model: str) -> tuple[dict, dict[str, str]]:
    raw = _expect(response.get("output"), list, "output")
    visible, calls = _native_parts(raw)
    reply = responses_turn.decode_reply({**response, "output": visible})
    validate_reply(reply.blocks, reply.finish)
    message = messages_turn.encode_reply(reply, model)
    if response.get("status") == "completed":
        for block in message["content"]:
            if block["type"] == "tool_use":
                block["id"] = _tool_alias(reply.response_id, block["id"])
    return message, {_tool_alias(reply.response_id, call): call for call in calls}


def encode_reply(response: dict, model: str, carrier: ResponsesReasoningCarrier, prefix: str) -> dict:
    if response.get("error") is not None:
        raise UnsupportedProtocolFeature("Unsuccessful Responses continuation")
    message, _ = _visible_reply(response, model)
    if response.get("status") == "completed":
        token = carrier.seal_envelope({
            "prefix": prefix,
            "id": response["id"],
            "output": response["output"],
            "issued": int(time.time()),
        })
        message["content"].insert(0, {"type": "redacted_thinking", "data": token})
    elif any(item.get("type") == "reasoning" for item in response["output"]):
        raise UnsupportedProtocolFeature("A truncated Responses reasoning continuation cannot be replayed")
    return message


def _restore(token: object, carrier: ResponsesReasoningCarrier, prefix: list, visible: list[dict]):
    state = carrier.open_envelope(token)
    if (set(state) != {"prefix", "id", "output", "issued"} or type(state["issued"]) is not int
            or not 0 <= int(time.time()) - state["issued"] <= _TTL_SECONDS
            or not isinstance(state["prefix"], str)
            or not hmac.compare_digest(state["prefix"], input_fingerprint(prefix))):
        _fail()
    declared, aliases = _visible_reply({
        "id": state["id"], "status": "completed", "output": state["output"],
        "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
    }, "unused")
    if _json(declared["content"]) != _json(visible):
        _fail()
    return state["output"], aliases


def encode_request(payload: dict, model: str, carrier: ResponsesReasoningCarrier) -> dict:
    """Restore only authenticated, unedited assistant turns into stateless input."""
    entries = _expect(payload.get("messages"), list, "messages")
    if len(entries) > _MAX_HISTORY:
        raise UnsupportedProtocolFeature("Too many Messages continuation history turns")
    clean, tokens, system_entries = [], [], {}
    # Recent Claude Code builds send in-band system text at a precise point.
    # Keep it in order as a Responses system message, rather than folding it
    # into top-level instructions or mistaking it for user/tool output.
    for entry in entries:
        entry = _object(entry, "Messages history entry", "role", "content")
        if entry.get("role") == "system":
            text = messages_turn.decode_text(entry.get("content"), "in-band system message")
            if not text:
                raise UnsupportedProtocolFeature("In-band system message requires text")
            system_entries.setdefault(len(clean), []).append({"type": "message", "role": "system", "content": [
                {"type": "input_text", "text": block.text} for block in text
            ]})
            continue
        blocks = entry.get("content")
        token = None
        if isinstance(blocks, list) and blocks and isinstance(blocks[0], dict) and blocks[0].get("type") == "redacted_thinking":
            if entry.get("role") != "assistant" or set(blocks[0]) != {"type", "data"} or not isinstance(blocks[0]["data"], str):
                _fail()
            token, blocks = blocks[0]["data"], blocks[1:]
        clean.append({**entry, "content": blocks})
        tokens.append(token)
    request = messages_turn.decode_request({**payload, "messages": clean})
    result = responses_turn.encode_request(replace(request, turns=()), model)
    items: list[dict] = []
    used: dict[str, str] = {}
    for index, (turn, token) in enumerate(zip(request.turns, tokens, strict=True)):
        items.extend(system_entries.get(index, ()))
        if token is not None:
            native, aliases = _restore(token, carrier, items, [messages_turn.encode_block(block) for block in turn.blocks])
            if used.keys() & aliases.keys():
                _fail()
            items.extend(native)
            used.update(aliases)
            continue
        if any(isinstance(block, ToolCall) for block in turn.blocks):
            _fail()
        blocks = []
        for block in turn.blocks:
            if isinstance(block, ToolResult):
                if block.call_id not in used:
                    _fail()
                block = replace(block, call_id=used[block.call_id])
            blocks.append(block)
        items.extend(responses_turn.encode_turn(replace(turn, blocks=tuple(blocks))))
    items.extend(system_entries.get(len(clean), ()))
    input_fingerprint(items)
    result["input"] = items
    result["include"] = ["reasoning.encrypted_content"]
    return result
