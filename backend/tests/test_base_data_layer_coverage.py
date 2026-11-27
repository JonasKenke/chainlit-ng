from unittest.mock import AsyncMock, patch

import pytest

from chainlit.data.base import BaseDataLayer, _find_step, _normalize_metadata


async def _noop(self, *args, **kwargs):
    return None


_STUB_METHODS = {name: _noop for name in BaseDataLayer.__abstractmethods__}


def _stub(**overrides):
    attrs = dict(_STUB_METHODS)
    attrs.update({name: staticmethod(value) for name, value in overrides.items()})
    return type("StubDataLayer", (BaseDataLayer,), attrs)()


@pytest.mark.asyncio
async def test_optional_features_fail_closed_on_custom_layers():
    layer = _stub()
    methods = (
        ("list_thread_grants", ("t1",)),
        ("create_thread_grant", (object(),)),
        ("delete_thread_grant", ("t1", "u1")),
        ("get_feedback_thread_id", ("f1",)),
        ("delete_all_threads", ("u1",)),
        ("create_prompt", ({},)),
        ("list_prompts", ("u1",)),
        ("get_prompt", ("p1",)),
        ("update_prompt", ({},)),
        ("delete_prompt", ("p1", "u1")),
        ("list_prompt_versions", ("p1",)),
        ("get_prompt_version", ("p1", "v1")),
        ("list_prompt_updates", ("u1",)),
        ("ack_prompt_update", ("u1", "p1", 2)),
        ("create_skill", ({},)),
        ("list_skills", ("u1",)),
        ("get_skill", ("s1", "u1")),
        ("update_skill", ({},)),
        ("delete_skill", ("s1", "u1")),
        ("get_shared_skill", ("s1",)),
        ("list_skill_updates", ("u1",)),
        ("ack_skill_update", ("u1", "s1", 2)),
        ("create_scheduled_task", ({},)),
        ("list_scheduled_tasks", ("u1",)),
        ("get_scheduled_task", ("t1",)),
        ("update_scheduled_task", ({},)),
        ("delete_scheduled_task", ("t1", "u1")),
        ("request_scheduled_task_run", ("t1", "u1", "now")),
        ("claim_due_scheduled_tasks", ("now", "later", "worker", 1)),
        ("renew_scheduled_task_lease", ("t1", "lease", "later")),
        ("complete_scheduled_task_run", ("t1", "lease", object())),
    )
    for name, args in methods:
        with pytest.raises(NotImplementedError):
            await getattr(layer, name)(*args)


@pytest.mark.asyncio
async def test_get_thread_owner_handles_missing_and_invalid_authors():
    async def author(thread_id):
        return "owner"

    layer = _stub(get_thread_author=author)
    assert (await layer.get_thread_owner("t1")).identifier == "owner"

    async def empty(thread_id):
        return ""

    layer = _stub(get_thread_author=empty)
    assert await layer.get_thread_owner("t1") is None

    async def broken(thread_id):
        raise ValueError("missing")

    layer = _stub(get_thread_author=broken)
    assert await layer.get_thread_owner("t1") is None


@pytest.mark.asyncio
async def test_step_belongs_to_thread_fails_closed():
    async def broken(thread_id):
        raise RuntimeError("db")

    layer = _stub(get_thread=broken)
    assert await layer.step_belongs_to_thread("t1", "s1") is False

    layer = _stub()
    assert await layer.step_belongs_to_thread("t1", "s1") is False

    async def thread(thread_id):
        return {"id": "t1", "steps": [{"id": "s1"}]}

    layer = _stub(get_thread=thread)
    assert await layer.step_belongs_to_thread("t1", "s1") is True
    assert await layer.step_belongs_to_thread("t1", "missing") is False


@pytest.mark.asyncio
async def test_set_step_favorite_updates_serialized_metadata():
    step = {"id": "s1", "metadata": {"existing": True}}
    calls = []

    async def update_step(step):
        calls.append(step)

    layer = _stub(update_step=update_step)
    result = await layer.set_step_favorite(step, True)
    assert result["metadata"] == {"existing": True, "favorite": True}
    assert calls == [result]


@pytest.mark.asyncio
async def test_write_approval_rejects_missing_or_stale_steps():
    layer = _stub()
    record = {"id": "a1", "status": "pending", "revision": 1}

    assert (
        await layer.write_approval(
            thread_id="t1", step_id="s1", record=record, expected_revision=None
        )
        is False
    )

    async def thread_with_pending(thread_id):
        return {
            "steps": [
                {
                    "id": "s1",
                    "metadata": {
                        "approval": {"id": "a0", "status": "pending"},
                    },
                }
            ]
        }

    layer = _stub(get_thread=thread_with_pending)
    assert (
        await layer.write_approval(
            thread_id="t1", step_id="s1", record=record, expected_revision=None
        )
        is False
    )
    assert (
        await layer.write_approval(
            thread_id="t1", step_id="s1", record=record, expected_revision=2
        )
        is False
    )


@pytest.mark.asyncio
async def test_write_approval_verifies_durable_reread():
    stored = {
        "steps": [
            {
                "id": "s1",
                "metadata": {
                    "approval": {"id": "a1", "status": "pending", "revision": 1}
                },
            }
        ]
    }
    reads = []

    async def get_thread(thread_id):
        reads.append(stored)
        return reads[-1]

    async def update_step(step):
        stored["steps"][0]["metadata"]["approval"] = step["metadata"]["approval"]

    layer = _stub(get_thread=get_thread, update_step=update_step)
    record = {"id": "a1", "status": "pending", "revision": 1}
    assert (
        await layer.write_approval(
            thread_id="t1", step_id="s1", record=record, expected_revision=1
        )
        is True
    )

    async def failed_update(step):
        raise RuntimeError("db")

    layer = _stub(get_thread=get_thread, update_step=failed_update)
    assert (
        await layer.write_approval(
            thread_id="t1", step_id="s1", record=record, expected_revision=1
        )
        is False
    )


@pytest.mark.asyncio
async def test_write_approval_rejects_non_dict_stored_metadata():
    stored = {"steps": [{"id": "s1", "metadata": {"approval": "not-a-dict"}}]}

    async def get_thread(thread_id):
        return stored

    async def update_step(step):
        stored["steps"][0]["metadata"]["approval"] = step["metadata"]["approval"]

    layer = _stub(get_thread=get_thread, update_step=update_step)
    assert (
        await layer.write_approval(
            thread_id="t1",
            step_id="s1",
            record={"id": "a1", "status": "pending", "revision": 1},
            expected_revision=1,
        )
        is False
    )


def test_base_data_layer_helpers_normalize_and_find():
    assert _normalize_metadata('{"a": 1}') == {"a": 1}
    assert _normalize_metadata("invalid") == {}
    assert _normalize_metadata(["not", "dict"]) == {}
    assert _find_step(None, "s1") is None
    assert _find_step({"steps": "invalid"}, "s1") is None
    assert _find_step({"steps": [None, {"id": "s1"}]}, "s1") == {"id": "s1"}


@pytest.mark.asyncio
async def test_ensure_thread_not_deleted_checks_live_tombstones():
    layer = _stub()
    assert await layer._ensure_thread_not_deleted(None) is None

    with patch(
        "chainlit.approval.is_thread_deleted_across_workers",
        AsyncMock(return_value=True),
    ):
        with pytest.raises(Exception, match="deleted"):
            await layer._ensure_thread_not_deleted("t1")


@pytest.mark.asyncio
async def test_get_user_for_acl_delegates_to_get_user():
    async def get_user(identifier):
        return identifier

    layer = _stub(get_user=get_user)
    assert await layer.get_user_for_acl("u1") == "u1"


@pytest.mark.asyncio
async def test_write_approval_rejects_missing_or_mismatched_reread():
    record = {"id": "a1", "status": "pending", "revision": 1}

    async def run(second_thread):
        threads = [
            {"steps": [{"id": "s1", "metadata": {}}]},
            second_thread,
        ]

        async def get_thread(thread_id):
            return threads.pop(0)

        async def update_step(step):
            return None

        layer = _stub(get_thread=get_thread, update_step=update_step)
        return await layer.write_approval(
            thread_id="t1", step_id="s1", record=record, expected_revision=1
        )

    assert await run({"steps": []}) is False
    assert await run({"steps": [{"id": "s1", "metadata": {}}]}) is False
    assert (
        await run(
            {
                "steps": [
                    {
                        "id": "s1",
                        "metadata": {
                            "approval": {
                                "id": "other",
                                "status": "pending",
                                "revision": 1,
                            }
                        },
                    }
                ]
            }
        )
        is False
    )
