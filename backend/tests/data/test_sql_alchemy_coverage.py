import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import SQLAlchemyError

from chainlit.context import context_var

pytest_plugins = ["tests.data.test_prompt_sql_alchemy"]


@pytest.fixture(autouse=True)
def data_layer_context():
    token = context_var.set(SimpleNamespace(session=None))
    yield
    context_var.reset(token)


@pytest.fixture
def skill_data(user_id):
    return {
        "id": str(uuid.uuid4()),
        "title": "Review emails",
        "description": "Review an email before sending",
        "content": "Check the recipient and body",
        "userId": user_id,
        "isShared": False,
        "enabled": False,
        "createdAt": "2024-01-01T00:00:00Z",
        "updatedAt": "2024-01-01T00:00:00Z",
    }


async def test_prompt_versions_are_listed_and_read(data_layer, prompt_data):
    created = await data_layer.create_prompt(prompt_data)
    versions = await data_layer.list_prompt_versions(created["id"])
    assert len(versions) == 1

    fetched = await data_layer.get_prompt_version(created["id"], versions[0]["id"])
    assert fetched is not None
    assert fetched["content"] == prompt_data["content"]
    assert await data_layer.get_prompt_version(created["id"], "missing") is None


async def test_update_prompt_without_content_change_keeps_version(
    data_layer, prompt_data
):
    created = await data_layer.create_prompt(prompt_data)
    updated = await data_layer.update_prompt(
        {**created, "updatedAt": "2024-06-01T00:00:00Z"}
    )
    assert updated["version"] == 1
    assert len(await data_layer.list_prompt_versions(created["id"])) == 1


async def test_skill_crud_paths(data_layer, skill_data, user_id):
    created = await data_layer.create_skill(skill_data)
    assert created["id"] == skill_data["id"]

    skills = await data_layer.list_skills(user_id)
    assert [skill["id"] for skill in skills] == [skill_data["id"]]

    fetched = await data_layer.get_skill(skill_data["id"], user_id)
    assert fetched is not None
    assert fetched["title"] == skill_data["title"]
    assert await data_layer.get_skill("missing", user_id) is None

    updated = await data_layer.update_skill(
        {**fetched, "description": "Updated description"}
    )
    assert updated["title"] == skill_data["title"]

    deleted = await data_layer.delete_skill(skill_data["id"], user_id)
    assert deleted is True
    assert await data_layer.get_skill(skill_data["id"], user_id) is None


async def test_shared_skill_read_and_missing_source(data_layer, skill_data):
    created = await data_layer.create_skill({**skill_data, "isShared": True})
    shared = await data_layer.get_shared_skill(created["id"])
    assert shared is not None
    assert shared["isShared"] is True
    assert await data_layer.get_shared_skill("missing") is None


async def test_delete_step_and_delete_feedback_call_sql(data_layer, monkeypatch):
    execute = AsyncMock(return_value=1)
    monkeypatch.setattr(data_layer, "execute_sql", execute)

    await data_layer.delete_step("s1")
    assert execute.await_count == 3

    execute.reset_mock()
    assert await data_layer.delete_feedback("f1") is True
    execute.assert_awaited_once()


async def test_get_step_maps_row_to_dict(data_layer, monkeypatch):
    row = {
        "step_id": "s1",
        "step_name": "run",
        "step_type": "run",
        "step_threadid": "t1",
        "step_parentid": None,
        "step_streaming": False,
        "step_waitforanswer": False,
        "step_iserror": False,
        "step_metadata": "{}",
        "step_tags": "[]",
        "step_input": "{}",
        "step_output": "done",
        "step_createdat": "2026-01-01T00:00:00Z",
        "step_start": "2026-01-01T00:00:00Z",
        "step_end": "2026-01-01T00:00:01Z",
        "step_generation": None,
        "step_showinput": None,
        "step_language": None,
        "feedback_value": 1,
        "feedback_comment": "good",
        "feedback_id": "f1",
    }
    monkeypatch.setattr(data_layer, "execute_sql", AsyncMock(return_value=[row]))
    step = await data_layer.get_step("s1")
    assert step is not None
    assert step["id"] == "s1"
    assert step["output"] == "done"
    assert step["feedback"]["comment"] == "good"

    monkeypatch.setattr(data_layer, "execute_sql", AsyncMock(return_value=[]))
    assert await data_layer.get_step("missing") is None


def test_execute_sql_handles_quiet_and_raising_errors():
    from chainlit.data.sql_alchemy import SQLAlchemyDataLayer

    layer = SQLAlchemyDataLayer("sqlite+aiosqlite:///:memory:")
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock()
    session.begin = AsyncMock()
    session.rollback = AsyncMock()
    session.execute = AsyncMock(side_effect=SQLAlchemyError("db"))
    layer.async_session = MagicMock(return_value=session)

    assert asyncio.run(layer.execute_sql("SELECT 1", {}, quiet=True)) is None
    session.execute.side_effect = RuntimeError("boom")
    assert asyncio.run(layer.execute_sql("SELECT 1", {}, quiet=True)) is None
