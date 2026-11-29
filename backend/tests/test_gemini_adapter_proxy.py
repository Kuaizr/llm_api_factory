import asyncio
import json

import httpx
import pytest

from app.api.v1.route_modules import proxy_agent_handler
from app.services import router as router_module
from app.services.agent_transport import AgentStream, AgentStreamError
from test_protocol_adapter_proxy import chat_stream, setup_proxy, sse


_GEMINI = '/gemini/v1beta/models/test-model'
_CHAT = '/openai/v1/chat/completions'
_AUTH = {'Authorization': 'Bearer fk-authorized', 'X-Rule-Group': 'bridge'}
_USER = {'role': 'user', 'parts': [{'text': 'weather'}]}
_CHAT_USER = {'role': 'user', 'content': 'weather'}


def native_candidate(*, part=None, finish=None):
    candidate = {'index': 0}
    if part:
        candidate['content'] = {'role': 'model', 'parts': [part]}
    if finish:
        candidate['finishReason'] = finish
    return {'responseId': 'gemini-response-1', 'candidates': [candidate]}


@pytest.mark.asyncio
async def test_gemini_stream_from_chat_supports_state_free_tool_replay(db_session, monkeypatch):
    seen = []

    def upstream(req):
        assert req.url.path == '/v1/chat/completions' and not req.url.query
        assert req.headers['Authorization'] == 'Bearer upstream-test-key'
        assert 'x-goog-api-key' not in req.headers
        p = json.loads(req.content)
        assert p['model'] == 'real-model'
        seen.append(p)
        if len(seen) == 2:
            assert p['messages'][-1] == {
                'role': 'tool', 'tool_call_id': 'call-weather', 'content': '{"forecast":"sunny"}',
            }
        assert p['stream'] is True and p['stream_options'] == {'include_usage': True}
        return httpx.Response(200, content=chat_stream(call=len(seen) == 1),
                              headers={'content-type': 'text/event-stream'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as upstream_client:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'gemini->chat', upstream_client)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as cli:
            path = _GEMINI + ':streamGenerateContent?alt=sse&key=fk-authorized&diagnostic=drop'
            headers = {'X-Rule-Group': 'bridge'}
            result = await cli.post(path, headers=headers, json={'contents': [_USER]})
            assert result.status_code == 200
            assert '[DONE]' not in result.text
            events = [json.loads(line[6:]) for line in result.text.splitlines() if line.startswith('data: ')]
            call = events[0]['candidates'][0]['content']['parts'][0]['functionCall']
            assert call == {'id': 'call-weather', 'name': 'weather', 'args': {'city': 'Shanghai'}}
            assert events[-1]['candidates'][0]['finishReason'] == 'STOP'
            history = [_USER, {'role': 'model', 'parts': [{'functionCall': call}]}, {'role': 'user', 'parts': [
                {'functionResponse': {'id': call['id'], 'name': call['name'], 'response': {'forecast': 'sunny'}}},
            ]}]
            followup = await cli.post(path, headers=headers, json={'contents': history})
        await asyncio.sleep(0)
    assert followup.status_code == 200 and 'Weather is sunny.' in followup.text
    assert len(seen) == 2
    assert [item.outcome for item in records.attempts] == ['success', 'success']


@pytest.mark.parametrize('mode', ['success', 'truncated_tail', 'transport_failure', 'json_mime'])
@pytest.mark.asyncio
async def test_gemini_stream_via_agent_joins_transport_and_terminal_once(db_session, monkeypatch, mode):
    calls = []

    class Manager:
        def get(self, name):
            return self if name == 'test-edge' else None

        async def send_request(self, name, request):
            calls.append(request)
            assert name == 'test-edge' and request.stream
            assert request.url == 'https://upstream.example/v1beta/models/real-model:streamGenerateContent?alt=sse'
            assert {key.lower(): value for key, value in request.headers.items()}['x-goog-api-key'] == 'upstream-test-key'
            body = json.loads(request.body)
            assert 'stream' not in body and 'model' not in body
            mime = 'application/json' if mode == 'json_mime' else 'text/event-stream; charset=utf-8'
            stream = AgentStream('gemini-test', status_code=200, headers={'content-type': mime})
            chunks = [
                sse(native_candidate(part={'text': '天气 ☀'})),
                sse(native_candidate(finish='STOP')),
                b'data: {"usageMetadata": {\ndata: "promptTokenCount": 5}}\n\n',
                sse({'usageMetadata': {'candidatesTokenCount': 3, 'totalTokenCount': 8}}),
            ]
            if mode == 'truncated_tail':
                chunks.append(b'data: {broken\n')
            if mode == 'transport_failure':
                chunks.append(AgentStreamError('synthetic transport failure'))
            for chunk in chunks:
                stream._queue.put_nowait(chunk)
            stream._queue.put_nowait(None)
            stream._started.set()
            return stream

    manager = Manager()
    monkeypatch.setattr(router_module, 'get_agent_manager', lambda: manager)
    monkeypatch.setattr(proxy_agent_handler, 'get_agent_manager', lambda: manager)

    def deny_direct(_):
        pytest.fail('bound Agent must not be bypassed')

    async with httpx.AsyncClient(transport=httpx.MockTransport(deny_direct)) as upstream_client:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'chat->gemini', upstream_client, via_agent=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as cli:
            res = await cli.post(_CHAT + '?key=do-not-forward&alt=wrong', headers=_AUTH, json={
                'model': 'test-model', 'messages': [_CHAT_USER], 'stream': True,
                'stream_options': {'include_usage': True},
            })
        await asyncio.sleep(0)
    assert len(calls) == 1 and len(records.attempts) == 1
    if mode == 'success':
        assert res.status_code == 200 and res.text.endswith('data: [DONE]\n\n')
        assert '"total_tokens":8' in res.text
        assert records.attempts[0].outcome == 'success'
        assert records.metrics[0].total_tokens == 8
        assert records.metrics[0].prompt_tokens == 5
    elif mode == 'json_mime':
        assert res.status_code == 502 and res.json()['error']['type'] == 'api_error'
        assert records.attempts[0].failure_reason == 'unexpected_upstream_stream_content_type'
    else:
        assert res.status_code == 200 and '"error":' in res.text and '[DONE]' not in res.text
        assert records.attempts[0].outcome == 'error'


@pytest.mark.asyncio
async def test_gemini_buffered_path_mode_and_gemini_error_shape(db_session, monkeypatch):
    calls = []

    def upstream(req):
        calls.append(req)
        obj = json.loads(req.content)
        assert 'stream' not in obj
        assert req.url.path == '/v1/chat/completions'
        return httpx.Response(200, json={
            'id': 'chatcmpl-valid', 'created': 42, 'object': 'chat.completion', 'model': 'real-model',
            'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'sunny'}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 5, 'completion_tokens': 3, 'total_tokens': 8},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as upstream_client:
        app, _, _ = await setup_proxy(monkeypatch, db_session, 'gemini->chat', upstream_client)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as cli:
            url = _GEMINI + ':generateContent'
            ok = await cli.post(url, headers={**_AUTH, 'Accept': 'text/event-stream'}, json={'contents': [_USER]})
            unsupported = await cli.post(url, headers=_AUTH, json={
                'contents': [{'role': 'user', 'parts': [{'text': 'not allowed', 'thoughtSignature': 'opaque'}]}],
            })
            unsupported_alt = await cli.post(_GEMINI + ':streamGenerateContent', headers=_AUTH,
                                             json={'contents': [_USER]})
            denied = await cli.post(url, headers={**_AUTH, 'Authorization': 'Bearer fk-default-only'},
                                    json={'contents': [_USER]})
    assert unsupported_alt.status_code == 400 and 'alt=sse' in unsupported_alt.json()['error']['message']
    assert denied.status_code == 404  # Existing routing hides inaccessible groups.
    assert len(calls) == 1
    assert ok.status_code == 200 and ok.json()['candidates'][0]['content']['parts'] == [{'text': 'sunny'}]
    assert unsupported.status_code == 400 and unsupported.json()['error']['status'] == 'INVALID_ARGUMENT'
    assert 'opaque' not in unsupported.text


@pytest.mark.asyncio
async def test_google_sdk_stream_and_tool_replay(db_session, monkeypatch):
    genai = pytest.importorskip('google.genai')
    from google.genai import types

    seen = []

    def upstream(req):
        assert req.url.path == '/v1/chat/completions'
        p = json.loads(req.content)
        seen.append(p)
        if len(seen) == 2:
            assert p['messages'][-1]['tool_call_id'] == 'call-weather'
            assert json.loads(p['messages'][-1]['content']) == {'forecast': 'sunny'}
        return httpx.Response(200, content=chat_stream(call=len(seen) == 1),
                              headers={'content-type': 'text/event-stream'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as upstream_client:
        app, _, _ = await setup_proxy(monkeypatch, db_session, 'gemini->chat', upstream_client)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as transport:
            async with genai.Client(api_key='fk-authorized', http_options=types.HttpOptions(
                base_url='http://factory/gemini', api_version='v1beta', httpx_async_client=transport,
                headers={'X-Rule-Group': 'bridge'},
            )).aio as client:
                first = await client.models.generate_content_stream(model='test-model', contents='weather')
                chunks = [chunk async for chunk in first]
                call = chunks[0].candidates[0].content.parts[0].function_call
                assert call.id == 'call-weather' and call.args == {'city': 'Shanghai'}
                assert chunks[-1].usage_metadata.total_token_count == 8
                full_history = [types.Content(role='user', parts=[types.Part(text='weather')]),
                                chunks[0].candidates[0].content,
                                types.Content(role='user', parts=[types.Part(function_response=types.FunctionResponse(
                                    id=call.id, name=call.name, response={'forecast': 'sunny'},
                                ))])]
                second = await client.models.generate_content_stream(model='test-model', contents=full_history)
                assert ''.join([chunk.text or '' async for chunk in second]) == 'Weather is sunny.'
    assert len(seen) == 2
