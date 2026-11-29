"""Anthropic Messages native SSE codec for neutral turn events."""

from dataclasses import dataclass, field
from typing import Any

from .messages_turn import usage_to_message
from .sse import encode_frame
from .stream_codec import (
    _Budget, _JSON, _MAX_ITEMS, _MAX_TOOLS, _Usage, _count, _dump_arguments, _fail,
    _finish_check, _json, _object, _only, _output_text, _text,
)
from .stream_events import Begin, CloseBlock, End, Fragment, OpenBlock, StreamEvent, ToolHeader
from .turn import Finish


@dataclass
class _MessageBlock:
    key: int
    tool: ToolHeader | None = None
    initial_args: bool = False
    fragments: list[str] = field(default_factory=list)


class MessagesReader:
    def __init__(self) -> None:
        self.id: str | None = None
        self.usage = _Usage("message")
        self.budget = _Budget()
        self.calls: set[str] = set()
        self.index = 0
        self.active: _MessageBlock | None = None
        self.finish: Finish | None = None
        self.native_finish: str | None = None
        self.in_message_delta = False

    def _start(self, payload: _JSON) -> list[StreamEvent]:
        native = _object(payload.get("content_block"))
        active = _MessageBlock(self.index)
        self.active = active
        if native.get("type") == "text":
            value = _output_text(native, "text")
            return [OpenBlock(active.key), Fragment(active.key, value)] if value else [OpenBlock(active.key)]
        if native.get("type") != "tool_use":
            _fail("Unsupported Messages content block type.")
        _only(native, "type", "id", "name", "input")
        ident = _text(native.get("id"), nonempty=True)
        name = _text(native.get("name"), nonempty=True)
        if ident in self.calls or len(self.calls) >= _MAX_TOOLS:
            _fail("Messages tool IDs are duplicated or exceed the translation limit.")
        self.calls.add(ident)
        self.budget.retain(ident)
        self.budget.retain(name)
        active.tool = ToolHeader(ident, name)
        args = _object(native.get("input", {}))
        active.initial_args = bool(args)
        if args:
            value = _dump_arguments(args)
            self.budget.add(active.fragments, value)
            return [OpenBlock(active.key, active.tool), Fragment(active.key, value)]
        return [OpenBlock(active.key, active.tool)]

    def _delta(self, active: _MessageBlock, payload: _JSON) -> list[StreamEvent]:
        native = _object(payload.get("delta"))
        if active.tool is None and native.get("type") == "text_delta":
            _only(native, "type", "text")
            value = _text(native.get("text"))
        elif active.tool is not None and native.get("type") == "input_json_delta" and not active.initial_args:
            _only(native, "type", "partial_json")
            value = _text(native.get("partial_json"))
            self.budget.add(active.fragments, value)
        else:
            _fail("Unsupported Messages content delta or opaque signature.")
        return [Fragment(active.key, value)] if value else []

    def _close(self, active: _MessageBlock) -> list[StreamEvent]:
        self.active = None
        self.index += 1
        if active.tool is None:
            return [CloseBlock(active.key)]
        if not active.fragments:
            return [Fragment(active.key, "{}"), CloseBlock(active.key, "{}")]
        value = "".join(active.fragments)
        _object(_json(value))
        return [CloseBlock(active.key, value)]

    def feed(self, event: str, value: _JSON) -> list[StreamEvent]:
        kind = _text(value.get("type"))
        if event not in ("", "message", kind):
            _fail("Messages SSE event name disagrees with the payload type.")
        if kind == "ping":
            return []
        if kind == "message_start":
            native = _object(value.get("message"))
            if (self.id is not None or native.get("role") not in (None, "assistant") or native.get("content") not in (None, [])
                    or native.get("stop_reason") is not None or native.get("stop_sequence") is not None
                    or native.get("type") not in (None, "message")):
                _fail("Invalid Messages stream start.")
            self.id = _text(native.get("id"), nonempty=True)
            self.usage.merge(native.get("usage"))
            return [Begin(self.id)]
        if self.id is None:
            _fail("Missing message_start in the upstream stream.")
        if kind == "message_delta":
            if self.active is not None:
                _fail("Messages sent an overall delta with an open content block.")
            self.in_message_delta = True
            self.usage.merge(value.get("usage"))
            delta = _object(value.get("delta"))
            _only(delta, "stop_reason", "stop_sequence")
            reason = delta.get("stop_reason")
            if delta.get("stop_sequence") is not None:
                _text(delta["stop_sequence"], nonempty=True)
                if reason != "stop_sequence":
                    _fail("Messages stop sequence disagrees with its finish reason.")
            if reason is not None:
                finish = {"end_turn": Finish.STOP, "stop_sequence": Finish.STOP, "tool_use": Finish.TOOL_CALLS,
                          "max_tokens": Finish.LENGTH}.get(_text(reason))
                if finish is None or self.native_finish not in (None, reason):
                    _fail("Unsupported or inconsistent Messages finish reason.")
                self.finish = finish
                self.native_finish = reason
            return []
        if kind == "message_stop":
            if self.active is not None or self.finish is None:
                _fail("Messages stopped without closed blocks and a valid finish reason.")
            _finish_check(self.finish, self.calls)
            return [End(self.finish, self.usage.read(), self.usage.native)]
        if kind not in ("content_block_start", "content_block_delta", "content_block_stop"):
            _fail("Unsupported Messages stream event.")
        if self.in_message_delta or _count(value.get("index")) != self.index or self.index >= _MAX_ITEMS:
            _fail("Messages content block indices are out of order or exceed the translation limit.")
        if kind == "content_block_start":
            if self.active is not None:
                _fail("Messages content blocks overlap.")
            return self._start(value)
        active = self.active
        if active is None:
            _fail("Messages content event refers to an unopened block.")
        return self._delta(active, value) if kind == "content_block_delta" else self._close(active)


def message_event(kind: str, **fields: Any) -> bytes:
    return encode_frame({"type": kind, **fields}, kind)


@dataclass
class _QueuedBlock:
    tool: ToolHeader | None
    queued: list[str] = field(default_factory=list)
    started: bool = False
    closed: bool = False


class MessagesWriter:
    def __init__(self, model: str) -> None:
        self.model = model
        self.pending: dict[int, _QueuedBlock] = {}
        self.next_block = 0

    def _fragment(self, key: int, block: _QueuedBlock, value: str) -> bytes:
        delta = {"type": "text_delta", "text": value} if block.tool is None else {"type": "input_json_delta", "partial_json": value}
        return message_event("content_block_delta", index=key, delta=delta)

    def _release(self) -> list[bytes]:
        output: list[bytes] = []
        # Anthropic permits only one open content block. Queue only those that
        # cannot be opened yet, then flush immediately when their predecessor ends.
        while (block := self.pending.get(self.next_block)) is not None:
            key = self.next_block
            if not block.started:
                block.started = True
                if block.tool is None:
                    native = {"type": "text", "text": ""}
                else:
                    native = {"type": "tool_use", "id": block.tool.call_id, "name": block.tool.name, "input": {}}
                output.append(message_event("content_block_start", index=key, content_block=native))
                output.extend(self._fragment(key, block, value) for value in block.queued)
                block.queued.clear()
            if not block.closed:
                break
            output.append(message_event("content_block_stop", index=key))
            del self.pending[key]
            self.next_block += 1
        return output

    def feed(self, event: StreamEvent) -> list[bytes]:
        if isinstance(event, Begin):
            usage = usage_to_message(event.usage) if event.usage is not None else {"input_tokens": 0, "output_tokens": 0}
            return [message_event("message_start", message={
                "id": event.response_id, "type": "message", "role": "assistant", "model": self.model,
                "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage,
            })]
        if isinstance(event, OpenBlock):
            self.pending[event.key] = _QueuedBlock(event.tool)
            return self._release()
        if isinstance(event, Fragment):
            block = self.pending[event.key]
            if block.started:
                return [self._fragment(event.key, block, event.value)]
            block.queued.append(event.value)
            return []
        if isinstance(event, CloseBlock):
            self.pending[event.key].closed = True
            return self._release()
        if self.pending:
            _fail("Responses terminated with pending Messages blocks.")
        reason = {Finish.STOP: "end_turn", Finish.TOOL_CALLS: "tool_use", Finish.LENGTH: "max_tokens"}[event.finish]
        usage = usage_to_message(event.usage) if event.usage is not None else {"output_tokens": 0}
        return [
            message_event("message_delta", delta={"stop_reason": reason, "stop_sequence": None}, usage=usage),
            message_event("message_stop"),
        ]
