import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from chainlit.user import PersistedUser

USER = PersistedUser(
    id="user-1", identifier="slack:u1", createdAt="2026-01-01T00:00:00Z"
)


@pytest.mark.asyncio
async def test_slack_generic_listener_processes_only_human_dms(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "secret")
    module = importlib.import_module("chainlit.slack.app")

    with patch.object(module, "process_slack_message", AsyncMock()) as process:
        await module.handle_message(
            {
                "user": "u1",
                "channel": "d1",
                "channel_type": "im",
                "text": "hi",
                "ts": "1",
            },
            AsyncMock(),
        )
        process.assert_awaited_once()
        assert process.await_args.kwargs["bind_thread_to_user"] is True

        process.reset_mock()
        await module.handle_message(
            {
                "user": "u1",
                "channel": "c1",
                "channel_type": "channel",
                "text": "hi",
                "ts": "2",
            },
            AsyncMock(),
        )
        process.assert_not_awaited()

        await module.handle_message(
            {
                "user": "u1",
                "channel": "g1",
                "channel_type": "group",
                "text": "hi",
                "ts": "3",
            },
            AsyncMock(),
        )
        process.assert_not_awaited()


@pytest.mark.asyncio
async def test_slack_generic_listener_ignores_bots_and_edits_but_accepts_dm_broadcasts(
    monkeypatch,
):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "secret")
    module = importlib.import_module("chainlit.slack.app")

    with patch.object(module, "process_slack_message", AsyncMock()) as process:
        for event in (
            {
                "bot_id": "b1",
                "channel": "d1",
                "channel_type": "im",
                "text": "bot",
                "ts": "1",
            },
            {
                "user": "u1",
                "channel": "d1",
                "channel_type": "im",
                "subtype": "message_changed",
                "text": "edited",
                "ts": "2",
            },
        ):
            await module.handle_message(event, AsyncMock())
        process.assert_not_awaited()

        await module.handle_message(
            {
                "user": "u1",
                "channel": "d1",
                "channel_type": "im",
                "subtype": "thread_broadcast",
                "text": "thread reply",
                "ts": "3",
            },
            AsyncMock(),
        )
        process.assert_awaited_once()
        assert process.await_args.kwargs["bind_thread_to_user"] is True

        process.reset_mock()
        await module.handle_message(
            {
                "user": "u1",
                "channel": "d1",
                "channel_type": "im",
                "subtype": "file_share",
                "files": [{"name": "a.txt"}],
                "text": "file",
                "ts": "4",
            },
            AsyncMock(),
        )
        process.assert_awaited_once()
        assert process.await_args.kwargs["bind_thread_to_user"] is True


@pytest.mark.asyncio
async def test_slack_app_mention_does_not_transfer_shared_thread_ownership(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "secret")
    module = importlib.import_module("chainlit.slack.app")

    with patch.object(module, "process_slack_message", AsyncMock()) as process:
        await module.handle_app_mentions(
            {
                "user": "u1",
                "channel": "c1",
                "channel_type": "channel",
                "text": "<@bot> hi",
                "ts": "1",
            },
            AsyncMock(),
        )

    assert process.await_args.kwargs.get("bind_thread_to_user", False) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("bind", "expected"), [(True, USER.id), (False, None)])
async def test_slack_shared_threads_preserve_existing_owner(
    monkeypatch, bind, expected
):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "secret")
    module = importlib.import_module("chainlit.slack.app")
    layer = Mock()
    layer.update_thread = AsyncMock()
    session = Mock()
    session.to_persistable.return_value = {}
    session.delete = AsyncMock()

    monkeypatch.setattr(module, "get_user", AsyncMock(return_value=USER))
    with (
        patch.object(module, "HTTPSession", return_value=session),
        patch.object(module, "Message") as message_cls,
        patch.object(module, "download_slack_files", AsyncMock(return_value=[])),
        patch.object(module, "add_reaction_if_enabled", AsyncMock()),
        patch.object(module, "get_data_layer", return_value=layer),
        patch.object(module.config.code, "on_chat_start", None),
        patch.object(module.config.code, "on_message", None),
        patch.object(module.config.code, "on_chat_end", None),
    ):
        message_cls.return_value.content = "hi"
        await module._process_slack_message_locked(
            {"user": "u1", "channel": "c1", "text": "hi"},
            AsyncMock(),
            "thread-1",
            bind_thread_to_user=bind,
        )

    assert layer.update_thread.await_args.kwargs["user_id"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("conversation_type", "expected"),
    [("personal", USER.id), ("groupChat", None), ("channel", None)],
)
async def test_teams_shared_conversations_preserve_existing_owner(
    conversation_type, expected
):
    module = importlib.import_module("chainlit.teams.app")
    layer = Mock()
    layer.update_thread = AsyncMock()
    session = Mock()
    session.to_persistable.return_value = {}
    session.delete = AsyncMock()
    turn_context = Mock()
    turn_context.activity.conversation.id = "conversation-1"
    turn_context.activity.conversation.conversation_type = conversation_type
    turn_context.activity.text = "hi"
    turn_context.activity.attachments = []

    with (
        patch.object(module, "HTTPSession", return_value=session),
        patch.object(module, "get_user", AsyncMock(return_value=USER)),
        patch.object(
            module, "init_teams_context", return_value=SimpleNamespace(session=session)
        ),
        patch.object(module, "download_teams_files", AsyncMock(return_value=[])),
        patch.object(module, "Message") as message_cls,
        patch.object(module, "get_data_layer", return_value=layer),
        patch.object(module.config.code, "on_chat_start", None),
        patch.object(module.config.code, "on_message", None),
        patch.object(module.config.code, "on_chat_end", None),
    ):
        message_cls.return_value.send = AsyncMock()
        await module._process_teams_message_locked(turn_context, "thread-1", "thread")

    assert layer.update_thread.await_args.kwargs["user_id"] == expected
