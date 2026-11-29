"""Direct Messages ↔ Responses SSE via neutral turn events."""

from collections.abc import AsyncIterable, AsyncIterator, Callable

from .messages_chat import UnsupportedProtocolFeature
from .messages_turn_stream import MessagesReader, MessagesWriter, message_event
from .responses_turn_stream import ResponsesReader, ResponsesWriter
from .sse import StreamProtocolError, frames
from .stream_codec import _JSON, _fail, _json, _object
from .stream_events import End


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
    """Convert native events through typed neutral events; caller owns cleanup.

    The optional usage callback receives the parsed source-native ``{"usage": ...}``
    before terminal success. Chat usage options do not affect this direct pair.
    """
    if (source, target) not in (("message", "responses"), ("responses", "message")):
        raise ValueError("Expected distinct 'message' and 'responses' protocols.")
    upstream = aiter(chunks)
    incoming = frames(upstream, require_clean_eof=True)
    reader = MessagesReader() if source == "message" else ResponsesReader()
    writer = MessagesWriter(model) if target == "message" else ResponsesWriter(model, request_echo)
    emitted = 0
    finished = False
    try:
        async for kind, data in incoming:
            if kind in ("error", "response.failed", "response.cancelled"):
                _fail("The upstream stream reported an error.")
            payload = _object(_json(data))
            if payload.get("type") in ("error", "response.failed", "response.cancelled") or payload.get("error") is not None:
                _fail("The upstream stream reported an error.")
            events = reader.feed(kind, payload)
            for event in events:
                output = writer.feed(event)
                finished = isinstance(event, End)
                if isinstance(event, End) and event.native_usage is not None and on_native_usage is not None:
                    native_usage = {key: value.copy() if isinstance(value, dict) else value for key, value in event.native_usage.items()}
                    on_native_usage({"usage": native_usage})
                for i, piece in enumerate(output):
                    if finished and i == len(output) - 1 and on_terminal is not None:
                        on_terminal(True)
                    emitted += 1
                    yield piece
            if finished:
                break
        else:
            _fail("The upstream stream ended before its required terminal event.")
    except (StreamProtocolError, UnsupportedProtocolFeature, UnicodeError, RecursionError) as exc:
        reason = str(exc) if isinstance(exc, (StreamProtocolError, UnsupportedProtocolFeature)) else "Invalid encoding or JSON in the upstream stream."
        if on_terminal is not None:
            on_terminal(False)
        if isinstance(writer, ResponsesWriter):
            writer.native.sequence = emitted
            yield writer.native.emit("error", code="stream_translation_error", message=reason, param=None)
        else:
            yield message_event("error", error={"type": "api_error", "message": reason})
        return
    finally:
        await incoming.aclose()

    # A valid explicit lifecycle terminal commits success. Consume the rest
    # of the source for transport accounting without forwarding extra bytes.
    try:
        while True:
            await anext(upstream)
    except Exception:
        return
