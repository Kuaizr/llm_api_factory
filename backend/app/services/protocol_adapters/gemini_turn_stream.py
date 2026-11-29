"""Bounded Gemini GenerateContent SSE reader/writer for neutral turn events."""

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from . import gemini_turn as _codec
from .gemini_chat import SYNTHETIC_CALL_ID_PREFIX, synthetic_call_id
from .messages_responses_stream import (
    _Budget, _array, _count, _dump_arguments, _fail, _json, _object, _only, _text,
)
from .sse import encode_frame
from .stream_events import Begin, CloseBlock, End, Fragment, OpenBlock, StreamEvent, ToolHeader
from .turn import Finish

_JSON = dict[str, Any]
_MAX_TOOLS = 128
_MAX_BLOCKS = 256
_USAGE_COUNTS = (
    "promptTokenCount", "toolUsePromptTokenCount", "candidatesTokenCount", "thoughtsTokenCount",
    "cachedContentTokenCount", "totalTokenCount",
)


class GeminiReader:
    """Decode whole blocking tools and incremental text, commit only at EOF."""

    def __init__(self) -> None:
        self.response_id: str | None = None
        self.native_id: str | None = None
        self.usage: dict[str, int] | None = None
        self.finish_reason: str | None = None
        self.calls: set[str] = set()
        self.budget = _Budget()
        self.next_block = 0
        self.open_text: int | None = None

    def _key(self) -> int:
        if self.next_block >= _MAX_BLOCKS:
            _fail("Gemini output exceeds the translated block count limit.")
        key = self.next_block
        self.next_block += 1
        return key

    def _close_text(self) -> list[StreamEvent]:
        if self.open_text is None:
            return []
        event = CloseBlock(self.open_text)
        self.open_text = None
        return [event]

    def _part(self, value: Any) -> list[StreamEvent]:
        part = _object(value)
        if {"thought", "thoughtSignature", "thought_signature"}.intersection(part):
            _fail("Gemini thoughts and opaque signatures cannot be translated.")
        if set(part) == {"text"}:
            text = _text(part["text"])
            output: list[StreamEvent] = []
            if self.open_text is None:
                self.open_text = self._key()
                output.append(OpenBlock(self.open_text))
            if text:
                output.append(Fragment(self.open_text, text))
            return output
        if set(part) != {"functionCall"}:
            _fail("Only text and ordinary blocking Gemini function calls can be translated.")
        call = _object(part["functionCall"])
        if set(call) - {"id", "name", "args"}:
            _fail("Partial and advanced Gemini function calls cannot be translated.")
        if len(self.calls) >= _MAX_TOOLS:
            _fail("Too many Gemini function calls for translation.")
        name = _text(call.get("name"), nonempty=True)
        ident = call.get("id")
        if ident is None:
            assert self.response_id is not None
            ident = synthetic_call_id(self.response_id, len(self.calls))
        else:
            ident = _text(ident, nonempty=True)
            if ident.startswith(SYNTHETIC_CALL_ID_PREFIX):
                _fail("Gemini function call ID conflicts with the reserved translation namespace.")
        if ident in self.calls:
            _fail("Duplicate Gemini function call ID.")
        self.budget.retain(ident)
        self.budget.retain(name)
        self.calls.add(ident)
        arguments = _dump_arguments(_object(call.get("args", {})))
        key = self._key()
        return [*self._close_text(), OpenBlock(key, ToolHeader(ident, name)), Fragment(key, arguments), CloseBlock(key, arguments)]

    def _usage(self, raw: Any) -> None:
        if raw is None:
            return
        value = _object(raw)
        if self.usage is None:
            self.usage = {}
        for key in _USAGE_COUNTS:
            if value.get(key) is not None:
                self.usage[key] = _count(value[key])

    def feed(self, event: str, payload: _JSON) -> list[StreamEvent]:
        if event not in ("", "message"):
            _fail("Unsupported Gemini SSE event name.")
        _only(payload, "candidates", "usageMetadata", "modelVersion", "responseId", "createTime", "promptFeedback")
        if payload.get("responseId") is not None:
            ident = _text(payload["responseId"], nonempty=True)
            if self.native_id is not None and self.native_id != ident:
                _fail("Gemini response ID changed mid-stream.")
            self.native_id = ident
        if payload.get("promptFeedback") is not None:
            feedback = _object(payload["promptFeedback"])
            if feedback.get("blockReason") not in (None, "BLOCK_REASON_UNSPECIFIED"):
                _fail("The upstream Gemini prompt was blocked.")
        self._usage(payload.get("usageMetadata"))
        candidates = _array(payload.get("candidates", []))
        if not candidates:
            return []
        if len(candidates) != 1 or _count(_object(candidates[0]).get("index", 0)) != 0:
            _fail("Only Gemini candidate zero can be translated.")
        if self.finish_reason is not None:
            _fail("The Gemini candidate continued after its finish reason.")
        candidate = candidates[0]
        _only(candidate, "index", "content", "finishReason", "finishMessage", "safetyRatings", "tokenCount")
        finish = candidate.get("finishReason")
        if finish not in (None, "FINISH_REASON_UNSPECIFIED", "STOP", "MAX_TOKENS"):
            _fail("Unsupported Gemini finish reason.")
        output: list[StreamEvent] = []
        if self.response_id is None:
            self.response_id = self.native_id or f"msg_{uuid4().hex}"
            # Early Gemini counters may be incomplete or superseded by a late
            # snapshot, so the authoritative usage is emitted only at EOF.
            output.append(Begin(self.response_id))
        if candidate.get("content") is not None:
            content = _object(candidate["content"])
            if content.get("role") not in (None, "model") or set(content) - {"role", "parts"}:
                _fail("Unsupported Gemini model output content.")
            for part in _array(content.get("parts", [])):
                output.extend(self._part(part))
        if finish in ("STOP", "MAX_TOKENS"):
            if finish == "MAX_TOKENS" and self.calls:
                _fail("Token-limited Gemini function calls cannot be translated.")
            self.finish_reason = finish
            output.extend(self._close_text())
        return output

    def eof(self) -> End:
        if self.response_id is None or self.finish_reason is None:
            _fail("The Gemini stream ended without a valid candidate finish reason.")
        finish = Finish.LENGTH if self.finish_reason == "MAX_TOKENS" else (Finish.TOOL_CALLS if self.calls else Finish.STOP)
        if self.usage is None or "totalTokenCount" not in self.usage:
            _fail("The Gemini stream ended without final token usage.")
        return End(finish, _codec.usage_from_gemini(self.usage), self.usage)


@dataclass
class _Block:
    key: int
    tool: ToolHeader | None


class GeminiWriter:
    """Render incremental text, but emit only whole validated tool arguments."""

    def __init__(self, model: str) -> None:
        self.model = model
        self.response_id: str | None = None
        self.active: _Block | None = None
        self.text_seen = False
        self.tools_sent = 0

    def _frame(self, parts: list[_JSON], *, finish: str | None = None, usage: _JSON | None = None) -> bytes:
        candidate: _JSON = {"index": 0}
        if parts:
            candidate["content"] = {"role": "model", "parts": parts}
        if finish is not None:
            candidate["finishReason"] = finish
        native: _JSON = {"responseId": self.response_id, "modelVersion": self.model, "candidates": [candidate]}
        if usage is not None:
            native["usageMetadata"] = usage
        return encode_frame(native)

    def feed(self, event: StreamEvent) -> Iterator[bytes]:
        if isinstance(event, Begin):
            self.response_id = event.response_id
        elif isinstance(event, OpenBlock):
            if self.active is not None:
                _fail("Overlapping neutral blocks cannot be rendered to Gemini.")
            if event.tool is not None and event.tool.call_id.startswith(SYNTHETIC_CALL_ID_PREFIX):
                _fail("Tool call ID conflicts with the reserved Gemini translation namespace.")
            self.active = _Block(event.key, event.tool)
        elif isinstance(event, End):
            if self.active is not None:
                _fail("Unexpected end with an open Gemini block.")
            reason = "MAX_TOKENS" if event.finish == Finish.LENGTH else "STOP"
            usage = _codec.usage_to_gemini(event.usage) if event.usage is not None else None
            parts = [] if self.text_seen or self.tools_sent else [{"text": ""}]
            yield self._frame(parts, finish=reason, usage=usage)
        else:
            active = self.active
            if active is None or active.key != event.key:
                _fail("Unexpected Gemini block delta or closure.")
            if isinstance(event, Fragment):
                if active.tool is None:
                    self.text_seen = True
                    yield self._frame([{"text": event.value}])
            else:
                self.active = None
                if active.tool is not None:
                    if event.arguments is None:
                        _fail("Missing complete tool arguments for Gemini output.")
                    args = _object(_json(event.arguments))
                    self.tools_sent += 1
                    yield self._frame([{"functionCall": {"id": active.tool.call_id, "name": active.tool.name, "args": args}}])
