import json

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1 import route_helpers
from app.api.v1.route_modules import admin_handlers
from app.api.v1.routes import router as v1_router
from app.core.config import Settings
from app.db.base import Base
from app.db.models import APIKey, Endpoint
from app.db.session import get_session
from app.services.audit import audit_snapshot
from app.services.secrets import decrypt_secret_value


def test_audit_snapshot_masks_secrets_but_keeps_routing_ids() -> None:
    snapshot = audit_snapshot(
        {
            "key": "sk-secret",
            "client_secret": "secret",
            "target_key_ids": [1, 2],
        }
    )

    assert snapshot["key"] == "********"
    assert snapshot["client_secret"] == "********"
    assert snapshot["target_key_ids"] == [1, 2]


@pytest.mark.asyncio
async def test_admin_config_changes_write_masked_audit_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_maker = async_sessionmaker(engine, expire_on_commit=False)

    async def override_session():
        async with session_maker() as session:
            yield session

    settings = Settings(master_auth_token="token", admin_legacy_master_bearer_enabled=True)
    monkeypatch.setattr(route_helpers, "get_settings", lambda: settings)
    monkeypatch.setattr(admin_handlers, "get_settings", lambda: settings)

    app = FastAPI()
    app.include_router(v1_router)
    app.dependency_overrides[get_session] = override_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        endpoint_response = await client.post(
            "/admin/endpoints",
            headers={"Authorization": "Bearer token"},
            json={
                "name": "Custom",
                "base_url": "https://api.example.com",
                "provider": "custom",
                "oauth_config": {
                    "client_id": "client",
                    "client_secret": "top-secret",
                },
            },
        )
        assert endpoint_response.status_code == 200
        endpoint_id = endpoint_response.json()["id"]

        key_response = await client.post(
            "/admin/api-keys",
            headers={"Authorization": "Bearer token"},
            json={
                "endpoint_id": endpoint_id,
                "name": "primary",
                "key": "sk-live-secret",
            },
        )
        assert key_response.status_code == 200

        logs_response = await client.get(
            "/admin/audit-logs",
            headers={"Authorization": "Bearer token"},
        )

    assert logs_response.status_code == 200
    logs = logs_response.json()
    assert len(logs) == 2

    key_log = next(item for item in logs if item["resource_type"] == "api_key")
    assert key_log["action"] == "create"
    assert key_log["resource_name"] == "primary"
    assert key_log["after"]["key"] == "********"
    assert "sk-live-secret" not in str(key_log)

    endpoint_log = next(item for item in logs if item["resource_type"] == "endpoint")
    assert endpoint_log["action"] == "create"
    assert endpoint_log["resource_name"] == "Custom"
    assert endpoint_log["after"]["oauth_config"] == "********"
    assert "top-secret" not in str(endpoint_log)

    await engine.dispose()


@pytest.mark.asyncio
async def test_codex_api_key_import_stores_only_required_credential_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_maker = async_sessionmaker(engine, expire_on_commit=False)

    async def override_session():
        async with session_maker() as session:
            yield session

    settings = Settings(master_auth_token="token", admin_legacy_master_bearer_enabled=True)
    monkeypatch.setattr(route_helpers, "get_settings", lambda: settings)
    monkeypatch.setattr(admin_handlers, "get_settings", lambda: settings)

    app = FastAPI()
    app.include_router(v1_router)
    app.dependency_overrides[get_session] = override_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        endpoint_response = await client.post(
            "/admin/endpoints",
            headers={"Authorization": "Bearer token"},
            json={
                "name": "Codex",
                "base_url": "https://chatgpt.com",
                "provider": "codex",
            },
        )
        assert endpoint_response.status_code == 200

        key_response = await client.post(
            "/admin/api-keys",
            headers={"Authorization": "Bearer token"},
            json={
                "endpoint_id": endpoint_response.json()["id"],
                "name": "imported-auth",
                "key": json.dumps(
                    {
                        "email": "private@example.test",
                        "id_token": "private-id-token",
                        "tokens": {
                            "access_token": "access",
                            "refresh_token": "refresh",
                            "account_id": "account",
                            "expires_at": 1_900_000_000,
                        },
                    }
                ),
            },
        )

        invalid_response = await client.post(
            "/admin/api-keys",
            headers={"Authorization": "Bearer token"},
            json={
                "endpoint_id": endpoint_response.json()["id"],
                "name": "invalid-auth",
                "key": "not-json",
            },
        )

    assert key_response.status_code == 200
    assert invalid_response.status_code == 400
    async with session_maker() as session:
        api_key = await session.scalar(select(APIKey).where(APIKey.name == "imported-auth"))
        assert api_key is not None
        stored = json.loads(decrypt_secret_value(api_key.key, settings=settings))
    assert stored == {
        "access_token": "access",
        "refresh_token": "refresh",
        "account_id": "account",
        "expires_at": 1_900_000_000,
    }

    await engine.dispose()


@pytest.mark.asyncio
async def test_codex_endpoint_and_initial_credential_are_created_atomically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_maker = async_sessionmaker(engine, expire_on_commit=False)

    async def override_session():
        async with session_maker() as session:
            yield session

    settings = Settings(master_auth_token="token", admin_legacy_master_bearer_enabled=True)
    monkeypatch.setattr(route_helpers, "get_settings", lambda: settings)
    monkeypatch.setattr(admin_handlers, "get_settings", lambda: settings)
    app = FastAPI()
    app.include_router(v1_router)
    app.dependency_overrides[get_session] = override_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        valid_response = await client.post(
            "/admin/endpoints",
            headers={"Authorization": "Bearer token"},
            json={
                "name": "Atomic Codex",
                "base_url": "https://chatgpt.com",
                "provider": "codex",
                "initial_key": {
                    "name": "Initial Auth",
                    "key": json.dumps(
                        {"access_token": "access", "account_id": "account"}
                    ),
                    "rule_groups": ["default"],
                },
            },
        )
        invalid_response = await client.post(
            "/admin/endpoints",
            headers={"Authorization": "Bearer token"},
            json={
                "name": "Rolled Back Codex",
                "base_url": "https://chatgpt.com",
                "provider": "codex",
                "initial_key": {"name": "Broken Auth", "key": "not-json"},
            },
        )

    assert valid_response.status_code == 200
    assert invalid_response.status_code == 400
    async with session_maker() as session:
        endpoints = (await session.execute(select(Endpoint))).scalars().all()
        api_keys = (await session.execute(select(APIKey))).scalars().all()
    assert [endpoint.name for endpoint in endpoints] == ["Atomic Codex"]
    assert [api_key.name for api_key in api_keys] == ["Initial Auth"]

    await engine.dispose()
