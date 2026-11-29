"""Direct Gemini GenerateContent ↔ Interactions SSE via neutral events."""

from collections.abc import AsyncIterable, AsyncIterator, Callable
from typing import Any

from .gemini_turn_stream import GeminiReader
from .interactions_stream import _event
from .interactions_turn_stream import InteractionsReader, InteractionsWriter
from .messages_responses_stream import _fail, _json, _object
from .responses_gemini_stream import _OrderedGeminiWriter
from .sse import StreamProtocolError, encode_frame, frames
from .stream_events import End
from .turn import Finish, UnsupportedProtocolFeature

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
    """Translate native stream events and report final usage after clean EOF.

    The original provider's validated counters are reported as ``usageMetadata``
    when Gemini is the source, or ``usage`` for Interactions. ``include_chat_usage``
    is a dispatcher compatibility option and has no effect on this pair.
    """
    if (source, target) not in (("gemini", "interactions"), ("interactions", "gemini")):
        raise ValueError("Expected distinct 'gemini' and 'interactions' protocols.")
    from_gemini = source == "gemini"
    reader = GeminiReader() if from_gemini else InteractionsReader()
    writer = InteractionsWriter(model) if from_gemini else _OrderedGeminiWriter(model)
    incoming = frames(aiter(chunks), require_clean_eof=True)
    terminal: End | None = None
    saw_done = False
    try:
        async for kind, data in incoming:
            if terminal is not None:
                # Official Interactions may end with one unnamed transport sentinel.
                if not from_gemini and not saw_done and kind in ("", "message") and data == "[DONE]":
                    saw_done = True
                    continue
                _fail("The Interaction sent data after its terminal event.")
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
        if isinstance(reader, GeminiReader):
            terminal = reader.eof()
        if terminal is None:
            _fail("The upstream Interaction ended without its required terminal event.")
        if terminal.usage is None:
            _fail("The upstream stream ended without final token usage.")
        if terminal.finish == Finish.LENGTH:
            _fail("Interactions has no equivalent token-limit completion status.")
        final = list(writer.feed(terminal))
    except (StreamProtocolError, UnsupportedProtocolFeature, UnicodeError, RecursionError) as exc:
        reason = str(exc) if isinstance(exc, (StreamProtocolError, UnsupportedProtocolFeature)) else "Invalid encoding or JSON in the upstream stream."
        if on_terminal is not None:
            on_terminal(False)
        if from_gemini:
            yield _event("error", error={"code": "urn:llm-factory:stream-translation-error", "message": reason})
        else:
            yield encode_frame({"error": {"code": 502, "message": reason, "status": "UNAVAILABLE"}})
        return
    finally:
        await incoming.aclose()
    if terminal.native_usage is not None and on_native_usage is not None:
        on_native_usage({"usageMetadata" if from_gemini else "usage": terminal.native_usage.copy()})
    for frame in final[:-1]:
        yield frame
    if on_terminal is not None:
        on_terminal(True)
    yield final[-1]
