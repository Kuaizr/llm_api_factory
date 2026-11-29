import asyncio
import json

import httpx
import pytest

from sqlalchemy import select

from app.db.models import APIKey, FactoryAccessKey, RoutingRule
from app.services.access_keys import hash_access_key
from test_protocol_adapter_proxy import setup_proxy


@pytest.mark.asyncio
async def test_proxy_selects_one_authorized_group_without_cross_group_fallback(db_session, monkeypatch):
    seen = []

    def upstream(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={
            "id": "chatcmpl-group", "model": "real-model", "object": "chat.completion",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as transport:
        app, _, records = await setup_proxy(monkeypatch, db_session, "chat->responses", transport, enabled=False)
        bridge_key = (await db_session.scalars(select(APIKey))).one()
        default_key = APIKey(endpoint_id=bridge_key.endpoint_id, key="default-upstream-key", rule_group="default")
        db_session.add(default_key)
        await db_session.flush()
        db_session.add_all([
            FactoryAccessKey(key=hash_access_key("fk-bridge-only"), rule_groups_json='["bridge"]'),
            FactoryAccessKey(key=hash_access_key("fk-multigroup"), rule_groups_json='["empty","bridge","default"]'),
            RoutingRule(group_name="default", model_pattern="^test-model$", target_key_ids_json=json.dumps({
                "target_key_ids": [default_key.id], "strategy": "sequential", "exposure_formats": ["chat"],
            })),
        ])
        await db_session.commit()
        body = {"model": "test-model", "messages": [{"role": "user", "content": "hello"}]}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://factory") as client:
            async def call(key, header=None, **extra):
                headers = {"Authorization": f"Bearer {key}"}
                if header is not None:
                    headers["X-Rule-Group"] = header
                result = await client.post("/openai/v1/chat/completions", headers=headers, json={**body, **extra})
                await asyncio.sleep(0)
                return result

            for key, group in [("fk-bridge-only", "blocked"), ("fk-bridge-only", "default"), ("fk-multigroup", "empty")]:
                rejected = await call(key, group)
                assert rejected.status_code == 404
                assert rejected.json() == {"detail": "No available API keys"}
            assert (await call("fk-bridge-only", rule_group="blocked")).status_code == 404
            assert (await call("fk-bridge-only", " ")).status_code == 400
            assert seen == []

            assert (await call("fk-bridge-only", " BrIdGe ", rule_group="blocked")).status_code == 200
            assert records.metrics[-1].requested_rule_group == "BrIdGe"
            assert records.metrics[-1].rule_group == "bridge"
            assert (await call("fk-bridge-only", rules="bridge")).status_code == 200
            assert (await call("fk-bridge-only")).status_code == 200
            assert records.metrics[-1].requested_rule_group is None
            assert records.metrics[-1].rule_group == "bridge"
            assert (await call("fk-multigroup")).status_code == 200
            assert records.metrics[-1].requested_rule_group is None
            assert records.metrics[-1].rule_group == "default"
