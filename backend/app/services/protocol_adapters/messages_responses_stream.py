"""Direct Messages ↔ Responses SSE via a neutral streamed turn, never Chat wire."""

import json
import math
from collections.abc import AsyncIterable, AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, NoReturn

from .messages_chat import UnsupportedProtocolFeature
from .messages_turn import usage_from_message, usage_to_message
from .responses_turn import response_item_id, usage_from_responses, usage_to_responses
from .responses_stream import _ResponsesRenderer
from .sse import StreamProtocolError, encode_frame, frames
from .stream_events import Begin, CloseBlock, End, Fragment, OpenBlock, StreamEvent, ToolHeader
from .turn import Finish, Usage

_JSON = dict[str, Any]
_MAX_ITEMS = 256
_MAX_TOOLS = 128
_MAX_RETAINED_BYTES = 4 << 20
_MAX_RETAINED_PARTS = 65_536
_MESSAGE_COUNTS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
_RESPONSE_COUNTS = ("input_tokens", "output_tokens", "total_tokens")
_RESPONSE_DETAILS = (
    ("input_tokens_details", ("cached_tokens", "cache_write_tokens")),
    ("output_tokens_details", ("reasoning_tokens",)),
)


def _fail(reason: str) -> NoReturn:
    raise StreamProtocolError(reason)


def _object(value: Any) -> _JSON:
    if not isinstance(value, dict):
        _fail("Expected a JSON object in the upstream stream.")
    return value


def _array(value: Any) -> list[Any]:
    if not isinstance(value, list):
        _fail("Expected a JSON array in the upstream stream.")
    return value


def _text(value: Any, *, nonempty: bool = False) -> str:
    if not isinstance(value, str) or (nonempty and not value):
        _fail("Expected text or an identifier in the upstream stream.")
    return value


def _count(value: Any) -> int:
    if type(value) is not int or value < 0:
        _fail("Expected a nonnegative integer in the upstream stream.")
    return value


def _date(value: Any) -> int | None:
    if value is None:
        return None
    if type(value) not in (int, float) or value < 0 or (type(value) is float and not math.isfinite(value)):
        _fail("Invalid upstream creation timestamp.")
    return int(value)


def _json(data: str) -> Any:
    def no_constant(_: str) -> NoReturn:
        _fail("Invalid numeric constant in the upstream stream.")

    def as_float(raw: str) -> float:
        value = float(raw)
        if not math.isfinite(value):
            _fail("Invalid numeric value in the upstream stream.")
        return value

    def object_pairs(pairs: list[tuple[str, Any]]) -> _JSON:
        result: _JSON = {}
        for key, value in pairs:
            if key in result:
                _fail("Duplicate JSON key in the upstream stream.")
            result[key] = value
        return result

    try:
        return json.loads(data, parse_float=as_float, parse_constant=no_constant, object_pairs_hook=object_pairs)
    except (ValueError, RecursionError) as exc:
        raise StreamProtocolError("Invalid JSON in the upstream stream.") from exc


def _dump_arguments(value: _JSON) -> str:
    return json.dumps(value, separators=(",", ":"))


def _only(obj: _JSON, *names: str) -> None:
    if any(key not in names and value not in (None, [], "") for key, value in obj.items()):
        _fail("Unsupported feature in the upstream stream.")


def _output_text(value: Any, kind: str) -> str:
    part = _object(value)
    if part.get("type") != kind:
        _fail("Only ordinary text content is supported by stream translation.")
    _only(part, "type", "text")
    return _text(part.get("text", ""))


@dataclass
class _Budget:
    bytes: int = 0
    parts: int = 0

    def retain(self, value: str) -> None:
        self.bytes += len(value.encode("utf-8", errors="surrogatepass"))
        self.parts += 1
        if self.bytes > _MAX_RETAINED_BYTES or self.parts > _MAX_RETAINED_PARTS:
            _fail("Buffered stream translation state exceeds its limit.")

    def add(self, values: list[str], fragment: str) -> None:
        if fragment:
            self.retain(fragment)
            values.append(fragment)


class _Usage:
    def __init__(self, protocol: str) -> None:
        self.protocol = protocol
        self.native: _JSON | None = None

    def merge(self, raw: Any) -> None:
        if raw is None:
            return
        value = _object(raw)
        if self.native is None:
            self.native = {}
        keys = _MESSAGE_COUNTS if self.protocol == "message" else _RESPONSE_COUNTS
        for key in keys:
            if value.get(key) is not None:
                self.native[key] = _count(value[key])
        if self.protocol == "responses":
            for detail, keys in _RESPONSE_DETAILS:
                if value.get(detail) is not None:
                    native = _object(value[detail])
                    for key in keys:
                        if native.get(key) is not None:
                            self.native.setdefault(detail, {})[key] = _count(native[key])

    def read(self) -> Usage | None:
        if self.native is None:
            return None
        return usage_from_message(self.native) if self.protocol == "message" else usage_from_responses(self.native)

    def early(self) -> Usage | None:
        # The initial frame may carry an incomplete snapshot completed by the end.
        required = ("input_tokens", "output_tokens") if self.protocol == "message" else _RESPONSE_COUNTS
        return self.read() if self.native is not None and all(key in self.native for key in required) else None


def _finish_check(finish: Finish, calls: set[str]) -> None:
    if bool(calls) != (finish == Finish.TOOL_CALLS):
        _fail("The upstream finish reason disagrees with its complete tool output.")


@dataclass
class _MessageBlock:
    key: int
    tool: ToolHeader | None = None
    initial_args: bool = False
    fragments: list[str] = field(default_factory=list)


class _MessagesReader:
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


@dataclass
class _ResponsePart:
    fragments: list[str] = field(default_factory=list)
    text_done: bool = False
    closed: bool = False

    def verify(self, value: Any) -> None:
        if _output_text(value, "output_text") != "".join(self.fragments):
            _fail("Responses content snapshot disagrees with the streamed text.")


@dataclass
class _ResponseItem:
    id: str
    tool: ToolHeader | None = None
    content: list[_ResponsePart] = field(default_factory=list)
    arguments: list[str] = field(default_factory=list)
    arguments_done: bool = False
    closed: bool = False
    status: str | None = None

    def verify(self, raw: Any) -> None:
        item = _object(raw)
        kind = "message" if self.tool is None else "function_call"
        if item.get("id") != self.id or item.get("type") != kind:
            _fail("Responses output item identity changed mid-stream.")
        if self.tool is not None:
            _only(item, "type", "id", "call_id", "name", "arguments", "status")
            if item.get("call_id") != self.tool.call_id or item.get("name") != self.tool.name:
                _fail("Responses function call identity changed mid-stream.")
            if not self.arguments_done or item.get("arguments") != "".join(self.arguments):
                _fail("Responses function snapshot disagrees with the streamed arguments.")
            return
        _only(item, "type", "id", "role", "content", "status")
        if item.get("role") != "assistant":
            _fail("Only assistant Responses messages can be translated.")
        content = _array(item.get("content"))
        if len(content) != len(self.content):
            _fail("Responses message snapshot has missing or unexpected content parts.")
        for part, snapshot in zip(self.content, content):
            if not part.closed:
                _fail("Responses output item was closed before its content part.")
            part.verify(snapshot)


class _ResponsesReader:
    def __init__(self) -> None:
        self.id: str | None = None
        self.usage = _Usage("responses")
        self.budget = _Budget()
        self.items: list[_ResponseItem] = []
        self.calls: set[str] = set()
        self.item_ids: set[str] = set()
        self.part_count = 0

    def _resource(self, raw: Any) -> _JSON:
        value = _object(raw)
        if (value.get("error") is not None or value.get("previous_response_id") is not None
                or value.get("conversation") is not None or value.get("background") not in (None, False)
                or value.get("object") not in (None, "response")):
            _fail("Unsupported state or error in the upstream Responses resource.")
        if self.id is not None and value.get("id") != self.id:
            _fail("Responses ID changed mid-stream.")
        self.usage.merge(value.get("usage"))
        return value

    def _new_item(self, raw: Any, index: int) -> list[StreamEvent]:
        if index != len(self.items) or index >= _MAX_ITEMS:
            _fail("Responses output item indices are out of order or exceed the translation limit.")
        native = _object(raw)
        kind = native.get("type")
        ident = _text(native.get("id"), nonempty=True)
        if ident in self.item_ids:
            _fail("Duplicate Responses output item ID.")
        if native.get("status") not in (None, "in_progress"):
            _fail("Responses output item started in an invalid state.")
        self.item_ids.add(ident)
        self.budget.retain(ident)
        item = _ResponseItem(ident)
        self.items.append(item)
        if kind == "message":
            _only(native, "type", "id", "role", "content", "status")
            if native.get("role") != "assistant" or native.get("content") not in (None, []):
                _fail("Expected an initially empty assistant Responses output item.")
            return [OpenBlock(index)]
        if kind != "function_call":
            _fail("Unsupported Responses output item type.")
        _only(native, "type", "id", "call_id", "name", "arguments", "status")
        call_id = _text(native.get("call_id"), nonempty=True)
        name = _text(native.get("name"), nonempty=True)
        if call_id in self.calls or len(self.calls) >= _MAX_TOOLS:
            _fail("Responses function call IDs are duplicated or exceed the translation limit.")
        self.calls.add(call_id)
        self.budget.retain(call_id)
        self.budget.retain(name)
        item.tool = ToolHeader(call_id, name)
        args = _text(native.get("arguments", ""))
        self.budget.add(item.arguments, args)
        return [OpenBlock(index, item.tool), Fragment(index, args)] if args else [OpenBlock(index, item.tool)]

    def _item(self, index: int, payload: _JSON) -> _ResponseItem:
        if index >= len(self.items) or self.items[index].closed:
            _fail("Responses event refers to a missing or closed output item.")
        item = self.items[index]
        if payload.get("item_id") not in (None, item.id):
            _fail("Responses event item ID disagrees with its index.")
        return item

    def _text_part(self, kind: str, item: _ResponseItem, index: int, payload: _JSON) -> list[StreamEvent]:
        if item.tool is not None:
            _fail("Responses text event refers to a function call.")
        content_index = _count(payload.get("content_index"))
        if kind == "response.content_part.added":
            if (content_index != len(item.content) or self.part_count >= _MAX_ITEMS
                    or (item.content and not item.content[-1].closed)):
                _fail("Responses content parts overlap or exceed the translation limit.")
            part = _ResponsePart()
            self.part_count += 1
            item.content.append(part)
            text = _output_text(payload.get("part"), "output_text")
            self.budget.add(part.fragments, text)
            return [Fragment(index, text)] if text else []
        if content_index >= len(item.content) or item.content[content_index].closed:
            _fail("Responses event refers to a missing or closed content part.")
        part = item.content[content_index]
        if payload.get("logprobs") not in (None, []) or payload.get("annotations") not in (None, []):
            _fail("Responses annotations or logprobs are unsupported.")
        if kind == "response.output_text.delta" and not part.text_done:
            text = _text(payload.get("delta"))
            self.budget.add(part.fragments, text)
            return [Fragment(index, text)] if text else []
        if kind == "response.output_text.done" and not part.text_done:
            if payload.get("text") != "".join(part.fragments):
                _fail("Responses text completion disagrees with the streamed text.")
            part.text_done = True
            return []
        if kind == "response.content_part.done" and part.text_done:
            part.verify(payload.get("part"))
            part.closed = True
            return []
        _fail("Responses text events are out of order.")

    def _arguments(self, kind: str, item: _ResponseItem, index: int, payload: _JSON) -> list[StreamEvent]:
        if item.tool is None or item.arguments_done:
            _fail("Responses function event refers to a non-function or closed item.")
        if payload.get("name") not in (None, item.tool.name) or payload.get("call_id") not in (None, item.tool.call_id):
            _fail("Responses function event disagrees with its tool identity.")
        if kind == "response.function_call_arguments.delta":
            args = _text(payload.get("delta"))
            self.budget.add(item.arguments, args)
            return [Fragment(index, args)] if args else []
        args = "".join(item.arguments)
        if payload.get("arguments") != args:
            _fail("Responses function completion disagrees with the streamed arguments.")
        _object(_json(args))
        item.arguments_done = True
        return []

    def _final(self, kind: str, value: _JSON) -> list[StreamEvent]:
        status = "completed" if kind == "response.completed" else "incomplete"
        if value.get("status") != status or any(not item.closed for item in self.items):
            _fail("Responses terminal event has an inconsistent status or unclosed output items.")
        output = _array(value.get("output"))
        if len(output) != len(self.items):
            _fail("Responses terminal event has missing or unexpected output items.")
        for item, raw in zip(self.items, output):
            item.verify(raw)
            final_status = raw.get("status")
            if final_status not in (None, "completed", status) or (item.status is not None and final_status not in (None, item.status)):
                _fail("Responses terminal event disagrees with an output item status.")
            if item.status == "incomplete" and status == "completed":
                _fail("A completed response contains an incomplete item.")
        if status == "incomplete":
            if _object(value.get("incomplete_details")).get("reason") != "max_output_tokens":
                _fail("Unsupported Responses incomplete reason.")
            finish = Finish.LENGTH
        else:
            if value.get("incomplete_details") is not None:
                _fail("Completed Responses stream has incomplete details.")
            finish = Finish.TOOL_CALLS if self.calls else Finish.STOP
        _finish_check(finish, self.calls)
        return [End(finish, self.usage.read(), self.usage.native)]

    def feed(self, event: str, payload: _JSON) -> list[StreamEvent]:
        kind = _text(payload.get("type"))
        if event not in ("", "message", kind):
            _fail("Responses SSE event name disagrees with the payload type.")
        if kind == "response.created":
            if self.id is not None:
                _fail("Responses stream started more than once.")
            resource = self._resource(payload.get("response"))
            if resource.get("status") not in (None, "queued", "in_progress") or resource.get("output") not in (None, []):
                _fail("Invalid Responses stream start.")
            self.id = _text(resource.get("id"), nonempty=True)
            return [Begin(self.id, _date(resource.get("created_at")), self.usage.early())]
        if self.id is None:
            _fail("Missing response.created in the upstream stream.")
        if kind in ("response.in_progress", "response.completed", "response.incomplete"):
            resource = self._resource(payload.get("response"))
            if kind == "response.in_progress":
                if resource.get("status") not in (None, "in_progress") or resource.get("output") not in (None, []):
                    _fail("Invalid response.in_progress event.")
                return []
            return self._final(kind, resource)
        index = _count(payload.get("output_index"))
        if kind == "response.output_item.added":
            return self._new_item(payload.get("item"), index)
        item = self._item(index, payload)
        if kind == "response.output_item.done":
            snapshot = _object(payload.get("item"))
            item.verify(snapshot)
            status = snapshot.get("status")
            if status not in (None, "completed", "incomplete"):
                _fail("Responses output item closed in an invalid state.")
            item.status = status
            item.closed = True
            return [CloseBlock(index, "".join(item.arguments) if item.tool is not None else None)]
        if kind in ("response.content_part.added", "response.content_part.done", "response.output_text.delta", "response.output_text.done"):
            return self._text_part(kind, item, index, payload)
        if kind in ("response.function_call_arguments.delta", "response.function_call_arguments.done"):
            return self._arguments(kind, item, index, payload)
        _fail("Unsupported Responses stream event.")


def _message_event(kind: str, **fields: Any) -> bytes:
    return encode_frame({"type": kind, **fields}, kind)


@dataclass
class _QueuedBlock:
    tool: ToolHeader | None
    queued: list[str] = field(default_factory=list)
    started: bool = False
    closed: bool = False


class _MessagesWriter:
    def __init__(self, model: str) -> None:
        self.model = model
        self.pending: dict[int, _QueuedBlock] = {}
        self.next_block = 0

    def _fragment(self, key: int, block: _QueuedBlock, value: str) -> bytes:
        delta = {"type": "text_delta", "text": value} if block.tool is None else {"type": "input_json_delta", "partial_json": value}
        return _message_event("content_block_delta", index=key, delta=delta)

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
                output.append(_message_event("content_block_start", index=key, content_block=native))
                output.extend(self._fragment(key, block, value) for value in block.queued)
                block.queued.clear()
            if not block.closed:
                break
            output.append(_message_event("content_block_stop", index=key))
            del self.pending[key]
            self.next_block += 1
        return output

    def feed(self, event: StreamEvent) -> list[bytes]:
        if isinstance(event, Begin):
            usage = usage_to_message(event.usage) if event.usage is not None else {"input_tokens": 0, "output_tokens": 0}
            return [_message_event("message_start", message={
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
            _message_event("message_delta", delta={"stop_reason": reason, "stop_sequence": None}, usage=usage),
            _message_event("message_stop"),
        ]


def _response_text(text: str) -> _JSON:
    return {"type": "output_text", "text": text, "annotations": [], "logprobs": []}


@dataclass
class _EmittedItem:
    index: int
    id: str
    tool: ToolHeader | None
    parts: list[str] = field(default_factory=list)
    arguments: str | None = None

    def snapshot(self, status: str) -> _JSON:
        base = {"id": self.id, "status": status}
        if self.tool is None:
            return {**base, "type": "message", "role": "assistant", "content": [_response_text(text) for text in self.parts]}
        return {**base, "type": "function_call", "call_id": self.tool.call_id, "name": self.tool.name,
                "arguments": self.arguments if self.arguments is not None else ""}


@dataclass
class _ActivePart:
    key: int
    item: _EmittedItem
    fragments: list[str] = field(default_factory=list)


class _ResponsesWriter:
    def __init__(self, model: str, request_echo: _JSON | None) -> None:
        self.native = _ResponsesRenderer(model, request_echo)
        self.budget = _Budget()
        self.items: list[_EmittedItem] = []
        self.reserved: set[str] = set()
        self.active: _ActivePart | None = None

    def _new(self, tool: ToolHeader | None) -> _EmittedItem:
        index = len(self.items)
        if tool is not None:
            if tool.call_id in self.reserved and tool.call_id != self.native.id:
                _fail("Messages tool call ID conflicts with a generated Responses item ID.")
            self.reserved.add(tool.call_id)
        ident = response_item_id("msg" if tool is None else "fc", self.native.id, index, self.reserved)
        item = _EmittedItem(index, ident, tool)
        self.items.append(item)
        return item

    def _item_event(self, kind: str, item: _EmittedItem, **fields: Any) -> bytes:
        return self.native.emit(kind, output_index=item.index, item_id=item.id, **fields)

    def _open(self, event: OpenBlock) -> list[bytes]:
        output = []
        if event.tool is None and self.items and self.items[-1].tool is None:
            item = self.items[-1]
        else:
            item = self._new(event.tool)
            output.append(self.native.emit("response.output_item.added", output_index=item.index, item=item.snapshot("in_progress")))
        self.active = _ActivePart(event.key, item)
        if event.tool is None:
            output.append(self._item_event("response.content_part.added", item, content_index=len(item.parts), part=_response_text("")))
        return output

    def _fragment(self, event: Fragment, active: _ActivePart) -> list[bytes]:
        item = active.item
        if item.tool is not None:
            return [self._item_event("response.function_call_arguments.delta", item, delta=event.value)]
        self.budget.add(active.fragments, event.value)
        return [self._item_event("response.output_text.delta", item, content_index=len(item.parts), delta=event.value, logprobs=[])]

    def _close(self, event: CloseBlock, active: _ActivePart) -> list[bytes]:
        item = active.item
        self.active = None
        if item.tool is not None:
            if event.arguments is None:
                _fail("Missing complete function arguments for Responses output.")
            item.arguments = event.arguments
            return [self._item_event("response.function_call_arguments.done", item, name=item.tool.name, arguments=event.arguments)]
        text = "".join(active.fragments)
        content_index = len(item.parts)
        item.parts.append(text)
        return [
            self._item_event("response.output_text.done", item, content_index=content_index, text=text, logprobs=[]),
            self._item_event("response.content_part.done", item, content_index=content_index, part=_response_text(text)),
        ]

    def feed(self, event: StreamEvent) -> list[bytes]:
        if isinstance(event, Begin):
            self.reserved.add(event.response_id)
            return self.native.start(event.response_id, event.created_at)
        if isinstance(event, OpenBlock):
            return self._open(event)
        if isinstance(event, End):
            if self.active is not None:
                _fail("Messages terminated with an open Responses output part.")
            status = "incomplete" if event.finish == Finish.LENGTH else "completed"
            snapshots = [item.snapshot(status) for item in self.items]
            # The source stop reason is only known now; close item statuses and
            # terminal snapshots consistently while text/argument deltas are live.
            output = [self.native.emit("response.output_item.done", output_index=i, item=item) for i, item in enumerate(snapshots)]
            usage = usage_to_responses(event.usage) if event.usage is not None else None
            output.append(self.native.emit(f"response.{status}", response=self.native.envelope(status, snapshots, usage)))
            return output
        active = self.active
        if active is None or active.key != event.key:
            _fail("Messages event refers to a missing Responses output part.")
        return self._fragment(event, active) if isinstance(event, Fragment) else self._close(event, active)


async def translate_stream(
    chunks: AsyncIterable[bytes | str],
    source: str,
    target: str,
    model: str,
    *,
    on_terminal: Callable[[bool], None] | None = None,
    include_chat_usage: bool = False,
    request_echo: _JSON | None = None,
    on_native_usage: Callable[[_JSON], None] | None = None,
) -> AsyncIterator[bytes]:
    """Convert native events through typed neutral events; caller owns cleanup.

    The optional usage callback receives the parsed source-native ``{"usage": ...}``
    before terminal success. Chat usage options do not affect this direct pair.
    """
    if (source, target) not in (("message", "responses"), ("responses", "message")):
        raise ValueError("Expected distinct 'message' and 'responses' protocols.")
    upstream = aiter(chunks)
    incoming = frames(upstream, require_clean_eof=True)
    reader = _MessagesReader() if source == "message" else _ResponsesReader()
    writer = _MessagesWriter(model) if target == "message" else _ResponsesWriter(model, request_echo)
    emitted = 0
    finished = False
    try:
        async for kind, data in incoming:
            if kind in ("error", "response.failed", "response.cancelled"):
                _fail("The upstream stream reported an error.")
            payload = _object(_json(data))
            if payload.get("type") in ("error", "response.failed", "response.cancelled") or payload.get("error") is not None:
                _fail("The upstream stream reported an error.")
            events = reader.feed(kind, payload)
            for event in events:
                output = writer.feed(event)
                finished = isinstance(event, End)
                if isinstance(event, End) and event.native_usage is not None and on_native_usage is not None:
                    native_usage = {key: value.copy() if isinstance(value, dict) else value for key, value in event.native_usage.items()}
                    on_native_usage({"usage": native_usage})
                for i, piece in enumerate(output):
                    if finished and i == len(output) - 1 and on_terminal is not None:
                        on_terminal(True)
                    emitted += 1
                    yield piece
            if finished:
                break
        else:
            _fail("The upstream stream ended before its required terminal event.")
    except (StreamProtocolError, UnsupportedProtocolFeature, UnicodeError, RecursionError) as exc:
        reason = str(exc) if isinstance(exc, (StreamProtocolError, UnsupportedProtocolFeature)) else "Invalid encoding or JSON in the upstream stream."
        if on_terminal is not None:
            on_terminal(False)
        if isinstance(writer, _ResponsesWriter):
            writer.native.sequence = emitted
            yield writer.native.emit("error", code="stream_translation_error", message=reason, param=None)
        else:
            yield _message_event("error", error={"type": "api_error", "message": reason})
        return
    finally:
        await incoming.aclose()

    # A valid explicit lifecycle terminal commits success. Consume the rest
    # of the source for transport accounting without forwarding extra bytes.
    try:
        while True:
            await anext(upstream)
    except Exception:
        return
