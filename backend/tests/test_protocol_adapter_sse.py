import pytest

from app.services.protocol_adapters.sse import StreamProtocolError, encode_frame, frames


async def collect(raw: bytes, *, strict: bool):
    async def chunks():
        for value in raw:
            yield bytes([value])

    return [frame async for frame in frames(chunks(), require_clean_eof=strict)]


@pytest.mark.asyncio
async def test_fragmented_multiline_frame_and_clean_eof():
    raw = '\ufeff: keepalive\r\n\r\nevent: notice\r\ndata: 你\r\ndata: 好\r\n\r\n'.encode()
    assert await collect(raw, strict=True) == [('notice', '你\n好')]


@pytest.mark.asyncio
@pytest.mark.parametrize('tail', [b'data: partial', b'data: partial\n', b'event: notice\r\n'])
async def test_eof_terminal_protocol_rejects_unterminated_event(tail):
    complete = encode_frame({'type': 'finish'}, 'finish')
    assert await collect(complete + tail, strict=False) == [('finish', '{"type":"finish"}')]
    with pytest.raises(StreamProtocolError, match='ended inside an event'):
        await collect(complete + tail, strict=True)
