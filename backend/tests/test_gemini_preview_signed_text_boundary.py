"""Sanitized native Flash-Lite Preview shape: advisory usage and signed text."""

import json

import pytest

from app.services.protocol_adapters import (
    gemini_chat, gemini_interactions, gemini_interactions_stream, gemini_stream,
    messages_gemini, messages_gemini_stream, responses_gemini, responses_gemini_stream,
)
from app.services.protocol_adapters.turn import UnsupportedProtocolFeature

BRIDGES = [
    ('chat', gemini_chat, gemini_stream),
    ('message', messages_gemini, messages_gemini_stream),
    ('responses', responses_gemini, responses_gemini_stream),
    ('interactions', gemini_interactions, gemini_interactions_stream),
]
SIGNATURE = 'TEST_ONLY_INVALID_VENDOR_SIGNATURE'


def native(*, text, signature=False, terminal=True):
    part = {'text': text}
    if signature:
        part['thoughtSignature'] = SIGNATURE
    candidate = {'content': {'role': 'model', 'parts': [part]}, 'index': 0}
    if terminal:
        candidate['finishReason'] = 'STOP'
    return {'candidates': [candidate], 'modelVersion': 'gemini-3.1-flash-lite-preview', 'responseId': 'preview-fixture',
            'usageMetadata': {'promptTokenCount': 9, 'candidatesTokenCount': 1, 'totalTokenCount': 10,
                              'promptTokensDetails': [{'modality': 'TEXT', 'tokenCount': 9}], 'serviceTier': 'standard'}}


@pytest.mark.parametrize('target,buffered,streaming', BRIDGES)
def test_buffered_preview_rejects_signed_visible_text_but_accepts_usage_metadata(target, buffered, streaming):
    assert 'VISIBLE' in json.dumps(buffered.convert_response(native(text='VISIBLE'), 'gemini', target, 'alias'))
    with pytest.raises(UnsupportedProtocolFeature, match='(?i)thought.*signature') as exc:
        buffered.convert_response(native(text='SIGNED_PRIVATE', signature=True), 'gemini', target, 'alias')
    assert SIGNATURE not in str(exc.value)


@pytest.mark.parametrize('target,buffered,streaming', BRIDGES)
@pytest.mark.parametrize('signed', [False, True])
@pytest.mark.asyncio
async def test_preview_stream_with_advisory_metadata_and_optional_signed_terminal(target, buffered, streaming, signed):
    async def upstream():
        for payload in (native(text='VISIBLE', terminal=False), native(text='SECOND', signature=signed)):
            yield f'data: {json.dumps(payload)}\n\n'.encode()

    state, usage = [], []
    output = b''.join([frame async for frame in streaming.translate_stream(
        upstream(), 'gemini', target, 'alias', on_terminal=state.append, on_native_usage=usage.append)])
    terminal = {'chat': b'data: [DONE]', 'message': b'event: message_stop',
                'responses': b'event: response.completed', 'interactions': b'event: interaction.completed'}[target]
    if signed:
        assert state == [False] and usage == [] and terminal not in output
        assert b'VISIBLE' in output and SIGNATURE.encode() not in output and b'SECOND' not in output
        assert b'signature' in output.lower()
    else:
        assert state == [True] and usage[0]['usageMetadata']['totalTokenCount'] == 10
        assert terminal in output and b'VISIBLE' in output and b'SECOND' in output
