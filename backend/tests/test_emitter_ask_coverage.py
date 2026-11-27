import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from socketio.exceptions import TimeoutError as SocketTimeout

from chainlit.emitter import ChainlitEmitter
from chainlit.types import AskActionSpec, AskElementSpec, AskFileSpec, AskSpec


def _emitter(has_first=True):
    session = MagicMock()
    session.id = "s1"
    session.thread_id = "t1"
    session.emit = AsyncMock()
    session.emit_call = AsyncMock()
    session.files = {
        "f1": {
            "id": "f1",
            "name": "file.txt",
            "path": "/tmp/file.txt",
            "type": "text/plain",
        }
    }
    session.files_spec = {}
    session.has_first_interaction = has_first
    return ChainlitEmitter(session), session


@pytest.mark.asyncio
async def test_ask_user_text_response_is_processed():
    emitter, session = _emitter(has_first=False)
    response = {"id": str(uuid.uuid4()), "output": "answer", "type": "user_message"}
    session.emit_call.return_value = response
    spec = AskSpec(timeout=30, type="text", step_id="s1")
    with (
        patch.object(emitter, "process_message", AsyncMock()) as process,
        patch.object(emitter, "init_thread", AsyncMock()) as init_thread,
        patch.object(emitter, "task_end", AsyncMock()),
        patch.object(emitter, "task_start", AsyncMock()),
        patch.object(emitter, "clear", AsyncMock()) as clear,
    ):
        result = await emitter.send_ask_user({"parentId": "p1", "id": "s1"}, spec)

    assert result is response
    process.assert_awaited_once_with({"message": response, "fileReferences": None})
    init_thread.assert_awaited_once_with(interaction="answer")
    clear.assert_awaited_once_with("clear_ask")


@pytest.mark.asyncio
async def test_ask_user_file_response_persists_files():
    emitter, session = _emitter()
    spec = AskFileSpec(
        timeout=30,
        type="file",
        step_id="s1",
        accept=["text/plain"],
        max_files=1,
        max_size_mb=1,
    )
    session.emit_call.return_value = [{"id": "f1"}]
    created = AsyncMock()
    with (
        patch("chainlit.emitter.File") as file_cls,
        patch("chainlit.emitter.get_data_layer", return_value=MagicMock()),
        patch.object(emitter, "task_end", AsyncMock()),
        patch.object(emitter, "task_start", AsyncMock()),
        patch.object(emitter, "clear", AsyncMock()),
    ):
        file_cls.return_value._create = created
        result = await emitter.send_ask_user({"parentId": "p1", "id": "s1"}, spec)

    assert result[0]["name"] == "file.txt"
    created.assert_awaited_once()
    assert "p1" not in session.files_spec


@pytest.mark.asyncio
async def test_ask_user_action_and_element_responses():
    emitter, session = _emitter()
    action_spec = AskActionSpec(
        timeout=30, type="action", step_id="s1", keys=["confirm"]
    )
    session.emit_call.return_value = {"name": "confirm"}
    with (
        patch.object(emitter, "task_end", AsyncMock()),
        patch.object(emitter, "task_start", AsyncMock()),
        patch.object(emitter, "clear", AsyncMock()),
    ):
        assert await emitter.send_ask_user(
            {"parentId": "p1", "id": "s1"}, action_spec
        ) == {"name": "confirm"}

    element_spec = AskElementSpec(
        timeout=30, type="element", step_id="s1", element_id="e1"
    )
    session.emit_call.return_value = {"custom": True}
    with (
        patch.object(emitter, "task_end", AsyncMock()),
        patch.object(emitter, "task_start", AsyncMock()),
        patch.object(emitter, "clear", AsyncMock()),
    ):
        assert await emitter.send_ask_user(
            {"parentId": "p1", "id": "s1"}, element_spec
        ) == {"custom": True}


@pytest.mark.asyncio
async def test_ask_user_timeout_handles_raise_flag():
    emitter, session = _emitter()
    session.emit_call.side_effect = SocketTimeout()
    spec = AskSpec(timeout=30, type="text", step_id="s1")
    with (
        patch.object(emitter, "send_timeout", AsyncMock()) as timeout,
        patch.object(emitter, "task_end", AsyncMock()),
        patch.object(emitter, "task_start", AsyncMock()),
    ):
        assert await emitter.send_ask_user({"parentId": "p1", "id": "s1"}, spec) is None
        timeout.assert_awaited_once_with("ask_timeout")

        with pytest.raises(SocketTimeout):
            await emitter.send_ask_user(
                {"parentId": "p1", "id": "s1"}, spec, raise_on_timeout=True
            )


@pytest.mark.asyncio
async def test_flush_thread_queues_and_init_thread():
    emitter, session = _emitter()
    layer = SimpleNamespace(update_thread=AsyncMock(side_effect=RuntimeError("db")))
    with (
        patch("chainlit.emitter.get_data_layer", return_value=layer),
        patch("chainlit.emitter.create_persistence_task"),
    ):
        await emitter.init_thread("hello")
    layer.update_thread.assert_awaited_once()
    session.emit.assert_any_call(
        "first_interaction", {"interaction": "hello", "thread_id": "t1"}
    )


@pytest.mark.asyncio
async def test_process_message_normalizes_payload_and_attaches_files():
    from chainlit.emitter import chat_context
    from chainlit.user import User

    emitter, session = _emitter(has_first=False)
    session.user = User(identifier="alice", display_name="Alice")
    message_id = str(uuid.uuid4())
    payload = {
        "message": {
            "id": message_id.upper(),
            "type": "assistant_message",
            "output": "hi",
            "metadata": {"approval": {"id": "a1"}},
        },
        "fileReferences": [{"id": "f1", "name": "file.txt", "type": "text/plain"}],
    }
    message = SimpleNamespace(
        id=None,
        metadata={"approval": {"id": "a1"}},
        elements=[],
        content="hi",
        _create=AsyncMock(),
    )
    element = SimpleNamespace(send=AsyncMock())
    with (
        patch("chainlit.emitter.Message.from_dict", return_value=message),
        patch.object(chat_context, "add"),
        patch("chainlit.emitter.create_persistence_task"),
        patch("chainlit.emitter.Element.from_dict", return_value=element),
        patch("chainlit.emitter.Element.infer_type_from_mime", return_value="file"),
    ):
        result = await emitter.process_message(payload)

    assert result is message
    assert payload["message"]["id"] == message_id
    assert message.type == "user_message"
    assert message.author == "Alice"
    assert message.metadata == {}
    assert message.elements == [element]
    assert session.has_first_interaction is True


def test_set_modes_resolves_defaults_and_persists_values():
    from chainlit.mode import Mode, ModeOption

    emitter, session = _emitter()
    option = ModeOption(id="o1", name="One", default=True)
    mode = Mode(id="m1", name="Mode", options=[option], persist_to_user=True)
    from chainlit.context import context_var
    from chainlit.user_session import user_session

    token = context_var.set(SimpleNamespace(session=session))
    try:
        with patch.object(user_session, "set") as set_value:
            session.emit = MagicMock()
            emitter.set_modes([mode])
    finally:
        context_var.reset(token)
    assert session.modes == [mode]
    assert session.mode_values == {"m1": "o1"}
    set_value.assert_called_once_with("modes", {"m1": "o1"})


@pytest.mark.asyncio
async def test_resume_thread_and_simple_forwarders():
    emitter, session = _emitter()
    thread = {"id": "t1", "status": "ready", "metadata": {}}
    with patch("chainlit.emitter.live_interaction_ids", AsyncMock(return_value=[])):
        await emitter.resume_thread(thread)
        await emitter.send_resume_thread_error("bad")
        await emitter.update_audio_connection("on")
        await emitter.send_audio_chunk({"track": "t"})
        await emitter.send_audio_interrupt()
        await emitter.send_approval({"id": "a"})
        await emitter.send_question({"id": "q"})
    assert session.emit.await_count == 7
