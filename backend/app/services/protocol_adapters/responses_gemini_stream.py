"""Direct Responses ↔ Gemini GenerateContent SSE through neutral events."""

from collections.abc import AsyncIterable, AsyncIterator, Callable, Iterator
from dataclasses import dataclass
from typing import Any

from .gemini_chat import SYNTHETIC_CALL_ID_PREFIX
from .gemini_turn_stream import GeminiReader, GeminiWriter
from .stream_codec import _fail, _json, _object
from .responses_turn_stream import ResponsesReader, ResponsesWriter
from .sse import StreamProtocolError, encode_frame, frames
from .stream_events import Begin, CloseBlock, End, Fragment, OpenBlock, StreamEvent
from .turn import UnsupportedProtocolFeature

_JSON = dict[str, Any]


@dataclass
class _PendingBlock:
    opening: OpenBlock
    closing: CloseBlock | None = None
    text: list[Fragment] | None = None


class _OrderedGeminiWriter:
    """Commit complete tool objects in Responses output order, not close order."""

    def __init__(self, model: str) -> None:
        self.native = GeminiWriter(model)
        self.pending: dict[int, _PendingBlock] = {}
        self.next_key = 0
        self.active = False

    def _ready(self) -> Iterator[bytes]:
        while (block := self.pending.get(self.next_key)) is not None:
            if not self.active:
                self.active = True
                yield from self.native.feed(block.opening)
                if block.text is not None:
                    for fragment in block.text:
                        yield from self.native.feed(fragment)
                    block.text = None
            if block.closing is None:
                return
            yield from self.native.feed(block.closing)
            del self.pending[self.next_key]
            self.next_key += 1
            self.active = False

    def feed(self, event: StreamEvent) -> Iterator[bytes]:
        if isinstance(event, Begin):
            yield from self.native.feed(event)
        elif isinstance(event, OpenBlock):
            if event.tool is not None and event.tool.call_id.startswith(SYNTHETIC_CALL_ID_PREFIX):
                _fail("Tool call ID conflicts with the reserved Gemini translation namespace.")
            self.pending[event.key] = _PendingBlock(event)
            yield from self._ready()
        elif isinstance(event, Fragment):
            block = self.pending[event.key]
            # Gemini only accepts a full argument object, already supplied by
            # the Responses reader at CloseBlock. Never queue argument deltas.
            if block.opening.tool is not None:
                return
            if event.key == self.next_key and self.active:
                yield from self.native.feed(event)
            elif block.text is None:
                block.text = [event]
            else:
                block.text.append(event)
        elif isinstance(event, CloseBlock):
            self.pending[event.key].closing = event
            yield from self._ready()
        elif isinstance(event, End):
            if self.pending or self.active:
                _fail("Responses terminated with unrendered Gemini output blocks.")
            yield from self.native.feed(event)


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
    """Translate native lifecycles through neutral events and require clean EOF.

    Native usage is reported only after validation and raw EOF, named ``usage``
    for a Responses source and ``usageMetadata`` for Gemini. No Chat wire is
    involved, and ``include_chat_usage`` has no effect for this direct pair.
    """
    if (source, target) not in (("responses", "gemini"), ("gemini", "responses")):
        raise ValueError("Expected distinct 'responses' and 'gemini' protocols.")
    gemini_source = source == "gemini"
    reader = GeminiReader() if gemini_source else ResponsesReader()
    writer = ResponsesWriter(model, request_echo) if gemini_source else _OrderedGeminiWriter(model)
    incoming = frames(aiter(chunks), require_clean_eof=True)
    terminal: End | None = None
    emitted = 0
    try:
        async for event_name, data in incoming:
            if terminal is not None:
                _fail("The upstream Responses stream sent data after its terminal event.")
            if event_name in ("error", "response.failed", "response.cancelled"):
                _fail("The upstream stream reported an error.")
            payload = _object(_json(data))
            if payload.get("type") in ("error", "response.failed", "response.cancelled") or payload.get("error") is not None:
                _fail("The upstream stream reported an error.")
            for event in reader.feed(event_name, payload):
                if isinstance(event, End):
                    terminal = event
                else:
                    for frame in writer.feed(event):
                        emitted += 1
                        yield frame
        if isinstance(reader, GeminiReader):
            terminal = reader.eof()
        if terminal is None:
            _fail("The upstream Responses stream ended without a valid terminal event.")
        if terminal.usage is None:
            _fail("The Responses stream ended without final token usage.")
        final = list(writer.feed(terminal))
    except (StreamProtocolError, UnsupportedProtocolFeature, UnicodeError, RecursionError) as exc:
        reason = str(exc) if isinstance(exc, (StreamProtocolError, UnsupportedProtocolFeature)) else "Invalid encoding or JSON in the upstream stream."
        if on_terminal is not None:
            on_terminal(False)
        if isinstance(writer, ResponsesWriter):
            writer.native.sequence = emitted
            yield writer.native.emit("error", code="stream_translation_error", message=reason, param=None)
        else:
            yield encode_frame({"error": {"code": 502, "message": reason, "status": "UNAVAILABLE"}})
        return
    finally:
        await incoming.aclose()
    if terminal.native_usage is not None and on_native_usage is not None:
        usage = {key: value.copy() if isinstance(value, dict) else value for key, value in terminal.native_usage.items()}
        on_native_usage({"usageMetadata" if gemini_source else "usage": usage})
    for frame in final[:-1]:
        yield frame
    if on_terminal is not None:
        on_terminal(True)
    yield final[-1]
