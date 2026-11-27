import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

import chainlit.server as server_module
from chainlit.config import config
from chainlit.user import PersistedUser

USER = PersistedUser(id="p1", identifier="alice", createdAt="now")


@pytest.fixture(autouse=True)
def restore_runtime_state():
    fields = {
        name: getattr(config.code, name, None)
        for name in (
            "scheduled_task_after_hooks",
            "set_chat_profiles",
            "set_scheduled_task_models",
        )
    }
    origin = config.project.allow_origins
    chainlit_url = os.environ.get("CHAINLIT_URL")
    yield
    for name, value in fields.items():
        setattr(config.code, name, value)
    config.project.allow_origins = origin
    if chainlit_url is None:
        os.environ.pop("CHAINLIT_URL", None)
    else:
        os.environ["CHAINLIT_URL"] = chainlit_url


@pytest.mark.parametrize(
    ("origin", "environ", "chainlit_url", "expected"),
    [
        (
            "https://app.example",
            {"HTTP_X_FORWARDED_PROTO": "https", "HTTP_HOST": "app.example"},
            None,
            True,
        ),
        (
            "wss://app.example",
            {"asgi.scope": {"scheme": "wss"}, "HTTP_HOST": "app.example"},
            None,
            False,
        ),
        (
            "http://app.example",
            {"wsgi.url_scheme": "http", "HTTP_HOST": "app.example"},
            None,
            True,
        ),
        (
            "https://external.example",
            {},
            "https://external.example",
            True,
        ),
        ("https://external.example", {}, "not a url", False),
    ],
)
def test_socket_origin_allowed_scheme_sources(
    monkeypatch, origin, environ, chainlit_url, expected
):
    if chainlit_url is None:
        monkeypatch.delenv("CHAINLIT_URL", raising=False)
    else:
        monkeypatch.setenv("CHAINLIT_URL", chainlit_url)
    monkeypatch.setattr(config.project, "allow_origins", [])
    with patch.object(server_module, "require_login", return_value=True):
        assert server_module._socket_origin_allowed(origin, environ) is expected


def test_socket_origin_wildcard_requires_no_login(monkeypatch):
    monkeypatch.delenv("CHAINLIT_URL", raising=False)
    monkeypatch.setattr(config.project, "allow_origins", ["*"])
    with patch.object(server_module, "require_login", return_value=False):
        assert server_module._socket_origin_allowed(
            "https://widget.example", {"HTTP_HOST": "server.example"}
        )
    with patch.object(server_module, "require_login", return_value=True):
        assert not server_module._socket_origin_allowed(
            "https://widget.example", {"HTTP_HOST": "server.example"}
        )


def _payload(**overrides):
    values = {
        "prompt": None,
        "cron": None,
        "timezone": None,
        "afterHooks": None,
        "chatProfile": None,
        "model": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        _payload(cron="not a cron"),
        _payload(timezone="Not/AZone"),
        _payload(afterHooks=["a", "a"]),
    ],
)
async def test_validate_scheduled_payload_rejects_bad_values(payload):
    config.code.scheduled_task_after_hooks = {"a": {}}
    with pytest.raises(HTTPException) as exc_info:
        await server_module._validate_scheduled_payload(payload, USER)
    assert exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_validate_scheduled_payload_rejects_unknown_hook():
    config.code.scheduled_task_after_hooks = {}
    with pytest.raises(HTTPException) as exc_info:
        await server_module._validate_scheduled_payload(
            _payload(afterHooks=["missing"]), USER
        )
    assert "after-hook" in exc_info.value.detail


@pytest.mark.asyncio
async def test_validate_scheduled_payload_rejects_unknown_profile_and_model():
    config.code.set_chat_profiles = AsyncMock(return_value=[])
    config.code.set_scheduled_task_models = AsyncMock(return_value=[])
    with pytest.raises(HTTPException):
        await server_module._validate_scheduled_payload(
            _payload(chatProfile="missing"), USER
        )
    with pytest.raises(HTTPException):
        await server_module._validate_scheduled_payload(_payload(model="missing"), USER)

    config.code.set_chat_profiles = None
    config.code.set_scheduled_task_models = None
    with pytest.raises(HTTPException):
        await server_module._validate_scheduled_payload(
            _payload(chatProfile="missing"), USER
        )
    with pytest.raises(HTTPException):
        await server_module._validate_scheduled_payload(_payload(model="missing"), USER)
