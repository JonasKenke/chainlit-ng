from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from chainlit.config import config
from chainlit.data.base import BaseDataLayer
from chainlit.server import app
from chainlit.user import PersistedUser, User


def _server():
    import importlib

    return importlib.import_module("chainlit.server")


def _request(path="/", scheme="http", headers=None, method="POST"):
    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "scheme": scheme,
            "server": ("testserver", 80),
            "headers": headers or [(b"host", b"testserver")],
            "query_string": b"",
        }
    )


@pytest.mark.parametrize(
    ("origin", "environ", "expected"),
    [
        (None, {}, True),
        ("not a url", {}, False),
        ("https://app.example", {}, False),
        (
            "https://app.example",
            {
                "HTTP_HOST": "app.example",
                "HTTP_X_FORWARDED_PROTO": "https",
            },
            True,
        ),
    ],
)
def test_socket_origin_allowed(monkeypatch, origin, environ, expected):
    server = _server()
    monkeypatch.delenv("CHAINLIT_URL", raising=False)
    monkeypatch.setattr(config.project, "allow_origins", [])
    assert server._socket_origin_allowed(origin, environ) is expected


def test_socket_origin_allows_explicit_cors_origin(monkeypatch):
    server = _server()
    monkeypatch.setattr(config.project, "allow_origins", ["https://widget.example"])
    with patch.object(server, "require_login", return_value=False):
        assert server._socket_origin_allowed(
            "https://widget.example", {"HTTP_HOST": "server.example"}
        )


def test_max_request_body_bytes_handles_invalid_environment(monkeypatch):
    server = _server()
    monkeypatch.setenv("CHAINLIT_MAX_REQUEST_BODY_BYTES", "not-a-number")
    assert server._max_request_body_bytes() == server._DEFAULT_MAX_REQUEST_BODY_BYTES
    monkeypatch.setenv("CHAINLIT_MAX_REQUEST_BODY_BYTES", "-5")
    assert server._max_request_body_bytes() == 1


@pytest.mark.asyncio
async def test_body_limit_middleware_passes_non_http_and_uploads():
    server = _server()
    downstream = AsyncMock()
    middleware = server.RequestBodyLimitMiddleware(downstream)

    await middleware({"type": "websocket"}, AsyncMock(), AsyncMock())
    downstream.assert_awaited_once()

    downstream.reset_mock()
    upload_scope = {
        "type": "http",
        "method": "POST",
        "path": "/project/file",
        "headers": [(b"content-type", b"multipart/form-data; boundary=x")],
    }
    await middleware(upload_scope, AsyncMock(), AsyncMock())
    downstream.assert_awaited_once_with(upload_scope, ANY, ANY)


@pytest.mark.asyncio
async def test_body_limit_middleware_rejects_oversized_content_length(monkeypatch):
    server = _server()
    monkeypatch.setenv("CHAINLIT_MAX_REQUEST_BODY_BYTES", "10")
    sent = []

    async def send(message):
        sent.append(message)

    downstream = AsyncMock()
    middleware = server.RequestBodyLimitMiddleware(downstream)
    await middleware(
        {
            "type": "http",
            "method": "POST",
            "path": "/project/prompts",
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", b"100"),
            ],
        },
        AsyncMock(),
        send,
    )

    downstream.assert_not_awaited()
    assert sent[0]["status"] == 413


@pytest.mark.parametrize(
    "path",
    [
        "missing.txt",
        "assets/missing.js",
        "copilot/missing.js",
    ],
)
@pytest.mark.asyncio
async def test_static_file_routes_404_for_missing_files(path):
    server = _server()
    if path.startswith("assets/"):
        handler = server.serve_asset_file(path[len("assets/") :])
    elif path.startswith("copilot/"):
        handler = server.serve_copilot_file(path[len("copilot/") :])
    else:
        handler = server.serve_public_file(path)
    with pytest.raises(HTTPException) as exc_info:
        await handler
    assert exc_info.value.status_code == 404


def test_resolve_static_file_rejects_unsafe_paths(tmp_path):
    server = _server()
    with pytest.raises(HTTPException):
        server._resolve_static_file(tmp_path, "bad\x00name")
    with pytest.raises(HTTPException):
        server._resolve_static_file(tmp_path, "../secret")

    with pytest.raises(HTTPException):
        server._resolve_selected_static_file("/outside/file.txt", tmp_path)


@pytest.mark.parametrize(
    ("origin", "scheme", "expected"),
    [
        ("javascript:alert(1)", "http", 403),
        ("https://app.example", "https", 403),
    ],
)
def test_require_same_origin_rejects_unsafe_origins(
    monkeypatch, origin, scheme, expected
):
    server = _server()
    monkeypatch.delenv("CHAINLIT_URL", raising=False)
    monkeypatch.setattr(config.project, "allow_origins", [])
    request = _request(
        headers=[(b"origin", origin.encode()), (b"host", b"testserver")],
        scheme=scheme,
    )
    with pytest.raises(HTTPException) as exc_info:
        server._require_same_origin(request)
    assert exc_info.value.status_code == expected


@pytest.mark.asyncio
async def test_get_user_id_resolves_persisted_and_anonymous_users(monkeypatch):
    server = _server()
    layer = AsyncMock()
    persisted = PersistedUser(id="p1", identifier="alice", createdAt="now")
    assert await server._get_user_id(persisted, layer) == "p1"

    with patch.object(server, "require_login", return_value=False):
        assert await server._get_user_id(None, layer) == "anonymous"

        layer.get_user.return_value = persisted
        assert await server._get_user_id(User(identifier="alice"), layer) == "p1"
        layer.get_user.return_value = None
        with pytest.raises(HTTPException):
            await server._get_user_id(User(identifier="missing"), layer)

    with patch.object(server, "require_login", return_value=True):
        with pytest.raises(HTTPException):
            await server._get_user_id(None, layer)


def test_supports_scheduled_tasks_requires_overrides():
    server = _server()
    assert server._supports_scheduled_tasks(None) is False
    methods = {
        name: (lambda self, *a, **k: None) for name in BaseDataLayer.__abstractmethods__
    }
    layer = type("DummyLayer", (BaseDataLayer,), methods)()
    assert server._supports_scheduled_tasks(layer) is False

    layer = MagicMock(spec=BaseDataLayer)
    for name in server._SCHEDULED_TASK_METHODS:
        setattr(layer, name, AsyncMock())
    assert server._supports_scheduled_tasks(layer) is True


@pytest.mark.asyncio
async def test_validate_scheduled_payload_rejects_invalid_values():
    server = _server()
    user = PersistedUser(id="p1", identifier="alice", createdAt="now")

    with (
        patch.object(server, "validate_prompt", side_effect=ValueError("bad")),
        pytest.raises(HTTPException),
    ):
        await server._validate_scheduled_payload(
            SimpleNamespace(
                prompt="x",
                cron=None,
                timezone=None,
                afterHooks=None,
                chatProfile=None,
                model=None,
            ),
            user,
        )

    with patch.object(server, "validate_prompt"):
        with pytest.raises(HTTPException):
            await server._validate_scheduled_payload(
                SimpleNamespace(
                    prompt=None,
                    cron="invalid",
                    timezone=None,
                    afterHooks=None,
                    chatProfile=None,
                    model=None,
                ),
                user,
            )


@pytest.mark.asyncio
async def test_skill_review_hash_uses_explicit_and_content_hashes():
    server = _server()
    layer = AsyncMock(spec=BaseDataLayer)
    assert await server._skill_review_hash(layer, {"reviewHash": "r1"}) == "r1"
    assert await server._skill_review_hash(layer, {"contentHash": "c1"}) == "c1"


def test_require_authenticated_sharing_rejects_anonymous():
    server = _server()
    with pytest.raises(HTTPException):
        server._require_authenticated_sharing(None)


def test_header_auth_requires_callback():
    client = TestClient(app)
    response = client.post("/auth/header")
    client.close()
    assert response.status_code == 400
    assert "header_auth_callback" in response.json()["detail"]


def test_project_settings_reports_mcp_configuration(monkeypatch):
    client = TestClient(app)
    try:
        with patch("chainlit.server.get_configuration") as config_response:
            config_response.return_value = {"features": {"mcp": {"enabled": True}}}
            response = client.get("/auth/config")
    finally:
        client.close()
    assert response.status_code == 200
    assert response.json()["features"]["mcp"]["enabled"] is True


@pytest.mark.asyncio
async def test_logout_without_token_still_clears_cookie(monkeypatch):
    server = _server()
    request = _request(path="/logout")
    response = MagicMock()
    monkeypatch.setattr(server, "get_token_from_cookies", lambda _: None)
    with (
        patch.object(
            server, "resolve_current_user_optional", AsyncMock(return_value=None)
        ),
        patch.object(server, "clear_auth_cookie") as clear_cookie,
    ):
        await server.logout(request, response)
    clear_cookie.assert_called_once_with(request, response)
