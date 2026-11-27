from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import BaseModel

from chainlit.approval import (
    APPROVAL_METADATA_KEY,
    ApprovalError,
    QuestionInvalid,
    _edit_fields,
    _field_kind,
    _metadata_dict,
    _set_persisted_approval,
    _unwrap_optional_schema,
    _validate_question_answer,
    orphan_thread_approvals,
)


def test_metadata_dict_parses_json_and_fails_closed():
    assert _metadata_dict('{"a": 1}') == {"a": 1}
    assert _metadata_dict("invalid") is None
    assert _metadata_dict({"a": 1}) == {"a": 1}
    assert _metadata_dict([1]) is None


def test_set_persisted_approval_replaces_existing_record():
    thread = {
        "steps": [
            {"id": "s1", "metadata": '{"old": true}'},
            {"id": "s2", "metadata": {}},
            None,
        ]
    }
    record = {"id": "a1", "status": "pending"}
    _set_persisted_approval(thread, "s1", record)
    assert thread["steps"][0]["metadata"] == {
        "old": True,
        APPROVAL_METADATA_KEY: record,
    }
    assert record not in thread["steps"][1]["metadata"].values()

    before = repr(thread)
    _set_persisted_approval(thread, "missing", record)
    assert repr(thread) == before


@pytest.mark.parametrize(
    ("prop", "expected"),
    [
        (
            {"anyOf": [{"type": "null"}, {"type": "string"}]},
            ({"type": "string"}, True),
        ),
        (
            {"oneOf": [{"type": "string"}, {"type": "integer"}]},
            ({"oneOf": [{"type": "string"}, {"type": "integer"}]}, False),
        ),
        ({"type": ["null", "integer"]}, ({"type": "integer"}, True)),
        ({"type": "string"}, ({"type": "string"}, False)),
    ],
)
def test_unwrap_optional_schema(prop, expected):
    assert _unwrap_optional_schema(prop) == expected


@pytest.mark.parametrize(
    ("name", "prop", "expected"),
    [
        ("choice", {"enum": ["a", "b"]}, ("enum", ["a", "b"])),
        ("note", {"type": "string", "format": "textarea"}, ("text", None)),
        ("message", {"type": "string"}, ("text", None)),
        ("title", {"type": "string"}, ("string", None)),
        ("count", {"type": "integer"}, ("integer", None)),
        ("ratio", {"type": "number"}, ("number", None)),
        ("flag", {"type": "boolean"}, ("boolean", None)),
        (
            "items",
            {"type": "array", "items": {"type": "string"}},
            ("string_list", None),
        ),
        (
            "items",
            {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}},
            ("string_list", ["a", "b"]),
        ),
        ("unknown", {"type": "object"}, None),
    ],
)
def test_field_kind_classification(name, prop, expected):
    assert _field_kind(name, prop) == expected


class _Schema(BaseModel):
    title: str
    count: int


def test_edit_fields_builds_and_fails_closed():
    assert _edit_fields(None) is None
    fields = _edit_fields(_Schema)
    assert [field["name"] for field in fields] == ["title", "count"]

    class Broken(BaseModel):
        @classmethod
        def model_json_schema(cls):
            raise RuntimeError("bad schema")

    assert _edit_fields(Broken) is None

    class NoProperties(BaseModel):
        @classmethod
        def model_json_schema(cls):
            return {"required": []}

    assert _edit_fields(NoProperties) is None


def _question_entry(payload):
    return SimpleNamespace(payload=payload)


def test_validate_question_answer_single_choice_and_free_text():
    entry = _question_entry(
        {
            "structured": False,
            "options": [{"id": "a", "label": "A"}],
            "allowFreeText": True,
        }
    )
    assert _validate_question_answer(entry, {"optionId": "a"}) == {
        "optionId": "a",
        "label": "A",
    }
    assert _validate_question_answer(entry, {"text": " other "}) == {"text": "other"}
    with pytest.raises(QuestionInvalid):
        _validate_question_answer(entry, {})
    with pytest.raises(QuestionInvalid):
        _validate_question_answer(entry, {"optionId": "missing"})
    with pytest.raises(QuestionInvalid):
        _validate_question_answer(
            _question_entry({**entry.payload, "allowFreeText": False}),
            {"text": "other"},
        )
    with pytest.raises(QuestionInvalid):
        _validate_question_answer(entry, None)


def test_validate_question_answer_structured_forms():
    spec = {"id": "q1", "type": "text"}
    entry = _question_entry(
        {"structured": True, "questions": [spec], "allowFreeText": True}
    )
    result = _validate_question_answer(entry, {"text": "hello"})
    assert result["answers"][0]["text"] == "hello"

    multi = _question_entry(
        {"structured": True, "questions": [spec, {"id": "q2", "type": "text"}]}
    )
    with pytest.raises(QuestionInvalid):
        _validate_question_answer(multi, {"text": "hello"})

    with pytest.raises(QuestionInvalid):
        _validate_question_answer(
            entry, {"answers": [{"questionId": "q1", "text": "hello"}], "extra": 1}
        )
    assert (
        _validate_question_answer(
            entry, {"answers": [{"questionId": "q1", "text": "hello"}]}
        )["answers"][0]["text"]
        == "hello"
    )


@pytest.mark.asyncio
async def test_orphan_thread_approvals_transitions_live_and_remote_records():
    thread = {"id": "thread-1", "steps": [{"id": "s1", "metadata": {}}]}
    local = SimpleNamespace(approval_id="a1", step_id="s1", session_generation="old")
    kept = SimpleNamespace(approval_id="a2", step_id="s1", session_generation="keep")
    remote = SimpleNamespace(approval_id="a3", step_id="s1", session_generation="old")
    transition = AsyncMock(
        side_effect=lambda approval_id, *args, **kwargs: {
            "id": approval_id,
            "status": "orphaned",
        }
    )
    with (
        patch(
            "chainlit.approval.pending_approvals_for_thread",
            return_value=[local, kept],
        ),
        patch("chainlit.approval.transition", transition),
        patch("chainlit.approval._shared_ids", AsyncMock(return_value=["a3", "a2"])),
        patch("chainlit.approval._load_pending_entry", AsyncMock(return_value=remote)),
    ):
        await orphan_thread_approvals(thread, keep_generation="keep")

    assert transition.await_count == 2
    assert {call.args[0] for call in transition.await_args_list} == {"a1", "a3"}
    assert thread["steps"][0]["metadata"][APPROVAL_METADATA_KEY]["id"] == "a3"


@pytest.mark.asyncio
async def test_orphan_thread_approvals_ignores_bad_threads_and_failures():
    await orphan_thread_approvals({"id": None})

    entry = SimpleNamespace(approval_id="a1", step_id="s1", session_generation="old")
    with (
        patch(
            "chainlit.approval.pending_approvals_for_thread",
            return_value=[entry],
        ),
        patch(
            "chainlit.approval.transition",
            AsyncMock(side_effect=ApprovalError("failed")),
        ),
        patch("chainlit.approval._shared_ids", AsyncMock(return_value=[])),
    ):
        assert await orphan_thread_approvals({"id": "t1"}) is None
