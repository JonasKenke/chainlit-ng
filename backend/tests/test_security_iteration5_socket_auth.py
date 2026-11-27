from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from jwt import ExpiredSignatureError

import chainlit.socket as socket_module
from chainlit.config import config
from chainlit.session import WebsocketSession
from chainlit.socket import (
    _watch_session_auth,
    fetch_favorites,
    restore_existing_session,
)


def _session():
    return SimpleNamespace(
        id="session-1",
        socket_id="sid-1",
        thread_id="thread-1",
        thread_deleted=False,
        unavailable_chat_profile=None,
        user=SimpleNamespace(identifier="alice", id="alice-id"),
        token="stored-token",
        to_clear=False,
        run_tasks=set(),
        audio_tasks=set(),
        startup_tasks=set(),
        current_task=None,
        cancel_owned_tasks=AsyncMock(),
        restore=Mock(),
    )


@pytest.mark.asyncio
async def test_revoked_token_blocks_stateful_socket_event():
    session = _session()
    data_layer = Mock()
    data_layer.get_favorite_steps = AsyncMock(return_value=[])
    context = Mock()
    context.emitter = AsyncMock()

    with (
        patch("chainlit.socket.require_login", return_value=True),
        patch("chainlit.socket.is_token_revoked", AsyncMock(return_value=True)),
        patch("chainlit.socket.decode_jwt", return_value=session.user),
        patch("chainlit.socket.WebsocketSession.require", return_value=session),
        patch("chainlit.socket.init_ws_context", return_value=context),
        patch("chainlit.socket.get_data_layer", return_value=data_layer),
        patch("chainlit.socket.sio.disconnect", AsyncMock()) as disconnect,
        patch.object(config.features, "favorites", True),
    ):
        with pytest.raises(ConnectionRefusedError, match="authentication failed"):
            await fetch_favorites("sid-1")

    disconnect.assert_awaited_once_with("sid-1")
    session.cancel_owned_tasks.assert_awaited_once()
    data_layer.get_favorite_steps.assert_not_awaited()


@pytest.mark.asyncio
async def test_expired_token_blocks_stateful_socket_event():
    session = _session()
    data_layer = Mock()
    data_layer.get_favorite_steps = AsyncMock(return_value=[])
    context = Mock()
    context.emitter = AsyncMock()

    with (
        patch("chainlit.socket.require_login", return_value=True),
        patch("chainlit.socket.is_token_revoked", AsyncMock(return_value=False)),
        patch("chainlit.socket.decode_jwt", side_effect=ExpiredSignatureError()),
        patch("chainlit.socket.WebsocketSession.require", return_value=session),
        patch("chainlit.socket.init_ws_context", return_value=context),
        patch("chainlit.socket.get_data_layer", return_value=data_layer),
        patch("chainlit.socket.sio.disconnect", AsyncMock()),
        patch.object(config.features, "favorites", True),
    ):
        with pytest.raises(ConnectionRefusedError, match="authentication failed"):
            await fetch_favorites("sid-1")

    data_layer.get_favorite_steps.assert_not_awaited()


def test_session_restore_rotates_to_the_new_token():
    session = _session()

    with patch.object(WebsocketSession, "get_by_id", return_value=session):
        assert restore_existing_session(
            "sid-2",
            "session-1",
            Mock(),
            Mock(),
            {},
            user=session.user,
            token="fresh-token",
        )

    assert session.token == "fresh-token"


@pytest.mark.asyncio
async def test_auth_watchdog_invalidates_revoked_live_session():
    session = _session()

    with (
        patch("chainlit.socket.require_login", return_value=True),
        patch("chainlit.socket.is_token_revoked", AsyncMock(return_value=True)),
        patch("chainlit.socket.decode_jwt", return_value=session.user),
        patch("chainlit.socket.WebsocketSession.get_by_id", return_value=session),
        patch("chainlit.socket.sio.disconnect", AsyncMock()) as disconnect,
        patch.object(socket_module, "_AUTH_CHECK_INTERVAL", 0.01),
    ):
        await _watch_session_auth(session)

    assert session.auth_invalid is True
    session.cancel_owned_tasks.assert_awaited_once()
    disconnect.assert_awaited_once_with("sid-1")
