"""Direct, bounded Messages ↔ Gemini SSE with clean EOF in both directions."""

from collections.abc import AsyncIterable, AsyncIterator, Callable
from typing import Any

from .gemini_turn_stream import GeminiReader, GeminiWriter
from .stream_codec import _fail, _json, _object
from .messages_turn_stream import message_event, MessagesReader, MessagesWriter
from .sse import StreamProtocolError, encode_frame, frames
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
    """Translate using native reader/writer state and neutral stream events.

    Require a valid source finish and clean raw EOF before emitting a target
    terminal. Report validated native usage under ``usageMetadata`` for Gemini
    and ``usage`` for Messages. The caller owns cancellation and raw cleanup.
    """
    if (source, target) not in (("gemini", "message"), ("message", "gemini")):
        raise ValueError("Expected distinct 'message' and 'gemini' protocols.")
    gemini_source = source == "gemini"
    reader = GeminiReader() if gemini_source else MessagesReader()
    writer = MessagesWriter(model) if gemini_source else GeminiWriter(model)
    incoming = frames(aiter(chunks), require_clean_eof=True)
    terminal: End | None = None
    try:
        async for kind, data in incoming:
            if terminal is not None:
                _fail("The upstream Messages stream sent data after message_stop.")
            if kind == "error":
                _fail("The upstream stream reported an error.")
            payload = _object(_json(data))
            if payload.get("type") == "error" or payload.get("error") is not None:
                _fail("The upstream stream reported an error.")
            for event in reader.feed(kind, payload):
                if isinstance(event, End):
                    terminal = event
                else:
                    for frame in writer.feed(event):
                        yield frame
        if isinstance(reader, GeminiReader):
            terminal = reader.eof()
        if terminal is None:
            _fail("The upstream Messages stream ended without message_stop.")
        final = list(writer.feed(terminal))
    except (StreamProtocolError, UnsupportedProtocolFeature, UnicodeError, RecursionError) as exc:
        reason = str(exc) if isinstance(exc, (StreamProtocolError, UnsupportedProtocolFeature)) else "Invalid encoding or JSON in the upstream stream."
        if on_terminal is not None:
            on_terminal(False)
        if gemini_source:
            yield message_event("error", error={"type": "api_error", "message": reason})
        else:
            yield encode_frame({"error": {"code": 502, "message": reason, "status": "UNAVAILABLE"}})
        return
    finally:
        await incoming.aclose()
    if terminal.native_usage is not None and on_native_usage is not None:
        on_native_usage({"usageMetadata" if gemini_source else "usage": terminal.native_usage.copy()})
    for frame in final[:-1]:
        yield frame
    if on_terminal is not None:
        on_terminal(True)
    yield final[-1]
