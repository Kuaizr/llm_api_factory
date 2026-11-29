"""Bounded, incremental SSE translation for Responses and Chat Completions."""

import hashlib
import json
import time
from collections.abc import AsyncIterable, AsyncIterator, Callable
from copy import deepcopy
from dataclasses import dataclass, field
from math import isfinite
from typing import Any

from .sse import StreamProtocolError, encode_frame, frames

_JSON = dict[str, Any]
_DONE = b"data: [DONE]\n\n"
_MAX_ITEMS = 256
_MAX_TOOLS = 128
_MAX_BYTES = 4 << 20
_MAX_PARTS = 65_536
_REQUEST_ECHO_FIELDS = (
    "instructions", "max_output_tokens", "parallel_tool_calls", "temperature", "top_p", "tool_choice", "tools",
)


def _bad(message: str) -> None:
    raise StreamProtocolError(message)


def _obj(value: Any) -> _JSON:
    if not isinstance(value, dict):
        raise StreamProtocolError("Expected a JSON object in the upstream stream.")
    return value


def _list(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise StreamProtocolError("Expected a JSON array in the upstream stream.")
    return value


def _str(value: Any, *, nonempty: bool = False) -> str:
    if not isinstance(value, str) or (nonempty and not value):
        raise StreamProtocolError("Invalid text or identifier in the upstream stream.")
    return value


def _int(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise StreamProtocolError("Invalid counter or index in the upstream stream.")
    return value


def _timestamp(value: Any) -> int:
    if value is None:
        return int(time.time())
    if type(value) not in (int, float) or value < 0 or (type(value) is float and not isfinite(value)):
        raise StreamProtocolError("Invalid timestamp in the upstream stream.")
    return int(value)


def _usage_detail(value: Any, field: str, limit: int) -> int | None:
    if value is None:
        return None
    details = _obj(value)
    if details.get(field) is None:
        return None
    counter = _int(details[field])
    if counter > limit:
        _bad("A usage detail exceeds its token total in the upstream stream.")
    return counter


def _json(data: str) -> Any:
    def invalid_constant(_: str) -> None:
        _bad("Invalid JSON constant in the upstream stream.")

    try:
        return json.loads(data, parse_constant=invalid_constant)
    except (ValueError, RecursionError) as exc:
        raise StreamProtocolError("Invalid JSON in the upstream stream.") from exc


def _arguments(value: str) -> str:
    if not isinstance(_json(value), dict):
        raise StreamProtocolError("Function arguments must be a complete JSON object.")
    return value


@dataclass
class _Budget:
    bytes: int = 0
    parts: int = 0

    def add(self, text: str) -> None:
        self.bytes += len(text.encode("utf-8", errors="surrogatepass"))
        self.parts += 1
        if self.bytes > _MAX_BYTES or self.parts > _MAX_PARTS:
            _bad("Buffered Responses translation state exceeds its limit.")

    def append(self, parts: list[str], text: str) -> None:
        if text:
            self.add(text)
            parts.append(text)


def _empty_features(obj: _JSON, *names: str) -> None:
    if any(obj.get(name) not in (None, "", []) for name in names):
        _bad("Unsupported feature in the upstream stream.")


def _responses_usage(value: Any) -> _JSON | None:
    if value is None:
        return None
    usage = _obj(value)
    prompt = _int(usage.get("input_tokens"))
    completion = _int(usage.get("output_tokens"))
    result: _JSON = {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}
    if usage.get("total_tokens") is not None and _int(usage["total_tokens"]) != prompt + completion:
        _bad("Inconsistent Responses stream usage totals.")
    cached = _usage_detail(usage.get("input_tokens_details"), "cached_tokens", prompt)
    reasoning = _usage_detail(usage.get("output_tokens_details"), "reasoning_tokens", completion)
    if cached is not None:
        result["prompt_tokens_details"] = {"cached_tokens": cached}
    if reasoning is not None:
        result["completion_tokens_details"] = {"reasoning_tokens": reasoning}
    return result


class _ChatRenderer:
    def __init__(self, model: str, include_usage: bool) -> None:
        self.model = model
        self.include_usage = include_usage
        self.id = ""
        self.created = 0

    def base(self) -> _JSON:
        return {"id": self.id, "object": "chat.completion.chunk", "created": self.created, "model": self.model}

    def chunk(self, delta: _JSON, finish_reason: str | None = None) -> bytes:
        payload: _JSON = {**self.base(), "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}
        if self.include_usage:
            payload["usage"] = None
        return encode_frame(payload)

    def start(self, id_: str, created: Any) -> bytes:
        self.id = id_
        self.created = _timestamp(created)
        return self.chunk({"role": "assistant", "content": ""})

    def finish(self, reason: str, usage: _JSON | None) -> list[bytes]:
        output = [self.chunk({}, reason)]
        if self.include_usage and usage is not None:
            output.append(encode_frame({**self.base(), "choices": [], "usage": usage}))
        return [*output, _DONE]


@dataclass
class _TextPart:
    fragments: list[str] = field(default_factory=list)
    text_done: bool = False
    done: bool = False

    def verify(self, snapshot: Any) -> None:
        part = _obj(snapshot)
        if part.get("type") != "output_text" or part.get("text") != "".join(self.fragments):
            _bad("Responses text snapshot disagrees with the streamed text.")
        _empty_features(part, "annotations", "logprobs")


@dataclass
class _ResponseItem:
    id: str
    kind: str
    call_id: str | None = None
    name: str | None = None
    tool_index: int | None = None
    text_parts: list[_TextPart] = field(default_factory=list)
    arguments: list[str] = field(default_factory=list)
    arguments_done: bool = False
    done: bool = False
    status: str | None = None

    def verify(self, snapshot: Any) -> None:
        item = _obj(snapshot)
        if item.get("id") != self.id or item.get("type") != self.kind:
            _bad("Responses output item identity changed mid-stream.")
        if self.kind == "function_call":
            if item.get("call_id") != self.call_id or item.get("name") != self.name:
                _bad("Responses tool call identity changed mid-stream.")
            if not self.arguments_done or item.get("arguments") != "".join(self.arguments):
                _bad("Responses function arguments snapshot disagrees with the streamed arguments.")
        else:
            if item.get("role") != "assistant" or item.get("phase") is not None:
                _bad("Only unphased assistant Responses messages can be translated.")
            content = _list(item.get("content"))
            if len(content) != len(self.text_parts):
                _bad("Responses output item has missing or unexpected content parts.")
            for part, native in zip(self.text_parts, content):
                if not part.done:
                    _bad("Responses output item closed before its content part.")
                part.verify(native)


class _ResponsesToChat:
    def __init__(self, model: str, include_usage: bool) -> None:
        self.chat = _ChatRenderer(model, include_usage)
        self.items: list[_ResponseItem] = []
        self.item_ids: set[str] = set()
        self.call_ids: set[str] = set()
        self.budget = _Budget()
        self.part_count = 0
        self.message_item: _ResponseItem | None = None

    def _call(self, item: _ResponseItem, arguments: str, *, initial: bool = False) -> bytes:
        call: _JSON = {"index": item.tool_index, "function": {"arguments": arguments}}
        if initial:
            call.update(id=item.call_id, type="function")
            call["function"]["name"] = item.name
        return self.chat.chunk({"tool_calls": [call]})

    def _item(self, payload: _JSON) -> _ResponseItem:
        index = _int(payload.get("output_index"))
        if index >= len(self.items) or self.items[index].done:
            raise StreamProtocolError("Responses event references a missing or closed output item.")
        item = self.items[index]
        if payload.get("item_id") not in (None, item.id):
            _bad("Responses output item ID disagrees with its index.")
        return item

    def _add_item(self, payload: _JSON) -> list[bytes]:
        if _int(payload.get("output_index")) != len(self.items) or len(self.items) >= _MAX_ITEMS:
            _bad("Responses output item indices are out of order or exceed the translation limit.")
        value = _obj(payload.get("item"))
        kind = _str(value.get("type"))
        ident = _str(value.get("id"), nonempty=True)
        if ident in self.item_ids:
            _bad("Duplicate Responses output item ID.")
        item = _ResponseItem(id=ident, kind=kind)
        self.item_ids.add(ident)
        self.budget.add(ident)
        self.items.append(item)
        if value.get("status") not in (None, "in_progress"):
            _bad("Responses output item started in an invalid state.")
        if kind == "message":
            if (self.message_item is not None or value.get("role") != "assistant"
                    or value.get("content") != [] or value.get("phase") is not None):
                _bad("Only one initially empty assistant Responses message is supported.")
            self.message_item = item
            return []
        if kind != "function_call":
            _bad("Unsupported Responses output item type.")
        call_id = _str(value.get("call_id"), nonempty=True)
        name = _str(value.get("name"), nonempty=True)
        if call_id in self.call_ids or len(self.call_ids) >= _MAX_TOOLS:
            _bad("Responses function call IDs are duplicated or exceed the translation limit.")
        item.tool_index = len(self.call_ids)
        self.call_ids.add(call_id)
        self.budget.add(call_id)
        self.budget.add(name)
        item.call_id, item.name = call_id, name
        arguments = _str(value.get("arguments", ""))
        self.budget.append(item.arguments, arguments)
        return [self._call(item, arguments, initial=True)]

    def _text(self, event: str, payload: _JSON, item: _ResponseItem) -> list[bytes]:
        if item.kind != "message":
            _bad("Responses text event references a non-message output item.")
        index = _int(payload.get("content_index"))
        if event == "response.content_part.added":
            if index != len(item.text_parts) or self.part_count >= _MAX_ITEMS or (index and not item.text_parts[-1].done):
                _bad("Responses content parts overlap or exceed the translation limit.")
            native = _obj(payload.get("part"))
            if native.get("type") != "output_text":
                _bad("Unsupported Responses content part type.")
            _empty_features(native, "annotations", "logprobs")
            text = _str(native.get("text"))
            part = _TextPart()
            self.part_count += 1
            item.text_parts.append(part)
            self.budget.append(part.fragments, text)
            return [self.chat.chunk({"content": text})] if text else []
        if index >= len(item.text_parts) or item.text_parts[index].done:
            _bad("Responses event references a missing or closed content part.")
        part = item.text_parts[index]
        _empty_features(payload, "logprobs", "annotations")
        if event == "response.output_text.delta" and not part.text_done:
            delta = _str(payload.get("delta"))
            self.budget.append(part.fragments, delta)
            return [self.chat.chunk({"content": delta})] if delta else []
        if event == "response.output_text.done" and not part.text_done:
            if payload.get("text") != "".join(part.fragments):
                _bad("Responses text done event disagrees with streamed text.")
            part.text_done = True
            return []
        if event == "response.content_part.done" and part.text_done:
            part.verify(payload.get("part"))
            part.done = True
            return []
        raise StreamProtocolError("Responses text events are out of order.")

    def _tool(self, event: str, payload: _JSON, item: _ResponseItem) -> list[bytes]:
        if item.kind != "function_call" or item.arguments_done:
            _bad("Responses function event references a non-function or closed item.")
        if payload.get("name") not in (None, item.name) or payload.get("call_id") not in (None, item.call_id):
            _bad("Responses function event disagrees with its tool identity.")
        if event == "response.function_call_arguments.delta":
            delta = _str(payload.get("delta"))
            self.budget.append(item.arguments, delta)
            return [self._call(item, delta)] if delta else []
        if payload.get("arguments") != "".join(item.arguments):
            _bad("Responses function done event disagrees with the streamed arguments.")
        item.arguments_done = True
        return []

    def _terminal(self, event: str, response: _JSON) -> list[bytes]:
        status = "completed" if event == "response.completed" else "incomplete"
        if response.get("status") != status or response.get("error") is not None or any(not item.done for item in self.items):
            _bad("Responses terminal event disagrees with the output state.")
        output = _list(response.get("output"))
        if len(output) != len(self.items) or (status == "completed" and not output):
            _bad("Responses terminal event has missing or unexpected output items.")
        for item, snapshot in zip(self.items, output):
            item.verify(snapshot)
            final_status = snapshot.get("status")
            if final_status not in (None, "completed", status) or (
                item.status is not None and final_status not in (None, item.status)
            ):
                _bad("Responses output item status disagrees with the terminal event.")
            if status == "completed" and item.kind == "function_call":
                _arguments(snapshot["arguments"])
        if status == "incomplete":
            if _obj(response.get("incomplete_details")).get("reason") != "max_output_tokens":
                _bad("Unsupported Responses incomplete reason.")
            reason = "length"
        else:
            if response.get("incomplete_details") is not None:
                _bad("Responses completion contains inconsistent incomplete details.")
            reason = "tool_calls" if self.call_ids else "stop"
        return self.chat.finish(reason, _responses_usage(response.get("usage")))

    def feed(self, event: str, payload: _JSON) -> tuple[list[bytes], bool]:
        kind = _str(payload.get("type"))
        if event not in ("", "message", kind):
            _bad("Responses SSE event name disagrees with its payload type.")
        if kind == "response.created":
            native = _obj(payload.get("response"))
            if self.chat.id or native.get("output", []) != [] or native.get("status") not in (None, "in_progress"):
                _bad("Invalid initial state in the Responses stream.")
            return [self.chat.start(_str(native.get("id"), nonempty=True), native.get("created_at"))], False
        if not self.chat.id:
            _bad("Missing response.created in the upstream stream.")
        if kind in ("response.in_progress", "response.completed", "response.incomplete"):
            response = _obj(payload.get("response"))
            if response.get("id") != self.chat.id:
                _bad("Responses ID changed mid-stream.")
            if kind == "response.in_progress":
                if response.get("status") not in (None, "in_progress"):
                    _bad("Invalid response.in_progress status.")
                return [], False
            return self._terminal(kind, response), True
        if kind == "response.output_item.added":
            return self._add_item(payload), False
        if kind == "response.output_item.done":
            item = self._item(payload)
            snapshot = _obj(payload.get("item"))
            item.verify(snapshot)
            status = snapshot.get("status")
            if status not in (None, "completed", "incomplete"):
                _bad("Responses output item closed in an invalid state.")
            item.status = status
            item.done = True
            return [], False
        if kind in ("response.content_part.added", "response.content_part.done", "response.output_text.delta", "response.output_text.done"):
            return self._text(kind, payload, self._item(payload)), False
        if kind in ("response.function_call_arguments.delta", "response.function_call_arguments.done"):
            return self._tool(kind, payload, self._item(payload)), False
        raise StreamProtocolError("Unsupported Responses stream event.")


def _chat_usage(value: Any) -> _JSON:
    usage = _obj(value)
    prompt = _int(usage.get("prompt_tokens"))
    completion = _int(usage.get("completion_tokens"))
    if usage.get("total_tokens") is not None and _int(usage["total_tokens"]) != prompt + completion:
        _bad("Inconsistent Chat stream usage totals.")
    cached = _usage_detail(usage.get("prompt_tokens_details"), "cached_tokens", prompt)
    reasoning = _usage_detail(usage.get("completion_tokens_details"), "reasoning_tokens", completion)
    return {
        "input_tokens": prompt,
        "input_tokens_details": {"cached_tokens": cached if cached is not None else 0},
        "output_tokens": completion,
        "output_tokens_details": {"reasoning_tokens": reasoning if reasoning is not None else 0},
        "total_tokens": prompt + completion,
    }


class _ResponsesRenderer:
    def __init__(self, model: str, request_echo: _JSON | None) -> None:
        self.model = model
        self.id = ""
        self.created_at = 0
        self.sequence = 0
        self.item_ids: set[str] = set()
        self.echo = deepcopy({key: request_echo[key] for key in _REQUEST_ECHO_FIELDS if key in request_echo}) if request_echo else {}

    def emit(self, event: str, **fields: Any) -> bytes:
        sequence = self.sequence
        self.sequence += 1
        return encode_frame({"type": event, "sequence_number": sequence, **fields}, event)

    def start(self, id_: str, created: Any) -> list[bytes]:
        self.id = id_
        self.created_at = _timestamp(created)
        response = self.envelope("in_progress", [], None)
        return [self.emit("response.created", response=response), self.emit("response.in_progress", response=response)]

    def item_id(self, prefix: str, index: int, call_ids: set[str]) -> str:
        salt = 0
        while True:
            seed = f"{self.id}:{index}:{salt}".encode("utf-8", errors="surrogatepass")
            ident = f"{prefix}_{hashlib.sha256(seed).hexdigest()[:32]}"
            if ident != self.id and ident not in self.item_ids and ident not in call_ids:
                self.item_ids.add(ident)
                return ident
            salt += 1

    def envelope(self, status: str, output: list[_JSON], usage: _JSON | None) -> _JSON:
        return {
            "id": self.id, "object": "response", "created_at": self.created_at,
            "status": status, "model": self.model, "output": output, "error": None,
            "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None,
            "usage": usage, "instructions": None, "metadata": {}, "parallel_tool_calls": True,
            "temperature": None, "top_p": None, "tool_choice": "auto", "tools": [],
            "previous_response_id": None, "store": False, "truncation": "disabled",
            "text": {"format": {"type": "text"}},
            **self.echo,
        }


@dataclass
class _RenderedItem:
    id: str
    index: int
    call_id: str | None = None
    name: str | None = None
    parts: list[str] = field(default_factory=list)

    def text_part(self, *, starting: bool = False) -> _JSON:
        return {"type": "output_text", "text": "" if starting else "".join(self.parts), "annotations": [], "logprobs": []}

    def snapshot(self, status: str, *, starting: bool = False) -> _JSON:
        if self.call_id is None:
            return {"type": "message", "id": self.id, "status": status, "role": "assistant",
                    "content": [] if starting else [self.text_part()]}
        return {"type": "function_call", "id": self.id, "status": status, "call_id": self.call_id,
                "name": self.name, "arguments": "" if starting else "".join(self.parts)}


@dataclass
class _PendingTool:
    call_id: str | None = None
    name: str | None = None
    fragments: list[str] = field(default_factory=list)
    rendered: _RenderedItem | None = None


class _ChatToResponses:
    def __init__(self, model: str, request_echo: _JSON | None) -> None:
        self.native = _ResponsesRenderer(model, request_echo)
        self.budget = _Budget()
        self.message: _RenderedItem | None = None
        self.output: list[_RenderedItem] = []
        self.tools: dict[int, _PendingTool] = {}
        self.call_ids: set[str] = set()
        self.next_tool = 0
        self.stop: str | None = None
        self.usage: _JSON | None = None

    def _item_event(self, kind: str, item: _RenderedItem, **fields: Any) -> bytes:
        return self.native.emit(kind, item_id=item.id, output_index=item.index, **fields)

    def _args_event(self, item: _RenderedItem, fragment: str) -> bytes:
        return self._item_event("response.function_call_arguments.delta", item, delta=fragment)

    def _text(self, text: str) -> list[bytes]:
        output = []
        if self.message is None:
            index = len(self.output)
            self.message = _RenderedItem(self.native.item_id("msg", index, self.call_ids), index)
            self.output.append(self.message)
            output.append(self.native.emit("response.output_item.added", output_index=index,
                                           item=self.message.snapshot("in_progress", starting=True)))
            output.append(self._item_event("response.content_part.added", self.message, content_index=0,
                                           part=self.message.text_part(starting=True)))
        if text:
            self.budget.append(self.message.parts, text)
            output.append(self._item_event("response.output_text.delta", self.message, content_index=0,
                                           delta=text, logprobs=[]))
        return output

    def _tools(self, calls: list[Any]) -> list[bytes]:
        output = []
        for raw in calls:
            call = _obj(raw)
            index = _int(call.get("index"))
            if index >= _MAX_TOOLS or call.get("type") not in (None, "function"):
                _bad("Unsupported Chat tool type or index.")
            tool = self.tools.setdefault(index, _PendingTool())
            if call.get("id") is not None:
                call_id = _str(call["id"], nonempty=True)
                if tool.call_id is None:
                    if call_id in self.call_ids or call_id in self.native.item_ids:
                        _bad("Duplicate or conflicting Chat tool call ID.")
                    self.budget.add(call_id)
                    tool.call_id = call_id
                    self.call_ids.add(call_id)
                elif tool.call_id != call_id:
                    _bad("Chat tool call ID changed mid-stream.")
            if call.get("function") is not None:
                fn = _obj(call["function"])
                if fn.get("name") is not None:
                    name = _str(fn["name"], nonempty=True)
                    if tool.name is None:
                        self.budget.add(name)
                        tool.name = name
                    elif tool.name != name:
                        _bad("Chat tool call name changed mid-stream.")
                if fn.get("arguments") is not None and (fragment := _str(fn["arguments"])):
                    self.budget.append(tool.fragments, fragment)
                    if tool.rendered is not None:
                        output.append(self._args_event(tool.rendered, fragment))
            while (pending := self.tools.get(self.next_tool)) is not None and pending.call_id and pending.name:
                item_index = len(self.output)
                ident = self.native.item_id("fc", item_index, self.call_ids)
                item = _RenderedItem(ident, item_index, pending.call_id, pending.name, pending.fragments)
                self.output.append(item)
                pending.rendered = item
                self.next_tool += 1
                output.append(self.native.emit("response.output_item.added", output_index=item_index,
                                               item=item.snapshot("in_progress", starting=True)))
                output.extend(self._args_event(item, fragment) for fragment in item.parts)
        return output

    def feed(self, payload: _JSON) -> list[bytes]:
        if payload.get("object") not in (None, "chat.completion.chunk"):
            _bad("Unsupported Chat stream object.")
        if payload.get("usage") is not None:
            self.usage = _chat_usage(payload["usage"])
        output = []
        if not self.native.id:
            output.extend(self.native.start(_str(payload.get("id"), nonempty=True), payload.get("created")))
        elif payload.get("id") not in (None, self.native.id):
            _bad("Chat completion ID changed mid-stream.")
        choices = _list(payload.get("choices"))
        if not choices:
            return output
        if len(choices) != 1 or _int(_obj(choices[0]).get("index", 0)) != 0:
            _bad("Multiple Chat choices cannot be translated to Responses.")
        if self.stop is not None:
            _bad("Chat stream sent a choice after its finish reason.")
        choice = choices[0]
        finish = choice.get("finish_reason")
        delta = choice.get("delta", {})
        delta = {} if delta is None and finish is not None else _obj(delta)
        _empty_features(choice, "logprobs")
        _empty_features(delta, "function_call", "refusal", "reasoning", "reasoning_content", "audio", "annotations")
        if delta.get("role") not in (None, "assistant"):
            _bad("Expected an assistant role in the Chat stream.")
        if delta.get("content") is not None and (text := _str(delta["content"])):
            output.extend(self._text(text))
        if delta.get("tool_calls") is not None:
            output.extend(self._tools(_list(delta["tool_calls"])))
        if finish is not None:
            if finish not in ("stop", "tool_calls", "length"):
                _bad("Unsupported Chat finish reason.")
            # Named tool choice can produce a native `stop`; finish() still
            # validates the complete argument object before publishing success.
            if finish == "tool_calls" and not self.tools:
                _bad("Chat finish reason disagrees with the tool data.")
            if self.next_tool != len(self.tools):
                _bad("Chat tool IDs, names, or indices are incomplete.")
            self.stop = finish
        return output

    def finish(self) -> list[bytes]:
        if not self.native.id or self.stop is None:
            _bad("Chat stream ended without a completion finish reason.")
        status = "incomplete" if self.stop == "length" else "completed"
        output = self._text("") if status == "completed" and not self.output else []
        snapshots: list[_JSON] = []
        for item in self.output:
            snapshot = item.snapshot(status)
            if item.call_id is None:
                part = snapshot["content"][0]
                output.append(self._item_event("response.output_text.done", item, content_index=0,
                                               text=part["text"], logprobs=[]))
                output.append(self._item_event("response.content_part.done", item, content_index=0, part=part))
            else:
                arguments = snapshot["arguments"]
                if status == "completed":
                    _arguments(arguments)
                output.append(self._item_event("response.function_call_arguments.done", item,
                                               name=item.name, arguments=arguments))
            output.append(self.native.emit("response.output_item.done", output_index=item.index, item=snapshot))
            snapshots.append(snapshot)
        output.append(self.native.emit(f"response.{status}", response=self.native.envelope(status, snapshots, self.usage)))
        return output


async def translate_stream(
    chunks: AsyncIterable[bytes | str],
    source: str,
    target: str,
    model: str,
    *,
    on_terminal: Callable[[bool], None] | None = None,
    include_chat_usage: bool = False,
    request_echo: _JSON | None = None,
) -> AsyncIterator[bytes]:
    """Translate a live cross-protocol stream; the caller owns transport cleanup.

    Responses output may echo allowlisted fields from the original, validated
    Responses request. Echo fields cannot override IDs, model, status or output.
    """
    if (source, target) not in (("responses", "chat"), ("chat", "responses")):
        raise ValueError("Expected distinct 'chat' and 'responses' protocols.")
    upstream = aiter(chunks)
    incoming = frames(upstream)
    responses = _ResponsesToChat(model, include_chat_usage) if source == "responses" else None
    chat = _ChatToResponses(model, request_echo) if source == "chat" else None
    emitted = 0
    try:
        async for event, data in incoming:
            if event in ("error", "response.failed", "response.cancelled"):
                _bad("The upstream stream reported an error.")
            if event == "ping" and chat is not None:
                continue
            if chat is not None and data.strip() == "[DONE]":
                output, done = chat.finish(), True
            else:
                payload = _obj(_json(data))
                if payload.get("type") in ("error", "response.failed", "response.cancelled") or payload.get("error") is not None:
                    _bad("The upstream stream reported an error.")
                if chat is not None:
                    output, done = chat.feed(payload), False
                else:
                    assert responses is not None
                    output, done = responses.feed(event, payload)
            for index, piece in enumerate(output):
                if done and index == len(output) - 1 and on_terminal is not None:
                    on_terminal(True)
                emitted += 1
                yield piece
            if done:
                break
        else:
            _bad("The upstream stream ended before its terminal event.")
    except (StreamProtocolError, UnicodeError, RecursionError) as exc:
        message = str(exc) if isinstance(exc, StreamProtocolError) else "Invalid encoding or JSON in the upstream stream."
        if on_terminal is not None:
            on_terminal(False)
        if chat is not None:
            chat.native.sequence = emitted
            yield chat.native.emit("error", code="stream_translation_error", message=message, param=None)
        else:
            yield encode_frame({"error": {"type": "api_error", "message": message, "code": "stream_translation_error", "param": None}})
        return
    finally:
        await incoming.aclose()

    # Deliver the logical terminal before draining; keep transport accounting
    # on natural EOF but do not forward bytes or a transport error after success.
    try:
        while True:
            await anext(upstream)
    except Exception:
        return
