from dataclasses import dataclass
from datetime import datetime, timezone

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1 import route_helpers
from app.api.v1.route_modules import agent_handlers
from app.api.v1.routes import router as v1_router
from app.core.config import Settings
from app.db.base import Base
from app.db.models import Agent
from app.db.session import get_session
from app.services.agents import hash_agent_token


@dataclass
class AgentStub:
    id: int
    name: str
    region: str | None
    endpoint_url: str | None
    is_active: bool
    last_seen_at: datetime | None
    supports_gpt: bool | None = None
    supports_gemini: bool | None = None
    supports_claude: bool | None = None
    probe_latency_ms: int | None = None
    probe_checked_at: datetime | None = None


class FakeSession:
    async def execute(self, stmt):  # noqa: ANN001
        return []


@pytest.mark.asyncio
async def test_admin_agents_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(timezone.utc)
    agents = [
        AgentStub(
            id=1,
            name="edge-hk",
            region="hk",
            endpoint_url=None,
            is_active=True,
            last_seen_at=now,
        )
    ]
    settings = Settings(master_auth_token="token", admin_legacy_master_bearer_enabled=True, agent_heartbeat_timeout_seconds=60)

    async def override_session():
        yield FakeSession()

    async def fake_list_agents(_session):
        return agents

    monkeypatch.setattr(route_helpers, "get_settings", lambda: settings)
    monkeypatch.setattr(agent_handlers, "get_settings", lambda: settings)
    monkeypatch.setattr(agent_handlers, "list_agents", fake_list_agents)

    app = FastAPI()
    app.include_router(v1_router)
    app.dependency_overrides[get_session] = override_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            "/admin/agents", headers={"Authorization": "Bearer token"}
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload[0]["status"] == "online"
    assert payload[0]["name"] == "edge-hk"


@pytest.mark.asyncio
async def test_admin_agent_drain_survives_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    session = session_maker()
    agent = Agent(name="edge-vps", region="us", is_active=True)
    session.add(agent)
    await session.commit()
    await session.refresh(agent)

    async def override_session():
        yield session

    settings = Settings(
        master_auth_token="token", admin_legacy_master_bearer_enabled=True,
    )
    monkeypatch.setattr(route_helpers, "get_settings", lambda: settings)
    monkeypatch.setattr(agent_handlers, "get_settings", lambda: settings)

    app = FastAPI()
    app.include_router(v1_router)
    app.dependency_overrides[get_session] = override_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        drain_response = await client.post(
            f"/admin/agents/{agent.id}/drain",
            headers={"Authorization": "Bearer token"},
        )
        assert drain_response.status_code == 200
        assert drain_response.json()["is_active"] is True
        assert drain_response.json()["is_draining"] is True

        heartbeat_response = await client.post(
            "/agent/heartbeat",
            json={
                "name": "edge-vps",
                "region": "us",
                "network_group": "restricted",
                "labels": ["openai"],
            },
        )
        assert heartbeat_response.status_code == 200
        payload = heartbeat_response.json()
        assert payload["is_active"] is True
        assert payload["is_draining"] is True
        assert payload["status"] == "draining"

        enable_response = await client.post(
            f"/admin/agents/{agent.id}/enable",
            headers={"Authorization": "Bearer token"},
        )
        assert enable_response.status_code == 200
        assert enable_response.json()["is_active"] is True
        assert enable_response.json()["is_draining"] is False

    await session.close()
    await engine.dispose()


@pytest.mark.asyncio
async def test_admin_delete_agent_shutdowns_and_rejects_old_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    session = session_maker()
    agent = Agent(
        name="edge-vps",
        region="us",
        is_active=True,
        auth_token_hash=hash_agent_token("old-token"),
    )
    session.add(agent)
    await session.commit()
    await session.refresh(agent)

    class FakeAgentManager:
        def __init__(self) -> None:
            self.shutdown_calls: list[str] = []

        async def shutdown(self, name: str) -> bool:
            self.shutdown_calls.append(name)
            return True

    manager = FakeAgentManager()

    async def override_session():
        yield session

    settings = Settings(
        master_auth_token="token", admin_legacy_master_bearer_enabled=True,
    )
    monkeypatch.setattr(route_helpers, "get_settings", lambda: settings)
    monkeypatch.setattr(agent_handlers, "get_settings", lambda: settings)
    monkeypatch.setattr(agent_handlers, "get_agent_manager", lambda: manager)

    app = FastAPI()
    app.include_router(v1_router)
    app.dependency_overrides[get_session] = override_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        delete_response = await client.delete(
            f"/admin/agents/{agent.id}",
            headers={"Authorization": "Bearer token"},
        )
        assert delete_response.status_code == 200

        heartbeat_response = await client.post(
            "/agent/heartbeat",
            json={"name": "edge-vps", "token": "old-token"},
        )
        assert heartbeat_response.status_code == 401

    assert manager.shutdown_calls == ["edge-vps"]
    remaining = (await session.execute(select(Agent))).scalars().all()
    assert remaining == []

    await session.close()
    await engine.dispose()
