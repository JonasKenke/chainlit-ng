import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from chainlit.config import config
from chainlit.message import Message
from chainlit.scheduler import ScheduledTaskWorker
from chainlit.types import ChatProfile
from chainlit.user import PersistedUser


@pytest.fixture
def task():
    return {
        "id": "task-1",
        "userId": "user-1",
        "userIdentifier": "one@example.com",
        "prompt": "hello",
        "chatProfile": None,
        "cron": "* * * * *",
        "timezone": "UTC",
        "enabled": True,
        "afterHooks": ["notify", "missing"],
        "nextRunAt": "2000-01-01T00:00:00Z",
        "manualRunRequestedAt": None,
        "lastRunAt": None,
        "lastStatus": None,
        "lastError": None,
        "lastThreadId": None,
        "leaseId": "worker:lease",
        "leaseUntil": "2099-01-01T00:00:00Z",
        "createdAt": "2000-01-01T00:00:00Z",
        "updatedAt": "2000-01-01T00:00:00Z",
    }


@pytest.mark.asyncio
async def test_run_executes_normal_callbacks_and_isolates_hook_failure(
    task, monkeypatch
):
    layer = AsyncMock()
    layer.get_user.return_value = PersistedUser(
        id="user-1", identifier="one@example.com", createdAt="now"
    )
    layer.renew_scheduled_task_lease.return_value = True
    layer.complete_scheduled_task_run.return_value = True
    start = AsyncMock()

    async def send_output(_message):
        await Message(content="answer").send()

    message = AsyncMock(side_effect=send_output)
    hook = AsyncMock(side_effect=RuntimeError("hook failed"))
    old = (
        config.code.on_chat_start,
        config.code.on_message,
        config.code.scheduled_task_after_hooks,
    )
    config.code.on_chat_start = start
    config.code.on_message = message
    config.code.scheduled_task_after_hooks = {
        "notify": {"name": "notify", "default": True, "callback": hook}
    }
    monkeypatch.setattr("chainlit.message.get_data_layer", lambda: None)
    try:
        await ScheduledTaskWorker(layer).run_task(task)
    finally:
        (
            config.code.on_chat_start,
            config.code.on_message,
            config.code.scheduled_task_after_hooks,
        ) = old

    start.assert_awaited_once()
    message.assert_awaited_once()
    hook.assert_awaited_once()
    layer.update_thread.assert_awaited_once()
    completion = layer.complete_scheduled_task_run.await_args.args[2]
    assert completion.status == "success_with_warnings"
    assert completion.lastThreadId
    assert hook.await_args.args[0].outputMessages == ["answer"]


@pytest.mark.asyncio
async def test_run_sends_the_prompt_before_on_message(task, monkeypatch):
    layer = AsyncMock()
    layer.get_user.return_value = PersistedUser(
        id="user-1", identifier="one@example.com", createdAt="now"
    )
    layer.renew_scheduled_task_lease.return_value = True
    layer.complete_scheduled_task_run.return_value = True
    prompt = Mock()
    prompt.send = AsyncMock()
    prompt_cls = Mock(return_value=prompt)
    observed = {}

    async def on_message(_message):
        observed["sends"] = prompt.send.await_count

    old = (
        config.code.on_chat_start,
        config.code.on_message,
        config.code.scheduled_task_after_hooks,
    )
    config.code.on_chat_start = None
    config.code.on_message = AsyncMock(side_effect=on_message)
    config.code.scheduled_task_after_hooks = {}
    monkeypatch.setattr("chainlit.scheduler.Message", prompt_cls)
    try:
        await ScheduledTaskWorker(layer).run_task(task)
    finally:
        (
            config.code.on_chat_start,
            config.code.on_message,
            config.code.scheduled_task_after_hooks,
        ) = old

    prompt_cls.assert_called_once()
    assert prompt_cls.call_args.kwargs["content"] == "hello"
    assert prompt_cls.call_args.kwargs["type"] == "user_message"
    prompt.send.assert_awaited_once()
    assert observed["sends"] == 1


@pytest.mark.asyncio
async def test_run_applies_saved_model_setting(task, monkeypatch):
    layer = AsyncMock()
    layer.get_user.return_value = PersistedUser(
        id="user-1", identifier="one@example.com", createdAt="now"
    )
    layer.complete_scheduled_task_run.return_value = True
    settings_update = AsyncMock()
    message = AsyncMock()
    old = (
        config.code.on_chat_start,
        config.code.on_message,
        config.code.on_settings_update,
    )
    config.code.on_chat_start = None
    config.code.on_message = message
    config.code.on_settings_update = settings_update
    monkeypatch.setattr("chainlit.message.get_data_layer", lambda: None)
    try:
        await ScheduledTaskWorker(layer).run_task(
            {**task, "model": "🔷 Gemini 3.5 Flash"}
        )
    finally:
        (
            config.code.on_chat_start,
            config.code.on_message,
            config.code.on_settings_update,
        ) = old

    settings_update.assert_awaited_once_with({"model": "🔷 Gemini 3.5 Flash"})


@pytest.mark.asyncio
async def test_removed_profile_fails_and_pauses(task):
    layer = AsyncMock()
    layer.get_user.return_value = PersistedUser(
        id="user-1", identifier="one@example.com", createdAt="now"
    )
    old_profiles = config.code.set_chat_profiles

    async def profiles(_user, _language):
        return [ChatProfile(name="current", markdown_description="current")]

    config.code.set_chat_profiles = profiles
    task = {**task, "chatProfile": "removed"}
    try:
        await ScheduledTaskWorker(layer).run_task(task)
    finally:
        config.code.set_chat_profiles = old_profiles

    completion = layer.complete_scheduled_task_run.await_args.args[2]
    assert completion.status == "failure"
    assert completion.enabled is False


@pytest.mark.asyncio
async def test_run_failure_still_completes_and_runs_hooks(task, monkeypatch):
    layer = AsyncMock()
    layer.get_user.return_value = PersistedUser(
        id="user-1", identifier="one@example.com", createdAt="now"
    )
    layer.complete_scheduled_task_run.return_value = True
    failure = AsyncMock(side_effect=RuntimeError("callback failed"))
    hook = AsyncMock()
    old = (
        config.code.on_chat_start,
        config.code.on_message,
        config.code.scheduled_task_after_hooks,
    )
    config.code.on_chat_start = None
    config.code.on_message = failure
    config.code.scheduled_task_after_hooks = {
        "notify": {"name": "notify", "default": True, "callback": hook}
    }
    monkeypatch.setattr("chainlit.message.get_data_layer", lambda: None)
    try:
        await ScheduledTaskWorker(layer).run_task(task)
    finally:
        (
            config.code.on_chat_start,
            config.code.on_message,
            config.code.scheduled_task_after_hooks,
        ) = old

    failure.assert_awaited_once()
    hook.assert_awaited_once()
    completion = layer.complete_scheduled_task_run.await_args.args[2]
    assert completion.status == "failure"
    assert completion.lastError == "Scheduled task execution failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "renewals",
    [
        [False],
        [RuntimeError("renewal failed")],
        [True, True, True, False],
    ],
)
async def test_lease_loss_stops_execution_before_hooks(task, monkeypatch, renewals):
    layer = AsyncMock()
    layer.get_user.return_value = PersistedUser(
        id="user-1", identifier="one@example.com", createdAt="now"
    )
    layer.renew_scheduled_task_lease.side_effect = renewals
    started = asyncio.Event()
    message = AsyncMock()
    hook = AsyncMock()

    async def slow_message(_message):
        started.set()
        await asyncio.sleep(2)

    message.side_effect = slow_message
    old = (
        config.code.on_chat_start,
        config.code.on_message,
        config.code.scheduled_task_after_hooks,
    )
    config.code.on_chat_start = None
    config.code.on_message = message
    config.code.scheduled_task_after_hooks = {
        "notify": {"name": "notify", "default": True, "callback": hook}
    }
    monkeypatch.setattr("chainlit.message.get_data_layer", lambda: None)
    worker = ScheduledTaskWorker(layer, lease_seconds=0.01)
    try:
        with pytest.raises(asyncio.CancelledError):
            await worker.run_task(task)
    finally:
        (
            config.code.on_chat_start,
            config.code.on_message,
            config.code.scheduled_task_after_hooks,
        ) = old

    assert started.is_set() is (len(renewals) > 3)
    hook.assert_not_awaited()
    # Cancellation is recorded best-effort under the claimed lease before
    # propagating; with a real lease-CAS layer a lost lease makes this a
    # no-op, but hooks still never run for a cancelled run.
    layer.complete_scheduled_task_run.assert_awaited_once()
    completion = layer.complete_scheduled_task_run.await_args.args[2]
    assert completion.status == "cancelled"
    assert completion.expectedCron == task["cron"]
    assert completion.expectedTimezone == task["timezone"]


@pytest.mark.asyncio
async def test_cancellation_during_run_records_cancelled_completion(task, monkeypatch):
    layer = AsyncMock()
    layer.get_user.return_value = PersistedUser(
        id="user-1", identifier="one@example.com", createdAt="now"
    )
    layer.renew_scheduled_task_lease.return_value = True
    recorded = {}

    async def complete(*args):
        await asyncio.sleep(0)
        recorded["completion"] = args[2]
        return True

    layer.complete_scheduled_task_run.side_effect = complete
    started = asyncio.Event()

    async def slow_message(_message):
        started.set()
        await asyncio.sleep(60)

    hook = AsyncMock()
    old = (
        config.code.on_chat_start,
        config.code.on_message,
        config.code.scheduled_task_after_hooks,
    )
    config.code.on_chat_start = None
    config.code.on_message = AsyncMock(side_effect=slow_message)
    config.code.scheduled_task_after_hooks = {
        "notify": {"name": "notify", "default": True, "callback": hook}
    }
    monkeypatch.setattr("chainlit.message.get_data_layer", lambda: None)
    run = asyncio.create_task(ScheduledTaskWorker(layer).run_task(task))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
    finally:
        (
            config.code.on_chat_start,
            config.code.on_message,
            config.code.scheduled_task_after_hooks,
        ) = old

    assert run.cancelled()
    hook.assert_not_awaited()
    layer.complete_scheduled_task_run.assert_awaited_once()
    completion = recorded["completion"]
    assert completion.status == "cancelled"
    assert completion.lastError == "Scheduled task execution was cancelled"
    # Scheduled (non-manual) run advances so the lapsed lease cannot re-claim it.
    assert completion.nextRunAt is not None
    assert completion.expectedCron == task["cron"]
    assert completion.expectedTimezone == task["timezone"]


@pytest.mark.asyncio
async def test_cancellation_is_not_masked_by_completion_failure(task, monkeypatch):
    layer = AsyncMock()
    layer.get_user.return_value = PersistedUser(
        id="user-1", identifier="one@example.com", createdAt="now"
    )
    layer.renew_scheduled_task_lease.return_value = True
    layer.complete_scheduled_task_run.side_effect = RuntimeError("db down")
    started = asyncio.Event()

    async def slow_message(_message):
        started.set()
        await asyncio.sleep(60)

    old = (config.code.on_chat_start, config.code.on_message)
    config.code.on_chat_start = None
    config.code.on_message = AsyncMock(side_effect=slow_message)
    monkeypatch.setattr("chainlit.message.get_data_layer", lambda: None)
    run = asyncio.create_task(ScheduledTaskWorker(layer).run_task(task))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
    finally:
        config.code.on_chat_start, config.code.on_message = old

    layer.complete_scheduled_task_run.assert_awaited_once()


@pytest.mark.asyncio
async def test_hook_with_inputs_receives_values_and_schema_defaults(task, monkeypatch):
    layer = AsyncMock()
    layer.get_user.return_value = PersistedUser(
        id="user-1", identifier="one@example.com", createdAt="now"
    )
    layer.renew_scheduled_task_lease.return_value = True
    layer.complete_scheduled_task_run.return_value = True
    received = {}

    async def send_output(_message):
        await Message(content="answer").send()

    async def hook(result, inputs):
        received["result"] = result
        received["inputs"] = inputs

    old = (
        config.code.on_chat_start,
        config.code.on_message,
        config.code.scheduled_task_after_hooks,
    )
    config.code.on_chat_start = AsyncMock()
    config.code.on_message = AsyncMock(side_effect=send_output)
    config.code.scheduled_task_after_hooks = {
        "alert": {
            "name": "alert",
            "default": True,
            "callback": hook,
            "inputs": [
                {
                    "name": "to",
                    "label": "To",
                    "type": "email",
                    "required": True,
                    "default": None,
                },
                {
                    "name": "retries",
                    "label": "Retries",
                    "type": "number",
                    "required": False,
                    "default": 3,
                },
            ],
        }
    }
    monkeypatch.setattr("chainlit.message.get_data_layer", lambda: None)
    alert_task = {
        **task,
        "afterHooks": ["alert"],
        "afterHookInputs": {"alert": {"to": "a@b.com"}},
    }
    try:
        await ScheduledTaskWorker(layer).run_task(alert_task)
    finally:
        (
            config.code.on_chat_start,
            config.code.on_message,
            config.code.scheduled_task_after_hooks,
        ) = old

    assert received["inputs"] == {"to": "a@b.com", "retries": 3}
    assert received["result"].outputMessages == ["answer"]


@pytest.mark.asyncio
async def test_legacy_hook_without_inputs_called_with_result_only(task, monkeypatch):
    layer = AsyncMock()
    layer.get_user.return_value = PersistedUser(
        id="user-1", identifier="one@example.com", createdAt="now"
    )
    layer.renew_scheduled_task_lease.return_value = True
    layer.complete_scheduled_task_run.return_value = True

    async def send_output(_message):
        await Message(content="answer").send()

    hook = AsyncMock()
    old = (
        config.code.on_chat_start,
        config.code.on_message,
        config.code.scheduled_task_after_hooks,
    )
    config.code.on_chat_start = AsyncMock()
    config.code.on_message = AsyncMock(side_effect=send_output)
    config.code.scheduled_task_after_hooks = {
        "notify": {"name": "notify", "default": True, "callback": hook}
    }
    monkeypatch.setattr("chainlit.message.get_data_layer", lambda: None)
    legacy_task = {**task, "afterHooks": ["notify"]}
    try:
        await ScheduledTaskWorker(layer).run_task(legacy_task)
    finally:
        (
            config.code.on_chat_start,
            config.code.on_message,
            config.code.scheduled_task_after_hooks,
        ) = old

    hook.assert_awaited_once()
    assert len(hook.await_args.args) == 1
    assert hook.await_args.args[0].outputMessages == ["answer"]


@pytest.mark.asyncio
async def test_hook_inputs_filter_stale_stored_keys(task, monkeypatch):
    layer = AsyncMock()
    layer.get_user.return_value = PersistedUser(
        id="user-1", identifier="one@example.com", createdAt="now"
    )
    layer.renew_scheduled_task_lease.return_value = True
    layer.complete_scheduled_task_run.return_value = True
    received = {}

    async def send_output(_message):
        await Message(content="answer").send()

    async def hook(result, inputs):
        received["inputs"] = inputs

    old = (
        config.code.on_chat_start,
        config.code.on_message,
        config.code.scheduled_task_after_hooks,
    )
    config.code.on_chat_start = AsyncMock()
    config.code.on_message = AsyncMock(side_effect=send_output)
    config.code.scheduled_task_after_hooks = {
        "alert": {
            "name": "alert",
            "default": True,
            "callback": hook,
            "inputs": [
                {
                    "name": "to",
                    "label": "To",
                    "type": "email",
                    "required": True,
                    "default": None,
                },
            ],
        }
    }
    monkeypatch.setattr("chainlit.message.get_data_layer", lambda: None)
    alert_task = {
        **task,
        "afterHooks": ["alert"],
        # "stale" predates the current schema (field renamed/removed later)
        "afterHookInputs": {"alert": {"to": "a@b.com", "stale": "gone"}},
    }
    try:
        await ScheduledTaskWorker(layer).run_task(alert_task)
    finally:
        (
            config.code.on_chat_start,
            config.code.on_message,
            config.code.scheduled_task_after_hooks,
        ) = old

    assert received["inputs"] == {"to": "a@b.com"}
