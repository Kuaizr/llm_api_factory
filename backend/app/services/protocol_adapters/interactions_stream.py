"""Stateless Interactions ↔ Chat SSE using the Google Gen AI 3.6.1 event schema."""

import json
import math
import time
from collections.abc import AsyncIterable, AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, NoReturn

from . import interactions_chat as _codec
from .sse import StreamProtocolError, encode_frame, frames

_JSON = dict[str, Any]
_DONE = b"data: [DONE]\n\n"
_MAX_STEPS = 256
_MAX_TOOLS = 128
_MAX_RETAINED_BYTES = 4 << 20
_MAX_RETAINED_PARTS = 65_536
_USAGE_COUNTERS = {
    "initial_input_tokens", "total_input_tokens", "total_output_tokens", "total_thought_tokens",
    "total_tool_use_tokens", "total_cached_tokens", "total_tokens",
}
_LIFECYCLE_FIELDS = {"id", "status", "agent", "continuation_token", "created", "model", "object", "service_tier", "steps", "updated", "usage"}
_EVENT_FIELDS = {"event_type", "event_id"}


def _fail(message: str) -> NoReturn:
    raise StreamProtocolError(message)


def _object(value: Any) -> _JSON:
    if not isinstance(value, dict):
        _fail("Expected a JSON object in the upstream stream.")
    return value


def _array(value: Any) -> list[Any]:
    if not isinstance(value, list):
        _fail("Expected a JSON array in the upstream stream.")
    return value


def _string(value: Any, *, nonempty: bool = False) -> str:
    if not isinstance(value, str) or (nonempty and not value):
        _fail("Expected text or an identifier in the upstream stream.")
    return value


def _count(value: Any) -> int:
    if type(value) is not int or value < 0:
        _fail("Expected a nonnegative integer in the upstream stream.")
    return value


def _fields(value: _JSON, allowed: set[str]) -> None:
    if set(value) - allowed:
        _fail("Unsupported field in the upstream Interactions stream.")


def _chat_fields(value: _JSON, allowed: set[str]) -> None:
    if any(key not in allowed and field not in (None, [], "") for key, field in value.items()):
        _fail("Unsupported field in the upstream Chat stream.")


def _decode(data: str) -> Any:
    def invalid_constant(_: str) -> NoReturn:
        _fail("Invalid JSON numeric constant in the upstream stream.")

    def finite_float(raw: str) -> float:
        value = float(raw)
        if not math.isfinite(value):
            _fail("Invalid JSON number in the upstream stream.")
        return value

    def unique_object(pairs: list[tuple[str, Any]]) -> _JSON:
        value: _JSON = {}
        for key, item in pairs:
            if key in value:
                _fail("Duplicate JSON object key in the upstream stream.")
            value[key] = item
        return value

    try:
        return json.loads(data, parse_constant=invalid_constant, parse_float=finite_float, object_pairs_hook=unique_object)
    except (ValueError, RecursionError) as exc:
        raise StreamProtocolError("Invalid JSON in the upstream stream.") from exc


def _arguments(args: _JSON) -> str:
    return json.dumps(args, separators=(",", ":"))


def _text_content(value: Any) -> list[str]:
    if value is None:
        return []
    output = []
    for raw in _array(value):
        part = _object(raw)
        _fields(part, {"type", "text", "annotations"})
        if part.get("type") != "text" or part.get("annotations") not in (None, []):
            _fail("Only ordinary unannotated Interactions text is supported.")
        output.append(_string(part.get("text")))
    return output


@dataclass
class _Budget:
    bytes: int = 0
    parts: int = 0

    def retain(self, text: str) -> None:
        self.bytes += len(text.encode("utf-8", errors="surrogatepass"))
        self.parts += 1
        if self.bytes > _MAX_RETAINED_BYTES or self.parts > _MAX_RETAINED_PARTS:
            _fail("Buffered Interactions translation state exceeds its limit.")

    def append(self, target: list[str], text: str) -> None:
        if text:
            self.retain(text)
            target.append(text)


class _ChatRenderer:
    def __init__(self, model: str, include_usage: bool) -> None:
        self.model = model
        self.include_usage = include_usage
        self.id: str | None = None
        self.created = int(time.time())

    def base(self) -> _JSON:
        return {"id": self.id, "object": "chat.completion.chunk", "created": self.created, "model": self.model}

    def chunk(self, delta: _JSON, reason: str | None = None) -> bytes:
        payload = {**self.base(), "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
        if self.include_usage:
            payload["usage"] = None
        return encode_frame(payload)

    def start(self, interaction: _JSON) -> bytes:
        self.id = _string(interaction.get("id"), nonempty=True)
        if interaction.get("created") is not None:
            self.created = _codec.created_to_chat(interaction["created"])
        return self.chunk({"role": "assistant", "content": ""})

    def finish(self, reason: str, usage: _JSON | None) -> list[bytes]:
        output = [self.chunk({}, reason)]
        if self.include_usage and usage is not None:
            output.append(encode_frame({**self.base(), "choices": [], "usage": usage}))
        return [*output, _DONE]


@dataclass
class _Step:
    kind: str
    call_id: str | None = None
    name: str | None = None
    tool_index: int | None = None
    has_initial_arguments: bool = False
    fragments: list[str] = field(default_factory=list)
    closed: bool = False


class _InteractionsToChat:
    def __init__(self, model: str, include_usage: bool) -> None:
        self.render = _ChatRenderer(model, include_usage)
        self.steps: list[_Step] = []
        self.first_index: int | None = None
        self.call_ids: set[str] = set()
        self.budget = _Budget()
        self.usage: dict[str, int] | None = None
        self.advisory_status: str | None = None
        self.active_text = False

    def _usage(self, value: Any) -> None:
        if value is None:
            return
        usage = _object(value)
        if self.usage is None:
            self.usage = {}
        for key in _USAGE_COUNTERS:
            if usage.get(key) is not None:
                self.usage[key] = _count(usage[key])

    def _lifecycle(self, value: Any) -> _JSON:
        interaction = _object(value)
        _fields(interaction, _LIFECYCLE_FIELDS)
        if interaction.get("agent") is not None or interaction.get("continuation_token") is not None:
            _fail("Agent or resumable Interactions cannot be translated.")
        if interaction.get("object") not in (None, "interaction"):
            _fail("Invalid Interactions resource type.")
        ident = _string(interaction.get("id"), nonempty=True)
        if self.render.id is not None and self.render.id != ident:
            _fail("Interaction ID changed mid-stream.")
        self._usage(interaction.get("usage"))
        return interaction

    def _tool(self, step: _Step, arguments: str, *, initial: bool = False) -> bytes:
        delta: _JSON = {"index": step.tool_index, "function": {"arguments": arguments}}
        if initial:
            delta.update(id=step.call_id, type="function")
            delta["function"]["name"] = step.name
        return self.render.chunk({"tool_calls": [delta]})

    def _start(self, index: int, value: Any) -> list[bytes]:
        if self.first_index is None:
            self.first_index = index
        if index != self.first_index + len(self.steps) or index >= _MAX_STEPS:
            _fail("Interaction step indices are out of order or exceed the translation limit.")
        item = _object(value)
        kind = item.get("type")
        if kind == "model_output":
            _fields(item, {"type", "content", "error"})
            if item.get("error") is not None or self.active_text:
                _fail("Failed or overlapping Interactions model outputs cannot be translated.")
            step = _Step(kind)
            self.steps.append(step)
            self.active_text = True
            output = []
            for text in _text_content(item.get("content")):
                if text:
                    self.budget.append(step.fragments, text)
                    output.append(self.render.chunk({"content": text}))
            return output
        if kind != "function_call":
            _fail("Unsupported Interactions step type.")
        _fields(item, {"type", "id", "name", "arguments"})
        ident = _string(item.get("id"), nonempty=True)
        name = _string(item.get("name"), nonempty=True)
        if ident in self.call_ids or len(self.call_ids) >= _MAX_TOOLS:
            _fail("Interaction function call IDs are duplicated or exceed the translation limit.")
        args = _object(item.get("arguments"))
        step = _Step(kind, ident, name, len(self.call_ids), bool(args))
        self.call_ids.add(ident)
        self.steps.append(step)
        self.budget.retain(ident)
        self.budget.retain(name)
        argument_text = _arguments(args) if args else ""
        self.budget.append(step.fragments, argument_text)
        return [self._tool(step, argument_text, initial=True)]

    def _existing(self, index: int) -> _Step:
        relative = index - (self.first_index or 0)
        if not 0 <= relative < len(self.steps) or self.steps[relative].closed:
            _fail("Interaction event references a missing or closed step.")
        return self.steps[relative]

    def _delta(self, step: _Step, value: Any) -> list[bytes]:
        delta = _object(value)
        kind = delta.get("type")
        if step.kind == "model_output" and kind == "text":
            _fields(delta, {"type", "text"})
            text = _string(delta.get("text"))
            self.budget.append(step.fragments, text)
            return [self.render.chunk({"content": text})] if text else []
        if step.kind == "function_call" and kind == "arguments_delta" and not step.has_initial_arguments:
            _fields(delta, {"type", "arguments"})
            args = _string(delta.get("arguments")) if delta.get("arguments") is not None else ""
            self.budget.append(step.fragments, args)
            return [self._tool(step, args)] if args else []
        _fail("Unsupported Interactions step delta or opaque signature.")

    def _stop(self, step: _Step) -> list[bytes]:
        step.closed = True
        if step.kind == "model_output":
            self.active_text = False
            return []
        if not step.fragments:
            self.budget.append(step.fragments, "{}")
            return [self._tool(step, "{}")]
        _object(_decode("".join(step.fragments)))
        return []

    def _verify(self, step: _Step, raw: Any) -> None:
        value = _object(raw)
        if value.get("type") != step.kind:
            _fail("Interaction snapshot disagrees with streamed step types.")
        if step.kind == "model_output":
            _fields(value, {"type", "content", "error"})
            if value.get("error") is not None or "".join(_text_content(value.get("content"))) != "".join(step.fragments):
                _fail("Interaction snapshot disagrees with the streamed text.")
        else:
            _fields(value, {"type", "id", "name", "arguments"})
            if value.get("id") != step.call_id or value.get("name") != step.name or (
                _object(value.get("arguments")) != _object(_decode("".join(step.fragments)))
            ):
                _fail("Interaction snapshot disagrees with the streamed function call.")

    def feed(self, event: str, payload: _JSON) -> tuple[list[bytes], bool]:
        kind = _string(payload.get("event_type"))
        if event not in ("", "message", kind):
            _fail("Interactions SSE event name disagrees with its payload type.")
        if payload.get("event_id") is not None:
            _string(payload["event_id"], nonempty=True)
        if kind == "interaction.created":
            _fields(payload, _EVENT_FIELDS | {"interaction"})
            resource = self._lifecycle(payload.get("interaction"))
            if self.render.id is not None or resource.get("status") not in ("queued", "in_progress") or resource.get("steps") not in (None, []):
                _fail("Invalid initial Interaction state.")
            return [self.render.start(resource)], False
        if self.render.id is None:
            _fail("Missing interaction.created in the upstream stream.")
        if kind == "interaction.status_update":
            _fields(payload, _EVENT_FIELDS | {"interaction_id", "status", "continuation_token", "usage"})
            status = payload.get("status")
            if (payload.get("interaction_id") != self.render.id or payload.get("continuation_token") is not None
                    or status not in ("queued", "in_progress", "completed", "requires_action")):
                _fail("Unsupported Interaction status update or continuation.")
            if self.advisory_status is not None and status != self.advisory_status:
                _fail("Interaction reported inconsistent terminal status updates.")
            if status in ("completed", "requires_action"):
                self.advisory_status = status
            self._usage(payload.get("usage"))
            return [], False
        if kind == "interaction.completed":
            _fields(payload, _EVENT_FIELDS | {"interaction"})
            resource = self._lifecycle(payload.get("interaction"))
            status = resource.get("status")
            if any(not step.closed for step in self.steps) or (self.advisory_status is not None and status != self.advisory_status):
                _fail("Interaction completed before all steps were closed or contradicted its status update.")
            reason = _codec.finish_to_chat(status, bool(self.call_ids))
            offset = 0
            if resource.get("steps") is not None:
                raw_steps = _array(resource["steps"])
                if len(raw_steps) > _MAX_STEPS:
                    _fail("Interaction terminal snapshot exceeds its step count limit.")
                snapshots = _codec.response_steps(raw_steps) if raw_steps else []
                offset = len(raw_steps) - len(snapshots)
                if len(snapshots) != len(self.steps):
                    _fail("Interaction terminal snapshot has missing or unexpected steps.")
                for step, snapshot in zip(self.steps, snapshots):
                    self._verify(step, snapshot)
            if self.first_index not in (None, 0, offset):
                _fail("Nonzero Interaction step index lacks a matching terminal input prefix.")
            usage = _codec.usage_to_chat(self.usage) if self.usage is not None else None
            return self.render.finish(reason, usage), True
        if kind == "step.start":
            _fields(payload, _EVENT_FIELDS | {"index", "step"})
            return self._start(_count(payload.get("index")), payload.get("step")), False
        if kind == "step.delta":
            _fields(payload, _EVENT_FIELDS | {"index", "delta", "metadata"})
            if payload.get("metadata") is not None:
                metadata = _object(payload["metadata"])
                _fields(metadata, {"total_usage"})
                self._usage(metadata.get("total_usage"))
            return self._delta(self._existing(_count(payload.get("index"))), payload.get("delta")), False
        if kind == "step.stop":
            _fields(payload, _EVENT_FIELDS | {"index", "usage", "step_usage"})
            self._usage(payload.get("usage"))
            if payload.get("step_usage") is not None:
                _object(payload["step_usage"])  # Per-step (not cumulative) usage is not billing input.
            return self._stop(self._existing(_count(payload.get("index")))), False
        _fail("Unsupported Interactions stream event.")


@dataclass
class _Output:
    index: int
    call_id: str | None = None
    name: str | None = None
    fragments: list[str] = field(default_factory=list)

    def snapshot(self, *, initial: bool = False) -> _JSON:
        if self.call_id is None:
            return {"type": "model_output", "content": [] if initial else [{"type": "text", "text": "".join(self.fragments)}]}
        arguments = {} if initial else _object(_decode("".join(self.fragments)))
        return {"type": "function_call", "id": self.call_id, "name": self.name, "arguments": arguments}


@dataclass
class _PendingCall:
    id: str | None = None
    name: str | None = None
    fragments: list[str] = field(default_factory=list)
    step: _Output | None = None


def _event(kind: str, **body: Any) -> bytes:
    return encode_frame({"event_type": kind, **body}, kind)


class _ChatToInteractions:
    def __init__(self, model: str) -> None:
        self.model = model
        self.id: str | None = None
        self.created: str | None = None
        self.status: str | None = None
        self.steps: list[_Output] = []
        self.text_step: _Output | None = None
        self.calls: dict[int, _PendingCall] = {}
        self.call_ids: set[str] = set()
        self.next_call = 0
        self.budget = _Budget()
        self.usage: _JSON | None = None

    def _resource(self, status: str) -> _JSON:
        return {"id": self.id, "status": status, "object": "interaction", "model": self.model, "created": self.created}

    @staticmethod
    def _text_delta(step: _Output, text: str) -> bytes:
        return _event("step.delta", index=step.index, delta={"type": "text", "text": text})

    @staticmethod
    def _arguments_delta(step: _Output, arguments: str) -> bytes:
        return _event("step.delta", index=step.index, delta={"type": "arguments_delta", "arguments": arguments})

    def _text(self, text: str) -> list[bytes]:
        output = []
        if self.text_step is None:
            self.text_step = _Output(len(self.steps))
            self.steps.append(self.text_step)
            output.append(_event("step.start", index=self.text_step.index, step=self.text_step.snapshot(initial=True)))
        if text:
            self.budget.append(self.text_step.fragments, text)
            output.append(self._text_delta(self.text_step, text))
        return output

    def _tool_deltas(self, tools: Any) -> list[bytes]:
        output = []
        for raw in _array(tools):
            call = _object(raw)
            _chat_fields(call, {"index", "id", "type", "function"})
            index = _count(call.get("index"))
            if index >= _MAX_TOOLS or call.get("type") not in (None, "function"):
                _fail("Unsupported Chat function call type or index.")
            pending = self.calls.setdefault(index, _PendingCall())
            if call.get("id") is not None:
                ident = _string(call["id"], nonempty=True)
                if pending.id is None:
                    if ident in self.call_ids:
                        _fail("Duplicate Chat function call ID.")
                    self.budget.retain(ident)
                    self.call_ids.add(ident)
                    pending.id = ident
                elif pending.id != ident:
                    _fail("Chat function call ID changed mid-stream.")
            if call.get("function") is not None:
                fn = _object(call["function"])
                _chat_fields(fn, {"name", "arguments"})
                if fn.get("name") is not None:
                    name = _string(fn["name"], nonempty=True)
                    if pending.name is None:
                        self.budget.retain(name)
                        pending.name = name
                    elif pending.name != name:
                        _fail("Chat function call name changed mid-stream.")
                if fn.get("arguments") is not None and (fragment := _string(fn["arguments"])):
                    self.budget.append(pending.fragments, fragment)
                    if pending.step is not None:
                        output.append(self._arguments_delta(pending.step, fragment))
            while (waiting := self.calls.get(self.next_call)) is not None and waiting.id and waiting.name:
                step = _Output(len(self.steps), waiting.id, waiting.name, waiting.fragments)
                self.steps.append(step)
                waiting.step = step
                self.next_call += 1
                output.append(_event("step.start", index=step.index, step=step.snapshot(initial=True)))
                output.extend(self._arguments_delta(step, item) for item in step.fragments)
        return output

    def feed(self, payload: _JSON) -> list[bytes]:
        if payload.get("object") not in (None, "chat.completion.chunk"):
            _fail("Unsupported Chat stream object.")
        output = []
        if self.id is None:
            self.id = _string(payload.get("id"), nonempty=True)
            created = payload.get("created")
            self.created = _codec.created_to_interactions(int(time.time()) if created is None else created)
            output.append(_event("interaction.created", interaction=self._resource("in_progress")))
        elif payload.get("id") not in (None, self.id):
            _fail("Chat completion ID changed mid-stream.")
        if payload.get("usage") is not None:
            self.usage = _codec.usage_to_interactions(payload["usage"])
        choices = _array(payload.get("choices"))
        if not choices:
            return output
        if len(choices) != 1 or _count(_object(choices[0]).get("index", 0)) != 0:
            _fail("Only Chat choice zero can be translated.")
        if self.status is not None:
            _fail("Chat sent more choice data after the finish reason.")
        choice = choices[0]
        _chat_fields(choice, {"index", "delta", "finish_reason"})
        finish = choice.get("finish_reason")
        raw_delta = choice.get("delta", {})
        delta = {} if raw_delta is None and finish is not None else _object(raw_delta)
        _chat_fields(delta, {"role", "content", "tool_calls"})
        if delta.get("role") not in (None, "assistant"):
            _fail("Expected assistant output in the upstream Chat stream.")
        if delta.get("content") is not None and (text := _string(delta["content"])):
            output.extend(self._text(text))
        if delta.get("tool_calls") is not None:
            output.extend(self._tool_deltas(delta["tool_calls"]))
        if finish is not None:
            if self.next_call != len(self.calls):
                _fail("Chat function call indices, IDs, or names are incomplete.")
            self.status = _codec.finish_to_interactions(finish, bool(self.calls))
        return output

    def finish(self) -> list[bytes]:
        if self.id is None or self.status is None:
            _fail("The upstream Chat stream ended without a valid finish reason.")
        output = self._text("") if not self.steps else []
        resource = {**self._resource(self.status), "steps": [step.snapshot() for step in self.steps]}
        if self.usage is not None:
            resource["usage"] = self.usage
        output.extend(_event("step.stop", index=step.index) for step in self.steps)
        output.append(_event("interaction.completed", interaction=resource))
        return output


async def translate_stream(
    chunks: AsyncIterable[bytes | str],
    source: str,
    target: str,
    model: str,
    *,
    on_terminal: Callable[[bool], None] | None = None,
    include_chat_usage: bool = False,
    on_native_usage: Callable[[_JSON], None] | None = None,
) -> AsyncIterator[bytes]:
    """Translate an explicit-terminal stream; the caller owns upstream cleanup.

    Native billing usage is reported for a validated Interactions source as
    ``{"usage": merged_native_counters}``, before the client terminal marker.
    """
    if (source, target) not in (("chat", "interactions"), ("interactions", "chat")):
        raise ValueError("Expected distinct 'chat' and 'interactions' protocols.")
    upstream = aiter(chunks)
    incoming = frames(upstream, require_clean_eof=True)
    chat = _InteractionsToChat(model, include_chat_usage) if source == "interactions" else None
    interactions = _ChatToInteractions(model) if source == "chat" else None
    try:
        async for event, data in incoming:
            if event == "error":
                _fail("The upstream stream reported an error.")
            if interactions is not None and event == "ping":
                continue
            if interactions is not None and data.strip() == "[DONE]":
                output, done = interactions.finish(), True
            else:
                payload = _object(_decode(data))
                if payload.get("event_type") == "error" or payload.get("type") == "error" or payload.get("error") is not None:
                    _fail("The upstream stream reported an error.")
                if interactions is not None:
                    if event not in ("", "message"):
                        _fail("Unsupported upstream Chat SSE event.")
                    output, done = interactions.feed(payload), False
                else:
                    assert chat is not None
                    output, done = chat.feed(event, payload)
            if done and chat is not None and chat.usage is not None and on_native_usage is not None:
                on_native_usage({"usage": dict(chat.usage)})
            for index, piece in enumerate(output):
                if done and index == len(output) - 1 and on_terminal is not None:
                    on_terminal(True)
                yield piece
            if done:
                break
        else:
            _fail("The upstream stream ended before its required terminal event.")
    except (StreamProtocolError, _codec.UnsupportedProtocolFeature, UnicodeError, RecursionError) as exc:
        reason = str(exc) if isinstance(exc, (StreamProtocolError, _codec.UnsupportedProtocolFeature)) else "Invalid encoding or JSON in the upstream stream."
        if on_terminal is not None:
            on_terminal(False)
        if interactions is not None:
            yield _event("error", error={"code": "urn:llm-factory:stream-translation-error", "message": reason})
        else:
            yield encode_frame({"error": {"type": "api_error", "code": "stream_translation_error", "message": reason, "param": None}})
        return
    finally:
        await incoming.aclose()

    # Logical completion precedes transport accounting. Do not forward trailing
    # events (including a provider's optional [DONE]) or errors after success.
    try:
        while True:
            await anext(upstream)
    except Exception:
        return
