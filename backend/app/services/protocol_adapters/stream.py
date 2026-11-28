"""Incremental translation between Chat Completions and Messages SSE streams."""

import json
import re
import time
from collections.abc import AsyncIterable, AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any


class _StreamError(ValueError):
    """A protocol failure whose message is safe to send to the client."""


_LINE_END = re.compile(rb"[\r\n]")
_CHAT_STOP = {"stop": "end_turn", "length": "max_tokens", "tool_calls": "tool_use"}
_MESSAGE_STOP = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length", "tool_use": "tool_calls"}
_DONE = b"data: [DONE]\n\n"
# Limits apply only to cross-protocol translation, not native passthrough.
_MAX_FRAME_BYTES = 1 << 20
_MAX_BUFFERED_BYTES = 4 << 20
_MAX_BUFFERED_PARTS = 65_536
_MAX_TOOLS = 128


async def _frames(iterator: AsyncIterator[bytes | str]) -> AsyncIterator[tuple[str, str]]:
    """Decode complete SSE frames; defer UTF-8 decoding until a line is whole."""
    line = bytearray()
    first_line = True
    after_cr = False
    event = ""
    data: list[str] = []
    frame_bytes = 0
    while True:
        try:
            chunk = await anext(iterator)
        except StopAsyncIteration:
            return  # SSE does not dispatch a frame without a blank line.
        except Exception as exc:
            raise _StreamError("Reading the upstream stream failed.") from exc
        raw = chunk if isinstance(chunk, bytes) else chunk.encode("utf-8")
        pos = 0
        for match in _LINE_END.finditer(raw):
            end = match.start()
            is_cr = raw[end] == 13
            if after_cr and end == pos and not is_cr:
                after_cr = False
                pos = end + 1
                continue
            line_bytes = len(line) + end - pos
            if line_bytes:
                frame_bytes += line_bytes + 1  # Normalize CRLF to one newline.
                if frame_bytes > _MAX_FRAME_BYTES:
                    raise _StreamError("Upstream SSE frame exceeds the translation size limit.")
            line.extend(raw[pos:end])
            pos = end + 1
            after_cr = is_cr
            text = line.decode("utf-8-sig" if first_line else "utf-8")
            first_line = False
            line.clear()
            if not text:
                if data:
                    yield event, "\n".join(data)
                event = ""
                data.clear()
                frame_bytes = 0
            elif not text.startswith(":"):
                key, _, value = text.partition(":")
                value = value.removeprefix(" ")
                if key == "event":
                    event = value
                elif key == "data":
                    data.append(value)
        if pos < len(raw):
            if frame_bytes + len(line) + len(raw) - pos >= _MAX_FRAME_BYTES:
                raise _StreamError("Upstream SSE frame exceeds the translation size limit.")
            after_cr = False
            line.extend(raw[pos:])


def _sse(payload: dict[str, Any], event: str | None = None) -> bytes:
    prefix = f"event: {event}\n" if event else ""
    return f"{prefix}data: {json.dumps(payload, separators=(',', ':'))}\n\n".encode("utf-8")


def _message(event: str, **fields: Any) -> bytes:
    return _sse({"type": event, **fields}, event)


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _StreamError("Expected a JSON object in the upstream stream.")
    return value


def _array(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise _StreamError("Expected a JSON array in the upstream stream.")
    return value


def _string(value: Any) -> str:
    if not isinstance(value, str):
        raise _StreamError("Expected a string in the upstream stream.")
    return value


def _identifier(value: Any) -> str:
    result = _string(value)
    if not result:
        raise _StreamError("Missing an identifier in the upstream stream.")
    return result


def _count(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise _StreamError("Expected a non-negative integer in the upstream stream.")
    return value


def _counts(state: dict[str, int], value: Any, *keys: str) -> None:
    if value is not None:
        usage = _object(value)
        for key in keys:
            if key in usage and usage[key] is not None:
                state[key] = _count(usage[key])


def _argument_object(parts: list[str]) -> None:
    try:
        value = json.loads("".join(parts))
    except ValueError as exc:
        raise _StreamError("Upstream tool arguments are not complete JSON.") from exc
    if not isinstance(value, dict):
        raise _StreamError("Upstream tool arguments must be a JSON object.")


@dataclass
class _FragmentBudget:
    bytes: int = 0
    parts: int = 0

    def retain(self, fragment: str) -> None:
        self.bytes += len(fragment.encode("utf-8", errors="surrogatepass"))
        self.parts += 1
        if self.bytes > _MAX_BUFFERED_BYTES or self.parts > _MAX_BUFFERED_PARTS:
            raise _StreamError("Buffered stream fragments exceed the translation limit.")

    def append(self, parts: list[str], fragment: str) -> None:
        self.retain(fragment)
        parts.append(fragment)


@dataclass
class _ChatTool:
    id: str | None = None
    name: str | None = None
    parts: list[str] = field(default_factory=list)
    sent: int = 0

    def update(self, delta: dict[str, Any], budget: _FragmentBudget) -> None:
        if delta.get("type") not in (None, "function"):
            raise _StreamError("Unsupported Chat tool call type.")
        if delta.get("id") is not None:
            ident = _identifier(delta["id"])
            if self.id is not None and ident != self.id:
                raise _StreamError("Chat tool call ID changed mid-stream.")
            if self.id is None:
                budget.retain(ident)
                self.id = ident
        if delta.get("function") is not None:
            fn = _object(delta["function"])
            if fn.get("name") is not None:
                name = _identifier(fn["name"])
                if self.name is not None and name != self.name:
                    raise _StreamError("Chat tool call name changed mid-stream.")
                if self.name is None:
                    budget.retain(name)
                    self.name = name
            if fn.get("arguments") is not None:
                part = _string(fn["arguments"])
                if part:
                    budget.append(self.parts, part)


class _ChatToMessage:
    def __init__(self, model: str) -> None:
        self.model = model
        self.id: str | None = None
        self.usage: dict[str, int] = {}
        self.stop: str | None = None
        self.tools: dict[int, _ChatTool] = {}
        self.trailing_text: list[str] = []
        self.fragments = _FragmentBudget()
        self.next_block = 0
        self.active: int | None = None

    def _start(self, kind: str, **fields: Any) -> bytes:
        self.active = self.next_block
        self.next_block += 1
        return _message("content_block_start", index=self.active, content_block={"type": kind, **fields})

    def _close(self) -> bytes:
        result = _message("content_block_stop", index=self.active)
        self.active = None
        return result

    def _text_delta(self, text: str) -> bytes:
        return _message("content_block_delta", index=self.active, delta={"type": "text_delta", "text": text})

    def _emit_tool(self, tool: _ChatTool) -> list[bytes]:
        output = [
            _message("content_block_delta", index=self.active, delta={"type": "input_json_delta", "partial_json": part})
            for part in tool.parts[tool.sent:]
        ]
        tool.sent = len(tool.parts)
        return output

    def _prompt_usage(self) -> dict[str, int]:
        total = self.usage.get("prompt_tokens", 0)
        cached = self.usage.get("cached_tokens", 0)
        if cached > total:
            raise _StreamError("Chat cached token count exceeds prompt token count.")
        counts = {"input_tokens": total - cached}
        if "cached_tokens" in self.usage:
            counts["cache_read_input_tokens"] = cached
        return counts

    def feed(self, payload: dict[str, Any]) -> list[bytes]:
        output: list[bytes] = []
        if payload.get("object") not in (None, "chat.completion.chunk"):
            raise _StreamError("Unsupported Chat stream chunk type.")
        if payload.get("usage") is not None:
            usage = _object(payload["usage"])
            _counts(self.usage, usage, "prompt_tokens", "completion_tokens")
            _counts(self.usage, usage.get("prompt_tokens_details"), "cached_tokens")
        if self.id is None:
            self.id = _identifier(payload.get("id"))
            output.append(_message("message_start", message={
                "id": self.id, "type": "message", "role": "assistant", "model": self.model,
                "content": [], "stop_reason": None, "stop_sequence": None,
                "usage": {**self._prompt_usage(), "output_tokens": self.usage.get("completion_tokens", 0)},
            }))
        elif payload.get("id") not in (None, self.id):
            raise _StreamError("Chat completion ID changed mid-stream.")

        choices = _array(payload.get("choices"))
        if not choices:
            return output
        if len(choices) != 1 or _count(_object(choices[0]).get("index", 0)) != 0:
            raise _StreamError("Multiple Chat choices cannot be translated to Messages.")
        if self.stop is not None:
            raise _StreamError("A Chat choice arrived after its finish reason.")
        choice = choices[0]
        raw_delta = choice.get("delta", {})
        delta = {} if raw_delta is None and choice.get("finish_reason") is not None else _object(raw_delta)
        if choice.get("logprobs") is not None or any(
            delta.get(key) not in (None, "", [])
            for key in ("function_call", "refusal", "reasoning", "reasoning_content", "audio", "annotations")
        ):
            raise _StreamError("Unsupported Chat choice or delta feature.")
        if delta.get("role") not in (None, "assistant"):
            raise _StreamError("Expected an assistant role in the Chat stream.")

        if delta.get("content") is not None and (text := _string(delta["content"])):
            if self.tools:
                # Chat's content is independent of its tool_calls array. Hold
                # trailing text until the ordered Messages tool blocks close.
                self.fragments.append(self.trailing_text, text)
            else:
                if self.active is None:
                    output.append(self._start("text", text=""))
                output.append(self._text_delta(text))

        if delta.get("tool_calls") is not None:
            for raw in _array(delta["tool_calls"]):
                call = _object(raw)
                index = _count(call.get("index"))
                if index >= _MAX_TOOLS:
                    raise _StreamError("Too many tool calls for stream translation.")
                if not self.tools and self.active is not None:
                    output.append(self._close())
                self.tools.setdefault(index, _ChatTool()).update(call, self.fragments)
            # Only index zero can stream immediately. Parallel calls are held until
            # the finish reason guarantees there will be no more fragments for it.
            first = self.tools.get(0)
            if first is not None and first.id and first.name:
                if self.active is None:
                    output.append(self._start("tool_use", id=first.id, name=first.name, input={}))
                output.extend(self._emit_tool(first))

        if choice.get("finish_reason") is not None:
            self.stop = _CHAT_STOP.get(_string(choice["finish_reason"]))
            if self.stop is None:
                raise _StreamError("Unsupported Chat finish reason.")
            if self.stop == "tool_use" and not self.tools:
                raise _StreamError("Chat reported tool calls without any tool data.")
            if sorted(self.tools) != list(range(len(self.tools))):
                raise _StreamError("Chat tool call indices are incomplete.")
            for index in range(len(self.tools)):
                tool = self.tools[index]
                if not tool.id or not tool.name:
                    raise _StreamError("Chat tool call ID or name is missing.")
                if tool.parts:
                    _argument_object(tool.parts)
                if self.active is None:
                    output.append(self._start("tool_use", id=tool.id, name=tool.name, input={}))
                    output.extend(self._emit_tool(tool))
                output.append(self._close())
            if self.trailing_text:
                output.append(self._start("text", text=""))
                output.extend(self._text_delta(text) for text in self.trailing_text)
                self.trailing_text.clear()
            if self.active is not None:
                output.append(self._close())
        return output

    def finish(self) -> list[bytes]:
        if self.id is None or self.stop is None:
            raise _StreamError("Chat stream ended without a completion finish reason.")
        return [
            _message("message_delta", delta={"stop_reason": self.stop, "stop_sequence": None}, usage={
                **self._prompt_usage(), "output_tokens": self.usage.get("completion_tokens", 0),
            }),
            _message("message_stop"),
        ]


@dataclass
class _MessageBlock:
    kind: str
    tool_index: int | None = None
    input_sent: bool = False
    parts: list[str] = field(default_factory=list)
    fragments: _FragmentBudget = field(default_factory=_FragmentBudget)


class _MessageToChat:
    def __init__(self, model: str, *, include_usage: bool) -> None:
        self.model = model
        self.include_usage = include_usage
        self.id: str | None = None
        self.created = int(time.time())
        self.usage: dict[str, int] = {}
        self.stop: str | None = None
        self.in_message_delta = False
        self.active: _MessageBlock | None = None
        self.block_index = 0
        self.tool_index = 0

    def _base(self) -> dict[str, Any]:
        return {"id": self.id, "object": "chat.completion.chunk", "created": self.created, "model": self.model}

    def _chunk(self, delta: dict[str, Any], finish_reason: str | None = None) -> bytes:
        return _sse({**self._base(), "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]})

    def _tool_args(self, block: _MessageBlock, args: str) -> bytes:
        return self._chunk({"tool_calls": [{"index": block.tool_index, "function": {"arguments": args}}]})

    def _usage(self, usage: Any) -> None:
        _counts(self.usage, usage, "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")

    def feed(self, event: str, payload: dict[str, Any]) -> tuple[list[bytes], bool]:
        kind = _string(payload.get("type"))
        if event not in ("", "message", kind):
            raise _StreamError("Messages SSE event does not match its payload type.")
        if kind == "ping":
            return [], False
        if kind == "message_start":
            if self.id is not None:
                raise _StreamError("Messages stream started more than once.")
            message = _object(payload.get("message"))
            if message.get("role") not in (None, "assistant") or message.get("content") not in (None, []):
                raise _StreamError("Unsupported Messages stream start.")
            self.id = _identifier(message.get("id"))
            self._usage(message.get("usage"))
            return [self._chunk({"role": "assistant", "content": ""})], False
        if self.id is None:
            raise _StreamError("Missing message_start in the upstream stream.")
        if kind == "message_stop":
            if self.active is not None or self.stop is None:
                raise _StreamError("Messages stream stopped before completing its blocks and finish reason.")
            output = [self._chunk({}, self.stop)]
            if self.include_usage and self.usage:
                cached = self.usage.get("cache_read_input_tokens", 0)
                prompt = self.usage.get("input_tokens", 0) + cached + self.usage.get("cache_creation_input_tokens", 0)
                completion = self.usage.get("output_tokens", 0)
                usage: dict[str, Any] = {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}
                if "cache_read_input_tokens" in self.usage:
                    usage["prompt_tokens_details"] = {"cached_tokens": cached}
                output.append(_sse({**self._base(), "choices": [], "usage": usage}))
            return [*output, _DONE], True
        if kind == "message_delta":
            if self.active is not None:
                raise _StreamError("Messages sent its finish reason before closing a block.")
            self.in_message_delta = True
            self._usage(payload.get("usage"))
            delta = _object(payload.get("delta"))
            if delta.get("stop_reason") is not None:
                stop = _MESSAGE_STOP.get(_string(delta["stop_reason"]))
                if stop is None or (self.stop is not None and self.stop != stop):
                    raise _StreamError("Unsupported or inconsistent Messages stop reason.")
                if stop == "tool_calls" and self.tool_index == 0:
                    raise _StreamError("Messages reported tool calls without any tool data.")
                self.stop = stop
            return [], False
        if not kind.startswith("content_block_"):
            raise _StreamError("Unsupported Messages stream event.")
        if self.in_message_delta or _count(payload.get("index")) != self.block_index:
            raise _StreamError("Messages content blocks are out of order.")
        if kind == "content_block_start":
            if self.active is not None:
                raise _StreamError("Messages content blocks overlap.")
            value = _object(payload.get("content_block"))
            if value.get("type") == "text" and not value.get("citations"):
                self.active = _MessageBlock("text")
                text = _string(value.get("text", ""))
                return [self._chunk({"content": text})] if text else [], False
            if value.get("type") == "tool_use":
                if self.tool_index >= _MAX_TOOLS:
                    raise _StreamError("Too many tool calls for stream translation.")
                initial = _object(value.get("input", {}))
                self.active = _MessageBlock("tool_use", self.tool_index, bool(initial))
                call = {"index": self.tool_index, "type": "function", "id": _identifier(value.get("id")), "function": {
                    "name": _identifier(value.get("name")), "arguments": json.dumps(initial, separators=(",", ":")) if initial else "",
                }}
                self.tool_index += 1
                return [self._chunk({"tool_calls": [call]})], False
            raise _StreamError("Unsupported Messages content block type.")
        block = self.active
        if block is None:
            raise _StreamError("Messages content delta or stop has no open block.")
        if kind == "content_block_delta":
            delta = _object(payload.get("delta"))
            if block.kind == "text" and delta.get("type") == "text_delta":
                return [self._chunk({"content": _string(delta.get("text"))})], False
            if block.kind == "tool_use" and delta.get("type") == "input_json_delta" and not block.input_sent:
                part = _string(delta.get("partial_json"))
                if not part:
                    return [], False
                block.fragments.append(block.parts, part)
                return [self._tool_args(block, part)], False
            raise _StreamError("Unsupported Messages content delta type.")
        if kind == "content_block_stop":
            self.active = None
            self.block_index += 1
            if block.kind == "tool_use" and not block.input_sent:
                if block.parts:
                    _argument_object(block.parts)
                else:
                    return [self._tool_args(block, "{}")], False
            return [], False
        raise _StreamError("Unsupported Messages stream event.")


async def translate_stream(
    chunks: AsyncIterable[bytes | str],
    source: str,
    target: str,
    model: str,
    *,
    on_terminal: Callable[[bool], None] | None = None,
    include_chat_usage: bool = True,
) -> AsyncIterator[bytes]:
    """Translate upstream SSE to the client dialect using the client-visible model.

    Callers own upstream timeouts and cleanup. On success, yield the terminal
    marker and drain the raw iterator for transport accounting. On failure,
    emit a protocol error instead and leave the source undrained. The optional
    callback receives the outcome immediately before the corresponding frame.
    Translation limits each SSE event to 1 MiB, concurrent retained fragments
    to 4 MiB / 65,536 parts, and each stream to 128 tool calls.
    """
    if (source, target) not in (("chat", "message"), ("message", "chat")):
        raise ValueError("Expected distinct 'chat' and 'message' protocols.")
    chat = _ChatToMessage(model) if source == "chat" else None
    message = _MessageToChat(model, include_usage=include_chat_usage) if source == "message" else None
    iterator = aiter(chunks)
    try:
        async for event, data in _frames(iterator):
            if event == "error":
                raise _StreamError("The upstream stream reported an error.")
            if event == "ping" and source == "chat":
                continue
            if chat is not None and data.strip() == "[DONE]":
                outgoing, done = chat.finish(), True
            else:
                try:
                    decoded = json.loads(data)
                except ValueError as exc:
                    raise _StreamError("Invalid JSON in the upstream stream.") from exc
                payload = _object(decoded)
                if payload.get("error") is not None or payload.get("type") == "error":
                    raise _StreamError("The upstream stream reported an error.")
                if chat is not None:
                    outgoing, done = chat.feed(payload), False
                else:
                    assert message is not None
                    outgoing, done = message.feed(event, payload)
            for index, output in enumerate(outgoing):
                if done and index == len(outgoing) - 1 and on_terminal is not None:
                    on_terminal(True)
                yield output
            if done:
                # Give the transport a natural EOF for accounting, without
                # delaying the client terminal event or translating trailing data.
                try:
                    while True:
                        await anext(iterator)
                except StopAsyncIteration:
                    return
                except Exception:
                    return  # No wire error can follow protocol success.
        raise _StreamError("The upstream stream ended before its terminal event.")
    except (_StreamError, UnicodeError, RecursionError) as exc:
        reason = str(exc) if isinstance(exc, _StreamError) else "Invalid encoding or JSON in the upstream stream."
        error = {"type": "api_error", "message": reason}
        if on_terminal is not None:
            on_terminal(False)
        if target == "message":
            yield _message("error", error=error)
        else:
            yield _sse({"error": {**error, "param": None, "code": "stream_translation_error"}})
