import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.api.v1 import routes
from app.db.models import Agent, APIKey, Endpoint, FactoryAccessKey, ModelMap, RoutingRule
from app.db.session import get_session
from app.services import router as router_module
from app.services.agent_transport import AgentResponse, AgentStream
from conftest import TestMemoryRedis as MemoryRedisStub


async def setup_proxy(monkeypatch, db, direction, transport, *, via_agent=False, enabled=True):
    client_protocol, target = direction.split("->")
    provider = "openai" if target == "chat" else "anthropic"
    endpoint = Endpoint(
        name="test", base_url="https://upstream.example/v1", provider=provider,
        auth_header_name="Authorization" if target == "chat" else "x-api-key",
        auth_header_prefix="Bearer" if target == "chat" else "",
        access_mode="via_agent" if via_agent else "direct", agent_node="test-edge" if via_agent else None,
    )
    db.add(endpoint)
    await db.flush()
    key = APIKey(endpoint_id=endpoint.id, key="upstream-test-key", rule_group="bridge")
    db.add_all([key, ModelMap(endpoint_id=endpoint.id, model_alias="test-model", real_model="real-model"),
                FactoryAccessKey(key="fk-authorized", rule_groups_json='["bridge"]'),
                FactoryAccessKey(key="fk-default-only", rule_groups_json='["default"]')])
    await db.flush()
    rule = RoutingRule(group_name="bridge", model_pattern="^test-model$", target_key_ids_json=json.dumps({
        "target_key_ids": [key.id], "strategy": "sequential",
        "exposure_formats": [client_protocol, "claude_code"] if client_protocol == "message" else ["chat"],
    }))
    db.add(rule)
    if via_agent:
        db.add(Agent(name="test-edge", is_active=True, is_draining=False))
    await db.commit()

    redis = MemoryRedisStub()
    records = SimpleNamespace(metrics=[], attempts=[])
    monkeypatch.setattr(router_module, "get_settings", lambda: SimpleNamespace(
        protocol_adapter_rules={rule.id: direction} if enabled else {}
    ))

    async def override_session():
        yield db

    async def get_redis():
        return redis

    async def get_client():
        return transport

    async def log_metrics(metrics):
        records.metrics.append(metrics)

    async def log_attempt(attempt):
        records.attempts.append(attempt)

    monkeypatch.setattr(routes, "get_redis", get_redis)
    monkeypatch.setattr(routes, "get_http_client", get_client)
    monkeypatch.setattr(routes, "get_notifier", lambda: None)
    monkeypatch.setattr(routes, "write_request_log", log_metrics)
    monkeypatch.setattr(routes, "write_request_attempt_log", log_attempt)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_session] = override_session
    return app, redis, records


def sse(payload):
    if isinstance(payload, dict):
        payload = json.dumps(payload)
    return f"data: {payload}\n\n".encode()


def chat_stream(*, call):
    delta = {"tool_calls": [
        {"index": 0, "id": "call-weather", "type": "function", "function": {"name": "weather", "arguments": '{"city":'}},
    ]} if call else {"content": "Weather is sunny."}
    delta2 = {"tool_calls": [{"index": 0, "function": {"arguments": '"Shanghai"}'}}]} if call else {}
    def chunk(delta, reason=None):
        return {"id": "chatcmpl-test", "object": "chat.completion.chunk", "model": "real-model",
                "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
    return b"".join([
        sse(chunk({"role": "assistant"})), sse(chunk(delta)), sse(chunk(delta2)),
        sse(chunk({}, "tool_calls" if call else "stop")),
        sse({"id": "chatcmpl-test", "choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}}),
        sse("[DONE]"),
    ])


def anthropic_events(response):
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


@pytest.mark.asyncio
async def test_messages_chat_streaming_tool_roundtrip_direct(db_session, monkeypatch):
    requests = []

    def upstream(request):
        assert request.url.path == "/v1/chat/completions"
        assert not request.url.query  # Client's query credential must not cross protocols.
        assert request.headers["authorization"] == "Bearer upstream-test-key"
        assert "anthropic-beta" not in request.headers
        body = json.loads(request.content)
        assert body["model"] == "real-model"
        assert body["stream"] is True
        assert body["stream_options"]["include_usage"] is True
        assert "rule_group" not in body
        requests.append(body)
        if len(requests) == 2:
            assert body["messages"][-1]["role"] == "tool"
            assert body["messages"][-1]["tool_call_id"] == "call-weather"
            assert body["messages"][-1]["content"] == "sunny"
        return httpx.Response(200, content=chat_stream(call=len(requests) == 1),
                              headers={"Content-Type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as upstream_client:
        app, _, _ = await setup_proxy(monkeypatch, db_session, "message->chat", upstream_client)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://factory") as client:
            body = {"model": "test-model", "max_tokens": 100, "rule_group": "bridge", "stream": True,
                    "messages": [{"role": "user", "content": "What’s the weather?"}],
                    "tools": [{"name": "weather", "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}}}]}
            path = "/anthropic/v1/messages?key=fk-authorized"
            headers = {"user-agent": "claude-code/mock", "anthropic-beta": "client-only"}
            first = await client.post(path, headers=headers, json=body)
            assert first.status_code == 200
            assert first.headers["content-type"].startswith("text/event-stream")
            events = anthropic_events(first)
            assert events[0]["message"]["model"] == "test-model"
            tool = next(e["content_block"] for e in events if e.get("content_block", {}).get("type") == "tool_use")
            args = json.loads("".join(e["delta"]["partial_json"] for e in events if e.get("delta", {}).get("type") == "input_json_delta"))
            assert tool["id"] == "call-weather"
            assert args == {"city": "Shanghai"}
            assert events[-1]["type"] == "message_stop"
            second = await client.post(path, headers=headers, json={**body, "messages": [
                *body["messages"], {"role": "assistant", "content": [{**tool, "input": args}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tool["id"], "content": "sunny"}]},
            ]})
            assert second.status_code == 200
            assert "Weather is sunny." in second.text
            assert anthropic_events(second)[-1]["type"] == "message_stop"
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_chat_messages_buffered_via_bound_agent(db_session, monkeypatch):
    calls = []

    def direct_forbidden(request):
        raise AssertionError("bound endpoint must never execute direct HTTP")

    class Manager:
        def get(self, name):
            return object() if name == "test-edge" else None

        async def send_request(self, name, request):
            calls.append(name)
            assert request.url == "https://upstream.example/v1/messages"
            assert request.headers["x-api-key"] == "upstream-test-key"
            assert request.headers["anthropic-version"] == "2023-06-01"
            assert "OpenAI-Beta" not in request.headers
            assert request.stream is False
            assert json.loads(request.body)["model"] == "real-model"
            body = {"id": "msg-1", "type": "message", "role": "assistant", "model": "real-model",
                    "content": [{"type": "text", "text": "via bound Agent"}], "stop_reason": "end_turn",
                    "stop_sequence": None, "usage": {"input_tokens": 2, "output_tokens": 3}}
            return AgentResponse(200, {"content-type": "application/json"}, json.dumps(body).encode())

    manager = Manager()
    monkeypatch.setattr(router_module, "get_agent_manager", lambda: manager)
    monkeypatch.setattr(routes, "get_agent_manager", lambda: manager)
    async with httpx.AsyncClient(transport=httpx.MockTransport(direct_forbidden)) as upstream_client:
        app, _, _ = await setup_proxy(monkeypatch, db_session, "chat->message", upstream_client, via_agent=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://factory") as client:
            response = await client.post("/openai/v1/chat/completions", json={
                "model": "test-model", "messages": [{"role": "user", "content": "hello"}], "max_tokens": 100,
            }, headers={"Authorization": "Bearer fk-authorized", "X-Rule-Group": "bridge", "OpenAI-Beta": "client-only"})
    assert calls == ["test-edge"]
    assert response.status_code == 200
    assert response.json()["model"] == "test-model"
    assert response.json()["choices"][0]["message"]["content"] == "via bound Agent"
    assert response.json()["usage"]["total_tokens"] == 5


@pytest.mark.parametrize("enabled,token,extra,expected", [
    (False, "fk-authorized", {}, 404),
    (True, "fk-default-only", {}, 404),
    (True, "fk-authorized", {"thinking": {"type": "enabled", "budget_tokens": 1024}}, 400),
])
@pytest.mark.asyncio
async def test_adapter_requires_opt_in_permission_and_supported_payload(db_session, monkeypatch, enabled, token, extra, expected):
    def upstream_forbidden(request):
        raise AssertionError("request must be rejected before egress")

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream_forbidden)) as upstream_client:
        app, redis, _ = await setup_proxy(monkeypatch, db_session, "message->chat", upstream_client, enabled=enabled)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://factory") as client:
            response = await client.post("/anthropic/v1/messages", json={
                "model": "test-model", "rule_group": "bridge", "max_tokens": 100,
                "messages": [{"role": "user", "content": "hello"}], **extra,
            }, headers={"x-api-key": token})
    assert response.status_code == expected
    if expected == 400:
        assert response.json()["type"] == "error"
        assert response.json()["error"]["type"] == "invalid_request_error"
    assert not any(name.startswith("circuit:") for name in redis.store)


@pytest.mark.asyncio
async def test_incomplete_chat_stream_is_an_error_without_retry(db_session, monkeypatch):
    calls = []

    def upstream(request):
        calls.append(request)
        content = chat_stream(call=False).removesuffix(sse("[DONE]"))
        return httpx.Response(200, content=content, headers={"Content-Type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as upstream_client:
        app, _, records = await setup_proxy(monkeypatch, db_session, "message->chat", upstream_client)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://factory") as client:
            response = await client.post("/anthropic/v1/messages", json={
                "model": "test-model", "rule_group": "bridge", "max_tokens": 100, "stream": True,
                "messages": [{"role": "user", "content": "hello"}],
            }, headers={"x-api-key": "fk-authorized"})
        await asyncio.sleep(0)
    assert response.status_code == 200
    assert len(calls) == 1
    assert anthropic_events(response)[-1]["type"] == "error"
    assert "message_stop" not in response.text
    assert len(records.attempts) == 1
    assert records.attempts[0].outcome == "error"
    assert records.attempts[0].failure_reason == "incomplete_translated_stream"


@pytest.mark.parametrize("include_usage", [True, False])
@pytest.mark.asyncio
async def test_chat_messages_stream_over_agent(db_session, monkeypatch, include_usage):
    def no_direct(request):
        raise AssertionError("must not bypass the bound Agent")

    class Manager:
        def get(self, name):
            return self if name == "test-edge" else None

        async def send_request(self, name, request):
            assert name == "test-edge"
            assert request.stream is True
            assert request.url.endswith("/v1/messages")
            assert json.loads(request.body)["stream"] is True
            stream = AgentStream("agent-test", status_code=200, headers={"content-type": "text/event-stream"})
            events = [
                {"type": "message_start", "message": {"id": "msg-test", "role": "assistant", "content": [], "usage": {"input_tokens": 4}}},
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Agent stream"}},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}},
                {"type": "message_stop"},
            ]
            for event in events:
                stream._queue.put_nowait(sse(event))
            stream._queue.put_nowait(None)
            stream._started.set()
            return stream

    manager = Manager()
    monkeypatch.setattr(router_module, "get_agent_manager", lambda: manager)
    monkeypatch.setattr(routes, "get_agent_manager", lambda: manager)
    async with httpx.AsyncClient(transport=httpx.MockTransport(no_direct)) as upstream_client:
        app, _, records = await setup_proxy(monkeypatch, db_session, "chat->message", upstream_client, via_agent=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://factory") as client:
            response = await client.post("/openai/v1/chat/completions", json={
                "model": "test-model", "rule_group": "bridge", "max_tokens": 100, "stream": True,
                "stream_options": {"include_usage": include_usage},
                "messages": [{"role": "user", "content": "hello"}],
            }, headers={"Authorization": "Bearer fk-authorized"})
        await asyncio.sleep(0)
    assert response.status_code == 200
    assert response.text.endswith("data: [DONE]\n\n")
    assert "Agent stream" in response.text
    assert ('"total_tokens":6' in response.text) is include_usage
    assert len(records.attempts) == 1 and records.attempts[0].outcome == "success"
    assert records.metrics[0].agent_node == "test-edge"
    assert records.metrics[0].total_tokens == 6
