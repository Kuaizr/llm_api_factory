"""Realistic sanitized Interactions thought signatures are kept native-only."""
import json

import pytest

from app.services.protocol_adapters import (
    gemini_interactions,
    gemini_interactions_stream,
    interactions_chat,
    interactions_stream,
    messages_interactions,
    messages_interactions_stream,
    responses_interactions,
    responses_interactions_stream,
)
from app.services.protocol_adapters.turn import UnsupportedProtocolFeature

BRIDGES = [
    ('chat', interactions_chat, interactions_stream),
    ('message', messages_interactions, messages_interactions_stream),
    ('responses', responses_interactions, responses_interactions_stream),
    ('gemini', gemini_interactions, gemini_interactions_stream),
]
SIGNATURE = 'SYNTHETIC_NOT_A_REAL_SIGNATURE'
USAGE = {'total_tokens':29,'total_input_tokens':9,'total_output_tokens':1,
         'total_thought_tokens':19,'total_cached_tokens':0,'total_tool_use_tokens':0,
         'input_tokens_by_modality':[{'modality':'text','tokens':9}], 'initial_input_tokens':9}
RESOURCE = {'id':'test-interaction', 'object':'interaction', 'model':'gemini-2.5-flash'}


def wire(kind, **fields):
    return ('data: '+json.dumps({'event_type':kind,**fields})+'\n\n').encode()


@pytest.mark.parametrize('target,buffered,streaming',BRIDGES)
def test_signed_thought_in_realistic_json_is_not_silently_removed(target, buffered, streaming):
    payload = {**RESOURCE,'status':'completed','usage':USAGE,'service_tier':'standard',
               'steps':[{'type':'thought','signature':SIGNATURE},
                        {'type':'model_output','content':[{'type':'text','text':'PING'}]}]}
    with pytest.raises(UnsupportedProtocolFeature) as exc:
        buffered.convert_response(payload,'interactions',target,'synthetic-alias')
    assert SIGNATURE not in str(exc.value)


@pytest.mark.parametrize('target,buffered,streaming',BRIDGES)
@pytest.mark.asyncio
async def test_signed_thought_sse_reports_error_without_terminal_success(target,buffered,streaming):
    async def upstream():
        yield wire('interaction.created',interaction={**RESOURCE,'status':'in_progress'})
        yield wire('interaction.status_update',interaction_id=RESOURCE['id'],status='in_progress')
        yield wire('step.start',index=0,step={'type':'thought'})
        yield wire('step.delta',index=0,delta={'type':'thought_signature','signature':SIGNATURE})
        yield wire('step.stop', index=0)
        yield wire('step.start',index=1,step={'type':'model_output'})
        yield wire('step.delta',index=1,delta={'type':'text','text':'PING'})
        yield wire('step.stop',index=1)
        yield wire('interaction.completed',interaction={**RESOURCE,'status':'completed','usage':USAGE})
        yield b'data: [DONE]\n\n'

    terminal = []
    usage = []
    data = b''.join([part async for part in streaming.translate_stream(
        upstream(),'interactions',target,'synthetic-alias',on_terminal=terminal.append,on_native_usage=usage.append)])
    assert terminal==[False] and usage==[]
    assert b'error' in data and SIGNATURE.encode() not in data and b'PING' not in data
    assert b'response.completed' not in data and b'message_stop' not in data and b'finishReason":"STOP' not in data
