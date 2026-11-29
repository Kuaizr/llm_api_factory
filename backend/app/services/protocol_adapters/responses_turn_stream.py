"""OpenAI Responses native SSE codec for neutral turn events."""

from dataclasses import dataclass, field
from typing import Any

from .responses_stream import _ResponsesRenderer
from .responses_turn import response_item_id, usage_to_responses
from .stream_codec import (
    _Budget, _JSON, _MAX_ITEMS, _MAX_TOOLS, _Usage, _array, _count, _date,
    _fail, _finish_check, _json, _object, _only, _output_text, _text,
)
from .stream_events import Begin, CloseBlock, End, Fragment, OpenBlock, StreamEvent, ToolHeader
from .turn import Finish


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


class ResponsesReader:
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


class ResponsesWriter:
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
