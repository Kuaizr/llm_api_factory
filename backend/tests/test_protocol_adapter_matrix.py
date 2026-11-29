"""Directional routing smoke tests with independent native upstream fixtures."""

import asyncio
import json
from itertools import permutations

import httpx
import pytest

from test_gemini_adapter_proxy import native_candidate
from test_messages_gemini_proxy import G_USER, gemini_text_stream
from test_messages_interactions_proxy import I_USER, RESOURCE, native_interaction_frames
from test_messages_responses_proxy import native_message_stream, native_response_frames
from test_protocol_adapter_proxy import chat_stream, setup_proxy

PROTOCOLS = ('chat', 'message', 'responses', 'gemini', 'interactions')
IN_PATH = {
    'chat': '/openai/v1/chat/completions', 'message': '/anthropic/v1/messages',
    'responses': '/openai/v1/responses', 'gemini': '/gemini/v1beta/models/test-model',
    'interactions': '/gemini/v1beta/interactions',
}
OUT_PATH = {
    'chat': '/v1/chat/completions', 'message': '/v1/messages', 'responses': '/v1/responses',
    'gemini': '/v1beta/models/real-model', 'interactions': '/v1beta/interactions',
}
CLIENT_BODY = {
    'chat': {'messages': [{'role': 'user', 'content': 'hello'}]},
    'message': {'messages': [{'role': 'user', 'content': 'hello'}], 'max_tokens': 128},
    'responses': {'input': 'hello', 'max_output_tokens': 128},
    'gemini': {'contents': [G_USER], 'generationConfig': {'maxOutputTokens': 128}},
    'interactions': {'input': [I_USER], 'generation_config': {'max_output_tokens': 128}},
}
NATIVE_TEXT = {
    'chat': 'Weather is sunny.', 'message': 'Weather is sunny.', 'responses': 'Hello from Responses.',
    'gemini': 'Weather is sunny.', 'interactions': 'Weather is sunny.',
}


def native_json(protocol):
    text = NATIVE_TEXT[protocol]
    if protocol == 'chat':
        return {'id': 'chatcmpl-native', 'object': 'chat.completion', 'model': 'real-model', 'created': 1795910400,
                'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': text}, 'finish_reason': 'stop'}],
                'usage': {'prompt_tokens': 5, 'completion_tokens': 3, 'total_tokens': 8}}
    if protocol == 'message':
        return {'type': 'message', 'id': 'msg_native', 'model': 'real-model', 'role': 'assistant',
                'content': [{'type': 'text', 'text': text}], 'stop_reason': 'end_turn', 'stop_sequence': None,
                'usage': {'input_tokens': 5, 'output_tokens': 3}}
    if protocol == 'responses':
        return {'id': 'resp_native', 'object': 'response', 'created_at': 1795910400, 'status': 'completed',
                'usage': {'input_tokens': 5, 'output_tokens': 3, 'total_tokens': 8},
                'output': [{'type': 'message', 'role': 'assistant', 'id': 'msg_native', 'status': 'completed',
                            'content': [{'type': 'output_text', 'text': text, 'annotations': []}]}]}
    if protocol == 'gemini':
        return {**native_candidate(part={'text': text}, finish='STOP'),
                'usageMetadata': {'promptTokenCount': 5, 'candidatesTokenCount': 3, 'totalTokenCount': 8}}
    return {**RESOURCE, 'status': 'completed',
            'usage': {'total_input_tokens': 5, 'total_output_tokens': 3, 'total_tokens': 8},
            'steps': [{'type': 'model_output', 'content': [{'type': 'text', 'text': text}]}]}


def native_sse(protocol):
    if protocol == 'chat':
        return chat_stream(call=False)
    if protocol == 'message':
        return native_message_stream(tool=False)
    if protocol == 'responses':
        return b''.join(native_response_frames())
    if protocol == 'gemini':
        return gemini_text_stream()
    return b''.join(native_interaction_frames())


def generate_path(base, stream):
    return base + (':streamGenerateContent' if stream else ':generateContent')


@pytest.mark.parametrize('source,target', list(permutations(PROTOCOLS, 2)),
                         ids=[f'{src}-to-{dst}' for src, dst in permutations(PROTOCOLS, 2)])
@pytest.mark.parametrize('stream', [False, True], ids=['json', 'sse'])
@pytest.mark.asyncio
async def test_each_direction_uses_native_upstream_and_client_transport(db_session, monkeypatch, source, target, stream):
    expected_url = OUT_PATH[target]
    if target == 'gemini':
        expected_url = generate_path(expected_url, stream) + ('?alt=sse' if stream else '')
    auth = ('x-goog-api-key' if target in {'gemini', 'interactions'} else
            'x-api-key' if target == 'message' else 'authorization')
    seen = []

    def upstream(req):
        assert str(req.url) == 'https://upstream.example' + expected_url
        assert req.headers[auth] == ('Bearer ' if auth == 'authorization' else '') + 'upstream-test-key'
        assert not ({'x-goog-api-key', 'x-api-key', 'authorization'} - {auth}).intersection(req.headers)
        body = json.loads(req.content)
        seen.append(body)
        if target == 'gemini':
            assert 'model' not in body and 'stream' not in body and body['contents']
        else:
            assert body['model'] == 'real-model' and bool(body.get('stream')) == stream
        if target == 'chat' and stream:
            assert body['stream_options']['include_usage'] is True
        elif target != 'chat':
            assert 'stream_options' not in body
        if target in {'responses', 'interactions'}:
            assert body['store'] is False
        if stream:
            return httpx.Response(200, content=native_sse(target), headers={'content-type': 'text/event-stream'})
        return httpx.Response(200, json=native_json(target))

    body = CLIENT_BODY[source].copy()
    request_path = IN_PATH[source]
    if source == 'gemini':
        request_path = generate_path(request_path, stream) + ('?alt=sse&' if stream else '?')
    else:
        body.update(model='test-model', stream=stream)
        request_path += '?'
    request_path += 'key=must-not-leak'
    headers = {'X-Goog-Api-Key': 'fk-authorized', 'X-Rule-Group': 'bridge'} if source in {'gemini', 'interactions'} else {
        'Authorization': 'Bearer fk-authorized', 'X-Rule-Group': 'bridge',
    }
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as up:
        app, _, records = await setup_proxy(monkeypatch, db_session, f'{source}->{target}', up)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            result = await client.post(request_path, headers=headers, json=body)
        await asyncio.sleep(0)  # Buffered request logging runs in a separate task.
    assert result.status_code == 200, result.text
    assert len(seen) == len(records.attempts) == 1 and records.attempts[0].outcome == 'success'
    if not stream:
        native = result.json()
        assert NATIVE_TEXT[target] in result.text
        assert {'chat': 'choices', 'message': 'content', 'responses': 'output',
                'gemini': 'candidates', 'interactions': 'steps'}[source] in native
        assert records.metrics[0].total_tokens == 8
        return
    assert result.headers['content-type'].startswith('text/event-stream')
    raw = [line[6:] for line in result.text.splitlines() if line.startswith('data: ')]
    assert NATIVE_TEXT[target] in result.text and raw
    if source == 'chat':
        assert raw[-1] == '[DONE]'
    else:
        assert '[DONE]' not in raw
        terminal = json.loads(raw[-1])
        if source == 'gemini':
            assert terminal['candidates'][0]['finishReason'] == 'STOP'
        elif source == 'interactions':
            assert terminal['event_type'] == 'interaction.completed'
        else:
            assert terminal['type'] == ('message_stop' if source == 'message' else 'response.completed')
