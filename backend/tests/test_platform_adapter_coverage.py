import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from botbuilder.schema import ActivityTypes, Attachment, ChannelAccount

from chainlit.user import PersistedUser, User


def _slack(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "secret")
    return importlib.import_module("chainlit.slack.app")


def _teams(monkeypatch):
    return importlib.import_module("chainlit.teams.app")


def _async_context_manager():
    manager = MagicMock()
    manager.__aenter__ = AsyncMock()
    manager.__aexit__ = AsyncMock()
    return manager


def _slack_client(module, client):
    return patch.object(module.slack_app, "_async_client", client)


@pytest.mark.asyncio
async def test_slack_emitter_uploads_inline_persisted_file(monkeypatch):
    module = _slack(monkeypatch)
    session = SimpleNamespace(files={"k": {"path": "/tmp/a.png"}})
    app = SimpleNamespace(client=SimpleNamespace(files_upload_v2=AsyncMock()))
    emitter = module.SlackEmitter(session, app, "C1", AsyncMock(), "123.4")

    await emitter.send_element(
        {"display": "inline", "chainlitKey": "k", "name": "a.png"}
    )

    app.client.files_upload_v2.assert_awaited_once_with(
        channel="C1", thread_ts="123.4", file="/tmp/a.png", title="a.png"
    )


@pytest.mark.asyncio
async def test_slack_emitter_uploads_successful_url_only(monkeypatch):
    module = _slack(monkeypatch)
    session = SimpleNamespace(files={})
    app = SimpleNamespace(client=SimpleNamespace(files_upload_v2=AsyncMock()))
    emitter = module.SlackEmitter(session, app, "C1", AsyncMock())

    class Client:
        def __init__(self, status):
            self.status = status

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url):
            return SimpleNamespace(
                status_code=self.status, content=b"bytes" if self.status == 200 else b""
            )

    clients = iter([Client(200), Client(404)])
    with patch.object(module.httpx, "AsyncClient", lambda: next(clients)):
        await emitter.send_element(
            {"display": "inline", "url": "https://example.invalid/a", "name": "a"}
        )
        await emitter.send_element(
            {"display": "inline", "url": "https://example.invalid/b", "name": "b"}
        )

    assert app.client.files_upload_v2.await_count == 1
    assert app.client.files_upload_v2.await_args.kwargs["file"] == b"bytes"


@pytest.mark.asyncio
async def test_slack_emitter_skips_non_inline_and_missing_files(monkeypatch):
    module = _slack(monkeypatch)
    app = SimpleNamespace(client=SimpleNamespace(files_upload_v2=AsyncMock()))
    emitter = module.SlackEmitter(SimpleNamespace(files={}), app, "C1", AsyncMock())

    await emitter.send_element({"display": "side", "url": "https://example.invalid/a"})
    await emitter.send_element({"display": "inline"})

    app.client.files_upload_v2.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("step", "with_layer", "expected_blocks"),
    [
        ({"type": "assistant_message", "output": "hi"}, False, 1),
        ({"type": "assistant_message", "output": "hi"}, True, 2),
        ({"type": "assistant_message", "output": ""}, True, 0),
        ({"type": "user_message", "output": "hi"}, True, 0),
    ],
)
async def test_slack_send_step_only_emits_assistant_output(
    monkeypatch, step, with_layer, expected_blocks
):
    module = _slack(monkeypatch)
    say = AsyncMock()
    emitter = module.SlackEmitter(SimpleNamespace(files={}), MagicMock(), "C1", say)
    layer = object() if with_layer else None

    with (
        patch.object(module, "get_data_layer", return_value=layer),
        patch.object(
            module, "context", SimpleNamespace(current_run=SimpleNamespace(id="run-1"))
        ),
    ):
        await emitter.send_step(step)

    if expected_blocks == 0:
        say.assert_not_awaited()
        return

    assert len(say.await_args.kwargs["blocks"]) == expected_blocks
    assert say.await_args.kwargs["text"] == "hi"
    if with_layer:
        values = [
            element["value"]
            for element in say.await_args.kwargs["blocks"][1]["elements"]
        ]
        assert values == ["run-1", "run-1"]


@pytest.mark.asyncio
async def test_slack_update_step_forwards_only_assistant_steps(monkeypatch):
    module = _slack(monkeypatch)
    emitter = module.SlackEmitter(
        SimpleNamespace(files={}), MagicMock(), "C1", AsyncMock()
    )

    with patch.object(emitter, "send_step", AsyncMock()) as send_step:
        await emitter.update_step({"type": "assistant_message", "output": "ok"})
        send_step.assert_awaited_once()
        send_step.reset_mock()
        await emitter.update_step({"type": "user_message", "output": "ok"})
        send_step.assert_not_awaited()


@pytest.mark.asyncio
async def test_slack_bot_user_id_is_cached_and_logs_failure(monkeypatch):
    module = _slack(monkeypatch)
    monkeypatch.setattr(module, "bot_user_id", None)
    client = SimpleNamespace(
        auth_test=AsyncMock(return_value={"ok": True, "user_id": "B1"})
    )

    with _slack_client(module, client):
        assert await module.get_bot_user_id() == "B1"
        assert await module.get_bot_user_id() == "B1"
    client.auth_test.assert_awaited_once()

    monkeypatch.setattr(module, "bot_user_id", None)
    client.auth_test.side_effect = RuntimeError("offline")
    with _slack_client(module, client):
        assert await module.get_bot_user_id() is None


@pytest.mark.asyncio
async def test_slack_get_user_creates_and_caches_persisted_user(monkeypatch):
    module = _slack(monkeypatch)
    monkeypatch.setattr(module, "users_by_slack_id", {})
    # Real persisted identifier is USER_PREFIX + email ("slack_...").
    persisted = PersistedUser(
        id="p1", identifier="slack_u@example.com", createdAt="now", metadata={}
    )
    client = SimpleNamespace(
        users_info=AsyncMock(
            return_value={
                "user": {"profile": {"email": "u@example.com", "real_name": "U"}}
            }
        )
    )
    data_layer = SimpleNamespace(create_user=AsyncMock(return_value=persisted))

    with (
        _slack_client(module, client),
        patch.object(module, "get_data_layer", return_value=data_layer),
    ):
        assert await module.get_user("U1") is persisted
        assert await module.get_user("U1") is persisted
    # Intentional: the profile is re-fetched on every call so an email
    # change rebinds the cache; DB creation still happens only once.
    assert client.users_info.await_count == 2
    data_layer.create_user.assert_awaited_once()


@pytest.mark.asyncio
async def test_slack_get_user_rebinds_on_email_change(monkeypatch):
    module = _slack(monkeypatch)
    monkeypatch.setattr(module, "users_by_slack_id", {})

    async def create_user(user):
        return PersistedUser(
            id=f"p-{user.identifier}",
            identifier=user.identifier,
            createdAt="now",
            metadata=user.metadata,
        )

    client = SimpleNamespace(
        users_info=AsyncMock(
            side_effect=[
                {"user": {"profile": {"email": "old@example.com"}}},
                {"user": {"profile": {"email": "new@example.com"}}},
            ]
        )
    )
    data_layer = SimpleNamespace(create_user=AsyncMock(side_effect=create_user))
    with (
        _slack_client(module, client),
        patch.object(module, "get_data_layer", return_value=data_layer),
    ):
        first = await module.get_user("U1")
        second = await module.get_user("U1")
    assert first.identifier == "slack_old@example.com"
    assert second.identifier == "slack_new@example.com"
    assert second.id != first.id
    assert data_layer.create_user.await_count == 2


@pytest.mark.asyncio
async def test_slack_identity_cache_is_bounded(monkeypatch):
    module = _slack(monkeypatch)
    monkeypatch.setattr(module, "users_by_slack_id", {})
    monkeypatch.setattr(module, "MAX_IDENTITY_CACHE_SIZE", 2)

    async def users_info(user):
        return {"user": {"profile": {"email": f"{user}@example.com"}}}

    client = SimpleNamespace(users_info=AsyncMock(side_effect=users_info))
    with (
        _slack_client(module, client),
        patch.object(module, "get_data_layer", return_value=None),
    ):
        for slack_id in ("U1", "U2", "U3"):
            await module.get_user(slack_id)
    assert len(module.users_by_slack_id) == 2
    assert set(module.users_by_slack_id) == {"U2", "U3"}


@pytest.mark.asyncio
async def test_slack_get_user_falls_back_to_bot_profile(monkeypatch):
    module = _slack(monkeypatch)
    monkeypatch.setattr(module, "users_by_slack_id", {})
    data_layer = SimpleNamespace(create_user=AsyncMock(side_effect=RuntimeError("db")))

    with (
        patch.object(
            module, "_get_bot_profile", AsyncMock(return_value={"real_name": "Bot"})
        ),
        patch.object(module, "get_data_layer", return_value=data_layer),
    ):
        user = await module.get_user("B1", is_bot=True)

    assert isinstance(user, User)
    assert user.metadata["real_name"] == "Bot"


@pytest.mark.asyncio
async def test_slack_bot_profile_uses_slack_name_or_fallback(monkeypatch):
    module = _slack(monkeypatch)
    client = SimpleNamespace(
        bots_info=AsyncMock(return_value={"bot": {"name": "Named"}})
    )
    with _slack_client(module, client):
        assert await module._get_bot_profile("B1") == {"real_name": "Named"}

    client.bots_info.side_effect = module.SlackApiError(
        response=SimpleNamespace(status_code=404), message="missing"
    )
    with _slack_client(module, client):
        assert await module._get_bot_profile("B2") == {"real_name": "B2"}


@pytest.mark.asyncio
async def test_slack_fetch_message_history_selects_channel_or_thread(monkeypatch):
    module = _slack(monkeypatch)
    client = SimpleNamespace(
        conversations_history=AsyncMock(
            return_value={"ok": True, "messages": [{"text": "channel"}]}
        ),
        conversations_replies=AsyncMock(
            return_value={"ok": False, "error": "not_in_channel"}
        ),
    )
    with _slack_client(module, client):
        assert await module.fetch_message_history("C1") == [{"text": "channel"}]
        with pytest.raises(Exception, match="not_in_channel"):
            await module.fetch_message_history("C1", "123.4")
    client.conversations_history.assert_awaited_once_with(channel="C1", limit=30)
    client.conversations_replies.assert_awaited_once_with(
        channel="C1", ts="123.4", limit=30
    )


@pytest.mark.asyncio
async def test_slack_download_files_passes_authorization_header(monkeypatch):
    module = _slack(monkeypatch)
    session = SimpleNamespace()
    with patch.object(
        module, "download_platform_files", AsyncMock(return_value=["element"])
    ) as download:
        result = await module.download_slack_files(
            session,
            [{"url_private": "https://example.invalid/f", "name": "f"}],
            "token",
        )

    assert result == ["element"]
    attachment = download.await_args.args[1][0]
    assert attachment.url == "https://example.invalid/f"
    assert download.await_args.kwargs["headers"] == {"Authorization": "Bearer token"}


@pytest.mark.asyncio
async def test_slack_reaction_is_added_only_when_feature_enabled(monkeypatch):
    module = _slack(monkeypatch)
    client = SimpleNamespace(reactions_add=AsyncMock())
    event = {"channel": "C1", "ts": "1"}
    with _slack_client(module, client):
        monkeypatch.setattr(
            module.config.features.slack, "reaction_on_message_received", False
        )
        await module.add_reaction_if_enabled(event)
        client.reactions_add.assert_not_awaited()

        monkeypatch.setattr(
            module.config.features.slack, "reaction_on_message_received", True
        )
        await module.add_reaction_if_enabled(event)
        client.reactions_add.assert_awaited_once_with(
            channel="C1", timestamp="1", name="eyes"
        )

        client.reactions_add.side_effect = RuntimeError("slack")
        await module.add_reaction_if_enabled(event)


@pytest.mark.asyncio
async def test_slack_process_message_guards_approval_and_serializes(monkeypatch):
    module = _slack(monkeypatch)
    guard = AsyncMock()
    locked = AsyncMock()
    with (
        patch.object(module, "guard_pending_approval", guard),
        patch.object(
            module, "queued_thread_execution", return_value=_async_context_manager()
        ),
        patch.object(module, "_process_slack_message_locked", locked),
    ):
        await module.process_slack_message({"ts": "1"}, AsyncMock(), "thread")

    guard.assert_awaited_once_with("thread")
    locked.assert_awaited_once()


@pytest.mark.asyncio
async def test_slack_process_locked_skips_events_without_user_or_bot(monkeypatch):
    module = _slack(monkeypatch)
    with patch.object(module, "get_user", AsyncMock()) as get_user:
        await module._process_slack_message_locked(
            {"channel": "C1", "ts": "1", "subtype": "message_changed"},
            AsyncMock(),
            "thread",
        )
    get_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_slack_process_locked_uses_bot_identity_and_runs_callbacks(monkeypatch):
    module = _slack(monkeypatch)
    user = PersistedUser(id="p1", identifier="bot", createdAt="now", metadata={})
    session = SimpleNamespace(
        thread_id="thread", to_persistable=dict, delete=AsyncMock()
    )
    layer = SimpleNamespace(update_thread=AsyncMock(side_effect=RuntimeError("db")))
    callbacks = [AsyncMock(), AsyncMock(), AsyncMock()]
    ctx = SimpleNamespace(session=session)
    token = module.context_var.set(ctx)
    try:
        with (
            patch.object(module, "add_reaction_if_enabled", AsyncMock()),
            patch.object(module, "get_user", AsyncMock(return_value=user)) as get_user,
            patch.object(module, "download_slack_files", AsyncMock(return_value=[])),
            patch.object(module, "init_slack_context", return_value=ctx),
            patch.object(module, "get_data_layer", return_value=layer),
            patch.object(module.config.code, "on_chat_start", callbacks[0]),
            patch.object(module.config.code, "on_message", callbacks[1]),
            patch.object(module.config.code, "on_chat_end", callbacks[2]),
        ):
            await module._process_slack_message_locked(
                {"bot_id": "B1", "channel": "C1", "text": "<@B1> hi", "ts": "1"},
                AsyncMock(),
                "thread",
                "name",
                bind_thread_to_user=True,
            )
    finally:
        module.context_var.reset(token)

    get_user.assert_awaited_once_with("B1", is_bot=True)
    for callback in callbacks:
        callback.assert_awaited_once()
    assert layer.update_thread.await_args.kwargs["user_id"] == "p1"
    session.delete.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event", "expected_processed"),
    [
        ({"user": "BOT", "item": {"channel": "C1", "ts": "1"}}, False),
        ({"user": "U1"}, False),
        (
            {"user": "U1", "item": {"ts": "1"}},
            False,
        ),
        (
            {
                "user": "U1",
                "item": {"channel": "C1", "ts": "1"},
            },
            False,
        ),
    ],
)
async def test_slack_reaction_added_skips_unauthorized_contexts(
    monkeypatch, event, expected_processed
):
    module = _slack(monkeypatch)
    client = SimpleNamespace(
        conversations_replies=AsyncMock(
            return_value={"ok": False, "error": "not_in_channel"}
        )
    )
    with (
        patch.object(module, "get_bot_user_id", AsyncMock(return_value="BOT")),
        _slack_client(module, client),
        patch.object(module, "get_user", AsyncMock()) as get_user,
    ):
        await module.handle_reaction_added(event)

    assert expected_processed is False
    get_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_slack_reaction_added_runs_callbacks_for_bot_message(monkeypatch):
    module = _slack(monkeypatch)
    event = {
        "user": "U1",
        "item": {"channel": "C1", "ts": "123.4"},
        "reaction": "eyes",
    }
    session = SimpleNamespace(delete=AsyncMock())
    client = SimpleNamespace(
        conversations_replies=AsyncMock(
            return_value={"ok": True, "messages": [{"user": "BOT"}]}
        ),
        chat_postMessage=AsyncMock(),
    )
    callbacks = [AsyncMock(), AsyncMock()]
    with (
        patch.object(module, "get_bot_user_id", AsyncMock(return_value="BOT")),
        _slack_client(module, client),
        patch.object(
            module, "get_user", AsyncMock(return_value=User(identifier="u"))
        ) as get_user,
        patch.object(
            module, "init_slack_context", return_value=SimpleNamespace(session=session)
        ),
        patch.object(module.config.code, "on_chat_start", callbacks[0]),
        patch.object(module.config.code, "on_slack_reaction_added", callbacks[1]),
    ):
        await module.handle_reaction_added(event)

    get_user.assert_awaited_once_with("U1")
    for callback in callbacks:
        callback.assert_awaited_once()
    session.delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_slack_reaction_added_ignores_other_users_messages(monkeypatch):
    module = _slack(monkeypatch)
    client = SimpleNamespace(
        conversations_replies=AsyncMock(
            return_value={"ok": True, "messages": [{"user": "OTHER"}]}
        )
    )
    with (
        patch.object(module, "get_bot_user_id", AsyncMock(return_value="BOT")),
        _slack_client(module, client),
        patch.object(module, "get_user", AsyncMock()) as get_user,
    ):
        await module.handle_reaction_added(
            {"user": "U1", "item": {"channel": "C1", "ts": "1"}}
        )
    get_user.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("thumb", "value", "emoji"),
    [("thumb_down", 0, ":thumbsdown:"), ("thumb_up", 1, ":thumbsup:")],
)
async def test_slack_feedback_actions_persist_and_update_message(
    monkeypatch, thumb, value, emoji
):
    module = _slack(monkeypatch)
    monkeypatch.setattr(module, "feedback_clickers", {})
    ack = AsyncMock()
    client = SimpleNamespace(chat_update=AsyncMock())
    data_layer = SimpleNamespace(upsert_feedback=AsyncMock())
    body = {
        "actions": [{"value": "step-1"}],
        "message": {
            "thread_ts": "123.4",
            "text": "original",
            "blocks": [{"type": "section"}, {"type": "actions"}],
        },
        "channel": {"id": "C1"},
        "container": {"message_ts": "123.5"},
    }
    with patch.object(module, "get_data_layer", return_value=data_layer):
        await getattr(module, thumb)(ack, SimpleNamespace(client=client), body)

    ack.assert_awaited_once()
    feedback = data_layer.upsert_feedback.await_args.args[0]
    assert feedback.forId == "step-1"
    assert feedback.value == value
    blocks = client.chat_update.await_args.kwargs["blocks"]
    assert blocks[0] == {"type": "section"}
    assert blocks[-1]["text"]["text"] == f"{emoji} Feedback received."


@pytest.mark.asyncio
async def test_slack_feedback_duplicate_click_by_same_user_rejected(monkeypatch):
    module = _slack(monkeypatch)
    monkeypatch.setattr(module, "feedback_clickers", {})
    client = SimpleNamespace(chat_update=AsyncMock())
    data_layer = SimpleNamespace(upsert_feedback=AsyncMock())

    def body(user_id):
        return {
            "actions": [{"value": "step-1"}],
            "user": {"id": user_id},
            "message": {
                "thread_ts": "123.4",
                "text": "original",
                "blocks": [{"type": "section"}, {"type": "actions"}],
            },
            "channel": {"id": "C1"},
            "container": {"message_ts": "123.5"},
        }

    context = SimpleNamespace(client=client)
    with patch.object(module, "get_data_layer", return_value=data_layer):
        await module.thumb_up(AsyncMock(), context, body("U1"))
        # Same user flipping to thumbdown on the same message is a replay.
        await module.thumb_down(AsyncMock(), context, body("U1"))
        assert data_layer.upsert_feedback.await_count == 1
        # A different user may still vote.
        await module.thumb_down(AsyncMock(), context, body("U2"))
    assert data_layer.upsert_feedback.await_count == 2


@pytest.mark.asyncio
async def test_teams_emitter_sends_inline_persisted_and_url_files(
    tmp_path, monkeypatch
):
    module = _teams(monkeypatch)
    path = tmp_path / "a.txt"
    path.write_bytes(b"hello")
    session = SimpleNamespace(files={"k": {"path": str(path)}})
    turn_context = SimpleNamespace(send_activity=AsyncMock())
    emitter = module.TeamsEmitter(session, turn_context)

    await emitter.send_element(
        {"display": "inline", "chainlitKey": "k", "name": "a", "mime": "text/plain"}
    )
    await emitter.send_element(
        {"display": "inline", "url": "https://example.invalid/a"}
    )
    await emitter.send_element({"display": "side", "url": "https://example.invalid/b"})
    await emitter.send_element({"display": "inline"})

    sent = [call.args[0] for call in turn_context.send_activity.await_args_list]
    assert len(sent) == 2
    assert sent[0].attachments[0].content_url.startswith("data:text/plain;base64,")
    assert sent[1].attachments[0].content_url == "https://example.invalid/a"


@pytest.mark.asyncio
async def test_teams_emitter_sends_assistant_output_with_feedback(monkeypatch):
    module = _teams(monkeypatch)
    turn_context = SimpleNamespace(send_activity=AsyncMock())
    emitter = module.TeamsEmitter(SimpleNamespace(files={}), turn_context)

    with (
        patch.object(module, "get_data_layer", return_value=object()),
        patch.object(
            module, "context", SimpleNamespace(current_run=SimpleNamespace(id="run-1"))
        ),
    ):
        await emitter.update_step({"type": "assistant_message", "output": "hi"})
        await emitter.update_step({"type": "assistant_message", "output": ""})
        await emitter.update_step({"type": "user_message", "output": "hi"})

    turn_context.send_activity.assert_awaited_once()
    reply = turn_context.send_activity.await_args.args[0]
    card = reply.attachments[0].content
    assert [button.title for button in card.buttons] == ["👍", "👎"]
    assert card.buttons[0].value == {"feedback": "like", "step_id": "run-1"}


@pytest.mark.asyncio
async def test_teams_get_user_migrates_legacy_identity_and_caches(monkeypatch):
    module = _teams(monkeypatch)
    monkeypatch.setattr(module, "users_by_teams_id", {})
    monkeypatch.setenv("TEAMS_APP_TENANT_ID", "tenant")
    account = ChannelAccount(id="T1", name="Alice")
    legacy = User(identifier="teams_Alice", metadata={"id": "T1", "old": True})
    persisted = PersistedUser(
        id="p1", identifier="teams:tenant:T1", createdAt="now", metadata={}
    )
    data_layer = SimpleNamespace(
        get_user=AsyncMock(return_value=legacy),
        create_user=AsyncMock(return_value=persisted),
    )
    with patch.object(module, "get_data_layer", return_value=data_layer):
        assert await module.get_user(account) is persisted
        assert await module.get_user(account) is persisted

    data_layer.get_user.assert_awaited_once_with("teams_Alice")
    assert data_layer.create_user.await_args.args[0].metadata["name"] == "Alice"


@pytest.mark.asyncio
async def test_teams_get_user_handles_persistence_failure(monkeypatch):
    module = _teams(monkeypatch)
    monkeypatch.delenv("TEAMS_APP_TENANT_ID", raising=False)
    monkeypatch.setattr(module, "users_by_teams_id", {})
    layer = SimpleNamespace(get_user=AsyncMock(side_effect=RuntimeError("db")))
    with patch.object(module, "get_data_layer", return_value=layer):
        user = await module.get_user(ChannelAccount(id="T2", name="Bob"))
    assert user.identifier == "teams:T2"


@pytest.mark.asyncio
async def test_teams_download_files_skips_non_dict_content(monkeypatch):
    module = _teams(monkeypatch)
    attachments = [
        Attachment(
            name="valid",
            content={"downloadUrl": "https://x/f", "contentType": "text/plain"},
        ),
        Attachment(name="invalid", content="not-a-dict"),
    ]
    with patch.object(
        module, "download_platform_files", AsyncMock(return_value=["element"])
    ) as download:
        assert await module.download_teams_files(SimpleNamespace(), attachments) == [
            "element"
        ]
    assert len(download.await_args.args[1]) == 1
    assert download.await_args.args[1][0].mime == "text/plain"


@pytest.mark.asyncio
async def test_teams_process_message_guards_and_serializes(monkeypatch):
    module = _teams(monkeypatch)
    turn_context = SimpleNamespace(
        activity=SimpleNamespace(conversation=SimpleNamespace(id="conv"))
    )
    guard = AsyncMock()
    locked = AsyncMock()
    with (
        patch.object(
            module,
            "datetime",
            SimpleNamespace(
                today=lambda: SimpleNamespace(strftime=lambda _: "2026-01-01")
            ),
        ),
        patch.object(module, "guard_pending_approval", guard),
        patch.object(
            module, "queued_thread_execution", return_value=_async_context_manager()
        ),
        patch.object(module, "_process_teams_message_locked", locked),
    ):
        await module.process_teams_message(turn_context, "name")
    guard.assert_awaited_once()
    locked.assert_awaited_once()


@pytest.mark.asyncio
async def test_teams_handle_message_records_feedback_and_removes_buttons(monkeypatch):
    module = _teams(monkeypatch)
    for text, value, emoji in (("like", 1, "👍"), ("dislike", 0, "👎")):
        turn_context = SimpleNamespace(
            activity=SimpleNamespace(
                type=ActivityTypes.message,
                text=text,
                value={"step_id": "step-1"},
                reply_to_id="reply-1",
                conversation=SimpleNamespace(id="conv-1"),
            ),
            update_activity=AsyncMock(),
            send_activity=AsyncMock(),
        )
        layer = SimpleNamespace(
            upsert_feedback=AsyncMock(),
            get_thread=AsyncMock(return_value={"steps": [{"id": "step-1"}]}),
        )
        with patch.object(module, "get_data_layer", return_value=layer):
            await module.handle_message(turn_context)
        feedback = layer.upsert_feedback.await_args.args[0]
        assert feedback.forId == "step-1"
        assert feedback.value == value
        assert feedback.threadId == module._teams_thread_id("conv-1")
        updated = turn_context.update_activity.await_args.args[0]
        assert updated.text == emoji
        assert updated.attachments == []


@pytest.mark.asyncio
async def test_teams_handle_message_rejects_forged_step_id(monkeypatch):
    module = _teams(monkeypatch)
    turn_context = SimpleNamespace(
        activity=SimpleNamespace(
            type=ActivityTypes.message,
            text="like",
            value={"step_id": "victim-step"},
            reply_to_id="reply-1",
            conversation=SimpleNamespace(id="attacker-conv"),
        ),
        update_activity=AsyncMock(),
        send_activity=AsyncMock(),
    )
    layer = SimpleNamespace(
        upsert_feedback=AsyncMock(),
        get_thread=AsyncMock(return_value={"steps": [{"id": "other-step"}]}),
    )
    with patch.object(module, "get_data_layer", return_value=layer):
        await module.handle_message(turn_context)
    layer.upsert_feedback.assert_not_awaited()
    turn_context.update_activity.assert_not_awaited()


@pytest.mark.asyncio
async def test_teams_handle_message_processes_regular_message(monkeypatch):
    module = _teams(monkeypatch)
    turn_context = SimpleNamespace(
        activity=SimpleNamespace(
            type=ActivityTypes.message,
            text="hello",
            from_property=ChannelAccount(id="T1", name="Alice"),
            recipient=ChannelAccount(id="BOT", name="Bot"),
            conversation=SimpleNamespace(id="conv"),
            attachments=[],
        ),
        send_activity=AsyncMock(),
    )
    process = AsyncMock()
    with patch.object(module, "process_teams_message", process):
        await module.handle_message(turn_context)
    turn_context.send_activity.assert_awaited_once()
    assert turn_context.send_activity.await_args.args[0].type == ActivityTypes.typing
    process.assert_awaited_once()
    assert "Alice Teams DM" in process.await_args.args[1]


@pytest.mark.asyncio
async def test_teams_on_turn_delegates_to_bot_and_handler(monkeypatch):
    module = _teams(monkeypatch)
    turn_context = SimpleNamespace()
    with patch.object(module, "handle_message", AsyncMock()) as handle:
        await module.on_turn(turn_context)
        await module.bot.on_turn(turn_context)
    assert handle.await_count == 2


@pytest.mark.asyncio
async def test_teams_emitter_appends_mime_extension_to_url_element(monkeypatch):
    module = _teams(monkeypatch)
    turn_context = SimpleNamespace(send_activity=AsyncMock())
    emitter = module.TeamsEmitter(SimpleNamespace(files={}), turn_context)

    await emitter.send_element(
        {
            "display": "inline",
            "url": "https://example.invalid/report",
            "mime": "text/plain",
            "name": "report",
        }
    )

    attachment = turn_context.send_activity.await_args.args[0].attachments[0]
    assert attachment.name == "report.txt"
    assert attachment.content_type == "text/plain"


@pytest.mark.asyncio
async def test_teams_send_step_ignores_non_assistant_directly(monkeypatch):
    module = _teams(monkeypatch)
    turn_context = SimpleNamespace(send_activity=AsyncMock())
    emitter = module.TeamsEmitter(SimpleNamespace(files={}), turn_context)

    await emitter.send_step({"type": "user_message", "output": "hi"})
    await emitter.send_step({"type": "assistant_message", "output": ""})

    turn_context.send_activity.assert_not_awaited()


@pytest.mark.asyncio
async def test_teams_init_context_exposes_turn_context(monkeypatch):
    module = _teams(monkeypatch)
    session = SimpleNamespace()
    turn_context = SimpleNamespace()
    with patch.object(module.user_session, "set") as set_value:
        ctx = module.init_teams_context(session, turn_context)

    assert ctx.session is session
    assert ctx.emitter.turn_context is turn_context
    set_value.assert_called_once_with("teams_turn_context", turn_context)


@pytest.mark.asyncio
async def test_teams_get_user_creates_new_identity_without_legacy(monkeypatch):
    module = _teams(monkeypatch)
    monkeypatch.delenv("TEAMS_APP_TENANT_ID", raising=False)
    monkeypatch.setattr(module, "users_by_teams_id", {})
    persisted = PersistedUser(
        id="p2", identifier="teams:T3", createdAt="now", metadata={}
    )
    layer = SimpleNamespace(
        get_user=AsyncMock(return_value=None),
        create_user=AsyncMock(return_value=persisted),
    )
    with patch.object(module, "get_data_layer", return_value=layer):
        assert await module.get_user(ChannelAccount(id="T3", name="Carol")) is persisted

    assert layer.create_user.await_args.args[0].identifier == "teams:T3"


@pytest.mark.asyncio
async def test_teams_process_locked_runs_callbacks_and_survives_db_error(monkeypatch):
    module = _teams(monkeypatch)
    user = PersistedUser(id="p1", identifier="teams:T1", createdAt="now", metadata={})
    session = SimpleNamespace(
        thread_id="thread", to_persistable=dict, delete=AsyncMock()
    )
    layer = SimpleNamespace(update_thread=AsyncMock(side_effect=RuntimeError("db")))
    callbacks = [AsyncMock(), AsyncMock(), AsyncMock()]
    turn_context = SimpleNamespace(
        activity=SimpleNamespace(
            conversation=SimpleNamespace(id="conv", conversation_type="personal"),
            text=" hi ",
            attachments=[],
            from_property=ChannelAccount(id="T1", name="Alice"),
        )
    )
    ctx = SimpleNamespace(session=session)
    token = module.context_var.set(ctx)
    try:
        with (
            patch.object(module, "get_user", AsyncMock(return_value=user)),
            patch.object(module, "download_teams_files", AsyncMock(return_value=[])),
            patch.object(module, "init_teams_context", return_value=ctx),
            patch.object(module, "Message") as message_cls,
            patch.object(module, "get_data_layer", return_value=layer),
            patch.object(module.config.code, "on_chat_start", callbacks[0]),
            patch.object(module.config.code, "on_message", callbacks[1]),
            patch.object(module.config.code, "on_chat_end", callbacks[2]),
        ):
            message_cls.return_value.send = AsyncMock()
            await module._process_teams_message_locked(turn_context, "thread", "name")
    finally:
        module.context_var.reset(token)

    for callback in callbacks:
        callback.assert_awaited_once()
    assert layer.update_thread.await_args.kwargs["user_id"] == "p1"
    session.delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_slack_app_home_opened_is_a_noop(monkeypatch):
    module = _slack(monkeypatch)
    assert await module.handle_app_home_opened({"user": "U1"}, AsyncMock()) is None


@pytest.mark.asyncio
async def test_slack_reaction_say_posts_to_original_thread(monkeypatch):
    module = _slack(monkeypatch)
    session = SimpleNamespace(delete=AsyncMock())
    ctx = SimpleNamespace(session=session)
    captured = {}
    client = SimpleNamespace(
        conversations_replies=AsyncMock(
            return_value={"ok": True, "messages": [{"user": "BOT"}]}
        ),
        chat_postMessage=AsyncMock(),
    )

    def init_context(*args, **kwargs):
        captured["say"] = kwargs["say"]
        return ctx

    with (
        patch.object(module, "get_bot_user_id", AsyncMock(return_value="BOT")),
        _slack_client(module, client),
        patch.object(module, "get_user", AsyncMock(return_value=User(identifier="u"))),
        patch.object(module, "init_slack_context", side_effect=init_context),
        patch.object(module.config.code, "on_chat_start", None),
        patch.object(module.config.code, "on_slack_reaction_added", None),
    ):
        await module.handle_reaction_added(
            {"user": "U1", "item": {"channel": "C1", "ts": "123.4"}}
        )
        await captured["say"]("hello", blocks=[])

    client.chat_postMessage.assert_awaited_once_with(
        channel="C1",
        text="hello",
        thread_ts="123.4",
        blocks=[],
    )
