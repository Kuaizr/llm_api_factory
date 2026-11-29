"""Mock-only coverage for stateless pooled upstream clients."""

import asyncio
from ipaddress import ip_address
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import websockets

from app.core import http_client
from app.services import agent_client, agent_worker

_URL = "https://provider.example.test/v1/test"
_RESPONSE_COOKIE = "mock_response=mock_value; Path=/; Secure"
_EXPLICIT_COOKIE = "mock_explicit=per_request"


class _StreamingBody(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"test data"


class _MockUpstream:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def respond(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, headers={"Set-Cookie": _RESPONSE_COOKIE}, stream=_StreamingBody())

    def check_isolation(self) -> None:
        assert [request.headers.get("Authorization") for request in self.requests] == [
            "Bearer mock-first", "Bearer mock-second", "Bearer mock-third",
        ]
        assert [request.headers.get("Cookie") for request in self.requests] == [None, _EXPLICIT_COOKIE, None]


@pytest.mark.asyncio
async def test_direct_pool_does_not_carry_response_cookies_or_replace_request_cookie(monkeypatch):
    upstream = _MockUpstream()
    def mock_client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(upstream.respond), **kwargs)

    monkeypatch.setattr(http_client, "AsyncClient", mock_client)
    monkeypatch.setattr(http_client, "_http_client", None)
    client = await http_client.get_http_client()
    try:
        assert await http_client.get_http_client() is client
        async with client.stream("GET", _URL, headers={"Authorization": "Bearer mock-first"}) as response:
            assert response.headers["Set-Cookie"] == _RESPONSE_COOKIE
            # Send another request while the first body remains open on the same pool.
            reply = await client.get(_URL, headers={"Authorization": "Bearer mock-second", "Cookie": _EXPLICIT_COOKIE})
            assert reply.content == b"test data"
            assert not client.cookies
        # Even deliberate client-level cookie assignment is not request-scoped.
        client.cookies.set("mock_ambient", "not_sent")
        reply = await client.get(_URL, headers={"Authorization": "Bearer mock-third"})
        assert reply.status_code == 200 and not client.cookies
        upstream.check_isolation()
    finally:
        await http_client.close_http_client()
    assert client.is_closed


class _WebSocket:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return None

    async def send(self, payload):
        self.sent.append(json.loads(payload))

    async def __aiter__(self):
        for index, (credential, cookie, stream) in enumerate((
            ("mock-first", None, True), ("mock-second", _EXPLICIT_COOKIE, False), ("mock-third", None, False),
        )):
            headers = {"Authorization": f"Bearer {credential}"}
            if cookie is not None:
                headers["Cookie"] = cookie
            yield json.dumps({"type": "proxy_request", "request_id": str(index), "method": "GET", "url": _URL,
                              "headers": headers, "stream": stream})
        yield json.dumps({"type": "shutdown"})


@pytest.mark.asyncio
async def test_stock_agent_pool_isolates_cookies_for_buffered_and_streaming_requests(monkeypatch):
    upstream = _MockUpstream()
    real_client = httpx.AsyncClient
    clients: list[httpx.AsyncClient] = []
    ws = _WebSocket()

    def make_client(**kwargs):
        client = real_client(transport=httpx.MockTransport(upstream.respond), **kwargs)
        clients.append(client)
        return client

    async def resolve_mock_host(host, port):
        assert host == "provider.example.test"
        return [ip_address("8.8.8.8")]  # Non-routable here: MockTransport handles every HTTP request.

    async def no_probe(self):
        pass

    async def no_status(self, client, url, headers):
        await asyncio.Event().wait()

    settings = SimpleNamespace(http_timeout_seconds=5, agent_upstream_read_timeout_seconds=5,
                               agent_allowed_targets="provider.example.test")
    monkeypatch.setattr(agent_client.httpx, "AsyncClient", make_client)
    monkeypatch.setattr(agent_client, "get_settings", lambda: settings)
    monkeypatch.setattr(agent_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(agent_worker, "_resolve_host_ips", resolve_mock_host)
    monkeypatch.setattr(agent_client.AgentClient, "_refresh_capabilities", no_probe)
    monkeypatch.setattr(agent_client.AgentClient, "_status_heartbeat", no_status)
    monkeypatch.setattr(agent_client, "_request_agent_service_stop", lambda: None)
    monkeypatch.setattr(websockets, "connect", lambda *_args, **_kwargs: ws)

    agent = agent_client.AgentClient("wss://control.example.test/agent/ws", "mock-agent", None)
    await asyncio.wait_for(agent.run(), timeout=2)
    upstream.check_isolation()
    assert len(clients) == 1 and clients[0].is_closed and not clients[0].cookies
    assert [message["type"] for message in ws.sent] == [
        "register", "proxy_response", "proxy_stream", "proxy_stream_end", "proxy_response", "proxy_response",
    ]
    assert [message["status_code"] for message in ws.sent if message["type"] == "proxy_response"] == [200, 200, 200]
