"""Central authentication guard coverage for the HTTP routers.

Private routes are protected by a router-level dependency, so a handler that
forgets ``UserParam`` cannot expose data. Public routes are only the ones on
``public_router`` / ``skills_public_router``; that set is pinned here so a new
anonymous route is a deliberate test change.
"""

from typing import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from chainlit.auth import create_jwt, ensure_auth_configuration, get_current_user
from chainlit.config import config
from chainlit.server import (
    app,
    public_router,
    router,
    skills_router,
)
from chainlit.user import PersistedUser, User

SECRET = "route-auth-test-secret-with-at-least-32-bytes"

EXPECTED_PUBLIC_ROUTES = {
    ("GET", "/public/{filename:path}"),
    ("GET", "/assets/{filename:path}"),
    ("GET", "/copilot/{filename:path}"),
    ("GET", "/auth/config"),
    ("POST", "/login"),
    ("POST", "/logout"),
    ("POST", "/auth/jwt"),
    ("POST", "/auth/header"),
    ("GET", "/auth/oauth/{provider_id}"),
    ("GET", "/auth/oauth/{provider_id}/callback"),
    ("POST", "/auth/oauth/azure-ad-hybrid/callback"),
    ("POST", "/set-session-cookie"),
    ("GET", "/project/translations"),
    ("GET", "/favicon"),
    ("GET", "/logo"),
    ("GET", "/avatars/{avatar_id:str}"),
    ("HEAD", "/"),
    ("GET", "/health"),
    ("GET", "/{full_path:path}"),
}

# Registered only when the platform tokens are present in the environment.
OPTIONAL_PUBLIC_ROUTES = {
    ("POST", "/slack/events"),
    ("POST", "/teams/events"),
}


def _api_routes(*routers) -> Iterator[APIRoute]:
    for api_router in routers:
        for route in api_router.routes:
            if isinstance(route, APIRoute):
                yield route


def _has_dependency(route: APIRoute, dependency) -> bool:
    def walk(dependant) -> bool:
        if dependant.call is dependency:
            return True
        return any(walk(child) for child in dependant.dependencies)

    return walk(route.dependant)


def _route_key(route: APIRoute) -> tuple[str, str]:
    # Every route in this audit answers one method; HEAD is declared alone.
    assert route.methods
    return (next(iter(route.methods)), route.path)


@pytest.fixture
def auth_required(monkeypatch) -> Iterator[None]:
    monkeypatch.setenv("CHAINLIT_AUTH_SECRET", SECRET)
    monkeypatch.setattr("chainlit.auth.require_login", lambda: True)
    monkeypatch.setattr("chainlit.server.require_login", lambda: True)
    monkeypatch.setattr(config.features, "prompt_gallery", True)
    app.dependency_overrides.pop(get_current_user, None)
    yield
    app.dependency_overrides.pop(get_current_user, None)


def _data_layer(prompts=None) -> MagicMock:
    data_layer = MagicMock()
    data_layer.list_prompts = AsyncMock(return_value=prompts or [])
    data_layer.get_user = AsyncMock(
        return_value=PersistedUser(
            id="user-1",
            identifier="alice",
            createdAt="2024-01-01T00:00:00Z",
        )
    )
    return data_layer


def test_private_routes_carry_the_central_auth_dependency():
    private_routes = list(_api_routes(router, skills_router))

    assert private_routes
    missing = [
        route.path
        for route in private_routes
        if not _has_dependency(route, get_current_user)
    ]
    assert missing == []


def test_only_explicit_routes_are_public():
    actual = {
        _route_key(route)
        for route in _api_routes(public_router)
        if _route_key(route) not in OPTIONAL_PUBLIC_ROUTES
    }

    assert actual == EXPECTED_PUBLIC_ROUTES


def test_prompt_list_without_a_token_is_rejected_before_the_data_layer(
    auth_required,
):
    data_layer = _data_layer()

    with patch("chainlit.server.get_data_layer", return_value=data_layer):
        response = TestClient(app).get("/project/prompts")

    assert response.status_code == 401
    data_layer.list_prompts.assert_not_awaited()


def test_private_routes_reject_missing_and_invalid_tokens(auth_required):
    data_layer = _data_layer()

    with patch("chainlit.server.get_data_layer", return_value=data_layer):
        client = TestClient(app)
        for path in ("/project/prompts", "/user", "/project/settings"):
            assert client.get(path).status_code == 401, path
        assert (
            client.get(
                "/project/prompts", headers={"Authorization": "Bearer invalid"}
            ).status_code
            == 401
        )


def test_valid_token_lists_only_the_authenticated_users_prompts(auth_required):
    data_layer = _data_layer()
    token = create_jwt(User(identifier="alice"))

    with patch("chainlit.server.get_data_layer", return_value=data_layer):
        response = TestClient(app).get(
            "/project/prompts", headers={"Authorization": f"Bearer {token}"}
        )

    assert response.status_code == 200
    data_layer.list_prompts.assert_awaited_once_with("user-1")


def test_public_routes_stay_public_when_login_is_required(auth_required):
    data_layer = _data_layer()
    data_layer.get_prompt = AsyncMock(return_value=None)

    with patch("chainlit.server.get_data_layer", return_value=data_layer):
        client = TestClient(app)
        assert client.get("/health").status_code == 200
        assert client.get("/auth/config").status_code == 200
        assert client.get("/project/translations").status_code == 200
        assert client.get("/project/prompt/share/missing").status_code == 401
        assert client.get("/").status_code == 200


def test_password_auth_callback_enforces_prompt_listing(monkeypatch):
    async def password_auth(username: str, password: str):
        return None

    monkeypatch.setattr(config.code, "password_auth_callback", password_auth)
    monkeypatch.setenv("CHAINLIT_AUTH_SECRET", SECRET)
    monkeypatch.setattr(config.features, "prompt_gallery", True)
    data_layer = _data_layer()
    app.dependency_overrides.pop(get_current_user, None)

    with patch("chainlit.server.get_data_layer", return_value=data_layer):
        response = TestClient(app).get("/project/prompts")

    assert response.status_code == 401
    data_layer.list_prompts.assert_not_awaited()


def test_shared_reads_require_login_when_enabled(auth_required):
    data_layer = _data_layer()
    data_layer.get_prompt = AsyncMock(return_value=None)
    data_layer.get_thread = AsyncMock(return_value=None)
    token = create_jwt(User(identifier="alice"))
    headers = {"Authorization": f"Bearer {token}"}

    with patch("chainlit.server.get_data_layer", return_value=data_layer):
        client = TestClient(app)
        for path in ("/project/prompt/share/missing", "/project/share/missing"):
            assert client.get(path).status_code == 401, path
            assert client.get(path, headers=headers).status_code != 401, path


def test_shared_skill_reads_require_login_when_enabled(auth_required):
    from fastapi import FastAPI

    skill_app = FastAPI()
    skill_app.include_router(skills_router)
    data_layer = _data_layer()
    data_layer.get_shared_skill = AsyncMock(return_value=None)
    token = create_jwt(User(identifier="alice"))
    headers = {"Authorization": f"Bearer {token}"}

    with patch("chainlit.server.get_data_layer", return_value=data_layer):
        client = TestClient(skill_app)
        assert client.get("/project/skill/share/missing").status_code == 401
        assert (
            client.get("/project/skill/share/missing", headers=headers).status_code
            != 401
        )


def test_shared_reads_stay_public_in_no_auth_mode(monkeypatch):
    monkeypatch.setattr("chainlit.auth.require_login", lambda: False)
    monkeypatch.setattr("chainlit.server.require_login", lambda: False)
    monkeypatch.setattr(config.features, "prompt_gallery", True)
    data_layer = _data_layer()
    data_layer.get_prompt = AsyncMock(return_value=None)
    data_layer.get_thread = AsyncMock(return_value=None)

    with patch("chainlit.server.get_data_layer", return_value=data_layer):
        client = TestClient(app)
        assert client.get("/project/prompt/share/missing").status_code == 404
        assert client.get("/project/share/missing").status_code == 404


def test_no_auth_mode_keeps_the_anonymous_prompt_gallery(monkeypatch):
    monkeypatch.setattr("chainlit.auth.require_login", lambda: False)
    monkeypatch.setattr("chainlit.server.require_login", lambda: False)
    monkeypatch.setattr(config.features, "prompt_gallery", True)
    data_layer = _data_layer()

    with patch("chainlit.server.get_data_layer", return_value=data_layer):
        response = TestClient(app).get("/project/prompts")

    assert response.status_code == 200
    data_layer.list_prompts.assert_awaited_once_with("anonymous")


def _oauth_misconfigured(monkeypatch):
    async def oauth_callback(*args, **kwargs):
        return None

    monkeypatch.setattr(config.code, "oauth_callback", oauth_callback)
    monkeypatch.setattr(config.code, "password_auth_callback", None)
    monkeypatch.setattr(config.code, "header_auth_callback", None)
    monkeypatch.delenv("CHAINLIT_CUSTOM_AUTH", raising=False)
    monkeypatch.delenv("CHAINLIT_ALLOW_ANONYMOUS", raising=False)
    monkeypatch.delenv("CHAINLIT_AUTH_SECRET", raising=False)
    monkeypatch.setattr("chainlit.auth.is_oauth_enabled", lambda: False)


def test_oauth_callback_without_a_provider_fails_closed_at_startup(monkeypatch):
    _oauth_misconfigured(monkeypatch)

    with pytest.raises(ValueError, match="no OAuth provider is configured"):
        ensure_auth_configuration()


def test_oauth_misconfiguration_is_allowed_with_explicit_opt_in(monkeypatch):
    _oauth_misconfigured(monkeypatch)
    monkeypatch.setenv("CHAINLIT_ALLOW_ANONYMOUS", "1")

    assert ensure_auth_configuration() is None


def test_oauth_misconfiguration_is_silent_when_password_auth_is_configured(
    monkeypatch,
):
    _oauth_misconfigured(monkeypatch)

    async def password_auth(username, password):
        return None

    monkeypatch.setattr(config.code, "password_auth_callback", password_auth)
    monkeypatch.setenv("CHAINLIT_AUTH_SECRET", SECRET)

    assert ensure_auth_configuration() is None
