import httpx
import pytest
from fastapi import FastAPI

from app.api.v1 import route_helpers
from app.api.v1.route_modules import auth_handlers
from app.api.v1.routes import router as v1_router
from app.core.config import Settings
from app.db.session import get_session
from app.services.admin_auth import issue_admin_session_token
from app.services.secrets import decrypt_secret_value, encrypt_secret_value


async def override_session():
    yield None


@pytest.mark.asyncio
async def test_auth_login_success(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(master_auth_token="token")
    monkeypatch.setattr(auth_handlers, "get_settings", lambda: settings)

    app = FastAPI()
    app.include_router(v1_router)
    app.dependency_overrides[get_session] = override_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/auth/login", json={"password": "token"})

    assert response.status_code == 200
    payload = response.json()
    assert payload["token"].startswith("adm.")
    assert payload["token"] != "token"
    assert payload["role"] == "admin"
    assert payload["issued_at"]


@pytest.mark.asyncio
async def test_auth_login_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(master_auth_token="token")
    monkeypatch.setattr(auth_handlers, "get_settings", lambda: settings)

    app = FastAPI()
    app.include_router(v1_router)
    app.dependency_overrides[get_session] = override_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/auth/login", json={"password": "bad"})

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_auth_me(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(master_auth_token="token")
    monkeypatch.setattr(auth_handlers, "get_settings", lambda: settings)

    app = FastAPI()
    app.include_router(v1_router)
    app.dependency_overrides[get_session] = override_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        token = issue_admin_session_token(settings)
        response = await client.get(
            "/auth/me", headers={"Authorization": f"Bearer {token}"}
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["role"] == "admin"
    assert payload["is_admin"] is True


@pytest.mark.asyncio
async def test_auth_me_invalid(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(master_auth_token="token")
    monkeypatch.setattr(auth_handlers, "get_settings", lambda: settings)

    app = FastAPI()
    app.include_router(v1_router)
    app.dependency_overrides[get_session] = override_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/auth/me", headers={"Authorization": "Bearer bad"})

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_auth_me_rejects_master_password_as_bearer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(master_auth_token="token")
    monkeypatch.setattr(auth_handlers, "get_settings", lambda: settings)

    app = FastAPI()
    app.include_router(v1_router)
    app.dependency_overrides[get_session] = override_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            "/auth/me", headers={"Authorization": "Bearer token"}
        )

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_auth_me_with_x_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(master_auth_token="token")
    monkeypatch.setattr(auth_handlers, "get_settings", lambda: settings)

    app = FastAPI()
    app.include_router(v1_router)
    app.dependency_overrides[get_session] = override_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        token = issue_admin_session_token(settings)
        response = await client.get("/auth/me", headers={"x-api-key": token})

    assert response.status_code == 200
    payload = response.json()
    assert payload["role"] == "admin"
    assert payload["is_admin"] is True


@pytest.mark.asyncio
async def test_auth_password_update_success(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(master_auth_token="token")
    monkeypatch.setattr(auth_handlers, "get_settings", lambda: settings)
    encrypted = encrypt_secret_value("sk-before-password-change", settings=settings)

    app = FastAPI()
    app.include_router(v1_router)
    app.dependency_overrides[get_session] = override_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        token = issue_admin_session_token(settings)
        update_response = await client.post(
            "/auth/password",
            headers={"Authorization": f"Bearer {token}"},
            json={"current_password": "token", "new_password": "next-token"},
        )
        old_login = await client.post("/auth/login", json={"password": "token"})
        new_login = await client.post("/auth/login", json={"password": "next-token"})

    assert update_response.status_code == 200
    assert update_response.json()["token"].startswith("adm.")
    assert update_response.json()["token"] != "next-token"
    assert old_login.status_code == 401
    assert new_login.status_code == 200
    assert settings.data_encryption_key == "token"
    assert (
        decrypt_secret_value(encrypted, settings=settings)
        == "sk-before-password-change"
    )


@pytest.mark.asyncio
async def test_auth_password_update_validates_current_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(master_auth_token="token")
    monkeypatch.setattr(auth_handlers, "get_settings", lambda: settings)

    app = FastAPI()
    app.include_router(v1_router)
    app.dependency_overrides[get_session] = override_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        token = issue_admin_session_token(settings)
        response = await client.post(
            "/auth/password",
            headers={"Authorization": f"Bearer {token}"},
            json={"current_password": "wrong", "new_password": "next-token"},
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "Current password is incorrect"


def test_extract_factory_api_key_prefers_bearer() -> None:
    assert route_helpers._extract_factory_api_key({"Authorization": "Bearer token-a"}) == "token-a"
    assert route_helpers._extract_factory_api_key({"x-api-key": "token-b"}) == "token-b"
    assert route_helpers._extract_factory_api_key({"X-API-Key": " token-c "}) == "token-c"
    assert (
        route_helpers._extract_factory_api_key(
            {"Authorization": "Bearer token-a", "x-api-key": "token-b"}
        )
        == "token-a"
    )
