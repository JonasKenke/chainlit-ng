import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from chainlit.user import PersistedUser, User


def _module():
    return importlib.import_module("chainlit.discord.app")


def _async_context_manager():
    manager = MagicMock()
    manager.__aenter__ = AsyncMock()
    manager.__aexit__ = AsyncMock()
    return manager


def _discord_user(module, user):
    return patch.object(module.client, "_connection", SimpleNamespace(user=user))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "reaction", "value"),
    [("thumbs_down", "👎", 0), ("thumbs_up", "👍", 1)],
)
async def test_feedback_view_records_feedback_and_reacts(method, reaction, value):
    module = _module()
    layer = SimpleNamespace(upsert_feedback=AsyncMock())
    message = SimpleNamespace(edit=AsyncMock(), add_reaction=AsyncMock())
    interaction = SimpleNamespace(message=message)
    view = module.FeedbackView("step-1")
    assert view.timeout is not None

    with patch.object(module, "get_data_layer", return_value=layer):
        await getattr(view, method).callback(interaction)

    feedback = layer.upsert_feedback.await_args.args[0]
    assert feedback.forId == "step-1"
    assert feedback.value == value
    # Intentional contract change: buttons are disabled (not removed) after
    # the first click and the view stops, so a second click is a no-op.
    message.edit.assert_awaited_once_with(view=view)
    assert all(child.disabled for child in view.children)
    message.add_reaction.assert_awaited_once_with(reaction)


@pytest.mark.asyncio
async def test_feedback_view_second_click_is_noop():
    module = _module()
    layer = SimpleNamespace(upsert_feedback=AsyncMock())
    message = SimpleNamespace(edit=AsyncMock(), add_reaction=AsyncMock())
    interaction = SimpleNamespace(message=message)
    view = module.FeedbackView("step-1")

    with patch.object(module, "get_data_layer", return_value=layer):
        await view.thumbs_up.callback(interaction)
        await view.thumbs_down.callback(interaction)

    assert layer.upsert_feedback.await_count == 1
    message.edit.assert_awaited_once()
    message.add_reaction.assert_awaited_once()


@pytest.mark.asyncio
async def test_feedback_view_survives_persistence_error_and_missing_message():
    module = _module()
    layer = SimpleNamespace(upsert_feedback=AsyncMock(side_effect=RuntimeError("db")))
    view = module.FeedbackView("step-1")

    with patch.object(module, "get_data_layer", return_value=layer):
        await view.thumbs_down.callback(SimpleNamespace(message=None))
        # Second click on the stopped view must not retry the upsert.
        await view.thumbs_up.callback(SimpleNamespace(message=None))

    assert layer.upsert_feedback.await_count == 1


@pytest.mark.asyncio
async def test_emitter_sends_inline_persisted_file_with_extension(tmp_path):
    module = _module()
    path = tmp_path / "a.bin"
    path.write_bytes(b"file")
    session = SimpleNamespace(files={"k": {"path": str(path)}})
    channel = SimpleNamespace(send=AsyncMock())
    emitter = module.DiscordEmitter(session, channel)

    await emitter.send_element(
        {
            "display": "inline",
            "chainlitKey": "k",
            "mime": "text/plain",
            "name": "report",
        }
    )

    sent = channel.send.await_args.kwargs["file"]
    assert sent.filename == "report.txt"


@pytest.mark.asyncio
async def test_emitter_uploads_successful_url_only():
    module = _module()
    channel = SimpleNamespace(send=AsyncMock())
    emitter = module.DiscordEmitter(SimpleNamespace(files={}), channel)

    class Client:
        def __init__(self, status):
            self.status = status

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url):
            return SimpleNamespace(
                status_code=self.status, content=b"PNG" if self.status == 200 else b""
            )

    clients = iter([Client(200), Client(404)])
    with (
        patch.object(module.httpx, "AsyncClient", lambda: next(clients)),
        patch.object(module.filetype, "guess_mime", return_value="image/png"),
    ):
        await emitter.send_element(
            {"display": "inline", "url": "https://example.invalid/a", "name": "a"}
        )
        await emitter.send_element(
            {"display": "inline", "url": "https://example.invalid/b", "name": "b"}
        )

    channel.send.assert_awaited_once()
    assert channel.send.await_args.kwargs["file"].filename == "a.png"


@pytest.mark.asyncio
async def test_emitter_skips_non_inline_and_missing_files():
    module = _module()
    channel = SimpleNamespace(send=AsyncMock())
    emitter = module.DiscordEmitter(SimpleNamespace(files={}), channel)
    await emitter.send_element({"display": "side", "url": "https://example.invalid/a"})
    await emitter.send_element({"display": "inline"})
    channel.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("step", "with_layer", "current_run", "expected_edit"),
    [
        ({"type": "assistant_message", "output": "hi"}, False, None, False),
        ({"type": "assistant_message", "output": "hi"}, True, None, False),
        (
            {"type": "assistant_message", "output": "hi"},
            True,
            SimpleNamespace(id="run-1"),
            True,
        ),
        ({"type": "assistant_message", "output": ""}, True, None, False),
        ({"type": "user_message", "output": "hi"}, True, None, False),
    ],
)
async def test_emitter_sends_assistant_output_with_optional_feedback(
    step, with_layer, current_run, expected_edit
):
    module = _module()
    posted = SimpleNamespace(edit=AsyncMock())
    channel = SimpleNamespace(send=AsyncMock(return_value=posted))
    emitter = module.DiscordEmitter(SimpleNamespace(files={}), channel)
    layer = object() if with_layer else None

    with (
        patch.object(module, "get_data_layer", return_value=layer),
        patch.object(module, "context", SimpleNamespace(current_run=current_run)),
    ):
        await emitter.send_step(step)

    if step["type"] != "assistant_message" or not step["output"]:
        channel.send.assert_not_awaited()
        return

    channel.send.assert_awaited_once_with("hi")
    assert posted.edit.await_count == int(expected_edit)
    if expected_edit:
        view = posted.edit.await_args.kwargs["view"]
        assert view.step_id == "run-1"


@pytest.mark.asyncio
async def test_init_discord_context_sets_session_values():
    module = _module()
    session, channel, message = SimpleNamespace(), SimpleNamespace(), SimpleNamespace()
    with patch.object(module.user_session, "set") as set_value:
        ctx = module.init_discord_context(session, channel, message)
    assert ctx.session is session
    assert ctx.emitter.channel is channel
    assert set_value.call_args_list[0].args == ("discord_message", message)
    assert set_value.call_args_list[1].args == ("discord_channel", channel)


@pytest.mark.asyncio
async def test_get_user_migrates_legacy_and_caches():
    module = _module()
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(module, "users_by_discord_id", {})
    discord_user = SimpleNamespace(id=123, name="Alice")
    legacy = User(identifier="discord_Alice", metadata={"id": "123", "old": True})
    persisted = PersistedUser(
        id="p1", identifier="discord:123", createdAt="now", metadata={}
    )
    layer = SimpleNamespace(
        get_user=AsyncMock(return_value=legacy),
        create_user=AsyncMock(return_value=persisted),
    )
    try:
        with patch.object(module, "get_data_layer", return_value=layer):
            assert await module.get_user(discord_user) is persisted
            assert await module.get_user(discord_user) is persisted
    finally:
        monkeypatch.undo()
    layer.get_user.assert_awaited_once_with("discord_Alice")
    assert layer.create_user.await_args.args[0].metadata["name"] == "Alice"


@pytest.mark.asyncio
async def test_get_user_creates_new_identity_and_survives_db_failure():
    module = _module()
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(module, "users_by_discord_id", {})
    discord_user = SimpleNamespace(id=456, name="Bob")
    layer = SimpleNamespace(
        get_user=AsyncMock(return_value=None),
        create_user=AsyncMock(side_effect=RuntimeError("db")),
    )
    try:
        with patch.object(module, "get_data_layer", return_value=layer):
            user = await module.get_user(discord_user)
    finally:
        monkeypatch.undo()
    assert user.identifier == "discord:456"


@pytest.mark.asyncio
async def test_download_files_builds_platform_attachments():
    module = _module()
    attachments = [
        SimpleNamespace(url="https://x/a", filename="a", content_type="text/plain"),
        SimpleNamespace(url="https://x/b", filename="b", content_type=None),
    ]
    with patch.object(
        module, "download_platform_files", AsyncMock(return_value=["element"])
    ) as download:
        assert await module.download_discord_files(SimpleNamespace(), attachments) == [
            "element"
        ]
    built = download.await_args.args[1]
    assert [item.mime for item in built] == ["text/plain", "application/octet-stream"]


def test_clean_content_strips_bot_mention_when_present():
    module = _module()
    message = SimpleNamespace(content=" <@123> hello ")
    with _discord_user(module, SimpleNamespace(id=123)):
        assert module.clean_content(message) == "hello"
    with _discord_user(module, None):
        assert module.clean_content(message) == " <@123> hello "


@pytest.mark.asyncio
async def test_process_message_guards_and_serializes():
    module = _module()
    guard = AsyncMock()
    locked = AsyncMock()
    with (
        patch.object(module, "guard_pending_approval", guard),
        patch.object(
            module, "queued_thread_execution", return_value=_async_context_manager()
        ),
        patch.object(module, "_process_discord_message_locked", locked),
    ):
        await module.process_discord_message(
            SimpleNamespace(), "thread", "name", SimpleNamespace()
        )
    guard.assert_awaited_once_with("thread")
    locked.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("bind", [True, False])
async def test_process_locked_runs_callbacks_and_sets_owner(bind):
    module = _module()
    user = PersistedUser(
        id="p1", identifier="discord:123", createdAt="now", metadata={}
    )
    session = SimpleNamespace(
        thread_id="thread", to_persistable=dict, delete=AsyncMock()
    )
    ctx = SimpleNamespace(session=session)
    channel = SimpleNamespace(typing=lambda: _async_context_manager())
    layer = SimpleNamespace(update_thread=AsyncMock(side_effect=RuntimeError("db")))
    callbacks = [AsyncMock(), AsyncMock(), AsyncMock()]
    message = SimpleNamespace(
        author=SimpleNamespace(id=123, name="Alice"),
        content="hi",
        attachments=[],
    )
    token = module.context_var.set(ctx)
    try:
        with (
            patch.object(module, "get_user", AsyncMock(return_value=user)),
            patch.object(module, "download_discord_files", AsyncMock(return_value=[])),
            patch.object(module, "init_discord_context", return_value=ctx),
            patch.object(module, "Message") as message_cls,
            patch.object(module, "get_data_layer", return_value=layer),
            patch.object(module.config.code, "on_chat_start", callbacks[0]),
            patch.object(module.config.code, "on_message", callbacks[1]),
            patch.object(module.config.code, "on_chat_end", callbacks[2]),
        ):
            message_cls.return_value.send = AsyncMock()
            await module._process_discord_message_locked(
                message, "thread", "name", channel, bind_thread_to_user=bind
            )
    finally:
        module.context_var.reset(token)

    for callback in callbacks:
        callback.assert_awaited_once()
    assert layer.update_thread.await_args.kwargs["user_id"] == ("p1" if bind else None)
    session.delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_on_ready_logs_client_user():
    module = _module()
    with _discord_user(module, SimpleNamespace(name="bot")):
        assert await module.on_ready() is None


@pytest.mark.asyncio
async def test_on_message_ignores_own_and_unmentioned_messages():
    module = _module()
    bot = SimpleNamespace(id=1, mentioned_in=lambda _: False)
    message = SimpleNamespace(
        author=bot,
        channel=SimpleNamespace(type=0),
        content="hi",
    )
    with (
        _discord_user(module, bot),
        patch.object(module, "process_discord_message", AsyncMock()) as process,
    ):
        await module.on_message(message)
        message.author = SimpleNamespace(id=2)
        await module.on_message(message)
    process.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("channel_kind", "expected_bind"),
    [
        ("thread", False),
        ("forum", False),
        ("dm", True),
        ("group", False),
        ("text", False),
    ],
)
async def test_on_message_routes_supported_channels(channel_kind, expected_bind):
    module = _module()
    bot = SimpleNamespace(id=1, mentioned_in=lambda _: True)

    class Dummy:
        pass

    classes = {
        "thread": "Thread",
        "forum": "ForumChannel",
        "dm": "DMChannel",
        "group": "GroupChannel",
        "text": "TextChannel",
    }
    monkeypatch = pytest.MonkeyPatch()
    dummy = type(f"Dummy{classes[channel_kind]}", (Dummy,), {})
    monkeypatch.setattr(module.discord, classes[channel_kind], dummy)
    channel = dummy()
    channel.id = 42
    channel.name = "channel"
    channel.type = 0
    channel.create_thread = AsyncMock(return_value=SimpleNamespace(name="created"))
    message = SimpleNamespace(
        author=SimpleNamespace(id=2),
        channel=channel,
        content="hello <@1>",
    )
    try:
        with (
            _discord_user(module, bot),
            patch.object(module, "clean_content", return_value="hello"),
            patch.object(module, "process_discord_message", AsyncMock()) as process,
        ):
            await module.on_message(message)
    finally:
        monkeypatch.undo()

    process.assert_awaited_once()
    assert process.await_args.kwargs["bind_thread_to_user"] is expected_bind
    if channel_kind == "text":
        channel.create_thread.assert_awaited_once_with(name="hello", message=message)


@pytest.mark.asyncio
async def test_on_message_ignores_unsupported_channel():
    module = _module()
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(module.discord, "Thread", type("DummyThread", (), {}))
    message = SimpleNamespace(
        author=SimpleNamespace(id=2),
        channel=SimpleNamespace(type=99),
        content="hi",
    )
    try:
        with (
            _discord_user(module, SimpleNamespace(id=1, mentioned_in=lambda _: True)),
            patch.object(module, "process_discord_message", AsyncMock()) as process,
        ):
            await module.on_message(message)
    finally:
        monkeypatch.undo()
    process.assert_not_awaited()


@pytest.mark.asyncio
async def test_emitter_update_step_forwards_assistant_steps_only():
    module = _module()
    emitter = module.DiscordEmitter(SimpleNamespace(files={}), SimpleNamespace())
    with patch.object(emitter, "send_step", AsyncMock()) as send_step:
        await emitter.update_step({"type": "assistant_message", "output": "hi"})
        send_step.assert_awaited_once()
        send_step.reset_mock()
        await emitter.update_step({"type": "user_message", "output": "hi"})
        send_step.assert_not_awaited()
