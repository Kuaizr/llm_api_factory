import asyncio
import json
from itertools import combinations

import httpx
import pytest

from app.api.v1 import routes
from app.api.v1.route_modules.proxy_protocol import _ADAPTERS
from app.core.config import Settings
from app.services import router as router_module
from app.services.agent_transport import AgentStream, AgentStreamError
from test_gemini_adapter_proxy import native_candidate
from test_messages_gemini_proxy import G_USER, gemini_text_stream, gemini_tool_stream
from test_messages_interactions_proxy import I_USER, RESOURCE, native_interaction_frames
from test_protocol_adapter_proxy import setup_proxy, sse

INTERACTIONS = '/gemini/v1beta/interactions'
GEMINI = '/gemini/v1beta/models/test-model'
AUTH = {'X-Goog-Api-Key': 'fk-authorized', 'X-Rule-Group': 'bridge'}


def test_all_twenty_cross_protocol_directions_are_opt_in(monkeypatch):
    protocols = ('chat', 'message', 'responses', 'gemini', 'interactions')
    assert set(_ADAPTERS) == {frozenset(pair) for pair in combinations(protocols, 2)}
    choices = [f'{src}->{dst}' for src in protocols for dst in protocols if src != dst]
    rules = dict(enumerate(choices, 1))
    monkeypatch.delenv('LLM_PROTOCOL_ADAPTER_RULES', raising=False)
    assert Settings(_env_file=None).protocol_adapter_rules == {}
    monkeypatch.setenv('LLM_PROTOCOL_ADAPTER_RULES', json.dumps(rules))
    assert Settings(_env_file=None).protocol_adapter_rules == rules


def sdk_options(transport, types):
    return types.HttpOptions(base_url='http://factory/gemini', api_version='v1beta',
                             httpx_async_client=transport, headers={'X-Rule-Group': 'bridge'})


@pytest.mark.asyncio
async def test_interactions_sdk_replays_idless_generatecontent_tools(db_session, monkeypatch):
    genai = pytest.importorskip('google.genai')
    from google.genai import types

    seen = []

    def upstream(req):
        assert str(req.url) == 'https://upstream.example/v1beta/models/real-model:streamGenerateContent?alt=sse'
        assert req.headers['x-goog-api-key'] == 'upstream-test-key' and 'authorization' not in req.headers
        body = json.loads(req.content)
        assert not {'model', 'store', 'stream', 'stream_options'}.intersection(body)
        assert body['generationConfig']['maxOutputTokens'] == 128
        seen.append(body)
        if len(seen) == 2:
            calls = [part['functionCall'] for part in body['contents'][-2]['parts']]
            outputs = [part['functionResponse'] for part in body['contents'][-1]['parts']]
            assert [call['args']['city'] for call in calls] == ['Shanghai', 'Oslo']
            assert [result['response'] for result in outputs] == [{'forecast': 'sunny'}, {'forecast': 'rainy'}]
            assert all('id' not in value for value in [*calls, *outputs])
        return httpx.Response(200, content=gemini_tool_stream() if len(seen) == 1 else gemini_text_stream(),
                              headers={'content-type': 'text/event-stream'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as up:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'interactions->gemini', up)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as transport:
            async with genai.Client(api_key='fk-authorized', http_options=sdk_options(transport, types)).aio as client:
                options = dict(model='test-model', api_version='v1beta', stream=True, store=False,
                               automatic_continuation=False, generation_config={'max_output_tokens': 128})
                first = await client.interactions.create(input=[I_USER], **options)
                events = [event async for event in first]
                assert all(event.event_type != 'UNKNOWN' for event in events)
                assert events[-1].event_type == 'interaction.completed'
                assert events[-1].interaction.status == 'requires_action' and events[-1].interaction.usage.total_tokens == 8
                calls = [step for step in events[-1].interaction.steps if step.type == 'function_call']
                assert [call.arguments['city'] for call in calls] == ['Shanghai', 'Oslo']
                assert len({call.id for call in calls}) == 2 and all(call.id.startswith('gemini_bridge_') for call in calls)
                history = [I_USER, *({'type': 'function_call', 'id': call.id, 'name': call.name,
                                       'arguments': call.arguments} for call in calls),
                           *({'type': 'function_result', 'call_id': call.id, 'name': call.name,
                              'result': {'forecast': forecast}}
                             for call, forecast in zip(reversed(calls), ['rainy', 'sunny']))]
                second = await client.interactions.create(input=history, **options)
                replay = [event async for event in second]
                assert all(event.event_type != 'UNKNOWN' for event in replay)
                assert replay[-1].interaction.status == 'completed'
                assert any('Weather is sunny.' in str(event) for event in replay if event.event_type == 'step.delta')
        await asyncio.sleep(0)
    assert len(seen) == len(records.attempts) == 2
    assert [row.outcome for row in records.attempts] == ['success', 'success']


@pytest.mark.asyncio
async def test_generatecontent_sdk_replays_native_interactions_steps(db_session, monkeypatch):
    genai = pytest.importorskip('google.genai')
    from google.genai import types

    seen = []

    def upstream(req):
        assert str(req.url) == 'https://upstream.example/v1beta/interactions'
        assert req.headers['x-goog-api-key'] == 'upstream-test-key' and 'authorization' not in req.headers
        body = json.loads(req.content)
        assert body['model'] == 'real-model' and body['store'] is False and body['stream'] is True
        assert body['generation_config']['max_output_tokens'] == 128
        assert 'stream_options' not in body
        seen.append(body)
        if len(seen) == 2:
            calls = [step for step in body['input'] if step['type'] == 'function_call']
            results = [step for step in body['input'] if step['type'] == 'function_result']
            assert [call['id'] for call in calls] == ['call_weather_0', 'call_weather_1']
            assert {result['call_id']: result['result'] for result in results} == {
                'call_weather_0': {'forecast': 'sunny'}, 'call_weather_1': {'forecast': 'rainy'},
            }
        return httpx.Response(200, content=b''.join(native_interaction_frames(tools=len(seen) == 1)),
                              headers={'content-type': 'text/event-stream'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as up:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'gemini->interactions', up)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as transport:
            async with genai.Client(api_key='fk-authorized', http_options=sdk_options(transport, types)).aio as client:
                config = types.GenerateContentConfig(max_output_tokens=128)
                first = await client.models.generate_content_stream(model='test-model', contents=[G_USER], config=config)
                chunks = [chunk async for chunk in first]
                calls = [part.function_call for chunk in chunks for cand in chunk.candidates or [] if cand.content
                         for part in cand.content.parts or [] if part.function_call]
                assert [call.id for call in calls] == ['call_weather_0', 'call_weather_1']
                assert [call.args['city'] for call in calls] == ['Shanghai', 'Oslo']
                assert chunks[-1].usage_metadata.total_token_count == 8
                call_turn = types.Content(role='model', parts=[types.Part(function_call=call) for call in calls])
                result_turn = types.Content(role='user', parts=[types.Part(function_response=types.FunctionResponse(
                    id=call.id, name=call.name, response={'forecast': forecast},
                )) for call, forecast in zip(reversed(calls), ['rainy', 'sunny'])])
                second = await client.models.generate_content_stream(model='test-model',
                    contents=[G_USER, call_turn, result_turn], config=config)
                assert ''.join([chunk.text or '' async for chunk in second]) == 'Weather is sunny.'
        await asyncio.sleep(0)
    assert len(seen) == len(records.attempts) == 2
    assert [row.outcome for row in records.attempts] == ['success', 'success']


@pytest.mark.parametrize('mode', ['success', 'late_error', 'limit', 'wrong_mime'])
@pytest.mark.asyncio
async def test_interactions_uses_bound_gemini_agent_with_eof_and_usage(db_session, monkeypatch, mode):
    class Manager:
        def get(self, name):
            return self if name == 'test-edge' else None

        async def send_request(self, name, request):
            assert name == 'test-edge' and request.stream
            assert request.url == 'https://upstream.example/v1beta/models/real-model:streamGenerateContent?alt=sse'
            assert {k.lower(): v for k, v in request.headers.items()}['x-goog-api-key'] == 'upstream-test-key'
            stream = AgentStream('gemini-edge', status_code=200,
                headers={'content-type': 'application/json' if mode == 'wrong_mime' else 'text/event-stream'})
            frames = [sse(native_candidate(part={'text': 'Agent text'})),
                      sse(native_candidate(finish='MAX_TOKENS' if mode == 'limit' else 'STOP')),
                      b'data: {"usageMetadata": {\ndata: "promptTokenCount": 5}}\n\n',
                      sse({'usageMetadata': {'candidatesTokenCount': 3, 'totalTokenCount': 8}})]
            for frame in frames:
                stream._queue.put_nowait(frame[:10])
                stream._queue.put_nowait(frame[10:])
            if mode == 'late_error':
                stream._queue.put_nowait(AgentStreamError('synthetic late Agent failure'))
            stream._queue.put_nowait(None)
            stream._started.set()
            return stream

    manager = Manager()
    monkeypatch.setattr(router_module, 'get_agent_manager', lambda: manager)
    monkeypatch.setattr(routes, 'get_agent_manager', lambda: manager)
    def deny(_):
        pytest.fail('bound Agent must not be bypassed')

    async with httpx.AsyncClient(transport=httpx.MockTransport(deny)) as up:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'interactions->gemini', up, via_agent=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            response = await client.post(INTERACTIONS + '?alt=ignore', headers=AUTH, json={
                'model': 'test-model', 'input': [I_USER], 'stream': True, 'store': False,
            })
        await asyncio.sleep(0)
    assert len(records.attempts) == 1
    if mode == 'wrong_mime':
        assert response.status_code == 502
        assert records.attempts[0].failure_reason == 'unexpected_upstream_stream_content_type'
        return
    assert response.status_code == 200
    data = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
    assert any(event.get('delta', {}).get('text') == 'Agent text' for event in data)
    if mode == 'success':
        assert data[-1]['event_type'] == 'interaction.completed' and records.attempts[0].outcome == 'success'
        assert records.metrics[0].prompt_tokens == 5 and records.metrics[0].total_tokens == 8
    else:
        assert data[-1]['event_type'] == 'error' and records.attempts[0].outcome == 'error'
        assert all(event['event_type'] != 'interaction.completed' for event in data)


@pytest.mark.parametrize('direction', ['gemini->interactions', 'interactions->gemini'])
@pytest.mark.asyncio
async def test_buffered_pair_preserves_stops_and_token_usage(db_session, monkeypatch, direction):
    from_gemini = direction == 'gemini->interactions'

    def upstream(req):
        body = json.loads(req.content)
        assert not req.url.query and not body.get('stream')
        if from_gemini:
            assert req.url.path == '/v1beta/interactions' and body['model'] == 'real-model' and body['store'] is False
            assert body['generation_config']['stop_sequences'] == ['STOP']
            payload = {**RESOURCE, 'status': 'completed', 'usage': {'total_input_tokens': 5, 'total_output_tokens': 3, 'total_tokens': 8},
                       'steps': [{'type': 'model_output', 'content': [{'type': 'text', 'text': 'ok'}]}]}
        else:
            assert req.url.path == '/v1beta/models/real-model:generateContent' and 'model' not in body
            assert body['generationConfig']['stopSequences'] == ['STOP']
            payload = {**native_candidate(part={'text': 'ok'}, finish='STOP'),
                       'usageMetadata': {'promptTokenCount': 5, 'candidatesTokenCount': 3, 'totalTokenCount': 8}}
        return httpx.Response(200, json=payload)

    request = ({'contents': [G_USER], 'generationConfig': {'stopSequences': ['STOP']}} if from_gemini
               else {'model': 'test-model', 'input': [I_USER], 'generation_config': {'stop_sequences': ['STOP']}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as up:
        app, _, records = await setup_proxy(monkeypatch, db_session, direction, up)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            result = await client.post(GEMINI + ':generateContent' if from_gemini else INTERACTIONS,
                                       headers=AUTH, json=request)
        await asyncio.sleep(0)
    assert result.status_code == 200 and records.metrics[0].total_tokens == 8
    body = result.json()
    if from_gemini:
        assert body['candidates'][0]['finishReason'] == 'STOP' and body['candidates'][0]['content']['parts'][0]['text'] == 'ok'
    else:
        assert body['status'] == 'completed' and body['steps'][0]['content'][0]['text'] == 'ok'


@pytest.mark.parametrize('enabled', [True, False])
@pytest.mark.asyncio
async def test_same_provider_distinguishes_adapter_from_native_passthrough(db_session, monkeypatch, enabled):
    seen = []

    def upstream(req):
        seen.append(req)
        assert not enabled  # Stateful request is invalid only when converted.
        assert req.url.path == '/v1beta/interactions'
        assert json.loads(req.content)['previous_interaction_id'] == 'native-fixture-id'
        return httpx.Response(200, json={'id': 'native-only', 'status': 'queued'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as up:
        app, _, _ = await setup_proxy(monkeypatch, db_session, 'interactions->gemini', up, enabled=enabled)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            request = {'model': 'test-model', 'input': [I_USER], 'previous_interaction_id': 'native-fixture-id'}
            result = await client.post(INTERACTIONS, headers=AUTH, json=request)
            unauthorized = await client.post(INTERACTIONS, json=request,
                                             headers={**AUTH, 'X-Goog-Api-Key': 'fk-default-only'})
    assert unauthorized.status_code == 404
    if enabled:
        assert len(seen) == 0 and result.status_code == 400 and 'native-fixture-id' not in result.text
    else:
        assert len(seen) == 1 and result.status_code == 200 and result.json()['id'] == 'native-only'
