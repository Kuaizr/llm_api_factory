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
from test_messages_responses_proxy import native_message_stream
from test_protocol_adapter_proxy import anthropic_events, setup_proxy, sse

MESSAGES = '/anthropic/v1/messages'
GEMINI = '/gemini/v1beta/models/test-model'
AUTH = {'Authorization': 'Bearer fk-authorized', 'X-Rule-Group': 'bridge'}
M_USER = {'role': 'user', 'content': 'weather'}
G_USER = {'role': 'user', 'parts': [{'text': 'weather'}]}


def test_only_generation_methods_are_eligible(monkeypatch):
    monkeypatch.setenv('LLM_PROTOCOL_ADAPTER_RULES', '{"41":"message->gemini","42":"gemini->message"}')
    assert Settings().protocol_adapter_rules == {41: 'message->gemini', 42: 'gemini->message'}
    for method, path in [('POST', GEMINI + ':countTokens'), ('POST', GEMINI + ':embedContent'),
                         ('GET', GEMINI + ':generateContent'), ('POST', MESSAGES + '/count_tokens')]:
        request = Request({'type': 'http', 'method': method, 'path': path, 'headers': []})
        assert client_protocol(request) is None


def gemini_tool_stream():
    parts = [{'functionCall': {'name': 'weather', 'args': {'city': 'Shanghai'}}},
             {'functionCall': {'name': 'weather', 'args': {'city': 'Oslo'}}}]
    return b''.join([*(sse(native_candidate(part=part)) for part in parts),
                     sse(native_candidate(finish='STOP')),
                     sse({'usageMetadata': {'promptTokenCount': 5, 'candidatesTokenCount': 3, 'totalTokenCount': 8}})])


def gemini_text_stream():
    return b''.join([sse(native_candidate(part={'text': 'Weather is sunny.'})),
                     sse(native_candidate(finish='STOP')),
                     sse({'usageMetadata': {'promptTokenCount': 5, 'candidatesTokenCount': 3, 'totalTokenCount': 8}})])


@pytest.mark.asyncio
async def test_google_sdk_replays_native_message_tool(db_session, monkeypatch):
    genai = pytest.importorskip('google.genai')
    from google.genai import types

    seen = []

    def upstream(req):
        assert str(req.url) == 'https://upstream.example/v1/messages'
        assert req.headers['x-api-key'] == 'upstream-test-key' and req.headers['anthropic-version'] == '2023-06-01'
        assert 'x-goog-api-key' not in req.headers and 'authorization' not in req.headers
        body = json.loads(req.content)
        assert body['model'] == 'real-model' and body['max_tokens'] == 128 and body['stream'] is True
        assert 'stream_options' not in body
        seen.append(body)
        if len(seen) == 2:
            use = body['messages'][-2]['content'][-1]
            result = body['messages'][-1]['content'][0]
            assert use['id'] == result['tool_use_id'] == 'toolu_weather'
            assert json.loads(result['content']) == {'forecast': 'sunny'}
        return httpx.Response(200, content=native_message_stream(tool=len(seen) == 1),
                              headers={'content-type': 'text/event-stream'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as up:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'gemini->message', up)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as transport:
            async with genai.Client(api_key='fk-authorized', http_options=types.HttpOptions(
                base_url='http://factory/gemini', api_version='v1beta', httpx_async_client=transport,
                headers={'X-Rule-Group': 'bridge'},
            )).aio as client:
                config = types.GenerateContentConfig(max_output_tokens=128)
                messages = [types.Content(role='user', parts=[types.Part(text='weather')])]
                first = await client.models.generate_content_stream(model='test-model', contents=messages, config=config)
                chunks = [chunk async for chunk in first]
                call_chunk = next(c.candidates[0].content for c in chunks if c.candidates and c.candidates[0].content
                                  and any(part.function_call for part in c.candidates[0].content.parts or []))
                call = call_chunk.parts[0].function_call
                assert call.id == 'toolu_weather' and call.args == {'city': 'Shanghai'}
                assert chunks[-1].usage_metadata.total_token_count == 8
                messages.extend([call_chunk, types.Content(role='user', parts=[types.Part(
                    function_response=types.FunctionResponse(id=call.id, name=call.name, response={'forecast': 'sunny'}),
                )])])
                second = await client.models.generate_content_stream(model='test-model', contents=messages, config=config)
                assert ''.join([chunk.text or '' async for chunk in second]) == 'Weather is sunny.'
        await asyncio.sleep(0)
    assert len(seen) == len(records.attempts) == 2
    assert [row.outcome for row in records.attempts] == ['success', 'success']


@pytest.mark.asyncio
async def test_anthropic_sdk_replays_idless_gemini_parallel_tools(db_session, monkeypatch):
    anthropic = pytest.importorskip('anthropic')
    httpx2 = pytest.importorskip('httpx2')
    seen = []

    def upstream(req):
        assert str(req.url) == 'https://upstream.example/v1beta/models/real-model:streamGenerateContent?alt=sse'
        assert req.headers['x-goog-api-key'] == 'upstream-test-key' and 'x-api-key' not in req.headers
        body = json.loads(req.content)
        assert 'stream' not in body and 'model' not in body
        assert body['generationConfig']['maxOutputTokens'] == 128
        seen.append(body)
        if len(seen) == 2:
            calls = [part['functionCall'] for part in body['contents'][-2]['parts']]
            results = [part['functionResponse'] for part in body['contents'][-1]['parts']]
            assert [call['args']['city'] for call in calls] == ['Shanghai', 'Oslo']
            assert [result['response'] for result in results] == [{'result': 'sunny'}, {'result': 'rainy'}]
            assert all('id' not in part for part in [*calls, *results])
        return httpx.Response(200, content=gemini_tool_stream() if len(seen) == 1 else gemini_text_stream(),
                              headers={'content-type': 'text/event-stream'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as up:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'message->gemini', up)
        async with anthropic.AsyncAnthropic(api_key='fk-authorized', base_url='http://factory/anthropic', max_retries=0,
              http_client=httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app))) as client:
            options = dict(model='test-model', max_tokens=128, extra_headers={'X-Rule-Group': 'bridge'},
                           tools=[{'name': 'weather', 'input_schema': {'type': 'object'}}])
            async with client.messages.stream(messages=[M_USER], **options) as stream:
                first = await stream.get_final_message()
            assert first.stop_reason == 'tool_use'
            assert [call.input['city'] for call in first.content] == ['Shanghai', 'Oslo']
            assert first.content[0].id != first.content[1].id
            assert all(call.id.startswith('gemini_bridge_') for call in first.content)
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


@pytest.mark.parametrize('mode', ['clean', 'partial_tail', 'late_error', 'wrong_mime'])
@pytest.mark.asyncio
async def test_bound_agent_gemini_tail_gates_messages_success(db_session, monkeypatch, mode):
    class Manager:
        def get(self, name):
            return self if name == 'test-edge' else None

        async def send_request(self, name, request):
            assert name == 'test-edge' and request.stream
            assert request.url == 'https://upstream.example/v1beta/models/real-model:streamGenerateContent?alt=sse'
            assert {k.lower(): v for k, v in request.headers.items()}['x-goog-api-key'] == 'upstream-test-key'
            mime = 'application/json' if mode == 'wrong_mime' else 'text/event-stream'
            stream = AgentStream('gemini-edge', status_code=200, headers={'content-type': mime})
            pieces = [sse(native_candidate(part={'text': '天气 ☀'})), sse(native_candidate(finish='MAX_TOKENS')),
                       b'data: {"usageMetadata": {\ndata: "promptTokenCount": 5}}\n\n',
                       sse({'usageMetadata': {'candidatesTokenCount': 3, 'totalTokenCount': 8}})]
            for piece in pieces:
                stream._queue.put_nowait(piece[:13])
                stream._queue.put_nowait(piece[13:])
            if mode == 'partial_tail':
                stream._queue.put_nowait(b'data: {partial\n')
            if mode == 'late_error':
                stream._queue.put_nowait(AgentStreamError('synthetic late transport failure'))
            stream._queue.put_nowait(None)
            stream._started.set()
            return stream

    manager = Manager()
    monkeypatch.setattr(router_module, 'get_agent_manager', lambda: manager)
    monkeypatch.setattr(routes, 'get_agent_manager', lambda: manager)

    def deny_direct(_):
        pytest.fail('bound Agent must not be bypassed')

    async with httpx.AsyncClient(transport=httpx.MockTransport(deny_direct)) as up:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'message->gemini', up, via_agent=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            result = await client.post(MESSAGES + '?alt=ignored&key=do-not-forward', headers=AUTH,
                json={'model': 'test-model', 'max_tokens': 128, 'stream': True, 'messages': [M_USER]})
        await asyncio.sleep(0)
    assert len(records.attempts) == 1
    if mode == 'wrong_mime':
        assert result.status_code == 502 and result.json()['type'] == 'error'
        return
    events = anthropic_events(result)
    assert result.status_code == 200 and any(e.get('delta', {}).get('text') == '天气 ☀' for e in events)
    if mode == 'clean':
        assert events[-1]['type'] == 'message_stop' and events[-2]['delta']['stop_reason'] == 'max_tokens'
        assert records.attempts[0].outcome == 'success'
        assert records.metrics[0].prompt_tokens == 5 and records.metrics[0].total_tokens == 8
    else:
        assert events[-1]['type'] == 'error' and all(e['type'] != 'message_stop' for e in events)
        assert records.attempts[0].outcome == 'error'


@pytest.mark.parametrize('direction', ['message->gemini', 'gemini->message'])
@pytest.mark.asyncio
async def test_buffered_pair_translates_stop_and_respects_native_http_method(db_session, monkeypatch, direction):
    from_message = direction == 'message->gemini'

    def upstream(req):
        body = json.loads(req.content)
        assert not req.url.query and not body.get('stream')
        if from_message:
            assert req.url.path == '/v1beta/models/real-model:generateContent' and 'model' not in body
            assert body['generationConfig']['stopSequences'] == ['STOP']
            native = {**native_candidate(part={'text': 'ok'}, finish='STOP'),
                      'usageMetadata': {'promptTokenCount': 5, 'candidatesTokenCount': 3, 'totalTokenCount': 8}}
        else:
            assert req.url.path == '/v1/messages' and body['model'] == 'real-model'
            assert body['stop_sequences'] == ['STOP']
            native = {'id': 'msg_upstream', 'type': 'message', 'model': 'real-model', 'role': 'assistant',
                      'content': [{'type': 'text', 'text': 'ok'}], 'stop_reason': 'stop_sequence',
                      'stop_sequence': 'STOP', 'usage': {'input_tokens': 5, 'output_tokens': 3}}
        return httpx.Response(200, json=native)

    body = ({'model': 'test-model', 'max_tokens': 128, 'messages': [M_USER], 'stop_sequences': ['STOP']}
            if from_message else {'contents': [G_USER], 'generationConfig': {'maxOutputTokens': 128,
                                                                             'stopSequences': ['STOP']}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as up:
        app, _, records = await setup_proxy(monkeypatch, db_session, direction, up)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            result = await client.post(MESSAGES if from_message else GEMINI + ':generateContent',
                                       headers={**AUTH, 'Accept': 'text/event-stream'} if not from_message else AUTH,
                                       json=body)
        await asyncio.sleep(0)
    assert result.status_code == 200 and records.metrics[0].total_tokens == 8
    parsed = result.json()
    if from_message:
        assert parsed['stop_reason'] == 'end_turn' and parsed['content'][0]['text'] == 'ok'
    else:
        assert parsed['candidates'][0]['finishReason'] == 'STOP'
        assert parsed['candidates'][0]['content']['parts'][0]['text'] == 'ok'


@pytest.mark.parametrize('enabled', [True, False])
@pytest.mark.asyncio
async def test_disabled_scope_unsupported_signature_and_alt_never_forward(db_session, monkeypatch, enabled):
    def deny(_):
        pytest.fail('invalid or unauthorized bridge requests must not reach upstream')

    async with httpx.AsyncClient(transport=httpx.MockTransport(deny)) as up:
        app, _, _ = await setup_proxy(monkeypatch, db_session, 'gemini->message', up, enabled=enabled)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            wrong = await client.post(GEMINI + ':streamGenerateContent?alt=json', headers=AUTH,
                                      json={'contents': [G_USER]})
            signature = await client.post(GEMINI + ':generateContent', headers=AUTH, json={
                'contents': [{'role': 'user', 'parts': [{'text': 'weather', 'thoughtSignature': 'do-not-log'}]}],
            })
            unauthorized = await client.post(GEMINI + ':generateContent', json={'contents': [G_USER]},
                                             headers={**AUTH, 'Authorization': 'Bearer fk-default-only'})
    assert wrong.status_code == signature.status_code == (400 if enabled else 404)
    assert unauthorized.status_code == 404 and 'do-not-log' not in signature.text
