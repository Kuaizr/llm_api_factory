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
from test_gemini_adapter_proxy import native_candidate
from test_messages_gemini_proxy import gemini_text_stream, gemini_tool_stream, G_USER
from test_messages_responses_proxy import native_response_frames
from test_protocol_adapter_proxy import setup_proxy, sse

RESPONSES = '/openai/v1/responses'
GEMINI = '/gemini/v1beta/models/test-model'
AUTH = {'Authorization': 'Bearer fk-authorized', 'X-Rule-Group': 'bridge'}


def test_generation_only_and_opt_in_settings(monkeypatch):
    monkeypatch.setenv('LLM_PROTOCOL_ADAPTER_RULES', '{"41":"responses->gemini","42":"gemini->responses"}')
    assert Settings().protocol_adapter_rules == {41: 'responses->gemini', 42: 'gemini->responses'}
    for method, path in [('POST', RESPONSES + '/compact'), ('POST', GEMINI + ':countTokens'),
                         ('GET', RESPONSES + '/existing-id'), ('POST', '/gemini/v1beta/interactions')]:
        protocol = client_protocol(Request({'type': 'http', 'method': method, 'path': path, 'headers': []}))
        assert protocol not in {'gemini', 'responses'}


@pytest.mark.asyncio
async def test_openai_sdk_replays_idless_gemini_calls_over_responses(db_session, monkeypatch):
    openai = pytest.importorskip('openai')
    seen = []

    def upstream(req):
        assert str(req.url) == 'https://upstream.example/v1beta/models/real-model:streamGenerateContent?alt=sse'
        assert req.headers['x-goog-api-key'] == 'upstream-test-key'
        assert 'authorization' not in req.headers and 'openai-beta' not in req.headers
        body = json.loads(req.content)
        assert not {'model', 'stream', 'store', 'stream_options'}.intersection(body)
        assert body['generationConfig']['maxOutputTokens'] == 128
        seen.append(body)
        if len(seen) == 2:
            calls = [part['functionCall'] for part in body['contents'][-2]['parts']]
            results = [part['functionResponse'] for part in body['contents'][-1]['parts']]
            assert [call['args']['city'] for call in calls] == ['Shanghai', 'Oslo']
            assert [response['response'] for response in results] == [{'result': 'sunny'}, {'result': 'rainy'}]
            assert all('id' not in value for value in [*calls, *results])
        return httpx.Response(200, content=gemini_tool_stream() if len(seen) == 1 else gemini_text_stream(),
                              headers={'content-type': 'text/event-stream'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as up:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'responses->gemini', up)
        async with openai.AsyncOpenAI(api_key='fk-authorized', base_url='http://factory/openai/v1', max_retries=0,
              http_client=httpx.AsyncClient(transport=httpx.ASGITransport(app=app))) as client:
            initial = [{'role': 'user', 'content': 'weather'}]
            options = dict(model='test-model', max_output_tokens=128, store=False, tools=[{
                'type': 'function', 'name': 'weather', 'strict': False, 'parameters': {'type': 'object'},
            }], extra_headers={'X-Rule-Group': 'bridge', 'openai-beta': 'do-not-forward'},
                extra_query={'key': 'do-not-forward', 'alt': 'ignored'})
            async with client.responses.stream(input=initial, **options) as stream:
                first = await stream.get_final_response()
            one, two = first.output
            assert first.status == 'completed' and first.usage.total_tokens == 8
            assert first.tools[0].name == 'weather'
            assert [call.type for call in (one, two)] == ['function_call', 'function_call']
            assert one.call_id != two.call_id and all(call.call_id.startswith('gemini_bridge_') for call in (one, two))
            assert one.id != one.call_id and two.id != two.call_id
            history = [*initial, *(call.to_dict(exclude_none=True) for call in (one, two)),
                       {'type': 'function_call_output', 'call_id': two.call_id, 'output': 'rainy'},
                       {'type': 'function_call_output', 'call_id': one.call_id, 'output': 'sunny'}]
            async with client.responses.stream(input=history, **options) as stream:
                assert (await stream.get_final_response()).output_text == 'Weather is sunny.'
        await asyncio.sleep(0)
    assert len(seen) == len(records.attempts) == 2
    assert [row.outcome for row in records.attempts] == ['success', 'success']


@pytest.mark.asyncio
async def test_google_sdk_replays_native_responses_parallel_calls(db_session, monkeypatch):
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
            assert [c['call_id'] for c in calls] == ['call_weather_0', 'call_weather_1']
            assert {r['call_id']: json.loads(r['output']) for r in results} == {
                'call_weather_0': {'forecast': 'sunny'}, 'call_weather_1': {'forecast': 'rainy'},
            }
        return httpx.Response(200, content=b''.join(native_response_frames(tools=len(seen) == 1)),
                              headers={'content-type': 'text/event-stream'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as up:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'gemini->responses', up)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as transport:
            async with genai.Client(api_key='fk-authorized', http_options=types.HttpOptions(
                base_url='http://factory/gemini', api_version='v1beta', httpx_async_client=transport,
                headers={'X-Rule-Group': 'bridge'},
            )).aio as client:
                config = types.GenerateContentConfig(max_output_tokens=128)
                first = await client.models.generate_content_stream(model='test-model', contents=[G_USER], config=config)
                chunks = [chunk async for chunk in first]
                calls = [part.function_call for chunk in chunks for cand in chunk.candidates or [] if cand.content
                         for part in cand.content.parts or [] if part.function_call]
                assert [call.id for call in calls] == ['call_weather_0', 'call_weather_1']
                assert [call.args['city'] for call in calls] == ['Shanghai', 'Oslo']
                assert chunks[-1].usage_metadata.total_token_count == 8
                tool_call = types.Content(role='model', parts=[types.Part(function_call=call) for call in calls])
                tool_result = types.Content(role='user', parts=[types.Part(function_response=types.FunctionResponse(
                    id=call.id, name=call.name, response={'forecast': forecast},
                )) for call, forecast in zip(reversed(calls), ['rainy', 'sunny'])])
                next_stream = await client.models.generate_content_stream(model='test-model',
                    contents=[G_USER, tool_call, tool_result], config=config)
                assert ''.join([chunk.text or '' async for chunk in next_stream]) == 'Hello from Responses.'
        await asyncio.sleep(0)
    assert len(seen) == len(records.attempts) == 2
    assert [row.outcome for row in records.attempts] == ['success', 'success']


@pytest.mark.parametrize('mode', ['success', 'trailing_error', 'wrong_mime'])
@pytest.mark.asyncio
async def test_agent_completed_marker_requires_clean_transport_and_late_usage(db_session, monkeypatch, mode):
    class Manager:
        def get(self, name):
            return self if name == 'test-edge' else None

        async def send_request(self, name, request):
            assert name == 'test-edge' and request.stream
            assert request.url == 'https://upstream.example/v1beta/models/real-model:streamGenerateContent?alt=sse'
            mime = 'application/json' if mode == 'wrong_mime' else 'text/event-stream'
            stream = AgentStream('gemini-edge', status_code=200, headers={'content-type': mime})
            frames = [sse(native_candidate(part={'text': '同时输出'})), sse(native_candidate(finish='MAX_TOKENS')),
                      b'data: {"usageMetadata": {\ndata: "promptTokenCount": 5}}\n\n',
                      sse({'usageMetadata': {'candidatesTokenCount': 3, 'totalTokenCount': 8}})]
            for frame in frames:
                stream._queue.put_nowait(frame[:10])
                stream._queue.put_nowait(frame[10:])
            if mode == 'trailing_error':
                stream._queue.put_nowait(AgentStreamError('synthetic late error'))
            stream._queue.put_nowait(None)
            stream._started.set()
            return stream

    manager = Manager()
    monkeypatch.setattr(router_module, 'get_agent_manager', lambda: manager)
    monkeypatch.setattr(routes, 'get_agent_manager', lambda: manager)
    def deny(_):
        pytest.fail('bound Agent must not be bypassed')

    async with httpx.AsyncClient(transport=httpx.MockTransport(deny)) as up:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'responses->gemini', up, via_agent=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            response = await client.post(RESPONSES, headers=AUTH, json={
                'model': 'test-model', 'input': 'weather', 'max_output_tokens': 128, 'stream': True,
            })
        await asyncio.sleep(0)
    assert len(records.attempts) == 1
    if mode == 'wrong_mime':
        assert response.status_code == 502
        assert records.attempts[0].failure_reason == 'unexpected_upstream_stream_content_type'
        return
    assert response.status_code == 200
    data = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
    assert any(event.get('delta') == '同时输出' for event in data)
    if mode == 'success':
        assert data[-1]['type'] == 'response.incomplete'
        assert data[-1]['response']['incomplete_details'] == {'reason': 'max_output_tokens'}
        assert records.attempts[0].outcome == 'success'
        assert records.metrics[0].prompt_tokens == 5 and records.metrics[0].total_tokens == 8
    else:
        assert data[-1]['type'] == 'error' and records.attempts[0].outcome == 'error'
        assert all(event['type'] not in {'response.completed', 'response.incomplete'} for event in data)


@pytest.mark.parametrize('direction', ['responses->gemini', 'gemini->responses'])
@pytest.mark.asyncio
async def test_direct_buffered_pair_keeps_token_limit_and_incomplete_reason(db_session, monkeypatch, direction):
    from_responses = direction == 'responses->gemini'

    def upstream(req):
        body = json.loads(req.content)
        assert not req.url.query and not body.get('stream')
        if from_responses:
            assert req.url.path == '/v1beta/models/real-model:generateContent' and 'model' not in body
            assert body['generationConfig']['maxOutputTokens'] == 128
            payload = {**native_candidate(part={'text': 'partial'}, finish='MAX_TOKENS'),
                       'usageMetadata': {'promptTokenCount': 5, 'candidatesTokenCount': 3, 'totalTokenCount': 8}}
        else:
            assert req.url.path == '/v1/responses' and body['model'] == 'real-model'
            assert body['store'] is False and body['max_output_tokens'] == 128
            payload = {'id': 'resp_native', 'object': 'response', 'created_at': 1795910400,
                       'status': 'incomplete', 'incomplete_details': {'reason': 'max_output_tokens'},
                       'output': [{'type': 'message', 'role': 'assistant', 'id': 'msg_native', 'status': 'incomplete',
                                   'content': [{'type': 'output_text', 'text': 'partial', 'annotations': []}]}],
                       'usage': {'input_tokens': 5, 'output_tokens': 3, 'total_tokens': 8}}
        return httpx.Response(200, json=payload)

    body = ({'model': 'test-model', 'input': 'weather', 'max_output_tokens': 128} if from_responses
            else {'contents': [G_USER], 'generationConfig': {'maxOutputTokens': 128}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as up:
        app, _, records = await setup_proxy(monkeypatch, db_session, direction, up)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            response = await client.post(RESPONSES if from_responses else GEMINI + ':generateContent',
                                         headers=AUTH, json=body)
        await asyncio.sleep(0)
    assert response.status_code == 200 and records.metrics[0].total_tokens == 8
    result = response.json()
    if from_responses:
        assert result['status'] == 'incomplete' and result['incomplete_details']['reason'] == 'max_output_tokens'
        assert result['output'][0]['content'][0]['text'] == 'partial'
    else:
        assert result['candidates'][0]['finishReason'] == 'MAX_TOKENS'
        assert result['candidates'][0]['content']['parts'][0]['text'] == 'partial'


@pytest.mark.parametrize('enabled', [True, False])
@pytest.mark.asyncio
async def test_gemini_stop_sequences_are_not_silently_dropped_on_responses_route(db_session, monkeypatch, enabled):
    def deny(_):
        pytest.fail('invalid or unauthorized bridge request must not reach upstream')

    async with httpx.AsyncClient(transport=httpx.MockTransport(deny)) as up:
        app, _, _ = await setup_proxy(monkeypatch, db_session, 'gemini->responses', up, enabled=enabled)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            body = {'contents': [G_USER], 'generationConfig': {'stopSequences': ['custom']}}
            rejected = await client.post(GEMINI + ':generateContent', headers=AUTH, json=body)
            unauthorized = await client.post(GEMINI + ':generateContent', json={'contents': [G_USER]},
                                             headers={**AUTH, 'Authorization': 'Bearer fk-default-only'})
    assert rejected.status_code == (400 if enabled else 404)
    assert unauthorized.status_code == 404
