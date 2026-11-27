import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from chainlit.config import config
from chainlit.scheduler import ScheduledTaskWorker
from chainlit.types import ChatProfile


def _task(**overrides):
    task = {
        "id": "task-1",
        "userId": "user-1",
        "userIdentifier": "one@example.com",
        "prompt": "hello",
        "chatProfile": None,
        "cron": "* * * * *",
        "timezone": "UTC",
        "enabled": True,
        "afterHooks": [],
        "nextRunAt": "2000-01-01T00:00:00Z",
        "manualRunRequestedAt": None,
        "leaseId": "lease-1",
        "model": None,
    }
    task.update(overrides)
    return task


def _layer():
    layer = AsyncMock()
    layer.renew_scheduled_task_lease.return_value = True
    layer.claim_due_scheduled_tasks.return_value = []
    return layer


@pytest.mark.asyncio
async def test_heartbeat_renews_until_lease_is_lost():
    layer = _layer()
    layer.renew_scheduled_task_lease.side_effect = [True, False]
    worker = ScheduledTaskWorker(layer, lease_seconds=2)
    owner = asyncio.create_task(asyncio.sleep(10))
    lost = asyncio.Event()

    with patch("chainlit.scheduler.asyncio.sleep", AsyncMock()):
        await worker._heartbeat("task-1", "lease-1", lost, owner)

    assert lost.is_set()
    await asyncio.sleep(0)
    assert owner.cancelled()
    await asyncio.gather(owner, return_exceptions=True)


@pytest.mark.asyncio
async def test_heartbeat_cancels_owner_when_renewal_fails():
    layer = _layer()
    layer.renew_scheduled_task_lease.side_effect = RuntimeError("db")
    worker = ScheduledTaskWorker(layer)
    owner = asyncio.create_task(asyncio.sleep(10))
    lost = asyncio.Event()

    with patch("chainlit.scheduler.asyncio.sleep", AsyncMock()):
        await worker._heartbeat("task-1", "lease-1", lost, owner)

    assert lost.is_set()
    await asyncio.sleep(0)
    assert owner.cancelled()
    await asyncio.gather(owner, return_exceptions=True)


@pytest.mark.asyncio
async def test_poll_once_respects_concurrency_and_claims_due_tasks():
    layer = _layer()
    layer.claim_due_scheduled_tasks.return_value = [_task(id="a"), _task(id="b")]
    worker = ScheduledTaskWorker(layer, limit=5, concurrency=1)
    worker.active.add(asyncio.create_task(asyncio.Event().wait()))

    assert await worker.poll_once() == []

    worker.active.clear()
    with patch.object(worker, "run_task", AsyncMock()) as run_task:
        created = await worker.poll_once()
        await asyncio.gather(*created)

    assert run_task.await_count == 1
    kwargs = layer.claim_due_scheduled_tasks.await_args.kwargs
    assert kwargs["limit"] == 1
    assert kwargs["worker_id"] == worker.worker_id


@pytest.mark.asyncio
async def test_task_finished_handles_success_cancellation_and_exception():
    worker = ScheduledTaskWorker(_layer())
    cancelled = asyncio.create_task(asyncio.sleep(10))
    cancelled.cancel()
    await asyncio.gather(cancelled, return_exceptions=True)

    async def failing():
        raise RuntimeError("boom")

    failed = asyncio.create_task(failing())
    await asyncio.gather(failed, return_exceptions=True)
    done = asyncio.create_task(asyncio.sleep(0))
    await done

    for task in (cancelled, failed, done):
        worker._task_finished(task)


@pytest.mark.asyncio
async def test_run_task_skips_missing_lease_or_current_task():
    layer = _layer()
    worker = ScheduledTaskWorker(layer)
    await worker.run_task(_task(leaseId=None))

    with patch("chainlit.scheduler.asyncio.current_task", return_value=None):
        await worker.run_task(_task())

    layer.get_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_task_completes_failure_when_owner_is_missing():
    layer = _layer()
    layer.get_user.return_value = None
    worker = ScheduledTaskWorker(layer)
    await worker.run_task(_task())

    completion = layer.complete_scheduled_task_run.await_args.args[2]
    assert completion.status == "failure"


@pytest.mark.asyncio
async def test_run_task_pauses_when_chat_profile_is_unavailable():
    layer = _layer()
    layer.get_user.return_value = SimpleNamespace(
        id="user-1", identifier="one@example.com", metadata={}
    )
    worker = ScheduledTaskWorker(layer)
    with patch.object(config.code, "set_chat_profiles", AsyncMock(return_value=[])):
        await worker.run_task(_task(chatProfile="missing"))

    completion = layer.complete_scheduled_task_run.await_args.args[2]
    assert completion.enabled is False
    assert completion.status == "failure"


@pytest.mark.asyncio
async def test_run_task_uses_chat_profile_overrides():
    layer = _layer()
    layer.get_user.return_value = SimpleNamespace(
        id="user-1", identifier="one@example.com", metadata={}
    )
    profile = ChatProfile(
        name="p", markdown_description="", config_overrides={"features": {}}
    )
    worker = ScheduledTaskWorker(layer)
    with (
        patch.object(
            config.code,
            "set_chat_profiles",
            AsyncMock(return_value=[profile]),
        ),
        patch.object(type(config), "with_overrides") as with_overrides,
    ):
        with_overrides.return_value = SimpleNamespace(code=SimpleNamespace())
        await worker.run_task(_task(chatProfile="p"))

    with_overrides.assert_called_once_with({"features": {}})


@pytest.mark.asyncio
async def test_run_task_logs_failure_message_errors(monkeypatch):
    layer = _layer()
    layer.get_user.side_effect = RuntimeError("db")
    worker = ScheduledTaskWorker(layer)
    with patch(
        "chainlit.scheduler.ErrorMessage", side_effect=RuntimeError("no message")
    ):
        await worker.run_task(_task())
    completion = layer.complete_scheduled_task_run.await_args.args[2]
    assert completion.status == "failure"


@pytest.mark.asyncio
async def test_run_task_marks_invalid_recurrence_as_failure(monkeypatch):
    layer = _layer()
    layer.get_user.return_value = SimpleNamespace(
        id="user-1", identifier="one@example.com", metadata={}
    )
    worker = ScheduledTaskWorker(layer)
    await worker.run_task(_task(cron="not a cron", enabled=True))

    completion = layer.complete_scheduled_task_run.await_args.args[2]
    assert completion.status == "failure"
    assert "recurrence" in completion.lastError


@pytest.mark.asyncio
async def test_run_loop_stops_after_poll_failure():
    worker = ScheduledTaskWorker(_layer(), poll_interval=0)
    worker.stop_event.set()
    with patch.object(
        worker, "poll_once", AsyncMock(side_effect=RuntimeError("poll"))
    ) as poll:
        await worker.run()
    poll.assert_not_awaited()

    worker.stop_event.clear()

    async def stop_after_poll():
        worker.stop_event.set()

    with patch.object(
        worker, "poll_once", AsyncMock(side_effect=stop_after_poll)
    ) as poll:
        await worker.run()
    poll.assert_awaited_once()


@pytest.mark.asyncio
async def test_shutdown_cancels_pending_work():
    worker = ScheduledTaskWorker(_layer(), shutdown_timeout=0)
    pending = asyncio.create_task(asyncio.Event().wait())
    done = asyncio.create_task(asyncio.sleep(0))
    await done
    worker.active.update({pending, done})

    await worker.shutdown()

    assert worker.stop_event.is_set()
    assert pending.cancelled()
    await asyncio.gather(pending, return_exceptions=True)
