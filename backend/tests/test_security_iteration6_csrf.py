from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from chainlit.auth import get_current_user
from chainlit.config import config
from chainlit.data.base import BaseDataLayer
from chainlit.server import app
from chainlit.user import PersistedUser

USER = PersistedUser(id="user-1", identifier="alice", createdAt="2026-01-01T00:00:00Z")


def _layer():
    layer = AsyncMock(spec=BaseDataLayer)
    layer.create_prompt.side_effect = lambda value: value
    return layer


def _client():
    app.dependency_overrides[get_current_user] = lambda: USER
    return TestClient(app)


def test_cross_origin_state_change_is_rejected_before_data_layer(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(config.features, "prompt_gallery", True)
    monkeypatch.setattr(config.project, "allow_origins", ["*"])
    layer = _layer()
    client = _client()

    try:
        with patch("chainlit.server.get_data_layer", return_value=layer):
            response = client.post(
                "/project/prompts",
                json={"title": "csrf", "content": "body"},
                headers={"Origin": "http://attacker.invalid"},
            )
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        client.close()

    assert response.status_code == 403
    layer.create_prompt.assert_not_awaited()


def test_explicit_allowlist_origin_is_accepted(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(config.features, "prompt_gallery", True)
    monkeypatch.setattr(config.project, "allow_origins", ["https://app.example"])
    layer = _layer()
    client = _client()

    try:
        with patch("chainlit.server.get_data_layer", return_value=layer):
            response = client.post(
                "/project/prompts",
                json={"title": "allowed", "content": "body"},
                headers={"Origin": "https://app.example"},
            )
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        client.close()

    assert response.status_code == 200
    layer.create_prompt.assert_awaited_once()


def test_wildcard_does_not_allow_an_arbitrary_origin(monkeypatch: pytest.MonkeyPatch):
    from fastapi import HTTPException

    from chainlit.server import _require_same_origin

    monkeypatch.setattr(config.project, "allow_origins", ["*"])
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/project/prompts",
            "headers": [
                (b"origin", b"http://attacker.invalid"),
                (b"host", b"testserver"),
            ],
            "scheme": "http",
            "server": ("testserver", 80),
        }
    )
    with pytest.raises(HTTPException) as exc_info:
        _require_same_origin(request)
    assert exc_info.value.status_code == 403


def test_missing_origin_remains_allowed_for_non_browser_clients(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(config.features, "prompt_gallery", True)
    monkeypatch.setattr(config.project, "allow_origins", ["*"])
    layer = _layer()
    client = _client()

    try:
        with patch("chainlit.server.get_data_layer", return_value=layer):
            response = client.post(
                "/project/prompts", json={"title": "cli", "content": "body"}
            )
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        client.close()

    assert response.status_code == 200
    layer.create_prompt.assert_awaited_once()


@pytest.mark.asyncio
async def test_guard_covers_skills_router_paths():
    from fastapi import HTTPException

    from chainlit.server import _csrf_guard

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/project/skills",
            "headers": [(b"origin", b"http://attacker.invalid")],
        }
    )
    with pytest.raises(HTTPException) as exc_info:
        await _csrf_guard(request)
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_signed_platform_and_oidc_callbacks_are_exempt():
    from chainlit.server import _csrf_guard

    for path in (
        "/slack/events",
        "/teams/events",
        "/auth/oauth/azure-ad-hybrid/callback",
    ):
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": path,
                "headers": [(b"origin", b"http://attacker.invalid")],
            }
        )
        await _csrf_guard(request)
