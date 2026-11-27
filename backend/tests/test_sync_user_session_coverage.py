from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import chainlit.sync as sync_module
from chainlit.context import context_var
from chainlit.user_session import SessionAccessor, user_session, user_sessions


@pytest.fixture(autouse=True)
def clean_context_and_sessions():
    user_sessions.clear()
    token = context_var.set(
        SimpleNamespace(
            id="s1",
            session=SimpleNamespace(
                id="s1",
                user_env={"env": "test"},
                chat_settings={},
                user=None,
                chat_profile=None,
                client_type="webapp",
            ),
        )
    )
    yield
    context_var.reset(token)
    user_sessions.clear()


def test_run_sync_uses_sync_on_main_thread():
    async def coroutine():
        return "done"

    co = coroutine()
    with (
        patch.object(sync_module.threading, "current_thread", return_value="main"),
        patch.object(sync_module.threading, "main_thread", return_value="main"),
        patch.object(
            sync_module,
            "sync",
            side_effect=lambda wrapper: (wrapper.close(), "done")[1],
        ) as sync_call,
    ):
        assert sync_module.run_sync(co) == "done"
    co.close()
    sync_call.assert_called_once()


def test_run_sync_dispatches_to_event_loop_from_worker_thread():
    async def coroutine():
        return "done"

    co = coroutine()
    future = Future()
    future.set_result("done")
    loop = MagicMock()
    with (
        patch.object(sync_module.threading, "current_thread", return_value="worker"),
        patch.object(
            sync_module.asyncio,
            "run_coroutine_threadsafe",
            side_effect=lambda wrapper, loop: (wrapper.close(), future)[1],
        ) as dispatch,
    ):
        context = SimpleNamespace(loop=loop)
        token = context_var.set(context)
        try:
            assert sync_module.run_sync(co) == "done"
        finally:
            context_var.reset(token)
    co.close()
    dispatch.assert_called_once()
    assert dispatch.call_args.kwargs["loop"] is loop


def test_user_session_get_and_set():
    assert user_session.get("missing", "fallback") == "fallback"
    user_session.set("k", "value")
    assert user_session.get("k") == "value"
    assert user_sessions["s1"]["id"] == "s1"
    assert user_sessions["s1"]["env"] == {"env": "test"}


def test_user_session_ignores_missing_context():
    token = context_var.set(SimpleNamespace(session=None))
    try:
        assert user_session.get("k", "fallback") == "fallback"
        assert user_session.set("k", "value") is None
    finally:
        context_var.reset(token)


def test_session_accessor_get_set_reset_and_apply():
    accessor: SessionAccessor[int] = user_session.create_accessor(
        "count", 1, apply_fn=lambda value: value + 1
    )
    assert accessor.get() == 1
    accessor.set(4)
    assert accessor.get() == 4
    assert accessor.apply() == 5
    accessor.reset()
    assert accessor.get() == 1
