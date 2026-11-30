import asyncio
import json

import httpx
import pytest
from fastapi import Request
from sqlalchemy import select

from app.api.v1 import route_helpers
from app.api.v1.route_modules import proxy_core
from app.api.v1.route_modules.proxy_payloads import extract_requested_rule_group
from app.core.config import Settings
from app.db.models import APIKey, FactoryAccessKey, RoutingRule
from app.services.access_keys import hash_access_key
from app.services.admin_auth import issue_admin_session_token
from test_protocol_adapter_proxy import setup_proxy


@pytest.mark.parametrize(("payload", "header", "expected"), [
    ({"rule_group": " bridge ", "rules": "ignored"}, "default", "bridge"),
    ({"rule_group": None, "rules": " bridge "}, "default", "bridge"),
    ({"rule_group": "", "rules": "ignored"}, "bridge", "bridge"),
    ({"rule_group": 42, "rules": "ignored"}, "bridge", "bridge"),
    ({"rule_group": " ", "rules": "ignored"}, "bridge", "default"),
    ({}, " ", "default"),
    ({}, None, "default"),
])
def test_legacy_proxy_selector_matches_old_body_and_header_precedence(payload, header, expected):
    headers = [] if header is None else [(b"x-rule-group", header.encode())]
    request = Request({"type": "http", "headers": headers})
    assert extract_requested_rule_group(request, payload, legacy=True) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True], ids=["strict-default", "legacy-opt-in"])
async def test_proxy_group_selection_rollout(db_session, monkeypatch, legacy):
    env = "LLM_PROXY_RULE_GROUP_SELECTION_MODE"
    monkeypatch.delenv(env, raising=False)
    if legacy:
        monkeypatch.setenv(env, "legacy")
    settings = Settings(_env_file=None, master_auth_token="test-admin")
    assert settings.proxy_rule_group_selection_mode == ("legacy" if legacy else "strict")
    monkeypatch.setattr(proxy_core, "get_settings", lambda: settings)
    monkeypatch.setattr(route_helpers, "get_settings", lambda: settings)

    seen = []

    def upstream(request):
        seen.append(request.headers["Authorization"])
        return httpx.Response(200, json={
            "id": "chatcmpl-group", "model": "real-model", "object": "chat.completion",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    def rule(group, target_id, *, pattern="^test-model$", entry="chat"):
        return RoutingRule(group_name=group, model_pattern=pattern, target_key_ids_json=json.dumps({
            "target_key_ids": [target_id], "strategy": "sequential", "exposure_formats": [entry],
        }))

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as transport:
        app, _, records = await setup_proxy(monkeypatch, db_session, "chat->responses", transport, enabled=False)
        bridge_key = (await db_session.scalars(select(APIKey))).one()
        default_key = APIKey(endpoint_id=bridge_key.endpoint_id, key="default-upstream-key", rule_group="default")
        inactive_key = APIKey(endpoint_id=bridge_key.endpoint_id, key="inactive-key", rule_group="unavailable", is_active=False)
        db_session.add_all([default_key, inactive_key])
        await db_session.flush()
        db_session.add_all([
            FactoryAccessKey(key=hash_access_key("fk-both"), rule_groups_json='["bridge","no-match","unavailable","wrong-entry","absent","default"]'),
            FactoryAccessKey(key=hash_access_key("fk-no-default"), rule_groups_json='["no-match","bridge"]'),
            rule("default", default_key.id),
            rule("no-match", bridge_key.id, pattern="^another-model$"),
            rule("unavailable", inactive_key.id),
            rule("wrong-entry", bridge_key.id, entry="codex"),
        ])
        await db_session.commit()
        body = {"model": "test-model", "messages": [{"role": "user", "content": "hello"}]}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://factory") as client:
            async def call(key, *groups, expected, requested=None, effective=None, **extra):
                headers = [("Authorization", f"Bearer {key}")] if key else []
                headers.extend(("X-Rule-Group", group) for group in groups)
                before = len(seen)
                result = await client.post("/openai/v1/chat/completions", headers=headers, json={**body, **extra})
                await asyncio.sleep(0)
                assert result.status_code == expected, result.text
                if expected == 200:
                    upstream_key = "default-upstream-key" if effective == "default" else "upstream-test-key"
                    assert seen[before:] == [f"Bearer {upstream_key}"]
                    assert records.metrics[-1].requested_rule_group == requested
                    assert records.metrics[-1].rule_group == effective
                else:
                    assert seen[before:] == []
                    if expected == 404:
                        assert result.json() == {"detail": "No available API keys"}

            await call(None, expected=401)
            await call("invalid-key", expected=401)
            await call("fk-both", expected=200, requested="default" if legacy else None, effective="default")
            await call("fk-authorized", expected=200, requested="default" if legacy else None, effective="bridge")
            await call("fk-both", expected=200, requested="bridge", effective="bridge", rules="bridge")
            for group in ("no-match", "absent"):
                await call("fk-no-default" if group == "no-match" else "fk-both", group, expected=404)
            for group in ("unavailable", "wrong-entry"):
                await call("fk-both", group, expected=404)
            await call(issue_admin_session_token(settings), "no-match", expected=404)

            if legacy:
                await call("fk-both", "default", rule_group=" BrIdGe ", expected=200, requested="BrIdGe", effective="bridge")
                await call("fk-both", "blocked", expected=200, requested="blocked", effective="bridge")
                await call("fk-both", "no-match", expected=200, requested="no-match", effective="default")
                await call("fk-both", "bridge", "default", expected=200, requested="bridge", effective="bridge")
                await call("fk-both", " ", expected=200, requested="default", effective="default")
            else:
                await call("fk-both", " BrIdGe ", rule_group="default", expected=200, requested="BrIdGe", effective="bridge")
                await call("fk-both", "blocked", expected=404)
                await call("fk-authorized", "default", expected=404)
                await call("fk-authorized", expected=404, rule_group="blocked")
                await call("fk-both", "no-match", expected=404)
                await call("fk-both", "bridge", "default", expected=400)
                await call("fk-both", " ", expected=400)
