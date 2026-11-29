"""Official Interactions may append one transport-only sentinel after completion."""

import pytest

from app.services.protocol_adapters import (
    gemini_interactions_stream,
    messages_interactions_stream,
    responses_interactions_stream,
)
from test_messages_interactions_stream import _I_USAGE, _iend, _istart

DONE = b"data: [DONE]\n\n"


@pytest.mark.parametrize("bridge,target", [
    (gemini_interactions_stream, "gemini"),
    (messages_interactions_stream, "message"),
    (responses_interactions_stream, "responses"),
])
@pytest.mark.parametrize("tail,expected", [
    (b"", True),
    (b"data: [DONE]\r\n\r\n", True),
    (DONE * 2, False),
    (b"event: error\n" + DONE, False),
    (DONE + b"data: partial\n", False),
    (None, False),
])
@pytest.mark.asyncio
async def test_interactions_trailer_waits_for_clean_eof(bridge, target, tail, expected):
    callbacks = []
    native_complete = _iend(usage=_I_USAGE)

    async def upstream():
        yield _istart()
        yield native_complete
        if tail is None:
            yield DONE
            assert not callbacks
            raise ConnectionError("synthetic disconnect")
        for char in tail:
            yield bytes((char,))
        assert not callbacks

    output = [frame async for frame in bridge.translate_stream(
        upstream(), "interactions", target, "alias",
        on_terminal=lambda ok: callbacks.append(("terminal", ok)),
        on_native_usage=lambda usage: callbacks.append(("usage", usage)),
    )]
    assert b"[DONE]" not in b"".join(output)
    assert callbacks == ([('usage', {'usage': _I_USAGE}), ('terminal', True)] if expected else [('terminal', False)])
    markers = {"gemini": b'"finishReason":"STOP"', "message": b'event: message_stop',
               "responses": b'event: response.completed'}
    assert (markers[target] in b"".join(output)) == expected


@pytest.mark.parametrize("bridge,target", [
    (gemini_interactions_stream, "gemini"),
    (messages_interactions_stream, "message"),
    (responses_interactions_stream, "responses"),
])
@pytest.mark.asyncio
async def test_interactions_sentinel_cannot_replace_terminal(bridge, target):
    callbacks = []

    async def upstream():
        yield _istart()
        yield DONE

    async for _ in bridge.translate_stream(upstream(), "interactions", target, "alias", on_terminal=callbacks.append):
        pass
    assert callbacks == [False]
