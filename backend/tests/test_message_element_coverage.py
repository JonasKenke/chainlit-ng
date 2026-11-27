import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from chainlit.context import context_var
from chainlit.message import Message


@pytest.fixture
def env():
    emitter = SimpleNamespace(
        update_step=AsyncMock(), delete_step=AsyncMock(), send_step=AsyncMock()
    )
    token = context_var.set(
        SimpleNamespace(
            id="s1",
            session=SimpleNamespace(id="s1", thread_id="t1"),
            emitter=emitter,
        )
    )
    yield emitter
    context_var.reset(token)


def test_message_from_dict_normalizes_metadata(env):
    message = Message.from_dict(
        {
            "id": "m1",
            "createdAt": "2026-01-01T00:00:00Z",
            "output": "old",
            "metadata": '{"elementsPosition": "above"}',
        }
    )
    assert message.metadata == {"elementsPosition": "above"}

    broken = Message.from_dict(
        {
            "id": "m2",
            "createdAt": "2026-01-01T00:00:00Z",
            "output": "old",
            "metadata": "not json",
        }
    )
    assert broken.metadata == {}


@pytest.mark.asyncio
async def test_message_update_and_remove_persist_and_emit(env):
    layer = SimpleNamespace(update_step=MagicMock(), delete_step=MagicMock())
    with patch("chainlit.message.get_data_layer", return_value=layer):
        message = Message(id="m1", content="hi", type="assistant_message")
        assert await message.update() is True
        assert await message.remove() is True
    await asyncio.sleep(0)
    layer.update_step.assert_called_once()
    layer.delete_step.assert_called_once()
    env.update_step.assert_awaited_once()
    env.delete_step.assert_awaited_once()


@pytest.mark.asyncio
async def test_message_create_persists_new_message(env):
    layer = SimpleNamespace(create_step=AsyncMock())
    with patch("chainlit.message.get_data_layer", return_value=layer):
        message = Message(id="m3", content="hi", type="assistant_message")
        message.persisted = False
        step_dict = await message._create()
    assert step_dict["id"] == "m3"
    await asyncio.sleep(0.01)
    assert message.persisted is True


def test_plot_elements_validate_figure_types(env):
    pytest.importorskip("matplotlib")
    pytest.importorskip("plotly")

    from chainlit.element import Plotly, Pyplot

    with pytest.raises(TypeError, match=r"matplotlib\.figure\.Figure"):
        Pyplot(name="plot", figure=object())
    with pytest.raises(TypeError, match=r"plotly\.graph_objects\.Figure"):
        Plotly(name="plot", figure=object())
