import asyncio
import json

import httpx
import pytest

from app.api.v1 import routes
from app.api.v1.route_modules.proxy_protocol import _ADAPTERS
from app.core.config import Settings
from app.services import router as router_module
from app.services.agent_transport import AgentStream, AgentStreamError
from test_messages_interactions_proxy import I_TOOL, I_USER, RESOURCE, native_interaction_frames
from test_messages_responses_proxy import native_response_frames
from test_protocol_adapter_proxy import setup_proxy

RESPONSES = '/openai/v1/responses'
INTERACTIONS = '/gemini/v1beta/interactions'
AUTH = {'Authorization': 'Bearer fk-authorized', 'X-Rule-Group': 'bridge'}


def test_registered_adapter_pairs_are_opt_in_and_configurable_both_ways(monkeypatch):
    monkeypatch.delenv('LLM_PROTOCOL_ADAPTER_RULES', raising=False)
    assert Settings(_env_file=None).protocol_adapter_rules == {}
    pairs = [tuple(sorted(pair)) for pair in _ADAPTERS]
    assert ('interactions', 'responses') in pairs
    directions = {idx: f'{src}->{dst}' for idx, (src, dst) in enumerate(
        [direction for left, right in pairs for direction in ((left, right), (right, left))], 1,
    )}
    monkeypatch.setenv('LLM_PROTOCOL_ADAPTER_RULES', json.dumps(directions))
    assert Settings(_env_file=None).protocol_adapter_rules == directions


@pytest.mark.asyncio
async def test_openai_sdk_replays_interaction_steps(db_session, monkeypatch):
    openai = pytest.importorskip('openai')
    seen = []

    def upstream(req):
        assert str(req.url) == 'https://upstream.example/v1beta/interactions'
        assert req.headers['x-goog-api-key'] == 'upstream-test-key' and 'authorization' not in req.headers
        body = json.loads(req.content)
        assert body['model'] == 'real-model' and body['stream'] is True and body['store'] is False
        assert body['generation_config']['max_output_tokens'] == 128
        assert 'stream_options' not in body
        seen.append(body)
        if len(seen) == 2:
            calls = [step for step in body['input'] if step['type'] == 'function_call']
            results = [step for step in body['input'] if step['type'] == 'function_result']
            assert [call['id'] for call in calls] == ['call_weather_0', 'call_weather_1']
            assert {result['call_id']: result['result'] for result in results} == {
                'call_weather_0': 'sunny', 'call_weather_1': 'rainy',
            }
        return httpx.Response(200, content=b''.join(native_interaction_frames(tools=len(seen) == 1)),
                              headers={'content-type': 'text/event-stream'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as up:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'responses->interactions', up)
        async with openai.AsyncOpenAI(api_key='fk-authorized', base_url='http://factory/openai/v1', max_retries=0,
                http_client=httpx.AsyncClient(transport=httpx.ASGITransport(app=app))) as client:
            initial = [{'role': 'user', 'content': 'weather'}]
            options = dict(model='test-model', max_output_tokens=128, store=False, tools=[{**I_TOOL, 'strict': False}],
                           extra_headers={'X-Rule-Group': 'bridge'}, extra_query={'key': 'do-not-forward'})
            async with client.responses.stream(input=initial, **options) as stream:
                first = await stream.get_final_response()
            assert first.status == 'completed' and first.usage.total_tokens == 8
            assert first.tools[0].name == 'weather'
            assert [call.call_id for call in first.output] == ['call_weather_0', 'call_weather_1']
            assert all(call.type == 'function_call' and call.id != call.call_id for call in first.output)
            history = [*initial, *(call.to_dict(exclude_none=True) for call in first.output),
                       {'type': 'function_call_output', 'call_id': first.output[1].call_id, 'output': 'rainy'},
                       {'type': 'function_call_output', 'call_id': first.output[0].call_id, 'output': 'sunny'}]
            async with client.responses.stream(input=history, **options) as stream:
                assert (await stream.get_final_response()).output_text == 'Weather is sunny.'
        await asyncio.sleep(0)
    assert len(seen) == len(records.attempts) == 2
    assert [row.outcome for row in records.attempts] == ['success', 'success']


@pytest.mark.asyncio
async def test_google_sdk_typed_replay_of_interleaved_responses_tools(db_session, monkeypatch):
    genai = pytest.importorskip('google.genai')
    from google.genai import types

    seen = []

    def upstream(req):
        assert str(req.url) == 'https://upstream.example/v1/responses'
        assert req.headers['authorization'] == 'Bearer upstream-test-key' and 'x-goog-api-key' not in req.headers
        body = json.loads(req.content)
        assert body['model'] == 'real-model' and body['stream'] is True and body['store'] is False
        assert body['max_output_tokens'] == 128 and 'stream_options' not in body
        seen.append(body)
        if len(seen) == 2:
            calls = [item for item in body['input'] if item['type'] == 'function_call']
            results = [item for item in body['input'] if item['type'] == 'function_call_output']
            assert [call['call_id'] for call in calls] == ['call_weather_0', 'call_weather_1']
            assert {result['call_id']: json.loads(result['output']) for result in results} == {
                'call_weather_0': {'forecast': 'sunny'}, 'call_weather_1': {'forecast': 'rainy'},
            }
        return httpx.Response(200, content=b''.join(native_response_frames(tools=len(seen) == 1)),
                              headers={'content-type': 'text/event-stream'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as up:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'interactions->responses', up)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as transport:
            async with genai.Client(api_key='fk-authorized', http_options=types.HttpOptions(
                base_url='http://factory/gemini', api_version='v1beta', httpx_async_client=transport,
                headers={'X-Rule-Group': 'bridge'},
            )).aio as client:
                options = dict(model='test-model', api_version='v1beta', stream=True, store=False,
                               automatic_continuation=False, generation_config={'max_output_tokens': 128}, tools=[I_TOOL])
                first = await client.interactions.create(input=[I_USER], **options)
                events = [event async for event in first]
                assert all(event.event_type != 'UNKNOWN' for event in events)
                final = events[-1].interaction
                assert events[-1].event_type == 'interaction.completed'
                assert final.status == 'requires_action' and final.usage.total_tokens == 8
                calls = [step for step in final.steps if step.type == 'function_call']
                assert [call.id for call in calls] == ['call_weather_0', 'call_weather_1']
                assert [call.arguments['city'] for call in calls] == ['Shanghai', 'Oslo']
                history = [I_USER, *({'type': 'function_call', 'id': call.id, 'name': call.name,
                                       'arguments': call.arguments} for call in calls),
                           *({'type': 'function_result', 'call_id': call.id, 'name': call.name,
                              'result': {'forecast': forecast}}
                             for call, forecast in zip(reversed(calls), ['rainy', 'sunny']))]
                second = await client.interactions.create(input=history, **options)
                replay = [event async for event in second]
                assert all(event.event_type != 'UNKNOWN' for event in replay)
                assert replay[-1].interaction.status == 'completed'
                assert any('Hello from Responses.' in str(event) for event in replay if event.event_type == 'step.delta')
        await asyncio.sleep(0)
    assert len(seen) == len(records.attempts) == 2
    assert [row.outcome for row in records.attempts] == ['success', 'success']


@pytest.mark.parametrize('mode', ['success', 'late_error', 'incomplete', 'wrong_mime'])
@pytest.mark.asyncio
async def test_responses_adapter_uses_bound_agent_and_clean_eof(db_session, monkeypatch, mode):
    class Manager:
        def get(self, name):
            return self if name == 'test-edge' else None

        async def send_request(self, name, request):
            assert name == 'test-edge' and request.stream
            assert request.url == 'https://upstream.example/v1beta/interactions'
            assert {k.lower(): v for k, v in request.headers.items()}['x-goog-api-key'] == 'upstream-test-key'
            stream = AgentStream('interactions-edge', status_code=200,
                headers={'content-type': 'application/json' if mode == 'wrong_mime' else 'text/event-stream'})
            for frame in native_interaction_frames(status='incomplete' if mode == 'incomplete' else None):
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
        app, _, records = await setup_proxy(monkeypatch, db_session, 'responses->interactions', up, via_agent=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            response = await client.post(RESPONSES, headers=AUTH, json={
                'model': 'test-model', 'max_output_tokens': 128, 'input': 'weather', 'stream': True,
            })
        await asyncio.sleep(0)
    assert len(records.attempts) == 1
    if mode == 'wrong_mime':
        assert response.status_code == 502
        assert records.attempts[0].failure_reason == 'unexpected_upstream_stream_content_type'
        return
    assert response.status_code == 200
    data = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
    assert any(event.get('delta') == 'Weather is sunny.' for event in data)
    if mode == 'success':
        assert data[-1]['type'] == 'response.completed'
        assert records.attempts[0].outcome == 'success'
        assert records.metrics[0].prompt_tokens == 5 and records.metrics[0].total_tokens == 8
    else:
        assert data[-1]['type'] == 'error' and records.attempts[0].outcome == 'error'
        assert all(event['type'] not in {'response.completed', 'response.incomplete'} for event in data)


@pytest.mark.parametrize('direction', ['responses->interactions', 'interactions->responses'])
@pytest.mark.asyncio
async def test_buffered_requests_and_usage(db_session, monkeypatch, direction):
    from_response = direction == 'responses->interactions'

    def upstream(req):
        body = json.loads(req.content)
        assert not req.url.query and body['model'] == 'real-model' and body['store'] is False and not body.get('stream')
        if from_response:
            assert req.url.path == '/v1beta/interactions' and body['generation_config']['max_output_tokens'] == 128
            payload = {**RESOURCE, 'status': 'completed', 'usage': {'total_input_tokens': 5, 'total_output_tokens': 3, 'total_tokens': 8},
                       'steps': [{'type': 'model_output', 'content': [{'type': 'text', 'text': 'ok'}]}]}
        else:
            assert req.url.path == '/v1/responses' and body['max_output_tokens'] == 128
            payload = {'id': 'resp_buffered', 'object': 'response', 'created_at': 1795910400, 'status': 'completed',
                       'usage': {'input_tokens': 5, 'output_tokens': 3, 'total_tokens': 8},
                       'output': [{'type': 'message', 'role': 'assistant', 'id': 'msg_buffered', 'status': 'completed',
                                   'content': [{'type': 'output_text', 'text': 'ok', 'annotations': []}]}]}
        return httpx.Response(200, json=payload)

    request = ({'model': 'test-model', 'input': 'weather', 'max_output_tokens': 128} if from_response
               else {'model': 'test-model', 'input': [I_USER], 'generation_config': {'max_output_tokens': 128}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as up:
        app, _, records = await setup_proxy(monkeypatch, db_session, direction, up)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            response = await client.post(RESPONSES if from_response else INTERACTIONS, headers=AUTH, json=request)
        await asyncio.sleep(0)
    assert response.status_code == 200 and records.metrics[0].total_tokens == 8
    body = response.json()
    assert body['status'] == 'completed'
    assert (body['output'] if from_response else body['steps'])[0]['content'][0]['text'] == 'ok'


@pytest.mark.parametrize('enabled', [True, False])
@pytest.mark.asyncio
async def test_interactions_stop_and_unauthorized_rules_do_not_forward(db_session, monkeypatch, enabled):
    def deny(_):
        pytest.fail('invalid or unauthorized adapter request must not reach upstream')

    async with httpx.AsyncClient(transport=httpx.MockTransport(deny)) as up:
        app, _, _ = await setup_proxy(monkeypatch, db_session, 'interactions->responses', up, enabled=enabled)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            body = {'model': 'test-model', 'input': [I_USER], 'store': False}
            response = await client.post(INTERACTIONS, headers=AUTH, json={**body,
                                              'generation_config': {'stop_sequences': ['custom']}})
            unauthorized = await client.post(INTERACTIONS, headers={**AUTH, 'Authorization': 'Bearer fk-default-only'},
                                             json=body)
    assert response.status_code == (400 if enabled else 404)
    assert unauthorized.status_code == 404
