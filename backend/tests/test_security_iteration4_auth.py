import asyncio
import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

import chainlit.server as server
from chainlit.approval import ApprovalPending
from chainlit.session import WebsocketSession
from chainlit.types import DeleteThreadRequest
from chainlit.user import PersistedUser, User

context_module = importlib.import_module("chainlit.context")


class RacingUsers:
    def __init__(self):
        self.users = {}

    async def get_user(self, identifier):
        return self.users.get(identifier)

    async def create_user(self, user):
        await asyncio.sleep(0)
        persisted = self.users.get(user.identifier)
        if persisted is None:
            persisted = PersistedUser(
                id=f"id-{len(self.users)}",
                identifier=user.identifier,
                createdAt="2026-01-01T00:00:00Z",
                metadata=user.metadata,
            )
            self.users[user.identifier] = persisted
        return persisted


@pytest.mark.asyncio
async def test_concurrent_first_oauth_logins_do_not_merge_providers(monkeypatch):
    layer = RacingUsers()
    monkeypatch.setattr(server, "get_data_layer", lambda: layer)
    issued = []

    def record_jwt(user):
        issued.append(user)
        return f"token-{len(issued)}"

    monkeypatch.setattr(server, "create_jwt", record_jwt)
    monkeypatch.setattr(server, "set_auth_cookie", lambda *_args: None)

    google = User(identifier="shared@example.com", metadata={"provider": "google"})
    github = User(identifier="shared@example.com", metadata={"provider": "github"})

    await asyncio.gather(
        server._authenticate_user(Mock(), google),
        server._authenticate_user(Mock(), github),
    )

    assert {user.identifier for user in issued} == {
        "shared@example.com",
        "github:shared@example.com",
    }
    assert len(layer.users) == 2


@pytest.mark.asyncio
async def test_identity_persistence_failure_does_not_mint_a_jwt(monkeypatch):
    layer = Mock()
    layer.get_user = AsyncMock(return_value=None)
    layer.create_user = AsyncMock(side_effect=RuntimeError("database unavailable"))
    monkeypatch.setattr(server, "set_auth_cookie", lambda *_args: None)
    monkeypatch.setattr(server, "get_data_layer", lambda: layer)
    monkeypatch.setattr(server, "create_jwt", Mock(return_value="must-not-be-issued"))

    with pytest.raises(HTTPException) as caught:
        await server._authenticate_user(
            Mock(), User(identifier="alice", metadata={"provider": "google"})
        )

    assert caught.value.status_code == 503
    server.create_jwt.assert_not_called()


@pytest.mark.asyncio
async def test_mismatched_persisted_identity_does_not_mint_a_jwt(monkeypatch):
    layer = Mock()
    layer.get_user = AsyncMock(return_value=None)
    layer.create_user = AsyncMock(
        return_value=PersistedUser(
            id="other-id",
            identifier="other-principal",
            createdAt="2026-01-01T00:00:00Z",
        )
    )
    monkeypatch.setattr(server, "set_auth_cookie", lambda *_args: None)
    monkeypatch.setattr(server, "get_data_layer", lambda: layer)
    monkeypatch.setattr(server, "create_jwt", Mock(return_value="must-not-be-issued"))

    with pytest.raises(HTTPException) as caught:
        await server._authenticate_user(
            Mock(), User(identifier="alice", metadata={"provider": "google"})
        )

    assert caught.value.status_code == 503
    server.create_jwt.assert_not_called()


@pytest.mark.asyncio
async def test_data_layer_returning_none_still_mints_a_jwt(monkeypatch):
    layer = Mock()
    layer.get_user = AsyncMock(return_value=None)
    layer.create_user = AsyncMock(return_value=None)
    issued = []
    monkeypatch.setattr(server, "set_auth_cookie", lambda *_args: None)
    monkeypatch.setattr(server, "get_data_layer", lambda: layer)
    monkeypatch.setattr(server, "create_jwt", issued.append)

    response = await server._authenticate_user(
        Mock(), User(identifier="alice", metadata={"provider": "google"})
    )

    assert response.status_code == 200
    assert [user.identifier for user in issued] == ["alice"]


@pytest.mark.asyncio
async def test_delete_thread_invalidates_live_sessions(monkeypatch):
    thread_id = "11111111-1111-4111-8111-111111111111"
    layer = Mock()
    layer.delete_thread = AsyncMock()
    session = Mock(thread_id=thread_id)
    session.invalidate_thread = AsyncMock()
    monkeypatch.setattr(server, "get_data_layer", lambda: layer)
    monkeypatch.setattr(server, "is_thread_author", AsyncMock())
    monkeypatch.setattr(server, "supersede_thread_approvals", AsyncMock())
    monkeypatch.setattr(
        WebsocketSession,
        "sessions_for_thread",
        classmethod(lambda _cls, _id: [session]),
    )

    response = await server.delete_thread(
        Mock(), DeleteThreadRequest(threadId=thread_id), User(identifier="alice")
    )

    assert response.status_code == 200
    layer.delete_thread.assert_awaited_once_with(thread_id)
    session.invalidate_thread.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_thread_reports_lock_contention_as_conflict(monkeypatch):
    from chainlit.state_store import LockNotAcquired

    thread_id = "22222222-2222-4222-8222-222222222222"
    layer = Mock()
    layer.delete_thread = AsyncMock()

    class BusyLock:
        async def __aenter__(self):
            raise LockNotAcquired("busy")

        async def __aexit__(self, *_args):
            return False

    monkeypatch.setattr(server, "get_data_layer", lambda: layer)
    monkeypatch.setattr(server, "is_thread_author", AsyncMock())
    monkeypatch.setattr(server, "thread_metadata_lock", lambda _thread_id: BusyLock())

    with pytest.raises(HTTPException) as caught:
        await server.delete_thread(
            Mock(), DeleteThreadRequest(threadId=thread_id), User(identifier="alice")
        )

    assert caught.value.status_code == 409
    layer.delete_thread.assert_not_awaited()


@pytest.mark.asyncio
async def test_action_callback_is_refused_while_approval_is_pending(monkeypatch):
    callback = AsyncMock()
    user = User(identifier="alice")
    session = Mock(
        thread_id="thread-1",
        user=user,
        unavailable_chat_profile=None,
        has_first_interaction=True,
        thread_deleted=False,
    )
    session.get_config.return_value = SimpleNamespace(
        code=SimpleNamespace(action_callbacks={"danger": callback})
    )
    context = Mock()
    context.emitter = AsyncMock()
    monkeypatch.setattr(server, "_get_ws_session", lambda _id: session)
    monkeypatch.setattr(context_module, "init_ws_context", lambda _session: context)
    monkeypatch.setattr(
        "chainlit.approval.guard_pending_approval",
        AsyncMock(side_effect=ApprovalPending("pending")),
    )
    payload = SimpleNamespace(
        sessionId="session-1", action={"name": "danger", "payload": {}}
    )

    with pytest.raises(HTTPException) as caught:
        await server.call_action(payload, user)

    assert caught.value.status_code == 409
    callback.assert_not_awaited()
