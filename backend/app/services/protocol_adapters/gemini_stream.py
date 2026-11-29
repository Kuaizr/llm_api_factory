"""Strict, stateless Gemini GenerateContent ↔ Chat Completions SSE translation."""

import json
import math
import time
from collections.abc import AsyncIterable, AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, NoReturn
from uuid import uuid4

from . import gemini_chat as _codec
from .gemini_chat import SYNTHETIC_CALL_ID_PREFIX, synthetic_call_id
from .sse import StreamProtocolError, encode_frame, frames

_JSON = dict[str, Any]
_DONE = b"data: [DONE]\n\n"
_MAX_TOOLS = 128
_MAX_RETAINED_BYTES = 4 << 20
_MAX_RETAINED_PARTS = 65_536


def _invalid(message: str) -> NoReturn:
    raise StreamProtocolError(message)


def _object(value: Any) -> _JSON:
    if not isinstance(value, dict):
        _invalid("Expected a JSON object in the upstream stream.")
    return value


def _array(value: Any) -> list[Any]:
    if not isinstance(value, list):
        _invalid("Expected a JSON array in the upstream stream.")
    return value


def _text(value: Any, *, nonempty: bool = False) -> str:
    if not isinstance(value, str) or (nonempty and not value):
        _invalid("Invalid text or identifier in the upstream stream.")
    return value


def _count(value: Any) -> int:
    if type(value) is not int or value < 0:
        _invalid("Invalid counter or index in the upstream stream.")
    return value


def _read_json(data: str) -> Any:
    def invalid_constant(_: str) -> NoReturn:
        _invalid("Invalid numeric constant in the upstream stream.")

    def finite_float(raw: str) -> float:
        value = float(raw)
        if not math.isfinite(value):
            _invalid("Invalid numeric value in the upstream stream.")
        return value

    try:
        return json.loads(data, parse_constant=invalid_constant, parse_float=finite_float)
    except (ValueError, RecursionError) as exc:
        raise StreamProtocolError("Invalid JSON in the upstream stream.") from exc


def _serialize_args(value: _JSON) -> str:
    return json.dumps(value, separators=(",", ":"))


def _nonempty_fields(payload: _JSON, allowed: set[str]) -> bool:
    return any(key not in allowed and value not in (None, [], "") for key, value in payload.items())


@dataclass
class _Budget:
    bytes: int = 0
    parts: int = 0

    def retain(self, value: str) -> None:
        self.bytes += len(value.encode("utf-8", errors="surrogatepass"))
        self.parts += 1
        if self.bytes > _MAX_RETAINED_BYTES or self.parts > _MAX_RETAINED_PARTS:
            _invalid("Buffered Gemini translation state exceeds its limit.")


class _ChatChunks:
    def __init__(self, model: str, include_usage: bool) -> None:
        self.model = model
        self.include_usage = include_usage
        self.id: str | None = None
        self.created = int(time.time())

    def base(self) -> _JSON:
        return {"id": self.id, "object": "chat.completion.chunk", "created": self.created, "model": self.model}

    def choice(self, delta: _JSON, finish_reason: str | None = None) -> bytes:
        body = {**self.base(), "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}
        if self.include_usage:
            body["usage"] = None
        return encode_frame(body)

    def start(self, id_: str | None) -> list[bytes]:
        if self.id is not None:
            return []
        self.id = id_ or f"chatcmpl-{uuid4().hex}"
        return [self.choice({"role": "assistant", "content": ""})]

    def finish(self, reason: str, usage: _JSON | None) -> list[bytes]:
        output = [self.choice({}, reason)]
        if self.include_usage and usage is not None:
            output.append(encode_frame({**self.base(), "choices": [], "usage": usage}))
        return [*output, _DONE]


_GEMINI_ENVELOPE_FIELDS = {"candidates", "usageMetadata", "modelVersion", "responseId", "createTime", "promptFeedback"}
_GEMINI_USAGE_COUNTS = {
    "promptTokenCount", "toolUsePromptTokenCount", "candidatesTokenCount", "thoughtsTokenCount",
    "cachedContentTokenCount", "totalTokenCount",
}


class _GeminiToChat:
    def __init__(self, model: str, include_usage: bool) -> None:
        self.chat = _ChatChunks(model, include_usage)
        self.native_id: str | None = None
        self.calls: set[str] = set()
        self.budget = _Budget()
        self.finish_reason: str | None = None
        self.usage: dict[str, int] | None = None

    def _part(self, value: Any) -> list[bytes]:
        part = _object(value)
        if {"thought", "thoughtSignature", "thought_signature"}.intersection(part):
            _invalid("Gemini thought parts and signatures cannot be translated.")
        contents = set(part)
        if contents == {"text"}:
            text = _text(part["text"])
            return [self.chat.choice({"content": text})] if text else []
        if contents != {"functionCall"}:
            _invalid("Unsupported Gemini output part; only text and blocking function calls can be translated.")
        call = _object(part["functionCall"])
        if set(call) - {"id", "name", "args"}:
            _invalid("Gemini partial or advanced function calls cannot be translated.")
        if len(self.calls) >= _MAX_TOOLS:
            _invalid("Too many Gemini function calls for stream translation.")
        name = _text(call.get("name"), nonempty=True)
        ident = call.get("id")
        if ident is None:
            # Freeze the scope when the rendered Chat stream starts; the
            # upstream responseId may be absent or only appear on later frames.
            assert self.chat.id is not None
            ident = synthetic_call_id(self.chat.id, len(self.calls))
        else:
            ident = _text(ident, nonempty=True)
            if ident.startswith(SYNTHETIC_CALL_ID_PREFIX):
                _invalid("Gemini function call ID conflicts with the translation namespace.")
        if ident in self.calls:
            _invalid("Duplicate Gemini function call ID.")
        tool_index = len(self.calls)
        self.calls.add(ident)
        self.budget.retain(ident)
        args = _object(call.get("args", {}))
        return [self.chat.choice({"tool_calls": [{
            "index": tool_index, "id": ident, "type": "function",
            "function": {"name": name, "arguments": _serialize_args(args)},
        }]})]

    def _usage(self, counters: Any) -> None:
        snapshot = _object(counters)
        if self.usage is None:
            self.usage = {}
        for key in _GEMINI_USAGE_COUNTS:
            if key in snapshot and snapshot[key] is not None:
                self.usage[key] = _count(snapshot[key])

    def feed(self, payload: _JSON) -> list[bytes]:
        if _nonempty_fields(payload, _GEMINI_ENVELOPE_FIELDS):
            _invalid("Unsupported Gemini stream envelope field.")
        if payload.get("responseId") is not None:
            ident = _text(payload["responseId"], nonempty=True)
            if self.native_id is not None and self.native_id != ident:
                _invalid("Gemini response ID changed mid-stream.")
            self.native_id = ident
        if payload.get("promptFeedback") is not None:
            feedback = _object(payload["promptFeedback"])
            if feedback.get("blockReason") not in (None, "BLOCK_REASON_UNSPECIFIED"):
                _invalid("The upstream Gemini prompt was blocked.")
        if payload.get("usageMetadata") is not None:
            self._usage(payload["usageMetadata"])
        values = _array(payload.get("candidates", []))
        if not values:
            return []
        if len(values) != 1 or _count(_object(values[0]).get("index", 0)) != 0:
            _invalid("Only Gemini candidate zero can be translated.")
        if self.finish_reason is not None:
            _invalid("The Gemini candidate continued after its finish reason.")
        candidate = values[0]
        if _nonempty_fields(candidate, {"index", "content", "finishReason", "finishMessage", "safetyRatings", "tokenCount"}):
            _invalid("Unsupported Gemini candidate metadata.")
        finish = candidate.get("finishReason")
        if finish not in (None, "FINISH_REASON_UNSPECIFIED", "STOP", "MAX_TOKENS"):
            _invalid("Unsupported Gemini finish reason.")
        output = self.chat.start(self.native_id)
        if candidate.get("content") is not None:
            content = _object(candidate["content"])
            if content.get("role") not in (None, "model") or set(content) - {"role", "parts"}:
                _invalid("Unsupported Gemini output content.")
            for part in _array(content.get("parts", [])):
                output.extend(self._part(part))
        if finish in ("STOP", "MAX_TOKENS"):
            if finish == "MAX_TOKENS" and self.calls:
                _invalid("Token-limited Gemini function calls cannot be translated.")
            self.finish_reason = "length" if finish == "MAX_TOKENS" else ("tool_calls" if self.calls else "stop")
        return output

    def finish(self) -> list[bytes]:
        if self.finish_reason is None:
            _invalid("The upstream Gemini stream ended without a valid candidate finish reason.")
        usage = _codec.usage_to_chat(self.usage) if self.usage is not None else None
        return self.chat.finish(self.finish_reason, usage)


@dataclass
class _PendingCall:
    id: str | None = None
    name: str | None = None
    arguments: list[str] = field(default_factory=list)


class _ChatToGemini:
    def __init__(self, model: str) -> None:
        self.model = model
        self.id: str | None = None
        self.finish_reason: str | None = None
        self.text_seen = False
        self.calls: dict[int, _PendingCall] = {}
        self.call_ids: set[str] = set()
        self.usage: _JSON | None = None
        self.budget = _Budget()

    def _candidate(self, *, part: _JSON | None = None, finish: str | None = None) -> bytes:
        candidate: _JSON = {"index": 0}
        if part is not None:
            candidate["content"] = {"role": "model", "parts": [part]}
        if finish is not None:
            candidate["finishReason"] = finish
        payload: _JSON = {"responseId": self.id, "modelVersion": self.model, "candidates": [candidate]}
        if finish is not None and self.usage is not None:
            payload["usageMetadata"] = self.usage
        return encode_frame(payload)

    def _tools(self, value: Any) -> None:
        for raw in _array(value):
            call = _object(raw)
            index = _count(call.get("index"))
            if index >= _MAX_TOOLS or call.get("type") not in (None, "function") or _nonempty_fields(
                call, {"index", "type", "id", "function"}
            ):
                _invalid("Unsupported Chat tool call type, metadata or index.")
            pending = self.calls.setdefault(index, _PendingCall())
            if call.get("id") is not None:
                ident = _text(call["id"], nonempty=True)
                if ident.startswith(SYNTHETIC_CALL_ID_PREFIX):
                    _invalid("Chat function call ID conflicts with the translation namespace.")
                if pending.id is None:
                    if ident in self.call_ids:
                        _invalid("Duplicate Chat function call ID.")
                    self.budget.retain(ident)
                    pending.id = ident
                    self.call_ids.add(ident)
                elif pending.id != ident:
                    _invalid("Chat function call ID changed mid-stream.")
            if call.get("function") is not None:
                fn = _object(call["function"])
                if _nonempty_fields(fn, {"name", "arguments"}):
                    _invalid("Unsupported Chat function call metadata.")
                if fn.get("name") is not None:
                    name = _text(fn["name"], nonempty=True)
                    if pending.name is None:
                        self.budget.retain(name)
                        pending.name = name
                    elif pending.name != name:
                        _invalid("Chat function call name changed mid-stream.")
                if fn.get("arguments") is not None and (part := _text(fn["arguments"])):
                    self.budget.retain(part)
                    pending.arguments.append(part)

    def feed(self, payload: _JSON) -> list[bytes]:
        if payload.get("object") not in (None, "chat.completion.chunk"):
            _invalid("Unsupported Chat stream object.")
        if self.id is None:
            self.id = _text(payload.get("id"), nonempty=True)
        elif payload.get("id") not in (None, self.id):
            _invalid("Chat completion ID changed mid-stream.")
        if payload.get("usage") is not None:
            self.usage = _codec.usage_to_gemini(payload["usage"])
        choices = _array(payload.get("choices"))
        if not choices:
            return []
        if len(choices) != 1 or _count(_object(choices[0]).get("index", 0)) != 0:
            _invalid("Only Chat choice zero can be translated.")
        if self.finish_reason is not None:
            _invalid("Chat completion sent a choice after its finish reason.")
        choice = choices[0]
        if _nonempty_fields(choice, {"index", "delta", "finish_reason"}):
            _invalid("Unsupported Chat choice metadata.")
        finish = choice.get("finish_reason")
        raw_delta = choice.get("delta", {})
        delta = {} if raw_delta is None and finish is not None else _object(raw_delta)
        if delta.get("role") not in (None, "assistant") or _nonempty_fields(delta, {"role", "content", "tool_calls"}):
            _invalid("Unsupported Chat delta role or feature.")
        output = []
        if delta.get("content") is not None and (text := _text(delta["content"])):
            self.text_seen = True
            output.append(self._candidate(part={"text": text}))
        if delta.get("tool_calls") is not None:
            self._tools(delta["tool_calls"])
        if finish is not None:
            if finish not in ("stop", "length", "tool_calls"):
                _invalid("Unsupported Chat finish reason.")
            # `stop` can complete a named function; finish() checks all
            # indices, IDs and argument objects before emitting Gemini STOP.
            if (finish == "tool_calls" and not self.calls) or (finish == "length" and self.calls):
                _invalid("Chat finish reason disagrees with blocking tool calls.")
            self.finish_reason = "MAX_TOKENS" if finish == "length" else "STOP"
        return output

    def finish(self) -> list[bytes]:
        if self.finish_reason is None:
            _invalid("The upstream Chat stream ended without a valid finish reason.")
        if sorted(self.calls) != list(range(len(self.calls))):
            _invalid("Chat tool call indices are incomplete.")
        output = []
        for index in range(len(self.calls)):
            call = self.calls[index]
            if not call.id or not call.name:
                _invalid("Chat tool call ID or name is missing.")
            args = _object(_read_json("".join(call.arguments)))
            output.append(self._candidate(part={"functionCall": {"id": call.id, "name": call.name, "args": args}}))
        empty_part = {"text": ""} if not self.text_seen and not self.calls else None
        output.append(self._candidate(part=empty_part, finish=self.finish_reason))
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
    """Translate cross-protocol text/tools and confirm a clean EOF before success.

    The caller owns the upstream transport and must close it on failure. No
    bytes after the Chat [DONE] marker except SSE comments/framing are accepted.
    For a successful Gemini source with usage, on_native_usage receives the
    merged, validated native usage envelope once before terminal success.
    """
    if (source, target) not in (("chat", "gemini"), ("gemini", "chat")):
        raise ValueError("Expected distinct 'chat' and 'gemini' protocols.")
    chat = _GeminiToChat(model, include_chat_usage) if source == "gemini" else None
    gemini = _ChatToGemini(model) if source == "chat" else None
    incoming = frames(aiter(chunks), require_clean_eof=True)
    done = False
    try:
        async for event, data in incoming:
            if done:
                _invalid("The upstream Chat stream sent data after [DONE].")
            if event == "error":
                _invalid("The upstream stream reported an error.")
            if gemini is not None and event == "ping":
                continue
            if event not in ("", "message"):
                _invalid("Unsupported upstream SSE event type.")
            if gemini is not None and data.strip() == "[DONE]":
                if gemini.finish_reason is None:
                    _invalid("The upstream Chat [DONE] arrived without a valid finish reason.")
                done = True
                continue
            payload = _object(_read_json(data))
            if payload.get("error") is not None or payload.get("type") == "error":
                _invalid("The upstream stream reported an error.")
            adapter = chat if chat is not None else gemini
            assert adapter is not None
            for frame in adapter.feed(payload):
                yield frame
        if gemini is not None and not done:
            _invalid("The upstream Chat stream ended without [DONE].")
        adapter = chat if chat is not None else gemini
        assert adapter is not None
        final = adapter.finish()
    except (StreamProtocolError, _codec.UnsupportedProtocolFeature, UnicodeError, RecursionError) as exc:
        if isinstance(exc, StreamProtocolError):
            reason = str(exc)
        elif isinstance(exc, _codec.UnsupportedProtocolFeature):
            reason = "Invalid token usage in the upstream stream."
        else:
            reason = "Invalid encoding or JSON in the upstream stream."
        if on_terminal is not None:
            on_terminal(False)
        if chat is not None:
            yield encode_frame({"error": {"type": "api_error", "code": "stream_translation_error", "message": reason, "param": None}})
        else:
            yield encode_frame({"error": {"code": 502, "message": reason, "status": "UNAVAILABLE"}})
        return
    finally:
        await incoming.aclose()
    if chat is not None and chat.usage is not None and on_native_usage is not None:
        on_native_usage({"usageMetadata": dict(chat.usage)})
    for frame in final[:-1]:
        yield frame
    if on_terminal is not None:
        on_terminal(True)
    yield final[-1]
