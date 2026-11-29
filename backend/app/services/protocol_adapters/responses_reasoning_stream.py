"""Collect one native Responses SSE result before exposing any of its output."""

import json
from collections.abc import AsyncIterable, AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from .sse import StreamProtocolError, frames

_MAX_BYTES = 4 << 20
_MAX_ITEMS = 256
_MAX_PARTS = 256
_TERMINALS = ("response.completed", "response.incomplete")
_TEXT_EVENTS = (
    "response.content_part.added", "response.content_part.done",
    "response.output_text.delta", "response.output_text.done",
)
_ARGUMENT_EVENTS = ("response.function_call_arguments.delta", "response.function_call_arguments.done")
_REASONING_EVENTS = (
    "response.reasoning_summary_part.added", "response.reasoning_summary_part.done",
    "response.reasoning_summary_text.delta", "response.reasoning_summary_text.done",
    "response.reasoning_text.delta", "response.reasoning_text.done",
)


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError


def _object(value: Any) -> dict:
    _require(isinstance(value, dict))
    return value


def _array(value: Any) -> list:
    _require(isinstance(value, list))
    return value


def _string(value: Any, *, nonempty: bool = False) -> str:
    _require(isinstance(value, str) and (not nonempty or bool(value)))
    # JSON accepts escaped lone surrogates; never return text that can't be sent as UTF-8.
    value.encode("utf-8")
    return value


def _index(value: Any, limit: int) -> int:
    _require(type(value) is int and 0 <= value < limit)
    return value


def _json(value: str) -> Any:
    def invalid_constant(_: str) -> None:
        raise ValueError

    def unique_object(pairs: list[tuple[str, Any]]) -> dict:
        result: dict = {}
        for key, obj in pairs:
            _require(key not in result)
            result[key] = obj
        return result

    return json.loads(value, parse_constant=invalid_constant, object_pairs_hook=unique_object)


async def _bounded(upstream: AsyncIterable[bytes | str]) -> AsyncIterator[bytes]:
    consumed = 0
    async for chunk in upstream:
        _require(isinstance(chunk, (bytes, str)))
        # Refuse oversized strings before allocating an encoded copy.
        _require(len(chunk) <= _MAX_BYTES - consumed)
        raw = chunk.encode("utf-8") if isinstance(chunk, str) else chunk
        consumed += len(raw)
        _require(consumed <= _MAX_BYTES)
        yield raw


def _part_text(raw: Any) -> str:
    part = _object(raw)
    _require(part.get("type") == "output_text")
    _require(set(part) <= {"type", "text", "annotations", "logprobs"})
    _require(all(part.get(key) in (None, []) for key in ("annotations", "logprobs")))
    return _string(part.get("text"))


def _summary_text(raw: Any) -> str:
    part = _object(raw)
    _require(set(part) == {"type", "text"} and part["type"] == "summary_text")
    return _string(part["text"])


@dataclass
class _Fragments:
    initial: str = ""
    deltas: list[str] = field(default_factory=list)
    final: str | None = None

    def add(self, delta: Any) -> None:
        _require(self.final is None)
        self.deltas.append(_string(delta))

    def verify(self, text: str) -> None:
        if self.final is not None:
            _require(text == self.final)
        elif self.deltas:
            _require(text == self.initial + "".join(self.deltas))
        else:
            _require(text.startswith(self.initial))

    def close(self, text: str) -> None:
        self.verify(text)
        self.final = text
        self.deltas.clear()


@dataclass
class _TextPart:
    text: _Fragments = field(default_factory=_Fragments)
    closed: bool = False


@dataclass
class _Item:
    id: str
    kind: str
    initial: dict
    arguments: _Fragments = field(default_factory=_Fragments)
    parts: list[_TextPart] = field(default_factory=list)
    done: dict | None = None

    def identity(self, item: dict) -> None:
        _require(item.get("id") == self.id and item.get("type") == self.kind)
        if self.kind == "message":
            _require(item.get("role") == "assistant")
            _require(item.get("phase") == self.initial.get("phase"))
        elif self.kind == "function_call":
            _require(all(item.get(key) == self.initial.get(key) for key in ("name", "call_id")))

    def text_event(self, kind: str, payload: dict) -> None:
        _require(self.kind == "message")
        _require(all(payload.get(key) in (None, []) for key in ("annotations", "logprobs")))
        index = _index(payload.get("content_index"), _MAX_PARTS)
        _require(index <= len(self.parts))
        if index == len(self.parts):
            self.parts.append(_TextPart())
        else:
            _require(kind != "response.content_part.added")
        part = self.parts[index]
        _require(not part.closed)
        if kind == "response.content_part.added":
            part.text.initial = _part_text(payload.get("part"))
        elif kind == "response.output_text.delta":
            part.text.add(payload.get("delta"))
        elif kind == "response.output_text.done":
            _require(part.text.final is None)
            part.text.close(_string(payload.get("text")))
        else:
            part.text.close(_part_text(payload.get("part")))
            part.closed = True

    def argument_event(self, kind: str, payload: dict) -> None:
        _require(self.kind == "function_call" and self.arguments.final is None)
        _require(all(payload.get(key) in (None, self.initial[key]) for key in ("name", "call_id")))
        if kind == "response.function_call_arguments.delta":
            self.arguments.add(payload.get("delta"))
        else:
            self.arguments.close(_string(payload.get("arguments")))

    def reasoning_event(self, kind: str, payload: dict) -> None:
        _require(self.kind == "reasoning")
        # Reasoning details may be present only as partial events. They never
        # build or substitute for the opaque state from native item snapshots.
        index_key = "summary_index" if kind.startswith("response.reasoning_summary_") else "content_index"
        _index(payload.get(index_key), _MAX_PARTS)
        if kind.startswith("response.reasoning_summary_part."):
            _summary_text(payload.get("part"))
        else:
            _string(payload.get("delta" if kind.endswith(".delta") else "text"))

    def close(self, item: dict) -> None:
        self.identity(item)
        _require(item.get("status") in (None, "completed", "incomplete"))
        if self.kind == "message":
            texts = [_part_text(part) for part in _array(item.get("content"))]
            _require(len(self.parts) <= len(texts) <= _MAX_PARTS)
            for part, text in zip(self.parts, texts):
                part.text.verify(text)
        elif self.kind == "function_call":
            args = _string(item.get("arguments"))
            self.arguments.verify(args)
        else:
            _reasoning_shape(item)
        self.done = item

    def reconcile(self, terminal: dict, status: str) -> None:
        assert self.done is not None  # Checked for all items before reconciliation.
        self.identity(terminal)
        final_status = terminal.get("status")
        done_status = self.done.get("status")
        _require(final_status in (None, "completed", status) and done_status in (None, "completed", status))
        _require(final_status is None or done_status is None or final_status == done_status)
        if self.kind == "reasoning":
            _merge_reasoning(self.initial, self.done, terminal)
            return
        if self.kind == "message":
            arrived = [_part_text(part) for part in _array(terminal.get("content"))]
            expected = [_part_text(part) for part in self.done["content"]]
            _require(arrived == expected)
            ignored_fields = {"content", "status"}
        else:
            _require(status == "completed" and terminal.get("arguments") == self.done["arguments"])
            _object(_json(terminal["arguments"]))
            ignored_fields = {"status"}
        # No native fields (such as tool attributes) may change between done
        # and terminal. A null optional field is equivalent to an omitted field.
        for key in (self.done.keys() | terminal.keys()) - ignored_fields:
            _require(self.done.get(key) == terminal.get(key))


def _reasoning_shape(item: dict) -> None:
    _require(set(item) <= {"type", "id", "status", "summary", "encrypted_content", "content"})
    _require(item.get("content") in (None, []))
    if item.get("encrypted_content") is not None:
        _string(item["encrypted_content"])
    if item.get("summary") is not None:
        parts = _array(item["summary"])
        _require(len(parts) <= _MAX_PARTS)
        for part in parts:
            _summary_text(part)


def _merge_reasoning(added: dict, done: dict, terminal: dict) -> None:
    _reasoning_shape(terminal)
    # OpenAI may reseal the same item between snapshots. Its terminal copy
    # is authoritative; an earlier copy is useful only when a newer one is
    # absent. All snapshots already share this item's verified ID and type.
    ciphertext = next((item["encrypted_content"] for item in (terminal, done, added) if item.get("encrypted_content")), None)
    _require(ciphertext is not None)
    terminal["encrypted_content"] = ciphertext

    early = added.get("summary") or []
    closed = done.get("summary") or []
    final = terminal.get("summary") or []
    _require(not closed or not final or closed == final)
    summary = final or closed or early
    _require(len(early) <= len(summary) and all(
        _summary_text(part).startswith(_summary_text(prefix)) for prefix, part in zip(early, summary)
    ))
    terminal["summary"] = summary


class _Collector:
    def __init__(self) -> None:
        self.id: str | None = None
        self.sequence: int | None = None
        self.in_progress = False
        self.items: list[_Item] = []
        self.ids: set[str] = set()
        self.calls: set[str] = set()
        self.terminal: dict | None = None

    def _resource(self, payload: dict) -> dict:
        response = _object(payload.get("response"))
        _require(response.get("object") in (None, "response"))
        _require(all(response.get(key) is None for key in ("error", "previous_response_id", "conversation")))
        _require(all(response.get(key) is None or response[key] is False for key in ("background", "store")))
        ident = _string(response.get("id"), nonempty=True)
        _require(self.id is None or ident == self.id)
        _require(payload.get("response_id") in (None, ident))
        return response

    def _add(self, payload: dict, index: int) -> None:
        _require(index == len(self.items))
        native = _object(payload.get("item"))
        ident = _string(native.get("id"), nonempty=True)
        kind = native.get("type")
        _require(ident not in self.ids and payload.get("item_id") in (None, ident))
        _require(kind in ("reasoning", "message", "function_call"))
        _require(native.get("status") in (None, "in_progress"))
        item = _Item(ident, kind, native)
        item.identity(native)
        if kind == "message":
            _require(native.get("content") in (None, []))
        elif kind == "function_call":
            call = _string(native.get("call_id"), nonempty=True)
            _string(native.get("name"), nonempty=True)
            _require(call not in self.calls)
            self.calls.add(call)
            item.arguments.initial = _string(native.get("arguments", ""))
        else:
            _reasoning_shape(native)
        self.ids.add(ident)
        self.items.append(item)

    def feed(self, event: str, payload: dict) -> None:
        kind = _string(payload.get("type"))
        _require(event in ("", "message", kind) and self.terminal is None and payload.get("error") is None)
        sequence = payload.get("sequence_number")
        if sequence is not None:
            _require(type(sequence) is int and sequence >= 0 and (self.sequence is None or sequence > self.sequence))
            self.sequence = sequence
        if kind == "response.created":
            _require(self.id is None)
            response = self._resource(payload)
            _require(response.get("status") in (None, "queued", "in_progress") and response.get("output") in (None, []))
            self.id = response["id"]
            return
        _require(self.id is not None and payload.get("response_id") in (None, self.id))
        if kind == "response.in_progress":
            _require(not self.in_progress and not self.items)
            response = self._resource(payload)
            _require(response.get("status") in (None, "in_progress") and response.get("output") in (None, []))
            self.in_progress = True
            return
        if kind in _TERMINALS:
            response = self._resource(payload)
            status = kind.removeprefix("response.")
            _require(response.get("status") == status)
            details = response.get("incomplete_details")
            if status == "incomplete":
                _require(_object(details).get("reason") == "max_output_tokens")
            else:
                _require(details is None)
            output = _array(response.get("output"))
            _require(len(output) == len(self.items) and all(item.done is not None for item in self.items))
            for item, final in zip(self.items, output):
                item.reconcile(_object(final), status)
            self.terminal = response
            return

        index = _index(payload.get("output_index"), _MAX_ITEMS)
        if kind == "response.output_item.added":
            self._add(payload, index)
            return
        _require(index < len(self.items))
        item = self.items[index]
        _require(item.done is None and payload.get("item_id") in (None, item.id))
        if kind == "response.output_item.done":
            item.close(_object(payload.get("item")))
        else:
            _require(payload.get("item_id") == item.id)
            if kind in _TEXT_EVENTS:
                item.text_event(kind, payload)
            elif kind in _ARGUMENT_EVENTS:
                item.argument_event(kind, payload)
            elif kind in _REASONING_EVENTS:
                item.reasoning_event(kind, payload)
            else:
                raise ValueError


async def _collect(upstream: AsyncIterable[bytes | str]) -> dict:
    collector = _Collector()
    bounded = _bounded(upstream)
    incoming = frames(bounded, require_clean_eof=True)
    try:
        async for event, data in incoming:
            collector.feed(event, _object(_json(data)))
        _require(collector.terminal is not None)
        return collector.terminal
    finally:
        await incoming.aclose()
        await bounded.aclose()


async def collect_response(upstream: AsyncIterable[bytes | str]) -> dict:
    """Return a native terminal Responses dict, with reconciled opaque reasoning.

    Reads to clean EOF before returning anything. The caller retains ownership of
    the upstream transport and is responsible for conversion before emission.
    """
    try:
        return await _collect(upstream)
    except Exception:
        # Neither provider payloads nor transport exceptions/causes are safe to
        # expose to clients. Cancellation is a BaseException and still propagates.
        pass
    raise StreamProtocolError("Invalid or incomplete upstream Responses stream.")
