"""Direct Responses ↔ Google Interactions SSE through neutral events."""

from collections.abc import AsyncIterable, AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from .interactions_stream import _event
from .interactions_turn_stream import InteractionsReader, InteractionsWriter
from .stream_codec import _fail, _json, _object
from .responses_turn_stream import ResponsesReader, ResponsesWriter
from .sse import StreamProtocolError, frames
from .stream_events import Begin, CloseBlock, End, Fragment, OpenBlock, StreamEvent
from .turn import Finish, UnsupportedProtocolFeature

_JSON = dict[str, Any]


@dataclass
class _PendingStep:
    opening: OpenBlock
    fragments: list[Fragment] = field(default_factory=list)
    closing: CloseBlock | None = None


class _OrderedResponsesWriter:
    """Release the first live step immediately and defer only successors."""

    def __init__(self, model: str, request_echo: _JSON | None) -> None:
        self.native = ResponsesWriter(model, request_echo)
        self.pending: dict[int, _PendingStep] = {}
        self.next_key = 0
        self.active = False

    def _ready(self) -> Iterator[bytes]:
        # The native reader limits all retained fragments. Storing these
        # neutral references for blocked steps adds no copy of their strings.
        while (step := self.pending.get(self.next_key)) is not None:
            if not self.active:
                self.active = True
                yield from self.native.feed(step.opening)
                for fragment in step.fragments:
                    yield from self.native.feed(fragment)
                step.fragments.clear()
            if step.closing is None:
                return
            yield from self.native.feed(step.closing)
            del self.pending[self.next_key]
            self.next_key += 1
            self.active = False

    def feed(self, event: StreamEvent) -> Iterator[bytes]:
        if isinstance(event, Begin):
            yield from self.native.feed(event)
        elif isinstance(event, OpenBlock):
            self.pending[event.key] = _PendingStep(event)
            yield from self._ready()
        elif isinstance(event, Fragment):
            if event.key == self.next_key and self.active:
                yield from self.native.feed(event)
            else:
                self.pending[event.key].fragments.append(event)
        elif isinstance(event, CloseBlock):
            self.pending[event.key].closing = event
            yield from self._ready()
        elif isinstance(event, End):
            if self.pending or self.active:
                _fail("The Interaction ended with unrendered Responses output.")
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
    """Translate without intermediate wire JSON and commit only at clean EOF."""
    if (source, target) not in (("responses", "interactions"), ("interactions", "responses")):
        raise ValueError("Expected distinct 'responses' and 'interactions' protocols.")
    from_interactions = source == "interactions"
    reader = InteractionsReader() if from_interactions else ResponsesReader()
    writer = _OrderedResponsesWriter(model, request_echo) if from_interactions else InteractionsWriter(model)
    incoming = frames(aiter(chunks), require_clean_eof=True)
    terminal: End | None = None
    saw_done = False
    emitted = 0
    try:
        async for kind, data in incoming:
            if terminal is not None:
                # Official Interactions may end with one unnamed transport sentinel.
                if from_interactions and not saw_done and kind in ("", "message") and data == "[DONE]":
                    saw_done = True
                    continue
                _fail("The upstream stream sent data after its terminal event.")
            if kind in ("error", "response.failed", "response.cancelled"):
                _fail("The upstream stream reported an error.")
            payload = _object(_json(data))
            if (payload.get("type") in ("error", "response.failed", "response.cancelled")
                    or payload.get("event_type") == "error" or payload.get("error") is not None):
                _fail("The upstream stream reported an error.")
            for event in reader.feed(kind, payload):
                if isinstance(event, End):
                    if event.finish == Finish.LENGTH:
                        _fail("Interactions has no equivalent token-limit completion status.")
                    if event.usage is None:
                        _fail("The upstream stream ended without final token usage.")
                    terminal = event
                else:
                    for frame in writer.feed(event):
                        emitted += 1
                        yield frame
        if terminal is None:
            _fail("The upstream stream ended without its required terminal event.")
        final = list(writer.feed(terminal))
    except (StreamProtocolError, UnsupportedProtocolFeature, UnicodeError, RecursionError) as exc:
        reason = str(exc) if isinstance(exc, (StreamProtocolError, UnsupportedProtocolFeature)) else "Invalid encoding or JSON in the upstream stream."
        if on_terminal is not None:
            on_terminal(False)
        if isinstance(writer, _OrderedResponsesWriter):
            writer.native.native.sequence = emitted
            yield writer.native.native.emit("error", code="stream_translation_error", message=reason, param=None)
        else:
            yield _event("error", error={"code": "urn:llm-factory:stream-translation-error", "message": reason})
        return
    finally:
        await incoming.aclose()
    if terminal.native_usage is not None and on_native_usage is not None:
        usage = {key: value.copy() if isinstance(value, dict) else value for key, value in terminal.native_usage.items()}
        on_native_usage({"usage": usage})
    for frame in final[:-1]:
        yield frame
    if on_terminal is not None:
        on_terminal(True)
    yield final[-1]
