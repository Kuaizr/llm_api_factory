import asyncio
import json

import httpx
import pytest
from starlette.requests import Request

from app.api.v1 import routes
from app.api.v1.route_modules.proxy_protocol import client_protocol
from app.core.config import Settings
from app.services import router as router_module
from app.services.agent_transport import AgentStream, AgentStreamError
from test_messages_responses_proxy import native_message_stream
from test_protocol_adapter_proxy import anthropic_events, setup_proxy

MESSAGES = '/anthropic/v1/messages'
INTERACTIONS = '/gemini/v1beta/interactions'
AUTH = {'Authorization': 'Bearer fk-authorized', 'X-Rule-Group': 'bridge'}
M_USER = {'role': 'user', 'content': 'weather'}
I_USER = {'type': 'user_input', 'content': [{'type': 'text', 'text': 'weather'}]}
I_TOOL = {'type': 'function', 'name': 'weather', 'parameters': {'type': 'object'}}
RESOURCE = {'id': 'interaction-native', 'model': 'real-model', 'created': '2026-11-29T00:00:00Z'}


def test_explicit_rule_and_creation_methods_only(monkeypatch):
    monkeypatch.setenv('LLM_PROTOCOL_ADAPTER_RULES', '{"41":"message->interactions","42":"interactions->message"}')
    assert Settings().protocol_adapter_rules == {41: 'message->interactions', 42: 'interactions->message'}
    for method, path in [('GET', INTERACTIONS + '/stored'), ('DELETE', INTERACTIONS + '/stored'),
                         ('POST', INTERACTIONS + '/stored/cancel'), ('POST', MESSAGES + '/count_tokens')]:
        assert client_protocol(Request({'type': 'http', 'method': method, 'path': path, 'headers': []})) is None


def native_interaction_frames(*, tools=False, status=None):
    """Native 3.6.1 wire fixtures, independent of the bridge under test."""
    events = [{'event_type': 'interaction.created', 'interaction': {**RESOURCE, 'status': 'in_progress'}}]
    snapshots = []
    if tools:
        for index, city in enumerate(['Shanghai', 'Oslo']):
            call = {'type': 'function_call', 'id': f'call_weather_{index}', 'name': 'weather', 'arguments': {}}
            events.append({'event_type': 'step.start', 'index': index, 'step': call})
            for piece in ['{"city":', json.dumps(city) + '}']:
                events.append({'event_type': 'step.delta', 'index': index,
                               'delta': {'type': 'arguments_delta', 'arguments': piece}})
            events.append({'event_type': 'step.stop', 'index': index, 'usage': {'total_input_tokens': 5}})
            snapshots.append({**call, 'arguments': {'city': city}})
    else:
        events.extend([
            {'event_type': 'step.start', 'index': 0, 'step': {'type': 'model_output', 'content': []}},
            {'event_type': 'step.delta', 'index': 0, 'delta': {'type': 'text', 'text': 'Weather is sunny.'}},
            {'event_type': 'step.stop', 'index': 0, 'usage': {'total_input_tokens': 5}},
        ])
        snapshots = [{'type': 'model_output', 'content': [{'type': 'text', 'text': 'Weather is sunny.'}]}]
    events.append({'event_type': 'interaction.completed', 'interaction': {
        **RESOURCE, 'status': status or ('requires_action' if tools else 'completed'), 'steps': snapshots,
        'usage': {'total_output_tokens': 3, 'total_tokens': 8},
    }})
    return [f"event: {event['event_type']}\ndata: {json.dumps(event)}\n\n".encode() for event in events]


@pytest.mark.asyncio
async def test_google_sdk_typed_interactions_replays_native_messages_tool(db_session, monkeypatch):
    genai = pytest.importorskip('google.genai')
    from google.genai import types

    seen = []

    def upstream(req):
        assert str(req.url) == 'https://upstream.example/v1/messages'
        assert req.headers['x-api-key'] == 'upstream-test-key' and req.headers['anthropic-version'] == '2023-06-01'
        assert 'x-goog-api-key' not in req.headers and 'authorization' not in req.headers
        body = json.loads(req.content)
        assert body['model'] == 'real-model' and body['stream'] is True and body['max_tokens'] == 128
        assert 'store' not in body and 'stream_options' not in body
        seen.append(body)
        if len(seen) == 2:
            call = body['messages'][-2]['content'][-1]
            result = body['messages'][-1]['content'][0]
            assert call['id'] == result['tool_use_id'] == 'toolu_weather' and result['content'] == 'sunny'
        return httpx.Response(200, content=native_message_stream(tool=len(seen) == 1),
                              headers={'content-type': 'text/event-stream'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as up:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'interactions->message', up)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as transport:
            async with genai.Client(api_key='fk-authorized', http_options=types.HttpOptions(
                base_url='http://factory/gemini', api_version='v1beta', httpx_async_client=transport,
                headers={'X-Rule-Group': 'bridge'},
            )).aio as client:
                options = dict(model='test-model', api_version='v1beta', stream=True, store=False,
                               automatic_continuation=False, generation_config={'max_output_tokens': 128},
                               tools=[I_TOOL])
                first = await client.interactions.create(input=[I_USER], **options)
                observed = [event async for event in first]
                assert all(event.event_type != 'UNKNOWN' for event in observed)
                assert observed[-1].event_type == 'interaction.completed'
                resource = observed[-1].interaction
                assert resource.status == 'requires_action' and resource.usage.total_tokens == 8
                call = next(step for step in resource.steps if step.type == 'function_call')
                assert call.id == 'toolu_weather' and call.arguments == {'city': 'Shanghai'}
                history = [I_USER, {'type': 'function_call', 'id': call.id, 'name': call.name,
                                    'arguments': call.arguments},
                           {'type': 'function_result', 'call_id': call.id, 'name': call.name, 'result': 'sunny'}]
                second = await client.interactions.create(input=history, **options)
                final = [event async for event in second]
                assert all(event.event_type != 'UNKNOWN' for event in final)
                assert final[-1].interaction.status == 'completed'
                assert any('Weather is sunny.' in str(event) for event in final if event.event_type == 'step.delta')
        await asyncio.sleep(0)
    assert len(seen) == len(records.attempts) == 2
    assert [row.outcome for row in records.attempts] == ['success', 'success']


@pytest.mark.asyncio
async def test_anthropic_sdk_replays_native_interactions_parallel_tools(db_session, monkeypatch):
    anthropic = pytest.importorskip('anthropic')
    httpx2 = pytest.importorskip('httpx2')
    seen = []

    def upstream(req):
        assert str(req.url) == 'https://upstream.example/v1beta/interactions'
        assert req.headers['x-goog-api-key'] == 'upstream-test-key' and 'x-api-key' not in req.headers
        body = json.loads(req.content)
        assert body['model'] == 'real-model' and body['store'] is False and body['stream'] is True
        assert body['generation_config']['max_output_tokens'] == 128
        seen.append(body)
        if len(seen) == 2:
            calls = [step for step in body['input'] if step['type'] == 'function_call']
            outputs = [step for step in body['input'] if step['type'] == 'function_result']
            assert [call['id'] for call in calls] == ['call_weather_0', 'call_weather_1']
            assert {result['call_id']: result['result'] for result in outputs} == {
                'call_weather_0': 'sunny', 'call_weather_1': 'rainy',
            }
        return httpx.Response(200, content=b''.join(native_interaction_frames(tools=len(seen) == 1)),
                              headers={'content-type': 'text/event-stream'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as up:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'message->interactions', up)
        async with anthropic.AsyncAnthropic(api_key='fk-authorized', base_url='http://factory/anthropic', max_retries=0,
              http_client=httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app))) as client:
            options = dict(model='test-model', max_tokens=128, extra_headers={'X-Rule-Group': 'bridge'},
                           tools=[{'name': 'weather', 'input_schema': {'type': 'object'}}])
            async with client.messages.stream(messages=[M_USER], **options) as stream:
                first = await stream.get_final_message()
            assert first.stop_reason == 'tool_use'
            assert [(call.id, call.input) for call in first.content] == [
                ('call_weather_0', {'city': 'Shanghai'}), ('call_weather_1', {'city': 'Oslo'}),
            ]
            history = [M_USER, {'role': 'assistant', 'content': [
                call.model_dump(exclude_none=True) for call in first.content]}, {'role': 'user', 'content': [
                {'type': 'tool_result', 'tool_use_id': first.content[1].id, 'content': 'rainy'},
                {'type': 'tool_result', 'tool_use_id': first.content[0].id, 'content': 'sunny'},
            ]}]
            async with client.messages.stream(messages=history, **options) as stream:
                assert [text async for text in stream.text_stream] == ['Weather is sunny.']
                final = await stream.get_final_message()
            assert final.stop_reason == 'end_turn'
            assert final.usage.input_tokens == 5 and final.usage.output_tokens == 3
        await asyncio.sleep(0)
    assert len(seen) == len(records.attempts) == 2
    assert [row.outcome for row in records.attempts] == ['success', 'success']


@pytest.mark.parametrize('mode', ['success', 'late_error', 'incomplete', 'wrong_mime'])
@pytest.mark.asyncio
async def test_bound_agent_validates_interactions_terminal_usage_and_clean_eof(db_session, monkeypatch, mode):
    class Manager:
        def get(self, name):
            return self if name == 'test-edge' else None

        async def send_request(self, name, request):
            assert name == 'test-edge' and request.stream
            assert request.url == 'https://upstream.example/v1beta/interactions'
            assert {k.lower(): v for k, v in request.headers.items()}['x-goog-api-key'] == 'upstream-test-key'
            mime = 'application/json' if mode == 'wrong_mime' else 'text/event-stream'
            stream = AgentStream('interactions-edge', status_code=200, headers={'content-type': mime})
            for frame in native_interaction_frames(status='incomplete' if mode == 'incomplete' else None):
                stream._queue.put_nowait(frame[:10])
                stream._queue.put_nowait(frame[10:])
            if mode == 'late_error':
                stream._queue.put_nowait(AgentStreamError('synthetic late failure after native terminal'))
            stream._queue.put_nowait(None)
            stream._started.set()
            return stream

    manager = Manager()
    monkeypatch.setattr(router_module, 'get_agent_manager', lambda: manager)
    monkeypatch.setattr(routes, 'get_agent_manager', lambda: manager)
    def deny(_):
        pytest.fail('bound Agent must not be bypassed')

    async with httpx.AsyncClient(transport=httpx.MockTransport(deny)) as up:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'message->interactions', up, via_agent=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            result = await client.post(MESSAGES + '?key=do-not-forward', headers=AUTH, json={
                'model': 'test-model', 'stream': True, 'max_tokens': 128, 'messages': [M_USER],
            })
        await asyncio.sleep(0)
    assert len(records.attempts) == 1
    if mode == 'wrong_mime':
        assert result.status_code == 502
        assert records.attempts[0].failure_reason == 'unexpected_upstream_stream_content_type'
        return
    assert result.status_code == 200
    events = anthropic_events(result)
    assert any(event.get('delta', {}).get('text') == 'Weather is sunny.' for event in events)
    if mode == 'success':
        assert events[-1]['type'] == 'message_stop' and records.attempts[0].outcome == 'success'
        assert records.metrics[0].prompt_tokens == 5 and records.metrics[0].total_tokens == 8
    else:
        assert events[-1]['type'] == 'error' and all(event['type'] != 'message_stop' for event in events)
        assert records.attempts[0].outcome == 'error'


@pytest.mark.parametrize('direction', ['message->interactions', 'interactions->message'])
@pytest.mark.asyncio
async def test_direct_buffered_protocol_preserves_model_limits_and_native_usage(db_session, monkeypatch, direction):
    from_message = direction == 'message->interactions'

    def upstream(req):
        body = json.loads(req.content)
        assert body['model'] == 'real-model' and not req.url.query and not body.get('stream')
        if from_message:
            assert req.url.path == '/v1beta/interactions' and body['store'] is False
            assert body['generation_config'] == {'max_output_tokens': 128, 'stop_sequences': ['STOP']}
            payload = {**RESOURCE, 'status': 'completed',
                       'steps': [{'type': 'model_output', 'content': [{'type': 'text', 'text': 'ok'}]}],
                       'usage': {'total_input_tokens': 5, 'total_output_tokens': 3, 'total_tokens': 8}}
        else:
            assert req.url.path == '/v1/messages' and body['max_tokens'] == 4096
            assert body['stop_sequences'] == ['STOP']
            payload = {'type': 'message', 'id': 'msg_native', 'model': 'real-model', 'role': 'assistant',
                       'content': [{'type': 'text', 'text': 'ok'}], 'stop_reason': 'end_turn', 'stop_sequence': None,
                       'usage': {'input_tokens': 5, 'output_tokens': 3}}
        return httpx.Response(200, json=payload)

    request = ({'model': 'test-model', 'messages': [M_USER], 'max_tokens': 128, 'stop_sequences': ['STOP']}
               if from_message else {'model': 'test-model', 'input': [I_USER], 'store': False,
                                     'generation_config': {'stop_sequences': ['STOP']}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as up:
        app, _, records = await setup_proxy(monkeypatch, db_session, direction, up)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            response = await client.post(MESSAGES if from_message else INTERACTIONS,
                                         headers=AUTH, json=request)
        await asyncio.sleep(0)
    assert response.status_code == 200 and records.metrics[0].total_tokens == 8
    result = response.json()
    if from_message:
        assert result['stop_reason'] == 'end_turn' and result['content'][0]['text'] == 'ok'
    else:
        assert result['status'] == 'completed' and result['steps'][0]['content'][0]['text'] == 'ok'


@pytest.mark.parametrize('enabled', [True, False])
@pytest.mark.asyncio
async def test_interactions_stateful_and_unauthorized_requests_do_not_reach_upstream(db_session, monkeypatch, enabled):
    def deny(_):
        pytest.fail('invalid or unauthorized bridge request must not reach upstream')

    async with httpx.AsyncClient(transport=httpx.MockTransport(deny)) as up:
        app, _, _ = await setup_proxy(monkeypatch, db_session, 'interactions->message', up, enabled=enabled)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            body = {'model': 'test-model', 'input': [I_USER], 'store': False}
            continuation = await client.post(INTERACTIONS, headers=AUTH, json={**body, 'previous_interaction_id': 'private-id'})
            unauthorized = await client.post(INTERACTIONS, headers={**AUTH, 'Authorization': 'Bearer fk-default-only'}, json=body)
    assert continuation.status_code == (400 if enabled else 404) and 'private-id' not in continuation.text
    assert unauthorized.status_code == 404
