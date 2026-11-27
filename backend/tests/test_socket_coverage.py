import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from chainlit.approval import ApprovalPending
from chainlit.context import context_var
from chainlit.mode import Mode, ModeOption


def _socket():
    import importlib

    return importlib.import_module("chainlit.socket")


def _thread_cm():
    manager = MagicMock()
    manager.__aenter__ = AsyncMock()
    manager.__aexit__ = AsyncMock()
    return manager


def _session(**overrides):
    session = SimpleNamespace(
        id="session-1",
        thread_id="thread-1",
        thread_deleted=False,
        unavailable_chat_profile=False,
        user=SimpleNamespace(id="user-1", identifier="alice"),
        chat_settings={},
        modes=[],
        mode_values={},
        audio_tasks=(),
        has_first_interaction=True,
        files={},
        get_config=lambda: SimpleNamespace(features=SimpleNamespace(audio=None)),
    )
    for key, value in overrides.items():
        setattr(session, key, value)
    return session


def _context(session):
    return SimpleNamespace(
        session=session,
        emitter=SimpleNamespace(
            update_step=AsyncMock(),
            set_favorites=AsyncMock(),
            send_toast=AsyncMock(),
            update_audio_connection=AsyncMock(),
            init_thread=AsyncMock(),
            task_start=AsyncMock(),
            task_end=AsyncMock(),
            emit=AsyncMock(),
        ),
    )


@pytest.fixture
def socket_env(monkeypatch):
    module = _socket()
    session = _session()
    ctx = _context(session)
    with (
        patch.object(
            module,
            "_require_authenticated_session",
            AsyncMock(return_value=session),
        ),
        patch.object(module, "init_ws_context", return_value=ctx),
        patch.object(
            module, "_refuse_if_approval_pending", AsyncMock(return_value=False)
        ),
        patch.object(module.otel, "start_turn", return_value=object()),
        patch.object(module.otel, "mark_turn_cancelled"),
        patch.object(module.otel, "mark_turn_error"),
        patch.object(module.otel, "end_turn"),
    ):
        yield module, session, ctx


@pytest.mark.asyncio
async def test_message_favorite_toggles_persisted_step(socket_env):
    module, _session, ctx = socket_env
    message = SimpleNamespace(
        id="s1",
        metadata={},
        to_dict=lambda: {"id": "s1", "metadata": {"favorite": True}},
    )
    layer = SimpleNamespace(
        set_step_favorite=AsyncMock(return_value={"id": "s1"}),
        get_favorite_steps=AsyncMock(return_value=[]),
    )
    with (
        patch.object(module.config.features, "favorites", True),
        patch.object(module.chat_context, "get", return_value=[message]),
        patch.object(module, "get_data_layer", return_value=layer),
        patch.object(module, "fetch_favorites", AsyncMock()),
    ):
        await module.message_favorite(
            "sid", {"message": {"id": "s1", "metadata": {"favorite": True}}}
        )
    assert message.metadata["favorite"] is True
    layer.set_step_favorite.assert_awaited_once()
    ctx.emitter.update_step.assert_awaited_once_with({"id": "s1"})


@pytest.mark.asyncio
async def test_message_favorite_clears_persisted_favorite(socket_env):
    module, _session, ctx = socket_env
    persisted = {"id": "s1", "metadata": {"favorite": True}}
    layer = SimpleNamespace(
        set_step_favorite=AsyncMock(return_value=persisted),
        get_favorite_steps=AsyncMock(return_value=[persisted]),
    )
    with (
        patch.object(module.config.features, "favorites", True),
        patch.object(module.chat_context, "get", return_value=[]),
        patch.object(module, "get_data_layer", return_value=layer),
        patch.object(module, "fetch_favorites", AsyncMock()),
    ):
        await module.message_favorite(
            "sid", {"message": {"id": "s1", "metadata": {"favorite": False}}}
        )

    layer.get_favorite_steps.assert_awaited_once_with("user-1")
    layer.set_step_favorite.assert_awaited_once_with(persisted, False)
    ctx.emitter.update_step.assert_awaited_once_with(persisted)


@pytest.mark.asyncio
async def test_message_favorite_without_data_layer_still_updates_the_step(socket_env):
    module, _session, ctx = socket_env
    message = SimpleNamespace(
        id="s1",
        metadata={},
        to_dict=lambda: {"id": "s1", "metadata": {"favorite": True}},
    )
    with (
        patch.object(module.config.features, "favorites", True),
        patch.object(module.chat_context, "get", return_value=[message]),
        patch.object(module, "get_data_layer", return_value=None),
        patch.object(module, "fetch_favorites", AsyncMock()),
    ):
        await module.message_favorite(
            "sid", {"message": {"id": "s1", "metadata": {"favorite": True}}}
        )

    assert message.metadata["favorite"] is True
    ctx.emitter.update_step.assert_awaited_once_with(
        {"id": "s1", "metadata": {"favorite": True}}
    )


@pytest.mark.asyncio
async def test_message_favorite_ignores_missing_configuration(socket_env):
    module, session, ctx = socket_env
    with patch.object(module.config.features, "favorites", False):
        await module.message_favorite("sid", {"message": {"id": "s1", "metadata": {}}})
    ctx.emitter.update_step.assert_not_awaited()

    session.user = None
    with patch.object(module.config.features, "favorites", True):
        await module.message_favorite("sid", {"message": {"id": "s1", "metadata": {}}})
    ctx.emitter.update_step.assert_not_awaited()


@pytest.mark.asyncio
async def test_fetch_favorites_publishes_persisted_steps(socket_env):
    module, _session, ctx = socket_env
    layer = SimpleNamespace(get_favorite_steps=AsyncMock(return_value=[{"id": "s1"}]))
    with (
        patch.object(module.config.features, "favorites", True),
        patch.object(module, "get_data_layer", return_value=layer),
    ):
        await module.fetch_favorites("sid")
    ctx.emitter.set_favorites.assert_awaited_once_with([{"id": "s1"}])

    with (
        patch.object(module.config.features, "favorites", True),
        patch.object(module, "get_data_layer", return_value=None),
    ):
        await module.fetch_favorites("sid")
    ctx.emitter.set_favorites.assert_awaited_once()


@pytest.mark.asyncio
async def test_window_message_runs_callback_and_ignores_refusals(socket_env):
    module, _session, _ctx = socket_env
    callback = AsyncMock()
    with (
        patch.object(module.config.code, "on_window_message", callback),
        patch.object(
            module,
            "thread_execution",
            return_value=_thread_cm(),
        ),
    ):
        await module.window_message("sid", {"type": "event"})

    callback.assert_awaited_once_with({"type": "event"})

    callback.side_effect = ApprovalPending("pending")
    with (
        patch.object(module.config.code, "on_window_message", callback),
        patch.object(
            module,
            "thread_execution",
            return_value=_thread_cm(),
        ),
    ):
        assert await module.window_message("sid", {}) is None


@pytest.mark.asyncio
async def test_audio_start_reports_connection_state(socket_env):
    module, session, ctx = socket_env
    audio_start = AsyncMock(return_value=True)
    config = SimpleNamespace(
        features=SimpleNamespace(audio=SimpleNamespace(enabled=True)),
        code=SimpleNamespace(on_audio_start=audio_start),
    )
    session.get_config = lambda: config
    with (
        patch.object(
            module.config.code, "on_audio_start", AsyncMock(return_value=True)
        ),
        patch.object(
            module,
            "thread_execution",
            return_value=_thread_cm(),
        ),
    ):
        await module.audio_start("sid")
    ctx.emitter.update_audio_connection.assert_awaited_once_with("on")


@pytest.mark.asyncio
async def test_audio_end_awaits_tasks_and_callback(socket_env):
    module, session, ctx = socket_env
    session.has_first_interaction = False
    session.audio_tasks = [asyncio.create_task(asyncio.sleep(0))]
    callback = AsyncMock()
    config = SimpleNamespace(
        features=SimpleNamespace(audio=SimpleNamespace(enabled=True)),
        code=SimpleNamespace(on_audio_end=callback),
    )
    session.get_config = lambda: config
    with (
        patch.object(module.config.code, "on_audio_end", callback),
        patch.object(
            module,
            "thread_execution",
            return_value=_thread_cm(),
        ),
    ):
        await module.audio_end("sid")
    callback.assert_awaited_once()
    ctx.emitter.init_thread.assert_awaited_once_with("audio")


@pytest.mark.asyncio
async def test_settings_handlers_forward_values(socket_env):
    module, session, _ctx = socket_env
    update = AsyncMock()
    edit = AsyncMock()
    with (
        patch.object(module.config.code, "on_settings_update", update),
        patch.object(module.config.code, "on_settings_edit", edit),
    ):
        await module.change_settings("sid", {"model": "m"})
        await module.edit_settings("sid", {"model": "m2"})
    assert session.chat_settings == {"model": "m"}
    update.assert_awaited_once_with({"model": "m"})
    edit.assert_awaited_once_with({"model": "m2"})


@pytest.mark.asyncio
async def test_change_mode_applies_and_persists_selection(socket_env):
    module, session, ctx = socket_env
    option = ModeOption(id="o1", name="O1")
    mode = Mode(id="m1", name="Mode", options=[option], persist_to_user=True)
    session.modes = [mode]
    hook = AsyncMock()
    token = context_var.set(SimpleNamespace(session=session))
    try:
        with (
            patch.object(module, "_persist_mode_selection", AsyncMock()) as persist,
            patch.object(module.config.code, "on_mode_update", hook),
        ):
            await module.change_mode("sid", {"modeId": "m1", "optionId": "o1"})
    finally:
        context_var.reset(token)
    assert session.mode_values == {"m1": "o1"}
    persist.assert_awaited_once_with(session, "m1", "o1")
    hook.assert_awaited_once_with({"m1": "o1"})
    ctx.emitter.emit.assert_awaited_once_with("mode_change", {"m1": "o1"})


@pytest.mark.asyncio
async def test_change_mode_rejects_unknown_selection(socket_env):
    module, session, ctx = socket_env
    await module.change_mode("sid", {"modeId": "missing", "optionId": "o1"})
    assert session.mode_values == {}
    ctx.emitter.emit.assert_awaited_once_with("mode_change", {})


@pytest.mark.asyncio
async def test_client_message_warns_when_queue_is_full(socket_env):
    module, _session, ctx = socket_env
    with (
        patch.object(module, "_mark_message_once", return_value=True),
        patch.object(module, "_start_run", return_value=None),
        patch.object(module, "process_message", MagicMock(return_value="task")),
    ):
        await module.message("sid", {"message": {"id": "s1"}})
    ctx.emitter.send_toast.assert_awaited_once()
    assert "Too many messages" in ctx.emitter.send_toast.await_args.args[0]


@pytest.mark.asyncio
async def test_audio_start_reports_disabled_and_enabled_state(socket_env):
    module, session, ctx = socket_env
    await module.audio_start("sid")
    ctx.emitter.update_audio_connection.assert_not_awaited()

    callback = AsyncMock(return_value=True)
    session.get_config = lambda: SimpleNamespace(
        features=SimpleNamespace(audio=SimpleNamespace(enabled=True)),
        code=SimpleNamespace(on_audio_start=callback),
    )
    with patch.object(module, "thread_execution", return_value=_thread_cm()):
        await module.audio_start("sid")
    ctx.emitter.update_audio_connection.assert_awaited_once_with("on")


@pytest.mark.asyncio
async def test_audio_chunk_invokes_callback(socket_env):
    module, session, _ctx = socket_env
    session.audio_tasks = set()
    callback = AsyncMock()
    session.get_config = lambda: SimpleNamespace(
        features=SimpleNamespace(audio=SimpleNamespace(enabled=True)),
        code=SimpleNamespace(on_audio_chunk=callback),
    )
    with patch.object(module, "thread_execution", return_value=_thread_cm()):
        await module.audio_chunk(
            "sid",
            {
                "isStart": True,
                "mimeType": "audio/pcm",
                "elapsedTime": 0.0,
                "data": b"audio",
            },
        )
    await asyncio.sleep(0)
    callback.assert_awaited_once()


@pytest.mark.asyncio
async def test_audio_end_runs_tasks_and_callback(socket_env):
    module, session, ctx = socket_env
    session.has_first_interaction = False
    session.audio_tasks = [asyncio.create_task(asyncio.sleep(0))]
    callback = AsyncMock()
    session.get_config = lambda: SimpleNamespace(
        features=SimpleNamespace(audio=SimpleNamespace(enabled=True)),
        code=SimpleNamespace(on_audio_end=callback),
    )
    with patch.object(module, "thread_execution", return_value=_thread_cm()):
        await module.audio_end("sid")
    callback.assert_awaited_once()
    ctx.emitter.init_thread.assert_awaited_once_with("audio")


@pytest.mark.asyncio
async def test_message_favorite_ignores_missing_data_layer(socket_env):
    module, _session, ctx = socket_env
    with (
        patch.object(module.config.features, "favorites", False),
        patch.object(module, "get_data_layer", return_value=None),
    ):
        await module.message_favorite(
            "sid", {"message": {"id": "m1", "metadata": {"favorite": True}}}
        )
    ctx.emitter.update_step.assert_not_awaited()


@pytest.mark.asyncio
async def test_window_message_ignores_cancellation(socket_env):
    module, _session, _ctx = socket_env
    with (
        patch.object(
            module.config.code,
            "on_window_message",
            AsyncMock(side_effect=asyncio.CancelledError),
        ),
        patch.object(module, "thread_execution", return_value=_thread_cm()),
    ):
        assert await module.window_message("sid", {"type": "event"}) is None
