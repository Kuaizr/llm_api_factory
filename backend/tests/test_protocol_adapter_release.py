"""Release checks for default-off/native and explicit opt-in boundaries."""

import json
from uuid import uuid4

import httpx
import pytest

from app.core.config import Settings
from app.services import router as router_module
from test_messages_gemini_proxy import G_USER
from test_messages_interactions_proxy import RESOURCE
from test_protocol_adapter_proxy import setup_proxy


@pytest.mark.parametrize('tool', [{'name': 'lookup'}, {'name': 'lookup', 'strict': None}])
@pytest.mark.asyncio
async def test_automatic_responses_tool_strictness_never_dispatches(db_session, monkeypatch, tool):
    def deny(_):
        pytest.fail('automatic Responses tool strictness must not reach Chat')

    async with httpx.AsyncClient(transport=httpx.MockTransport(deny)) as up:
        app, _, _ = await setup_proxy(monkeypatch, db_session, 'responses->chat', up)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            response = await client.post('/openai/v1/responses', headers={
                'Authorization': 'Bearer fk-authorized', 'X-Rule-Group': 'bridge',
            }, json={'model': 'test-model', 'input': 'question', 'tools': [{'type': 'function', **tool}]})
    assert response.status_code == 400 and 'automatic strict' in response.json()['error']['message']


@pytest.mark.parametrize('enabled', [True, False])
@pytest.mark.asyncio
async def test_gemini_resource_style_alias_respects_selected_rule(db_session, monkeypatch, enabled):
    alias = 'team/test-model'
    seen = []

    def upstream(req):
        seen.append(req.url.path)
        assert json.loads(req.content)
        if enabled:
            assert req.url.path == '/v1beta/interactions' and not req.url.query
            return httpx.Response(200, json={**RESOURCE, 'status': 'completed',
                'steps': [{'type': 'model_output', 'content': [{'type': 'text', 'text': 'translated'}]}],
                'usage': {'total_input_tokens': 3, 'total_output_tokens': 2, 'total_tokens': 5}})
        assert req.url.path == '/v1beta/models/real-model:generateContent'
        return httpx.Response(200, json={'native': True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as up:
        app, _, _ = await setup_proxy(monkeypatch, db_session, 'gemini->interactions', up, alias=alias, enabled=enabled)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            response = await client.post(f'/gemini/v1beta/models/{alias}:generateContent', headers={
                'x-goog-api-key': 'fk-authorized', 'X-Rule-Group': 'bridge',
            }, json={'contents': [G_USER]})
    assert len(seen) == 1 and response.status_code == 200
    assert ('translated' in response.text) if enabled else response.json() == {'native': True}


@pytest.mark.asyncio
async def test_adapter_excludes_oauth_endpoint_without_dispatch(db_session, monkeypatch):
    def deny(_):
        pytest.fail('OAuth endpoint must not receive translated request or token refresh')

    async with httpx.AsyncClient(transport=httpx.MockTransport(deny)) as up:
        app, _, _ = await setup_proxy(monkeypatch, db_session, 'responses->chat', up,
                                      oauth_config='{"token_url":"https://auth.example/token"}')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            response = await client.post('/openai/v1/responses', headers={
                'Authorization': 'Bearer fk-authorized', 'X-Rule-Group': 'bridge',
            }, json={'model': 'test-model', 'input': 'question'})
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_same_provider_stale_binding_does_not_fall_back_to_native(db_session, monkeypatch):
    def deny(_):
        pytest.fail('a stale identity must not dispatch to either Gemini API')

    async with httpx.AsyncClient(transport=httpx.MockTransport(deny)) as up:
        app, _, _ = await setup_proxy(monkeypatch, db_session, 'gemini->interactions', up)
        rule_id, = router_module.get_settings().protocol_adapter_rules
        stale = str(uuid4())
        settings = Settings(_env_file=None, protocol_adapter_rules={rule_id: {
            'direction': 'gemini->interactions', 'rule_identity': stale,
        }})
        monkeypatch.setattr(router_module, 'get_settings', lambda: settings)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://factory') as client:
            response = await client.post('/gemini/v1beta/models/test-model:generateContent', headers={
                'x-goog-api-key': 'fk-authorized', 'X-Rule-Group': 'bridge',
            }, json={'contents': [G_USER]})
    assert response.status_code == 404 and stale not in response.text
