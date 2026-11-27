import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from chainlit.context import context_var
from chainlit.step import Step, step


@pytest.fixture
def step_env():
    emitter = SimpleNamespace(
        send_step=AsyncMock(), update_step=AsyncMock(), delete_step=AsyncMock()
    )
    token = context_var.set(
        SimpleNamespace(session=SimpleNamespace(thread_id="t1"), emitter=emitter)
    )
    yield emitter
    context_var.reset(token)


@pytest.mark.asyncio
async def test_step_send_persists_and_emits(step_env):
    layer = SimpleNamespace(create_step=AsyncMock())
    with patch("chainlit.step.get_data_layer", return_value=layer):
        instance = Step(id="s1", type="run", name="run")
        result = await instance.send()
    assert result is instance
    await asyncio.sleep(0.01)
    layer.create_step.assert_awaited_once()
    step_env.send_step.assert_awaited_once()
    assert instance.persisted is True

    await instance.send()
    step_env.send_step.assert_awaited_once()


@pytest.mark.asyncio
async def test_step_update_and_remove_surface_persistence_errors(step_env):
    layer = SimpleNamespace(
        update_step=AsyncMock(side_effect=RuntimeError("db")),
        delete_step=AsyncMock(side_effect=RuntimeError("db")),
    )
    with patch("chainlit.step.get_data_layer", return_value=layer):
        instance = Step(id="s2", type="run", name="run")
        instance.fail_on_persist_error = True
        await instance.update()
        await instance.remove()

    step_env.update_step.assert_awaited_once()
    step_env.delete_step.assert_awaited_once()


@pytest.mark.asyncio
async def test_step_approval_managed_persistence_uses_lock(step_env):
    layer = SimpleNamespace(create_step=AsyncMock(), delete_step=AsyncMock())
    manager = MagicMock()
    manager.__aenter__ = AsyncMock()
    manager.__aexit__ = AsyncMock()
    with (
        patch("chainlit.step.get_data_layer", return_value=layer),
        patch("chainlit.approval.step_lock", return_value=manager),
        patch("chainlit.approval.is_thread_deleted", return_value=False),
    ):
        instance = Step(id="s3", type="run", name="run")
        instance._approval_managed = True
        await instance.send()
        await instance.remove()
    layer.create_step.assert_awaited_once()
    layer.delete_step.assert_awaited_once()


@pytest.mark.asyncio
async def test_step_decorator_wraps_sync_and_async_functions(step_env):
    @step(name="sync")
    def sync_tool(value):
        return value + 1

    @step(name="async")
    async def async_tool(value):
        return value + 2

    assert sync_tool(1) == 2
    assert await async_tool(1) == 3


@pytest.mark.asyncio
async def test_step_context_manager_sets_error_output(step_env):
    with pytest.raises(ValueError, match="boom"):
        with Step(type="run", name="run") as instance:
            raise ValueError("boom")
    assert instance.is_error is True
    assert instance.output == "boom"
