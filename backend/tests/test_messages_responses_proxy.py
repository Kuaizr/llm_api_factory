import asyncio
import json

import httpx
import pytest

from app.api.v1 import routes
from app.api.v1.route_modules.proxy_protocol import client_protocol
from app.core.config import Settings
from starlette.requests import Request
from app.services import router as router_module
from app.services.agent_transport import AgentStream, AgentStreamError
from test_protocol_adapter_proxy import anthropic_events, setup_proxy


AUTH = {'Authorization': 'Bearer fk-authorized', 'X-Rule-Group': 'bridge'}
MESSAGES = '/anthropic/v1/messages'
RESPONSES = '/openai/v1/responses'


def test_pair_opt_in_and_generation_only(monkeypatch):
    monkeypatch.setenv('LLM_PROTOCOL_ADAPTER_RULES', '{"41":"message->responses","42":"responses->message"}')
    assert Settings().protocol_adapter_rules == {41: 'message->responses', 42: 'responses->message'}
    for method, path in [('POST', RESPONSES + '/compact'), ('POST', MESSAGES + '/count_tokens'),
                         ('GET', RESPONSES), ('GET', RESPONSES + '/resp_existing'),
                         ('POST', RESPONSES + '/resp_existing/cancel')]:
        request = Request({'type': 'http', 'method': method, 'path': path, 'headers': []})
        assert client_protocol(request) is None


def frame(kind, body):
    return f'event: {kind}\ndata: {json.dumps({"type": kind, **body})}\n\n'.encode()


def native_message_stream(*, tool):
    start = {'id': 'msg_source', 'type': 'message', 'role': 'assistant', 'model': 'real-model',
             'content': [], 'stop_reason': None, 'stop_sequence': None,
             'usage': {'input_tokens': 5, 'output_tokens': 1}}
    call = {'type': 'tool_use', 'id': 'toolu_weather', 'name': 'weather', 'input': {}}
    text = {'type': 'text', 'text': ''}
    deltas = ([{'type': 'input_json_delta', 'partial_json': '{"city":'},
               {'type': 'input_json_delta', 'partial_json': '"Shanghai"}'}]
              if tool else [{'type': 'text_delta', 'text': 'Weather is sunny.'}])
    out = [frame('message_start', {'message': start}),
           frame('content_block_start', {'index': 0, 'content_block': call if tool else text})]
    out.extend(frame('content_block_delta', {'index': 0, 'delta': delta}) for delta in deltas)
    out.extend([frame('content_block_stop', {'index': 0}),
                frame('message_delta', {'delta': {'stop_reason': 'tool_use' if tool else 'end_turn',
                                                'stop_sequence': None}, 'usage': {'output_tokens': 3}}),
                frame('message_stop', {})])
    return b''.join(out)


def native_response_frames(*, status='completed', tools=False):
    response = {'id': 'resp_source', 'object': 'response', 'created_at': 1785420600, 'model': 'real-model',
                'status': 'in_progress', 'output': [], 'error': None, 'incomplete_details': None}
    item = {'id': 'msg_content', 'type': 'message', 'role': 'assistant', 'status': 'in_progress', 'content': []}
    part = {'type': 'output_text', 'text': '', 'annotations': []}
    end_part = {**part, 'text': 'Hello from Responses.'}
    end_item = {**item, 'content': [end_part], 'status': status}
    position = {'item_id': item['id'], 'output_index': 0, 'content_index': 0}
    messages = [
        ('response.created', {'response': response}), ('response.in_progress', {'response': response}),
        ('response.output_item.added', {'output_index': 0, 'item': item}),
        ('response.content_part.added', {**position, 'part': part}),
        ('response.output_text.delta', {**position, 'delta': end_part['text'], 'logprobs': []}),
        ('response.output_text.done', {**position, 'text': end_part['text'], 'logprobs': []}),
        ('response.content_part.done', {**position, 'part': end_part}),
        ('response.output_item.done', {'output_index': 0, 'item': end_item}),
        ('response.' + status, {'response': {**response, 'status': status, 'output': [end_item],
          'incomplete_details': {'reason': 'max_output_tokens'} if status == 'incomplete' else None,
          'usage': {'input_tokens': 5, 'output_tokens': 3, 'total_tokens': 8}}}),
    ]
    if tools:
        early, terminal = messages[:2], messages[-1][1]['response']
        calls = [
            {'id': f'fc_weather_{i}', 'call_id': f'call_weather_{i}', 'type': 'function_call',
             'name': 'weather', 'arguments': '', 'status': 'in_progress'} for i in range(2)
        ]
        early.extend(('response.output_item.added', {'output_index': i, 'item': call}) for i, call in enumerate(calls))
        combined = ['{"city":"Shanghai"}', '{"city":"Oslo"}']
        for start, end in [(0, 8), (8, None)]:
            early.extend(('response.function_call_arguments.delta', {
                'item_id': call['id'], 'output_index': i, 'delta': combined[i][start:end],
            }) for i, call in enumerate(calls))
        finished = [{**call, 'arguments': combined[i], 'status': 'completed'} for i, call in enumerate(calls)]
        for i, call in enumerate(finished):
            early.append(('response.function_call_arguments.done', {
                'item_id': call['id'], 'output_index': i, 'arguments': call['arguments'], 'name': 'weather',
            }))
            early.append(('response.output_item.done', {'output_index': i, 'item': call}))
        messages = [*early, ('response.completed', {'response': {**terminal, 'output': finished}})]
    return [frame(kind, {'sequence_number': index, **body}) for index, (kind, body) in enumerate(messages)]


@pytest.mark.asyncio
async def test_official_openai_sdk_stream_tools_via_native_messages(db_session, monkeypatch):
    openai = pytest.importorskip('openai')
    seen = []

    def upstream(request):
        assert str(request.url) == 'https://upstream.example/v1/messages'
        assert request.headers['x-api-key'] == 'upstream-test-key'
        assert request.headers['anthropic-version'] == '2023-06-01'
        assert 'authorization' not in request.headers and 'anthropic-beta' not in request.headers
        payload = json.loads(request.content)
        assert payload['model'] == 'real-model' and payload['stream'] is True
        assert payload['max_tokens'] == 200 and 'store' not in payload
        seen.append(payload)
        if len(seen) == 2:
            assert payload['messages'][-2]['content'][-1]['id'] == 'toolu_weather'
            assert payload['messages'][-1]['content'][0]['tool_use_id'] == 'toolu_weather'
        return httpx.Response(200, content=native_message_stream(tool=len(seen) == 1),
                              headers={'content-type': 'text/event-stream'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as upstream_client:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'responses->message', upstream_client)
        async with openai.AsyncOpenAI(api_key='fk-authorized', base_url='http://factory/openai/v1', max_retries=0,
              http_client=httpx.AsyncClient(transport=httpx.ASGITransport(app=app))) as client:
            kwargs = dict(model='test-model', max_output_tokens=200, store=False,
                          extra_headers={'X-Rule-Group': 'bridge', 'anthropic-beta': 'do-not-forward'},
                          extra_query={'api_key': 'do-not-forward'}, tools=[{
                              'type': 'function', 'name': 'weather', 'strict': False,
                              'parameters': {'type': 'object', 'properties': {'city': {'type': 'string'}}},
                          }])
            initial = [{'role': 'user', 'content': 'Weather please'}]
            async with client.responses.stream(input=initial, **kwargs) as first:
                result = await first.get_final_response()
            call = result.output[0]
            assert result.status == 'completed' and result.usage.total_tokens == 8
            assert result.tools[0].name == 'weather'
            assert call.type == 'function_call' and call.call_id == 'toolu_weather' and call.id != call.call_id
            assert json.loads(call.arguments) == {'city': 'Shanghai'}
            history = [*initial, call.to_dict(exclude_none=True),
                       {'type': 'function_call_output', 'call_id': call.call_id, 'output': 'sunny'}]
            async with client.responses.stream(input=history, **kwargs) as second:
                assert (await second.get_final_response()).output_text == 'Weather is sunny.'
        await asyncio.sleep(0)
    assert len(seen) == 2 and all(row.outcome == 'success' for row in records.attempts)


@pytest.mark.parametrize('mode', ['ok', 'truncated', 'wrong_mime'])
@pytest.mark.asyncio
async def test_messages_stream_to_responses_through_bound_agent(db_session, monkeypatch, mode):
    class Manager:
        def get(self, name):
            return self if name == 'test-edge' else None

        async def send_request(self, name, request):
            assert name == 'test-edge' and request.stream
            assert request.url == 'https://upstream.example/v1/responses'
            assert {k.lower(): v for k, v in request.headers.items()}['authorization'] == 'Bearer upstream-test-key'
            body = json.loads(request.body)
            assert body['model'] == 'real-model' and body['store'] is False and body['stream'] is True
            assert 'stream_options' not in body
            mime = 'application/json' if mode == 'wrong_mime' else 'text/event-stream'
            stream = AgentStream('responses-edge', status_code=200, headers={'content-type': mime})
            events = native_response_frames(status='incomplete')
            for chunk in events if mode == 'ok' else events[:-1]:
                stream._queue.put_nowait(chunk[:11])
                stream._queue.put_nowait(chunk[11:])
            stream._queue.put_nowait(AgentStreamError('synthetic transport failure') if mode == 'truncated' else None)
            stream._started.set()
            return stream

    manager = Manager()
    monkeypatch.setattr(router_module, 'get_agent_manager', lambda: manager)
    monkeypatch.setattr(routes, 'get_agent_manager', lambda: manager)
    def deny_direct(_):
        pytest.fail('bound Agent must not be bypassed')

    async with httpx.AsyncClient(transport=httpx.MockTransport(deny_direct)) as upstream_client:
        app, _, records = await setup_proxy(monkeypatch, db_session, 'message->responses', upstream_client, via_agent=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            result = await client.post(MESSAGES + '?key=do-not-forward', headers=AUTH, json={
                'model': 'test-model', 'max_tokens': 200, 'stream': True,
                'messages': [{'role': 'user', 'content': 'hello'}],
            })
        await asyncio.sleep(0)
    if mode == 'wrong_mime':
        assert result.status_code == 502 and result.json()['type'] == 'error'
        assert records.attempts[0].failure_reason == 'unexpected_upstream_stream_content_type'
        return
    assert result.status_code == 200
    events = anthropic_events(result)
    assert any(event['type'] == 'content_block_delta' and event['delta'].get('text') == 'Hello from Responses.'
               for event in events)
    if mode == 'truncated':
        assert events[-1]['type'] == 'error'
        assert all(event['type'] != 'message_stop' for event in events)
        assert records.attempts[0].outcome == 'error'
    else:
        assert events[-1]['type'] == 'message_stop'
        assert events[-2]['delta']['stop_reason'] == 'max_tokens'
        assert records.attempts[0].outcome == 'success'
        assert records.metrics[0].prompt_tokens == 5 and records.metrics[0].total_tokens == 8


@pytest.mark.asyncio
async def test_official_anthropic_sdk_replays_parallel_tool_stream(db_session, monkeypatch):
    anthropic = pytest.importorskip('anthropic')
    httpx2 = pytest.importorskip('httpx2')
    seen = []

    def upstream(request):
        assert request.url.path == '/v1/responses'
        payload = json.loads(request.content)
        assert payload['store'] is False
        seen.append(payload)
        if len(seen) == 2:
            calls = [item for item in payload['input'] if item['type'] == 'function_call']
            results = [item for item in payload['input'] if item['type'] == 'function_call_output']
            assert [c['call_id'] for c in calls] == ['call_weather_0', 'call_weather_1']
            assert {r['call_id']: r['output'] for r in results} == {
                'call_weather_0': 'sunny', 'call_weather_1': 'rainy',
            }
        return httpx.Response(200, content=b''.join(native_response_frames(tools=len(seen) == 1)),
                              headers={'content-type': 'text/event-stream'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as upstream_client:
        app, _, _ = await setup_proxy(monkeypatch, db_session, 'message->responses', upstream_client)
        async with anthropic.AsyncAnthropic(api_key='fk-authorized', base_url='http://factory/anthropic', max_retries=0,
              http_client=httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app))) as client:
            initial = [{'role': 'user', 'content': 'weather'}]
            options = dict(model='test-model', max_tokens=128, extra_headers={'X-Rule-Group': 'bridge'},
                           tools=[{'name': 'weather', 'input_schema': {'type': 'object'}}])
            async with client.messages.stream(messages=initial, **options) as stream:
                first = await stream.get_final_message()
            assert first.stop_reason == 'tool_use'
            assert [(call.type, call.id, call.input) for call in first.content] == [
                ('tool_use', 'call_weather_0', {'city': 'Shanghai'}), ('tool_use', 'call_weather_1', {'city': 'Oslo'}),
            ]
            history = [*initial, {'role': 'assistant', 'content': [
                call.model_dump(exclude_none=True) for call in first.content]}, {'role': 'user', 'content': [
                {'type': 'tool_result', 'tool_use_id': first.content[1].id, 'content': 'rainy'},
                {'type': 'tool_result', 'tool_use_id': first.content[0].id, 'content': 'sunny'},
            ]}]
            async with client.messages.stream(messages=history, **options) as stream:
                assert [text async for text in stream.text_stream] == ['Hello from Responses.']
                final = await stream.get_final_message()
            assert final.stop_reason == 'end_turn'
            assert final.usage.input_tokens == 5 and final.usage.output_tokens == 3
    assert len(seen) == 2


@pytest.mark.parametrize('direction', ['message->responses', 'responses->message'])
@pytest.mark.asyncio
async def test_buffered_protocol_bridge_keeps_token_limit_and_usage(db_session, monkeypatch, direction):
    from_messages = direction.startswith('message')

    def upstream(request):
        body = json.loads(request.content)
        assert body['model'] == 'real-model' and not body.get('stream')
        if from_messages:
            assert request.url.path == '/v1/responses'
            assert body['max_output_tokens'] == 200 and body['store'] is False
            native = {'id': 'resp_buffered', 'object': 'response', 'model': 'real-model', 'created_at': 1785420600,
                      'status': 'completed', 'output': [{'id': 'msg_buffered', 'type': 'message', 'role': 'assistant',
                          'status': 'completed', 'content': [{'type': 'output_text', 'text': 'hello', 'annotations': []}]}],
                      'usage': {'input_tokens': 5, 'output_tokens': 3, 'total_tokens': 8}}
        else:
            assert request.url.path == '/v1/messages' and body['max_tokens'] == 200
            native = {'id': 'msg_buffered', 'type': 'message', 'role': 'assistant', 'model': 'real-model',
                      'stop_reason': 'max_tokens', 'stop_sequence': None, 'content': [{'type': 'text', 'text': 'hello'}],
                      'usage': {'input_tokens': 5, 'output_tokens': 3}}
        return httpx.Response(200, json=native)

    body = ({'max_tokens': 200, 'messages': [{'role': 'user', 'content': 'hi'}]} if from_messages
            else {'max_output_tokens': 200, 'input': 'hi'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as upstream_client:
        app, _, records = await setup_proxy(monkeypatch, db_session, direction, upstream_client)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            response = await client.post(MESSAGES if from_messages else RESPONSES, headers=AUTH,
                                         json={'model': 'test-model', **body})
        await asyncio.sleep(0)
    assert response.status_code == 200 and records.metrics[0].total_tokens == 8
    output = response.json()
    if from_messages:
        assert output['stop_reason'] == 'end_turn' and output['content'][0]['text'] == 'hello'
    else:
        assert output['status'] == 'incomplete' and output['incomplete_details'] == {'reason': 'max_output_tokens'}
        assert output['max_output_tokens'] == 200 and output['output'][0]['content'][0]['text'] == 'hello'


@pytest.mark.parametrize('enabled', [True, False])
@pytest.mark.asyncio
async def test_unrepresentable_and_unauthorized_requests_never_reach_upstream(db_session, monkeypatch, enabled):
    def deny(_):
        pytest.fail('invalid or unauthorized bridge requests must not leave Factory')

    async with httpx.AsyncClient(transport=httpx.MockTransport(deny)) as upstream_client:
        app, _, _ = await setup_proxy(monkeypatch, db_session, 'message->responses', upstream_client, enabled=enabled)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            payload = {'model': 'test-model', 'max_tokens': 200, 'messages': [{'role': 'user', 'content': 'hello'}]}
            result = await client.post(MESSAGES, headers=AUTH, json={**payload, 'stop_sequences': ['custom']})
            denied = await client.post(MESSAGES, headers={**AUTH, 'Authorization': 'Bearer fk-default-only'}, json=payload)
    assert result.status_code == (400 if enabled else 404)
    assert denied.status_code == 404
