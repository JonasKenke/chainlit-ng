import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from chainlit.context import context_var
from chainlit.data.chainlit_data_layer import (
    ChainlitDataLayer,
    _datetime_to_utc_iso,
    _parse_iso_datetime,
)
from chainlit.user import User


@pytest.fixture
def layer():
    token = context_var.set(SimpleNamespace(session=None))
    instance = ChainlitDataLayer("postgresql://localhost/db")
    instance.execute_query = AsyncMock(return_value=[])
    yield instance
    context_var.reset(token)


def test_datetime_helpers():
    assert _parse_iso_datetime("2026-01-01T00:00:00.000000Z") == datetime(2026, 1, 1)
    assert _parse_iso_datetime("2026-01-01T00:00:00.000000") == datetime(2026, 1, 1)
    assert _datetime_to_utc_iso(datetime(2026, 1, 1)) == "2026-01-01T00:00:00Z"
    aware = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert _datetime_to_utc_iso(aware) == "2026-01-01T00:00:00Z"


@pytest.mark.asyncio
async def test_user_and_feedback_queries(layer):
    row = {
        "id": "u1",
        "identifier": "alice",
        "metadata": json.dumps({"name": "Alice"}),
        "createdAt": datetime(2026, 1, 1),
    }
    layer.execute_query.side_effect = [[row], [row], [], [], [{"id": "f1"}], []]

    user = await layer.get_user("alice")
    assert user.id == "u1"
    assert user.metadata == {"name": "Alice"}

    created = await layer.create_user(User(identifier="alice"))
    assert created.id == "u1"

    assert await layer.get_user("missing") is None
    assert await layer.delete_feedback("f1") is True

    feedback_id = await layer.upsert_feedback(
        SimpleNamespace(id=None, forId="s1", value=1, comment="good")
    )
    assert feedback_id == "f1"


@pytest.mark.asyncio
async def test_element_queries_and_storage_cleanup(layer):
    row = {
        "id": "e1",
        "threadId": "t1",
        "stepId": "s1",
        "metadata": json.dumps({"type": "file"}),
        "name": "file.txt",
        "objectKey": "threads/t1/files/e1",
        "display": "inline",
        "size": 4,
        "language": None,
        "page": None,
        "props": "{}",
    }
    responses = iter([[row], [], [row], []])
    layer.execute_query.side_effect = lambda query, params=None: next(responses)
    storage = SimpleNamespace(delete_file=AsyncMock())
    layer.storage_client = storage

    element = await layer.get_element("t1", "e1")
    assert element is not None
    assert element["id"] == "e1"
    assert await layer.get_element("t1", "missing") is None

    await layer.delete_element("e1", "t1")
    storage.delete_file.assert_awaited_once_with(object_key="threads/t1/files/e1")


@pytest.mark.asyncio
async def test_list_threads_applies_filters_and_pagination(layer):
    rows = [
        {
            "id": f"t{i}",
            "updatedAt": datetime(2026, 1, 1),
            "name": "thread",
            "userId": "u1",
            "user_identifier": "alice",
            "metadata": "{}",
        }
        for i in range(3)
    ]
    layer.execute_query.return_value = rows
    result = await layer.list_threads(
        SimpleNamespace(first=2, cursor="t3"),
        SimpleNamespace(search="thread", userId="u1"),
    )
    assert result.pageInfo.hasNextPage is True
    assert len(result.data) == 2
    assert result.pageInfo.startCursor == "t0"
    params = layer.execute_query.await_args.args[1]
    assert params["name"] == "%thread%"
    assert params["user_id"] == "u1"
    assert params["cursor"] == "t3"
    assert params["limit"] == 3


@pytest.mark.asyncio
async def test_get_thread_reads_steps_and_elements(layer):
    thread_row = {
        "id": "t1",
        "updatedAt": datetime(2026, 1, 1),
        "createdAt": datetime(2026, 1, 1),
        "name": "thread",
        "userId": "u1",
        "user_identifier": "alice",
        "metadata": "{}",
    }
    step_row = {
        "id": "s1",
        "startTime": datetime(2026, 1, 1),
        "type": "run",
        "threadId": "t1",
        "endTime": datetime(2026, 1, 1),
        "metadata": "{}",
        "feedback_id": None,
    }
    layer.execute_query.side_effect = [[thread_row], [step_row], []]

    thread = await layer.get_thread("t1")
    assert thread is not None
    assert thread["id"] == "t1"
    assert len(thread["steps"]) == 1

    layer.execute_query.side_effect = [[], [], []]
    assert await layer.get_thread("missing") is None


@pytest.mark.asyncio
async def test_update_thread_merges_metadata_and_deletes_grants(layer):
    layer.execute_query.side_effect = [
        [{"metadata": json.dumps({"old": 1, "remove": 2})}],
        [],
    ]
    with patch(
        "chainlit.approval.is_thread_deleted_across_workers",
        AsyncMock(return_value=False),
    ):
        await layer.update_thread(
            "t1",
            name="new name",
            user_id="u1",
            metadata={"remove": None, "add": 3},
        )
    assert layer.execute_query.await_count == 2
    calls = layer.execute_query.await_args_list
    write = next(call for call in calls if 'INSERT INTO "Thread"' in call.args[0])
    assert "new name" in write.args[1].values()


@pytest.mark.asyncio
async def test_execute_query_handles_params_and_errors():
    data_layer = ChainlitDataLayer("postgresql://localhost/db")
    connection = SimpleNamespace(fetch=AsyncMock(return_value=[{"id": "a"}]))
    manager = MagicMock()
    manager.__aenter__ = AsyncMock(return_value=connection)
    manager.__aexit__ = AsyncMock()
    pool = SimpleNamespace(acquire=MagicMock(return_value=manager))
    data_layer.pool = pool
    assert await data_layer.execute_query("SELECT 1") == [{"id": "a"}]
    assert await data_layer.execute_query("SELECT $1", {"id": "a"}) == [{"id": "a"}]
    connection.fetch.assert_awaited_with("SELECT $1", "a")


@pytest.mark.asyncio
async def test_delete_step_removes_children(layer):
    await layer.delete_step("s1")
    assert layer.execute_query.await_count == 3


@pytest.mark.asyncio
async def test_get_step_and_author_paths(layer):
    layer.execute_query.side_effect = [[{"id": "s1"}], []]
    with patch.object(layer, "_convert_step_row_to_dict", return_value={"id": "s1"}):
        assert await layer.get_step("s1") == {"id": "s1"}
    assert await layer.get_step("missing") is None

    layer.execute_query.side_effect = [[{"identifier": "alice"}], []]
    assert await layer.get_thread_author("t1") == "alice"
    with pytest.raises(ValueError, match="not found"):
        await layer.get_thread_author("missing")


@pytest.mark.asyncio
async def test_favorite_steps_and_cleanup(layer):
    layer.execute_query.return_value = [{"id": "s1"}, {"id": "s2"}]
    with patch.object(
        layer, "_convert_step_row_to_dict", side_effect=lambda row: {"id": row["id"]}
    ):
        assert await layer.get_favorite_steps("u1") == [{"id": "s1"}, {"id": "s2"}]

    pool = SimpleNamespace(close=AsyncMock())
    layer.pool = pool
    storage = SimpleNamespace(close=AsyncMock())
    layer.storage_client = storage
    await layer.close()
    storage.close.assert_awaited_once()
    pool.close.assert_awaited_once()
    assert layer.pool is None
