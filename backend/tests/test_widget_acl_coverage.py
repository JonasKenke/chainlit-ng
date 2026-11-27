from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from chainlit.config import config
from chainlit.context import context_var
from chainlit.data import acl
from chainlit.user import PersistedUser


@pytest.fixture
def env():
    token = context_var.set(SimpleNamespace(session=SimpleNamespace(thread_id="t1")))
    yield
    context_var.reset(token)


def test_date_picker_validates_modes_and_ranges(env):
    from chainlit.input_widget import DatePicker

    with pytest.raises(ValueError, match="single"):
        DatePicker(id="d", label="Date", mode="weekly")
    with pytest.raises(ValueError, match="must be a tuple"):
        DatePicker(id="d", label="Date", mode="range", initial="2026-01-01")
    with pytest.raises(ValueError, match="ISO format"):
        DatePicker(id="d", label="Date", initial="01/01/2026")
    with pytest.raises(ValueError, match="range is invalid"):
        DatePicker(
            id="d",
            label="Date",
            mode="range",
            initial=("2026-02-01", "2026-01-01"),
        )
    with pytest.raises(ValueError, match="within"):
        DatePicker(id="d", label="Date", initial="2025-01-01", min_date="2026-01-01")

    picker = DatePicker(
        id="d", label="Date", initial=date(2026, 1, 2), min_date="2026-01-01"
    )
    assert picker.to_dict()["initial"] == "2026-01-02"
    assert DatePicker._format_date("2026-01-01") == "2026-01-01"


def test_acl_owner_and_metadata_helpers():
    owner = SimpleNamespace(user_id="p1", identifier=None)
    user = PersistedUser(id="p1", identifier="alice", createdAt="now")
    assert acl._is_thread_owner(owner, user) is True
    assert (
        acl._is_thread_owner(SimpleNamespace(user_id=None, identifier="alice"), user)
        is True
    )
    assert acl._is_thread_owner(owner, None) is False

    assert acl._thread_metadata({"metadata": '{"favorite": true}'}) == {
        "favorite": True
    }
    assert acl._thread_metadata({"metadata": 42}) == {}


@pytest.mark.asyncio
async def test_is_thread_author_requires_data_layer_and_checks_ownership():
    with patch("chainlit.data.acl.get_data_layer", return_value=None):
        with pytest.raises(HTTPException) as exc_info:
            await acl.is_thread_author("alice", "t1")
    assert exc_info.value.status_code == 400

    layer = SimpleNamespace(get_thread_author=AsyncMock(return_value="alice"))
    with (
        patch.object(config.features, "thread_grants", False),
        patch("chainlit.data.acl.get_data_layer", return_value=layer),
    ):
        assert await acl.is_thread_author("alice", "t1") is True
        with pytest.raises(HTTPException):
            await acl.is_thread_author("bob", "t1")

    owner = SimpleNamespace(user_id="p1", identifier=None)
    layer = SimpleNamespace(
        get_thread_owner=AsyncMock(return_value=owner),
        get_user_for_acl=AsyncMock(
            return_value=PersistedUser(id="p1", identifier="alice", createdAt="now")
        ),
    )
    with (
        patch.object(config.features, "thread_grants", True),
        patch("chainlit.data.acl.get_data_layer", return_value=layer),
    ):
        assert await acl.is_thread_author("p1", "t1") is True
        denied = SimpleNamespace(
            get_thread_owner=AsyncMock(return_value=owner),
            get_user_for_acl=AsyncMock(return_value=None),
        )
        with patch("chainlit.data.acl.get_data_layer", return_value=denied):
            with pytest.raises(HTTPException):
                await acl.is_thread_author("p2", "t1")


def test_plot_elements_accept_real_figures(env):
    pytest.importorskip("matplotlib")
    pytest.importorskip("plotly")

    from matplotlib.figure import Figure
    from plotly import graph_objects as go

    from chainlit.element import Plotly, Pyplot

    pyplot = Pyplot(name="plot", figure=Figure())
    assert pyplot.content.startswith(b"\x89PNG")

    plotly_plot = Plotly(name="plot", figure=go.Figure())
    assert plotly_plot.content.startswith("{")
