"""Bounded event framing shared by cross-protocol stream codecs."""

import json
import re
from collections.abc import AsyncIterator
from typing import Any


class StreamProtocolError(ValueError):
    """A protocol failure with a message safe to send to clients."""


_LINE_END = re.compile(rb"[\r\n]")
MAX_FRAME_BYTES = 1 << 20


async def frames(
    iterator: AsyncIterator[bytes | str], *, require_clean_eof: bool = False
) -> AsyncIterator[tuple[str, str]]:
    """Decode complete SSE frames across arbitrary transport chunk boundaries.

    Protocols whose terminal signal includes EOF can reject a trailing partial
    event. Explicit-terminal protocols may use SSE's usual discard-at-EOF rule.
    """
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
            if require_clean_eof and (line or event or data):
                raise StreamProtocolError("Upstream SSE ended inside an event.") from None
            return
        except Exception as exc:
            raise StreamProtocolError("Reading the upstream stream failed.") from exc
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
                if frame_bytes > MAX_FRAME_BYTES:
                    raise StreamProtocolError("Upstream SSE frame exceeds the translation size limit.")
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
            if frame_bytes + len(line) + len(raw) - pos >= MAX_FRAME_BYTES:
                raise StreamProtocolError("Upstream SSE frame exceeds the translation size limit.")
            after_cr = False
            line.extend(raw[pos:])


def encode_frame(payload: dict[str, Any], event: str | None = None) -> bytes:
    prefix = f"event: {event}\n" if event else ""
    return f"{prefix}data: {json.dumps(payload, separators=(',', ':'))}\n\n".encode("utf-8")
