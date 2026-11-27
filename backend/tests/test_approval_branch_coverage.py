from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import BaseModel

import chainlit.approval as approval_module


@pytest.fixture(autouse=True)
def restore_approval_state():
    reservations = dict(approval_module._reservations)
    pending = dict(approval_module._pending_by_approval)
    yield
    approval_module._reservations.clear()
    approval_module._reservations.update(reservations)
    approval_module._pending_by_approval.clear()
    approval_module._pending_by_approval.update(pending)


@pytest.mark.asyncio
async def test_reserve_capacity_counts_pending_and_shared_store():
    approval_module._reservations["gen"] = (
        approval_module.MAX_PENDING_INTERACTIONS_PER_SESSION - 1
    )
    store = SimpleNamespace(
        shared=True,
        set=AsyncMock(),
        delete=AsyncMock(),
        exists=AsyncMock(return_value=False),
    )
    with (
        patch("chainlit.approval.get_state_store", return_value=store),
        patch(
            "chainlit.approval._reserve_shared_capacity", AsyncMock()
        ) as reserve_shared,
    ):
        await approval_module._reserve_capacity("gen", "a1", 30)
        reserve_shared.assert_awaited_once_with("gen", "a1", 30)

    approval_module._reservations["gen"] = (
        approval_module.MAX_PENDING_INTERACTIONS_PER_SESSION
    )
    with patch("chainlit.approval.get_state_store", return_value=store):
        with pytest.raises(approval_module.ApprovalLimitReached):
            await approval_module._reserve_capacity("gen", "a2", 30)


@pytest.mark.asyncio
async def test_clear_persisted_thread_deleted_uses_shared_store():
    shared = SimpleNamespace(shared=True, delete=AsyncMock())
    local = SimpleNamespace(shared=False, delete=AsyncMock())
    with patch("chainlit.approval.get_state_store", return_value=shared):
        await approval_module.clear_persisted_thread_deleted("t1")
    shared.delete.assert_awaited_once()
    with patch("chainlit.approval.get_state_store", return_value=local):
        await approval_module.clear_persisted_thread_deleted("t2")
    local.delete.assert_not_awaited()


def test_digest_key_uses_env_secret(monkeypatch):
    monkeypatch.delenv("CHAINLIT_AUTH_SECRET", raising=False)
    assert approval_module._digest_key() == approval_module._PROCESS_DIGEST_KEY
    monkeypatch.setenv("CHAINLIT_AUTH_SECRET", "long-enough-secret-for-tests")
    assert isinstance(approval_module._digest_key(), bytes)


class _Args(BaseModel):
    value: int


def test_validate_edited_rejects_invalid_arguments():
    with pytest.raises(approval_module.ApprovalInvalidArguments) as exc_info:
        approval_module._validate_edited({"value": "not-int"}, _Args)
    assert exc_info.value.field == "editedArguments.value"
    assert exc_info.value.error_type

    assert approval_module._validate_edited({"value": 3}, _Args) == {"value": 3}


def test_edit_fields_fails_closed_for_bad_schemas():
    assert approval_module._edit_fields(None) is None

    class Broken(BaseModel):
        @classmethod
        def model_json_schema(cls):
            raise RuntimeError("bad schema")

    class NoProperties(BaseModel):
        @classmethod
        def model_json_schema(cls):
            return {}

    assert approval_module._edit_fields(Broken) is None
    assert approval_module._edit_fields(NoProperties) is None
