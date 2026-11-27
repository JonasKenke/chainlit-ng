import asyncio
import weakref
from contextlib import asynccontextmanager
from typing import AsyncIterator

from chainlit.state_store import LockNotAcquired, get_state_store

_LOCK_TTL = 30.0
_LOCK_WAIT = 1.0
_RENEW_INTERVAL = 10.0
_QUEUE_WAIT = 30.0
_MAX_QUEUED_PER_THREAD = 8
_local_locks: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[str, asyncio.Lock]
] = weakref.WeakKeyDictionary()


class _ThreadQueue:
    __slots__ = ("lock", "waiters")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.waiters = 0


_queues: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[str, _ThreadQueue]
] = weakref.WeakKeyDictionary()


class ThreadBusy(RuntimeError):
    """Another session is currently executing work for this thread."""


class ThreadExecutionLost(RuntimeError):
    """The worker lost ownership of a thread execution lease."""


class ThreadExecutionUnavailable(RuntimeError):
    """The configured state store cannot provide a renewable thread lease."""


@asynccontextmanager
async def thread_execution(
    thread_id: str, *, check_pending: bool = True
) -> AsyncIterator[None]:
    """Serialize callbacks across every session bound to one thread.

    Redis-backed stores use a renewable, token-owned lease. Process-local
    stores use their renewable lock when available and otherwise fall back to
    a process-wide asyncio lock. Pending approvals are checked only after the
    gate is acquired, closing check/use races between sessions.
    """
    if not thread_id:
        yield
        return

    from chainlit.approval import guard_pending_approval

    store = get_state_store()
    lock = store.lock(f"thread-execution:{thread_id}", ttl=_LOCK_TTL, wait=_LOCK_WAIT)
    renew = getattr(lock, "renew", None)
    if not callable(renew):
        if store.shared:
            raise ThreadExecutionUnavailable(
                "Shared state store locks must support lease renewal"
            )
        loop = asyncio.get_running_loop()
        local = _local_locks.setdefault(loop, {}).get(thread_id)
        if local is None:
            local = asyncio.Lock()
            _local_locks[loop][thread_id] = local
        async with local:
            if check_pending:
                await guard_pending_approval(thread_id)
            yield
        return

    try:
        await lock.__aenter__()
    except LockNotAcquired as exc:
        raise ThreadBusy(f"Thread {thread_id} is busy") from exc

    owner = asyncio.current_task()
    if owner is None:
        await lock.__aexit__(None, None, None)
        raise ThreadExecutionUnavailable("Thread execution requires an active task")
    lease_lost = asyncio.Event()

    async def heartbeat() -> None:
        while True:
            await asyncio.sleep(_RENEW_INTERVAL)
            try:
                renewed = await renew()
            except Exception:
                lease_lost.set()
                owner.cancel()
                return
            if not renewed:
                lease_lost.set()
                owner.cancel()
                return

    heartbeat_task = asyncio.create_task(heartbeat())
    try:
        if check_pending:
            await guard_pending_approval(thread_id)
        yield
    except asyncio.CancelledError:
        if lease_lost.is_set():
            raise ThreadExecutionLost(
                f"Thread {thread_id} execution lease was lost"
            ) from None
        raise
    finally:
        heartbeat_task.cancel()
        await asyncio.gather(heartbeat_task, return_exceptions=True)
        await lock.__aexit__(None, None, None)


@asynccontextmanager
async def queued_thread_execution(thread_id: str) -> AsyncIterator[None]:
    """Queue platform messages behind local work, then take the shared lease.

    Socket runs already queue per session. Platform adapters derive one thread
    per conversation, so two quick messages would otherwise hit the one-second
    lease wait and be dropped. The queue is bounded and process-local; the
    cross-worker lease still rejects concurrent workers.
    """
    if not thread_id:
        async with thread_execution(thread_id):
            yield
        return

    loop = asyncio.get_running_loop()
    queues = _queues.setdefault(loop, {})
    queue = queues.setdefault(thread_id, _ThreadQueue())
    if queue.waiters >= _MAX_QUEUED_PER_THREAD:
        raise ThreadBusy(f"Thread {thread_id} queue is full")
    queue.waiters += 1
    acquired = False
    try:
        try:
            await asyncio.wait_for(queue.lock.acquire(), timeout=_QUEUE_WAIT)
        except asyncio.TimeoutError:
            raise ThreadBusy(f"Thread {thread_id} is busy") from None
        acquired = True
        async with thread_execution(thread_id):
            yield
    finally:
        if acquired:
            queue.lock.release()
        queue.waiters -= 1
        if queue.waiters == 0 and not queue.lock.locked():
            current = _queues.get(loop)
            if current is not None and current.get(thread_id) is queue:
                current.pop(thread_id, None)
