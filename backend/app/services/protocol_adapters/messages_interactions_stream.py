"""Direct Messages ↔ Google Interactions SSE bridge with clean EOF."""

from collections.abc import AsyncIterable, AsyncIterator, Callable
from typing import Any

from .interactions_stream import _event
from .interactions_turn_stream import InteractionsReader, InteractionsWriter
from .stream_codec import _fail, _json, _object
from .messages_turn_stream import message_event, MessagesReader, MessagesWriter
from .sse import StreamProtocolError, frames
from .stream_events import End
from .turn import UnsupportedProtocolFeature

_JSON = dict[str, Any]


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
    """Translate through neutral events and report validated native usage at EOF."""
    if (source, target) not in (("message", "interactions"), ("interactions", "message")):
        raise ValueError("Expected distinct 'message' and 'interactions' protocols.")
    from_interactions = source == "interactions"
    reader = InteractionsReader() if from_interactions else MessagesReader()
    writer = MessagesWriter(model) if from_interactions else InteractionsWriter(model)
    incoming = frames(aiter(chunks), require_clean_eof=True)
    terminal: End | None = None
    saw_done = False
    try:
        async for kind, data in incoming:
            if terminal is not None:
                # Official Interactions may end with one unnamed transport sentinel.
                if from_interactions and not saw_done and kind in ("", "message") and data == "[DONE]":
                    saw_done = True
                    continue
                _fail("The upstream stream sent data after its terminal event.")
            if kind == "error":
                _fail("The upstream stream reported an error.")
            payload = _object(_json(data))
            if payload.get("type") == "error" or payload.get("event_type") == "error" or payload.get("error") is not None:
                _fail("The upstream stream reported an error.")
            for event in reader.feed(kind, payload):
                if isinstance(event, End):
                    terminal = event
                else:
                    for frame in writer.feed(event):
                        yield frame
        if terminal is None:
            _fail("The upstream stream ended without its required terminal event.")
        final = writer.feed(terminal)
    except (StreamProtocolError, UnsupportedProtocolFeature, UnicodeError, RecursionError) as exc:
        reason = str(exc) if isinstance(exc, (StreamProtocolError, UnsupportedProtocolFeature)) else "Invalid encoding or JSON in the upstream stream."
        if on_terminal is not None:
            on_terminal(False)
        if from_interactions:
            yield message_event("error", error={"type": "api_error", "message": reason})
        else:
            yield _event("error", error={"code": "urn:llm-factory:stream-translation-error", "message": reason})
        return
    finally:
        await incoming.aclose()
    if terminal.native_usage is not None and on_native_usage is not None:
        on_native_usage({"usage": terminal.native_usage.copy()})
    for frame in final[:-1]:
        yield frame
    if on_terminal is not None:
        on_terminal(True)
    yield final[-1]
