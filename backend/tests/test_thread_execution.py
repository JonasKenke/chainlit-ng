import asyncio
from unittest.mock import AsyncMock

import pytest

from chainlit.approval import ApprovalPending
from chainlit.thread_execution import (
    ThreadBusy,
    ThreadExecutionLost,
    ThreadExecutionUnavailable,
    _queues,
    queued_thread_execution,
    thread_execution,
)


@pytest.mark.asyncio
async def test_thread_execution_is_shared_across_sessions(monkeypatch):
    monkeypatch.setattr("chainlit.thread_execution._LOCK_WAIT", 0)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def holder():
        async with thread_execution("thread-1"):
            entered.set()
            await release.wait()

    task = asyncio.create_task(holder())
    await asyncio.wait_for(entered.wait(), timeout=1)

    with pytest.raises(ThreadBusy):
        async with thread_execution("thread-1"):
            pass

    release.set()
    await task


@pytest.mark.asyncio
async def test_lost_thread_lease_cancels_the_callback(monkeypatch):
    class LostLease:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return False

        async def renew(self):
            return False

    class Store:
        shared = False

        def lock(self, *_args, **_kwargs):
            return LostLease()

    monkeypatch.setattr("chainlit.thread_execution.get_state_store", lambda: Store())
    monkeypatch.setattr("chainlit.thread_execution._RENEW_INTERVAL", 0.01)

    with pytest.raises(ThreadExecutionLost):
        async with thread_execution("thread-lost"):
            await asyncio.Future()


@pytest.mark.asyncio
async def test_pending_approval_is_checked_after_lock_acquisition(monkeypatch):
    guard = AsyncMock(side_effect=ApprovalPending("pending"))
    monkeypatch.setattr("chainlit.approval.guard_pending_approval", guard)

    with pytest.raises(ApprovalPending):
        async with thread_execution("thread-2"):
            pass

    guard.assert_awaited_once_with("thread-2")


@pytest.mark.asyncio
async def test_non_shared_store_without_renewal_uses_local_gate(monkeypatch):
    class PlainLock:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return False

    class Store:
        shared = False

        def lock(self, *_args, **_kwargs):
            return PlainLock()

    monkeypatch.setattr("chainlit.thread_execution.get_state_store", lambda: Store())

    async with thread_execution("local-thread"):
        pass
    async with thread_execution("local-thread"):
        pass


@pytest.mark.asyncio
async def test_shared_store_without_renewal_fails_closed(monkeypatch):
    class PlainLock:
        def __init__(self, shared):
            self.shared = shared

    class Store:
        shared = True

        def lock(self, *_args, **_kwargs):
            return PlainLock(self.shared)

    monkeypatch.setattr("chainlit.thread_execution.get_state_store", lambda: Store())

    with pytest.raises(ThreadExecutionUnavailable):
        async with thread_execution("shared-thread"):
            pass


@pytest.mark.asyncio
async def test_renewal_exception_cancels_the_callback(monkeypatch):
    class BrokenLease:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return False

        async def renew(self):
            raise RuntimeError("renewal failed")

    class Store:
        shared = False

        def lock(self, *_args, **_kwargs):
            return BrokenLease()

    monkeypatch.setattr("chainlit.thread_execution.get_state_store", lambda: Store())
    monkeypatch.setattr("chainlit.thread_execution._RENEW_INTERVAL", 0.01)

    with pytest.raises(ThreadExecutionLost):
        async with thread_execution("broken-thread"):
            await asyncio.Future()


@pytest.mark.asyncio
async def test_queued_thread_execution_waits_instead_of_dropping():
    order = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def first():
        async with queued_thread_execution("conversation-1"):
            order.append("first-in")
            entered.set()
            await release.wait()
            order.append("first-out")

    async def second():
        async with queued_thread_execution("conversation-1"):
            order.append("second-in")

    holder = asyncio.create_task(first())
    await asyncio.wait_for(entered.wait(), timeout=1)
    waiter = asyncio.create_task(second())
    await asyncio.sleep(0.05)
    assert order == ["first-in"]

    release.set()
    await asyncio.gather(holder, waiter)
    assert order == ["first-in", "first-out", "second-in"]


@pytest.mark.asyncio
async def test_queued_thread_execution_rejects_a_full_queue(monkeypatch):
    monkeypatch.setattr("chainlit.thread_execution._MAX_QUEUED_PER_THREAD", 1)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def holder():
        async with queued_thread_execution("conversation-full"):
            entered.set()
            await release.wait()

    task = asyncio.create_task(holder())
    await asyncio.wait_for(entered.wait(), timeout=1)
    with pytest.raises(ThreadBusy):
        async with queued_thread_execution("conversation-full"):
            pass

    release.set()
    await task
    loops = _queues.get(asyncio.get_running_loop(), {})
    assert "conversation-full" not in loops
