import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import chainlit.socket as socket_module
from chainlit.config import config
from chainlit.context import context_var


@pytest.fixture
def socket_env():
    context = SimpleNamespace(
        session=SimpleNamespace(id="s1", thread_id="t1"),
        emitter=SimpleNamespace(
            task_start=AsyncMock(), task_end=AsyncMock(), emit=AsyncMock()
        ),
    )
    token = context_var.set(context)
    with (
        patch("chainlit.socket.otel.start_turn", return_value=object()),
        patch("chainlit.socket.otel.end_turn"),
        patch("chainlit.socket.otel.mark_turn_cancelled"),
        patch("chainlit.socket.otel.mark_turn_error"),
    ):
        yield context
    context_var.reset(token)


@pytest.mark.asyncio
async def test_process_edit_message_updates_matching_message(socket_env):
    original = SimpleNamespace(
        id="m1",
        type="user_message",
        content="old",
        update=AsyncMock(),
        remove_children=AsyncMock(),
        remove=AsyncMock(),
    )
    other = SimpleNamespace(
        id="m2", type="user_message", remove=AsyncMock(), update=AsyncMock()
    )
    callback = AsyncMock()
    session = socket_env.session
    with (
        patch.object(socket_module.chat_context, "get", return_value=[original, other]),
        patch.object(config.code, "on_message", callback),
        patch.object(socket_module, "init_ws_context", return_value=socket_env),
    ):
        await socket_module.process_edit_message(
            session, {"message": {"id": "m1", "output": "new"}}
        )

    assert original.content == "new"
    original.update.assert_awaited_once()
    original.remove_children.assert_awaited_once()
    other.remove.assert_awaited_once()
    callback.assert_awaited_once_with(original)
    socket_env.emitter.task_start.assert_awaited_once()
    socket_env.emitter.task_end.assert_awaited_once()


@pytest.mark.asyncio
async def test_process_edit_message_handles_cancel_and_error(socket_env):
    with (
        patch.object(socket_module.chat_context, "get", return_value=[]),
        patch.object(socket_module, "init_ws_context", return_value=socket_env),
        patch.object(
            config.code, "on_message", AsyncMock(side_effect=asyncio.CancelledError)
        ),
    ):
        await socket_module.process_edit_message(
            socket_env.session, {"message": {"id": "m1", "output": "new"}}
        )

    with (
        patch.object(socket_module.chat_context, "get", return_value=[]),
        patch.object(socket_module, "init_ws_context", return_value=socket_env),
        patch.object(
            config.code, "on_message", AsyncMock(side_effect=RuntimeError("boom"))
        ),
    ):
        with pytest.raises(RuntimeError, match="boom"):
            await socket_module.process_edit_message(
                socket_env.session, {"message": {"id": "m1", "output": "new"}}
            )


@pytest.mark.asyncio
async def test_connect_rejects_invalid_session_and_thread_ids():
    with patch.object(socket_module, "is_valid_session_id", return_value=False):
        with pytest.raises(ConnectionRefusedError):
            await socket_module.connect("sid", {}, {"sessionId": "bad"})
    with pytest.raises(ConnectionRefusedError):
        await socket_module.connect(
            "sid", {}, {"sessionId": "valid-session", "threadId": "bad id"}
        )


@pytest.mark.asyncio
async def test_connect_rejects_deleted_thread():
    with (
        patch.object(socket_module, "is_valid_session_id", return_value=True),
        patch.object(socket_module, "is_valid_thread_id", return_value=True),
        patch.object(
            socket_module,
            "is_thread_deleted_across_workers",
            AsyncMock(return_value=True),
        ),
    ):
        with pytest.raises(ConnectionRefusedError):
            await socket_module.connect(
                "sid", {}, {"sessionId": "valid-session", "threadId": "thread-1"}
            )


@pytest.mark.asyncio
async def test_connect_rejects_failed_authentication():
    with (
        patch.object(socket_module, "is_valid_session_id", return_value=True),
        patch.object(socket_module, "require_login", return_value=True),
        patch.object(
            socket_module,
            "_authenticate_connection",
            AsyncMock(side_effect=RuntimeError("bad token")),
        ),
    ):
        with pytest.raises(ConnectionRefusedError):
            await socket_module.connect("sid", {}, {"sessionId": "valid-session"})


def _connection_context(**session_overrides):
    session = SimpleNamespace(
        id="s1",
        socket_id="sid",
        thread_id="thread-1",
        thread_id_to_resume=None,
        _resumed_thread=None,
        unavailable_chat_profile=None,
        restored=False,
        has_first_interaction=False,
        chat_started=False,
        _thread_resume_lock=asyncio.Lock(),
    )
    for key, value in session_overrides.items():
        setattr(session, key, value)
    emitter = SimpleNamespace(
        task_end=AsyncMock(),
        clear=AsyncMock(),
        emit=AsyncMock(),
        send_resume_thread_error=AsyncMock(),
        resume_thread=AsyncMock(),
    )
    return SimpleNamespace(session=session, emitter=emitter)


@pytest.mark.asyncio
async def test_connection_successful_starts_chat_for_new_session():
    ctx = _connection_context(restored=True)
    with (
        patch.object(socket_module, "init_ws_context", return_value=ctx),
        patch.object(socket_module, "_ensure_session_authenticated", AsyncMock()),
        patch.object(socket_module.config.code, "on_chat_start", AsyncMock()),
        patch.object(socket_module, "_start_chat_start") as start,
    ):
        await socket_module.connection_successful("sid")
    start.assert_called_once_with(ctx.session)
    assert ctx.session.chat_started is True


@pytest.mark.asyncio
async def test_connection_successful_reports_unavailable_profile():
    ctx = _connection_context(unavailable_chat_profile="blocked")
    with (
        patch.object(socket_module, "init_ws_context", return_value=ctx),
        patch.object(socket_module, "_ensure_session_authenticated", AsyncMock()),
    ):
        await socket_module.connection_successful("sid")
    ctx.emitter.emit.assert_awaited_once_with(
        "resume_thread_unavailable",
        {"thread_id": None, "message": "blocked"},
    )


@pytest.mark.asyncio
async def test_connection_successful_resume_failure_is_reported():
    ctx = _connection_context(thread_id_to_resume="thread-2")
    with (
        patch.object(socket_module, "init_ws_context", return_value=ctx),
        patch.object(socket_module, "_ensure_session_authenticated", AsyncMock()),
        patch.object(socket_module.config.code, "on_chat_resume", AsyncMock()),
        patch.object(
            socket_module,
            "resume_thread",
            AsyncMock(side_effect=RuntimeError("db")),
        ),
    ):
        await socket_module.connection_successful("sid")
    ctx.emitter.send_resume_thread_error.assert_awaited_once_with(
        "Failed to load conversation history."
    )
