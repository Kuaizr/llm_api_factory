import asyncio
import json

import httpx
import pytest

from app.api.v1.route_modules import proxy_agent_handler
from app.api.v1.route_modules.proxy_protocol import client_protocol
from starlette.requests import Request
from app.services import router as router_module
from app.services.agent_transport import AgentStream, AgentStreamError
from test_protocol_adapter_proxy import chat_stream, setup_proxy
from test_responses_chat_protocol import chat_payload


INTERACTIONS = '/gemini/v1beta/interactions'
CHAT = '/openai/v1/chat/completions'
AUTH = {'Authorization': 'Bearer fk-authorized', 'X-Rule-Group': 'bridge'}


@pytest.mark.parametrize(('method', 'path'), [
    ('GET', INTERACTIONS), ('GET', INTERACTIONS + '/existing-id'),
    ('POST', INTERACTIONS + '/existing-id/cancel'), ('DELETE', INTERACTIONS + '/existing-id'),
    ('POST', INTERACTIONS + '/auth_tokens'), ('POST', INTERACTIONS + '/not-create'),
])
def test_interactions_resource_operations_are_not_adapter_routes(method, path):
    assert client_protocol(Request({'type': 'http', 'method': method, 'path': path, 'headers': []})) is None


@pytest.mark.asyncio
async def test_interactions_flag_off_does_not_convert(db_session, monkeypatch):
    def deny_upstream(_):
        pytest.fail('cross-provider routing requires the adapter rule flag')

    async with httpx.AsyncClient(transport=httpx.MockTransport(deny_upstream)) as upstream_client:
        app, _, _ = await setup_proxy(monkeypatch, db_session, 'interactions->chat', upstream_client, enabled=False)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            result = await client.post(INTERACTIONS, headers=AUTH, json={
                'model': 'test-model', 'input': 'hello', 'store': False,
            })
    assert result.status_code == 404


@pytest.mark.parametrize('path', ['/gemini/interactions', INTERACTIONS])
@pytest.mark.asyncio
async def test_interactions_buffered_routes_are_opt_in_and_stateless(db_session, monkeypatch, path):
    seen = []

    def upstream(req):
        seen.append(req)
        assert req.url.path == '/v1/chat/completions' and not req.url.query
        p = json.loads(req.content)
        assert p['messages'] == [{'role': 'user', 'content': 'hello'}] and p['store'] is False
        assert not p.get('stream')
        return httpx.Response(200, json=chat_payload())

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as upstream_client:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'interactions->chat', upstream_client)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            body = {'model': 'test-model', 'input': 'hello', 'store': False}
            ok = await client.post(path + '?debug=ignore', headers=AUTH, json=body)
            stateful = await client.post(path, headers=AUTH, json={**body, 'previous_interaction_id': 'private-test'})
            unauthorized = await client.post(path, headers={**AUTH, 'Authorization': 'Bearer fk-default-only'}, json=body)
        await asyncio.sleep(0)
    assert len(seen) == 1
    assert ok.status_code == 200 and ok.json()['status'] == 'completed'
    assert ok.json()['steps'][0]['content'][0]['text'] == 'answer'
    assert stateful.status_code == 400 and stateful.json()['error']['status'] == 'INVALID_ARGUMENT'
    assert 'private-test' not in stateful.text
    assert unauthorized.status_code == 404
    assert records.attempts[0].outcome == 'success'


@pytest.mark.asyncio
async def test_interactions_google_sdk_decodes_typed_stream_and_replays_tool(db_session, monkeypatch):
    genai = pytest.importorskip('google.genai')
    from google.genai import types

    seen = []

    def upstream(req):
        assert req.url.path == '/v1/chat/completions'
        p = json.loads(req.content)
        seen.append(p)
        assert p['stream'] and p['stream_options'] == {'include_usage': True} and p['store'] is False
        if len(seen) == 2:
            assert p['messages'][-1] == {'role': 'tool', 'tool_call_id': 'call-weather', 'content': 'sunny'}
        return httpx.Response(200, content=chat_stream(call=len(seen) == 1),
                              headers={'content-type': 'text/event-stream'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as upstream_client:
        app, _, _ = await setup_proxy(monkeypatch, db_session, 'interactions->chat', upstream_client)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as transport:
            async with genai.Client(api_key='fk-authorized', http_options=types.HttpOptions(
                base_url='http://factory/gemini', api_version='v1beta', httpx_async_client=transport,
                headers={'X-Rule-Group': 'bridge'},
            )).aio as client:
                options = dict(model='test-model', api_version='v1beta', stream=True, store=False,
                               automatic_continuation=False)
                user = {'type': 'user_input', 'content': [{'type': 'text', 'text': 'weather'}]}
                first = await client.interactions.create(input=[user], **options)
                events = [event async for event in first]
                assert all(event.event_type != 'UNKNOWN' for event in events)
                assert events[0].event_type == 'interaction.created'
                assert events[-1].event_type == 'interaction.completed'
                assert events[-1].interaction.status == 'requires_action'
                assert events[-1].interaction.usage.total_tokens == 8
                assert any(event.event_type == 'step.stop' for event in events)
                call = next(step for step in events[-1].interaction.steps if step.type == 'function_call')
                assert call.type == 'function_call' and call.id == 'call-weather'
                assert call.arguments == {'city': 'Shanghai'}
                history = [user, {'type': 'function_call', 'id': call.id, 'name': call.name,
                                  'arguments': call.arguments},
                           {'type': 'function_result', 'call_id': call.id, 'name': call.name, 'result': 'sunny'}]
                second = await client.interactions.create(input=history, **options)
                final = [event async for event in second]
                assert all(event.event_type != 'UNKNOWN' for event in final)
                assert final[-1].interaction.status == 'completed'
                assert any('Weather is sunny.' in str(event) for event in final if event.event_type == 'step.delta')
    assert len(seen) == 2


@pytest.mark.asyncio
async def test_buffered_chat_to_interactions_uses_google_auth_and_native_steps(db_session, monkeypatch):
    seen = []

    def upstream(req):
        seen.append(req)
        assert str(req.url) == 'https://upstream.example/v1beta/interactions'
        assert req.headers['x-goog-api-key'] == 'upstream-test-key'
        assert 'authorization' not in req.headers
        return httpx.Response(200, json={
            'id': 'interaction-upstream', 'model': 'real-model', 'status': 'completed',
            'created': '2026-11-29T00:00:00Z',
            'steps': [{'type': 'model_output', 'content': [{'type': 'text', 'text': 'hello back'}]}],
            'usage': {'total_input_tokens': 5, 'total_output_tokens': 3, 'total_tokens': 8},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as upstream_client:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'chat->interactions', upstream_client)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            result = await client.post(CHAT + '?key=do-not-forward', headers=AUTH, json={
                'model': 'test-model', 'messages': [{'role': 'user', 'content': 'hello'}],
            })
        await asyncio.sleep(0)
    assert result.status_code == 200
    assert result.json()['choices'][0]['message'] == {'role': 'assistant', 'content': 'hello back'}
    assert result.json()['usage']['total_tokens'] == 8
    assert len(seen) == 1 and records.attempts[0].outcome == 'success'


@pytest.mark.parametrize('disconnect', [False, True])
@pytest.mark.asyncio
async def test_chat_stream_to_interactions_over_bound_agent(db_session, monkeypatch, disconnect):
    resource = {'id': 'interaction-upstream', 'model': 'real-model', 'created': '2026-11-29T00:00:00Z'}
    message = {'type': 'model_output', 'content': [{'type': 'text', 'text': 'Weather is sunny.'}]}
    native_events = [
        {'event_type': 'interaction.created', 'interaction': {**resource, 'status': 'in_progress'}},
        {'event_type': 'step.start', 'index': 0, 'step': {'type': 'model_output', 'content': []}},
        {'event_type': 'step.delta', 'index': 0, 'delta': {'type': 'text', 'text': 'Weather is sunny.'}},
        {'event_type': 'step.stop', 'index': 0, 'usage': {'total_input_tokens': 5}},
        {'event_type': 'interaction.completed', 'interaction': {
            **resource, 'status': 'completed', 'steps': [message],
            'usage': {'total_output_tokens': 3, 'total_tokens': 8},
        }},
    ]

    class Manager:
        def get(self, name):
            return self if name == 'test-edge' else None

        async def send_request(self, name, request):
            assert name == 'test-edge' and request.stream
            assert request.url == 'https://upstream.example/v1beta/interactions'
            assert {k.lower(): v for k, v in request.headers.items()}['x-goog-api-key'] == 'upstream-test-key'
            body = json.loads(request.body)
            assert body['model'] == 'real-model' and body['stream'] is True and body['store'] is False
            assert 'stream_options' not in body
            stream = AgentStream('interactions-test', status_code=200, headers={'content-type': 'text/event-stream'})
            for event in native_events:
                if disconnect and event['event_type'] == 'interaction.completed':
                    stream._queue.put_nowait(AgentStreamError('synthetic upstream disconnect'))
                    break
                frame = f"event: {event['event_type']}\ndata: {json.dumps(event)}\n\n".encode()
                stream._queue.put_nowait(frame[:12])
                stream._queue.put_nowait(frame[12:])
            stream._queue.put_nowait(None)
            stream._started.set()
            return stream

    def deny_direct(_):
        pytest.fail('bound Agent must not be bypassed')

    manager = Manager()
    monkeypatch.setattr(router_module, 'get_agent_manager', lambda: manager)
    monkeypatch.setattr(proxy_agent_handler, 'get_agent_manager', lambda: manager)
    async with httpx.AsyncClient(transport=httpx.MockTransport(deny_direct)) as upstream_client:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'chat->interactions', upstream_client, via_agent=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            result = await client.post(CHAT + '?key=do-not-forward', headers=AUTH, json={
                'model': 'test-model', 'messages': [{'role': 'user', 'content': 'hello'}], 'stream': True,
                'stream_options': {'include_usage': True},
            })
        await asyncio.sleep(0)
    assert result.status_code == 200 and len(records.attempts) == 1
    assert 'Weather is sunny.' in result.text
    if disconnect:
        assert '[DONE]' not in result.text and '"error":' in result.text
        assert records.attempts[0].outcome == 'error'
    else:
        assert result.text.endswith('data: [DONE]\n\n') and '"total_tokens":8' in result.text
        assert records.attempts[0].outcome == 'success'
        assert records.metrics[0].prompt_tokens == 5
        assert records.metrics[0].completion_tokens == 3
        assert records.metrics[0].total_tokens == 8
