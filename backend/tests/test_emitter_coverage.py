from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from socketio.exceptions import TimeoutError as SocketTimeout

from chainlit.emitter import (
    BaseChainlitEmitter,
    ChainlitEmitter,
    _resolve_modes,
    _saved_mode_values,
    open_side_view,
    refresh_threads,
    update_thread_title,
)
from chainlit.mode import MODE_PREFERENCES_METADATA_KEY, Mode, ModeOption


def _session(**overrides):
    session = MagicMock()
    session.emit = AsyncMock()
    session.emit_call = AsyncMock()
    session.user = None
    session.mode_values = {}
    session.chat_settings = {}
    session.has_first_interaction = True
    session.files = {}
    session.files_spec = {}
    session.thread_id = "thread-1"
    session.flush_method_queue = AsyncMock()
    for key, value in overrides.items():
        setattr(session, key, value)
    return session


@pytest.mark.asyncio
async def test_base_emitter_stubs_are_inert():
    session = _session()
    emitter = BaseChainlitEmitter(session)

    calls = [
        emitter.emit("event", {}),
        emitter.emit_call(),
        emitter.resume_thread({"id": "t"}),
        emitter.send_resume_thread_error("bad"),
        emitter.send_element({"id": "e"}),
        emitter.update_audio_connection("on"),
        emitter.send_audio_chunk({"track": "x"}),
        emitter.send_audio_interrupt(),
        emitter.send_step({"id": "s"}),
        emitter.update_step({"id": "s"}),
        emitter.delete_step({"id": "s"}),
        emitter.send_approval({"id": "a"}),
        emitter.open_side_view("e"),
        emitter.send_question({"id": "q"}),
        emitter.send_timeout("ask_timeout"),
        emitter.clear("clear_ask"),
        emitter.init_thread("hi"),
        emitter.send_ask_user({"id": "s"}, MagicMock()),
        emitter.send_call_fn("fn", {}),
        emitter.update_token_count(1),
        emitter.task_start(),
        emitter.task_end(),
        emitter.stream_start({"id": "s"}),
        emitter.send_token("s", "tok"),
        emitter.set_chat_settings({"model": "m"}),
        emitter.set_commands([]),
        emitter.set_modes([]),
        emitter.send_window_message({}),
        emitter.send_toast("hi"),
        emitter.set_favorites([]),
        emitter.update_thread_title("title"),
        emitter.refresh_threads(),
    ]
    for call in calls:
        if hasattr(call, "__await__"):
            assert await call is None
    session.emit.assert_not_awaited()
    with patch("chainlit.message.context", SimpleNamespace(session=session)):
        assert await emitter.process_message({"message": {}}) is not None


def test_saved_mode_values_handles_missing_or_invalid_metadata():
    assert _saved_mode_values(SimpleNamespace(user=None)) == {}
    assert _saved_mode_values(_session(user=SimpleNamespace(metadata=None))) == {}
    user = SimpleNamespace(metadata={MODE_PREFERENCES_METADATA_KEY: {"m1": "o2"}})
    assert _saved_mode_values(_session(user=user)) == {"m1": "o2"}


def test_resolve_modes_uses_current_saved_and_default_options():
    option_a = ModeOption(id="a", name="A", default=True)
    option_b = ModeOption(id="b", name="B")
    mode = Mode(
        id="m1", name="Mode", options=[option_a, option_b], persist_to_user=True
    )
    session = _session(
        user=SimpleNamespace(metadata={MODE_PREFERENCES_METADATA_KEY: {"m1": "b"}}),
        mode_values={"m1": "invalid"},
    )
    resolved, values = _resolve_modes(session, [mode])
    assert values == {"m1": "b"}
    assert resolved[0].options[1].default is True


def test_get_session_property_handles_missing_attribute():
    emitter = ChainlitEmitter(SimpleNamespace(thread_id="thread-1"))
    assert emitter._get_session_property("thread_id") == "thread-1"
    assert emitter._get_session_property("missing", raise_error=False) is None
    with pytest.raises(ValueError, match="missing"):
        emitter._get_session_property("missing")


@pytest.mark.asyncio
async def test_flush_thread_queues_survives_persistence_failure():
    session = _session(user=SimpleNamespace(id="u1"), chat_profile="dev")
    emitter = ChainlitEmitter(session)
    layer = SimpleNamespace(update_thread=AsyncMock(side_effect=RuntimeError("db")))
    with (
        patch("chainlit.emitter.get_data_layer", return_value=layer),
        patch("chainlit.emitter.create_persistence_task"),
    ):
        await emitter.flush_thread_queues("first")
    layer.update_thread.assert_awaited_once()
    assert layer.update_thread.await_args.kwargs["tags"] == ["dev"]


@pytest.mark.asyncio
async def test_process_message_rejects_invalid_ids():
    session = _session()
    session.emit = MagicMock()
    session.emit_call = MagicMock()
    session.flush_method_queue = MagicMock()
    emitter = ChainlitEmitter(session)
    with pytest.raises(ValueError, match="Invalid message id"):
        await emitter.process_message({"message": {"id": "not-a-uuid"}})
    with pytest.raises(ValueError, match="Invalid message id"):
        await emitter.process_message(
            {"message": {"id": "00000000-0000-0000-0000-000000000000"}}
        )


@pytest.mark.asyncio
async def test_send_call_fn_handles_success_and_timeout():
    session = _session()
    emitter = ChainlitEmitter(session)
    session.emit_call.return_value = {"ok": True}
    with patch.object(emitter, "clear", AsyncMock()) as clear:
        assert await emitter.send_call_fn("fn", {}) == {"ok": True}
        clear.assert_awaited_with("clear_call_fn")

    session.emit_call.side_effect = SocketTimeout()
    with (
        patch.object(emitter, "send_timeout", AsyncMock()) as timeout,
        patch.object(emitter, "clear", AsyncMock()),
    ):
        assert await emitter.send_call_fn("fn", {}) is None
        timeout.assert_awaited_with("call_fn_timeout")

    session.emit_call.side_effect = SocketTimeout()
    with (
        patch.object(emitter, "send_timeout", AsyncMock()),
        patch.object(emitter, "clear", AsyncMock()),
    ):
        with pytest.raises(SocketTimeout):
            await emitter.send_call_fn("fn", {}, raise_on_timeout=True)


def test_sync_emitter_methods_forward_expected_events():
    session = _session()
    session.emit = MagicMock()
    emitter = ChainlitEmitter(session)
    emitter.update_token_count(12)
    emitter.task_start()
    emitter.task_end()
    emitter.stream_start({"id": "s"})
    emitter.send_token("s", "tok", is_sequence=True, is_input=True)
    emitter.set_commands([{"id": "c"}])
    emitter.set_favorites([{"id": "s"}])
    emitter.send_window_message({"a": 1})
    emitter.set_chat_settings({"model": "m"})
    assert session.chat_settings == {"model": "m"}
    assert session.emit.call_args_list[-1].args == ("window_message", {"a": 1})


@pytest.mark.asyncio
async def test_send_toast_validates_type():
    emitter = ChainlitEmitter(_session())
    with pytest.raises(ValueError, match="Invalid toast type"):
        await emitter.send_toast("hi", "danger")
    await emitter.send_toast("hi", "error")
    assert emitter.session.emit.await_args.args == (
        "toast",
        {"message": "hi", "type": "error"},
    )


@pytest.mark.asyncio
async def test_thread_state_emits_to_all_sessions_and_skips_stale_socket():
    session = _session(user=SimpleNamespace(identifier="u1"))
    stale = _session(user=session.user)
    stale.emit.side_effect = RuntimeError("stale")
    emitter = ChainlitEmitter(session)
    with patch(
        "chainlit.emitter.WebsocketSession.sessions_for_user",
        return_value=[session, stale],
    ):
        await emitter.refresh_threads()

    assert session.emit.await_count >= 1
    assert stale.emit.await_count >= 1

    anonymous = ChainlitEmitter(_session(user=None))
    await anonymous.update_thread_title("title", "other-thread")
    assert anonymous.session.emit.await_args.args[0] == "thread_title_updated"


@pytest.mark.asyncio
async def test_module_level_emitter_helpers_delegate_to_context():
    emitter = MagicMock()
    emitter.open_side_view = AsyncMock()
    emitter.update_thread_title = AsyncMock()
    emitter.refresh_threads = AsyncMock()
    with patch("chainlit.emitter.context", SimpleNamespace(emitter=emitter)):
        await open_side_view("e")
        await update_thread_title("title")
        await refresh_threads()
    emitter.open_side_view.assert_awaited_once_with("e")
    emitter.update_thread_title.assert_awaited_once_with("title", thread_id=None)
    emitter.refresh_threads.assert_awaited_once()
