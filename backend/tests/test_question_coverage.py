from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from chainlit.approval import ApprovalUnsupported, QuestionInvalid
from chainlit.question import (
    Question,
    QuestionOption,
    _normalize_answers,
    _normalize_default,
    _normalize_field_answer,
    _normalize_options,
    _normalize_prompt,
    _normalize_question_text,
    _normalized_question_spec,
    _question_answer_from_record,
    _validate_typed_text,
    _validated_question_payload,
    _validated_questions_payload,
    ask,
)
from chainlit.user import User


def _choice_spec(**overrides):
    spec = {
        "id": "q1",
        "type": "choice",
        "multiple": False,
        "options": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}],
        "allowFreeText": True,
        "required": True,
    }
    spec.update(overrides)
    return spec


@pytest.mark.parametrize("value", [None, 1, "", "x" * 2001, "bad\x00text"])
def test_normalize_question_text_rejects_invalid_values(value):
    with pytest.raises(QuestionInvalid):
        _normalize_question_text(value)


@pytest.mark.parametrize(
    ("spec", "answer"),
    [
        (_choice_spec(), {"questionId": "q1", "extra": 1}),
        (_choice_spec(multiple=True), {"questionId": "q1", "optionId": "a"}),
        (_choice_spec(multiple=True), {"questionId": "q1", "optionIds": "a"}),
        (
            _choice_spec(multiple=True),
            {"questionId": "q1", "optionIds": [1]},
        ),
        (
            _choice_spec(multiple=True),
            {"questionId": "q1", "optionIds": ["missing"]},
        ),
        (
            _choice_spec(multiple=True),
            {"questionId": "q1", "optionIds": ["a", "a"]},
        ),
        (
            _choice_spec(multiple=True, allowFreeText=False),
            {"questionId": "q1", "text": "other"},
        ),
        (_choice_spec(multiple=True), {"questionId": "q1"}),
        (
            _choice_spec(),
            {"questionId": "q1", "optionIds": ["a"]},
        ),
        (
            _choice_spec(),
            {"questionId": "q1", "optionId": "a", "text": "other"},
        ),
        (_choice_spec(), {"questionId": "q1"}),
        (_choice_spec(), {"questionId": "q1", "optionId": "missing"}),
        (
            _choice_spec(allowFreeText=False),
            {"questionId": "q1", "text": "other"},
        ),
    ],
)
def test_normalize_field_answer_rejects_invalid_answers(spec, answer):
    with pytest.raises(QuestionInvalid):
        _normalize_field_answer(spec, answer)


def test_normalize_field_answer_accepts_multi_and_typed_text():
    multi = _normalize_field_answer(
        _choice_spec(multiple=True),
        {"questionId": "q1", "optionIds": ["a", "b"], "text": "  other  "},
    )
    assert multi["optionIds"] == ["a", "b"]
    assert multi["labels"] == ["A", "B"]
    assert multi["text"] == "other"

    typed = _normalize_field_answer(
        {"id": "q1", "type": "number", "allowFreeText": True},
        {"questionId": "q1", "text": "1.5"},
    )
    assert typed["text"] == "1.5"


@pytest.mark.parametrize(
    "answers",
    [
        "a",
        b"a",
        [{"questionId": "q1"}, {"questionId": "q1"}],
        [{"questionId": "missing"}],
        ["not-an-object"],
        [{"questionId": "q1"}, {"questionId": "q2"}],
    ],
)
def test_normalize_answers_rejects_invalid_sequences(answers):
    specs = [
        {"id": "q1", "type": "text", "required": True},
        {"id": "q2", "type": "text", "required": True},
    ]
    with pytest.raises(QuestionInvalid):
        _normalize_answers(specs, answers)


def test_normalize_answers_handles_empty_and_optional_questions():
    optional = [{"id": "q1", "type": "text", "required": False}]
    assert _normalize_answers(optional, []) == {"answers": []}
    with pytest.raises(QuestionInvalid):
        _normalize_answers(
            [{"id": "q1", "type": "text", "required": True}],
            [],
        )


@pytest.mark.parametrize("value", [None, 1, "", "x" * 2001])
def test_normalize_prompt_rejects_invalid_values(value):
    with pytest.raises(QuestionInvalid):
        _normalize_prompt(value)


@pytest.mark.parametrize(
    "options",
    [
        "a",
        [f"o{i}" for i in range(9)],
        [1],
        [{"id": "bad id", "label": "A"}],
        [{"id": "a", "label": "A"}, {"id": "a", "label": "B"}],
        [{"id": "a", "label": "  "}],
        [{"id": "a", "label": "x" * 201}],
        [{"id": "a", "label": "A", "description": 1}],
        [{"id": "a", "label": "A", "description": "x" * 501}],
    ],
)
def test_normalize_options_rejects_invalid_options(options):
    with pytest.raises(QuestionInvalid):
        _normalize_options(options)


def test_normalize_options_accepts_dataclass_and_mapping():
    normalized = _normalize_options(
        [QuestionOption("a", " A ", " desc "), {"id": "b", "label": "B"}]
    )
    assert normalized == [
        {"id": "a", "label": "A", "description": "desc"},
        {"id": "b", "label": "B", "description": None},
    ]


@pytest.mark.parametrize(
    ("question_type", "text"),
    [
        ("email", "not-an-email"),
        ("date", "01-01-2026"),
        ("date", "2026-13-01"),
        ("number", "1e3"),
        ("number", "x" * 101),
        ("url", "https://example.invalid/a b"),
        ("url", "ftp://example.invalid"),
        ("url", "https://"),
        ("tel", "abc"),
        ("unknown", "x"),
    ],
)
def test_validate_typed_text_rejects_invalid_values(question_type, text):
    with pytest.raises(QuestionInvalid):
        _validate_typed_text(question_type, text)


@pytest.mark.parametrize(
    ("question_type", "text"),
    [
        ("text", "anything"),
        ("email", "user@example.com"),
        ("date", "2026-11-26"),
        ("number", "-1.25"),
        ("number", ".5"),
        ("url", "https://example.invalid/path"),
        ("tel", "+49 123 456"),
    ],
)
def test_validate_typed_text_accepts_valid_values(question_type, text):
    assert _validate_typed_text(question_type, text) is None


@pytest.mark.parametrize(
    ("spec", "value"),
    [
        (_choice_spec(multiple=True), 1),
        (_choice_spec(multiple=True), ["missing"]),
        (_choice_spec(multiple=True), ["a", "a"]),
        (_choice_spec(), 1),
        (_choice_spec(), "missing"),
        ({"type": "email"}, "not-an-email"),
    ],
)
def test_normalize_default_rejects_invalid_values(spec, value):
    with pytest.raises(QuestionInvalid):
        _normalize_default(spec, value)


def test_normalize_default_accepts_valid_values():
    assert _normalize_default(_choice_spec(multiple=True), "a") == ["a"]
    assert _normalize_default(_choice_spec(multiple=True), []) == []
    assert _normalize_default(_choice_spec(), "b") == "b"
    assert _normalize_default({"type": "email"}, "  ") is None
    assert _normalize_default({"type": "email"}, "a@example.com") == "a@example.com"


@pytest.mark.parametrize(
    "item",
    [
        {"prompt": "hi", "unknown": 1},
        1,
        {"prompt": "hi", "id": "bad id"},
        {"prompt": "hi", "multiple": "yes"},
        {"prompt": "hi", "allowFreeText": "yes"},
        {"prompt": "hi", "required": "yes"},
        {"prompt": "hi", "multiline": "yes"},
        {"prompt": "hi", "type": "choice"},
        {"prompt": "hi", "options": [{"id": "a", "label": "A"}], "type": "text"},
        {"prompt": "hi", "type": "unknown"},
        {"prompt": "hi", "placeholder": 1},
        {"prompt": "hi", "placeholder": "x" * 201},
    ],
)
def test_normalized_question_spec_rejects_invalid_specs(item):
    with pytest.raises(QuestionInvalid):
        _normalized_question_spec(item, 0)


def test_normalized_question_spec_accepts_dataclass_and_mapping():
    from_dataclass = _normalized_question_spec(
        Question(prompt="Pick", type="choice", options=[QuestionOption("a", "A")]), 0
    )
    assert from_dataclass["type"] == "choice"
    assert from_dataclass["default"] is None

    from_mapping = _normalized_question_spec(
        {"prompt": "Email", "type": "email", "placeholder": " you@example.com "}, 1
    )
    assert from_mapping["id"] == "q2"
    assert from_mapping["placeholder"] == "you@example.com"
    assert from_mapping["allowFreeText"] is True


def test_validated_question_payload_rejects_bad_allow_free_text():
    with pytest.raises(QuestionInvalid):
        _validated_question_payload("hi", (), "yes")
    with pytest.raises(QuestionInvalid):
        _validated_question_payload("hi", (), False)


@pytest.mark.parametrize("questions", ["q", b"q", [], [{"prompt": "a"}] * 11])
def test_validated_questions_payload_rejects_bad_sequences(questions):
    with pytest.raises(QuestionInvalid):
        _validated_questions_payload(questions)


def test_validated_questions_payload_rejects_duplicate_ids():
    with pytest.raises(QuestionInvalid):
        _validated_questions_payload(
            [
                {"prompt": "a", "id": "same"},
                {"prompt": "b", "id": "same"},
            ]
        )


def test_question_answer_from_record_skips_malformed_fields():
    record = {
        "id": "q1",
        "threadId": "t1",
        "stepId": "s1",
        "status": "answered",
        "answer": {
            "answers": [1, {"questionId": 2}, {"questionId": "q1"}],
            "optionId": "a",
            "label": "A",
            "text": "answer",
        },
        "decidedAt": "now",
    }
    answer = _question_answer_from_record(record, None, True)
    assert answer.answered is True
    assert answer.durable is True
    assert answer.as_tool_result()["text"] == "answer"


def test_question_answer_from_record_promotes_single_field_answer():
    record = {
        "id": "q1",
        "threadId": "t1",
        "stepId": "s1",
        "status": "answered",
        "answer": {
            "answers": [
                {
                    "questionId": "q1",
                    "optionId": "a",
                    "label": "A",
                    "text": "answer",
                    "optionIds": [1, "a"],
                    "labels": [2, "A"],
                }
            ]
        },
    }
    answer = _question_answer_from_record(record, None, False)
    assert answer.option_id is None
    assert answer.answers["q1"].option_ids == ("a",)
    result = answer.as_tool_result()
    assert result["answers"][0]["optionIds"] == ["a"]


@pytest.mark.asyncio
async def test_ask_rejects_conflicting_arguments_and_bad_timeout():
    with pytest.raises(QuestionInvalid):
        await ask("prompt", questions=[{"prompt": "other"}])
    with pytest.raises(QuestionInvalid):
        await ask(questions=[{"prompt": "other"}], options=[QuestionOption("a", "A")])
    with pytest.raises(QuestionInvalid):
        await ask(questions=[])

    step = type("Step", (), {"id": "s", "thread_id": "t"})()
    with patch(
        "chainlit.question._interaction_session",
        return_value=(type("User", (), {"identifier": "u"})(), 1),
    ):
        with pytest.raises(ValueError, match="timeout must be positive"):
            await ask("prompt", step=step, timeout=0)

    with patch(
        "chainlit.question.context",
        SimpleNamespace(current_step=None, emitter=None),
    ):
        with pytest.raises(ApprovalUnsupported):
            await ask("prompt")


@pytest.mark.asyncio
async def test_ask_publishes_and_returns_answer():
    from chainlit.question import _question_payload

    step = MagicMock()
    step.id = "s1"
    step.thread_id = "t1"
    step.metadata = {}
    step.flush_persistence = AsyncMock()
    record = {
        "id": "q1",
        "stepId": "s1",
        "threadId": "t1",
        "status": "answered",
        "prompt": "prompt",
        "options": [],
        "questions": [],
        "answer": {"optionId": "a", "label": "A", "text": None},
        "decidedAt": "now",
    }
    manager = MagicMock()
    manager.__aenter__ = AsyncMock()
    manager.__aexit__ = AsyncMock()

    with (
        patch(
            "chainlit.question._interaction_session",
            return_value=(User(identifier="u"), 1),
        ),
        patch("chainlit.question._store_managed_thread", AsyncMock()),
        patch("chainlit.question._reserve_capacity", AsyncMock()),
        patch("chainlit.question._write", AsyncMock(return_value=True)),
        patch(
            "chainlit.question._start_shared_pending",
            AsyncMock(return_value=(None, None)),
        ),
        patch("chainlit.question._emit", AsyncMock()),
        patch("chainlit.question._ask", AsyncMock(return_value=record)),
        patch("chainlit.question._stop_shared_pending", AsyncMock()),
        patch("chainlit.question._commit_reservation"),
        patch("chainlit.question._remember_managed_thread"),
        patch("chainlit.question.step_lock", return_value=manager),
        patch(
            "chainlit.question.context",
            SimpleNamespace(current_step=step, emitter=object()),
        ),
    ):
        answer = await ask("prompt")

    assert answer.option_id == "a"
    assert "approval" in step.metadata
    assert _question_payload(record)["status"] == "answered"


def test_normalize_field_answer_covers_remaining_branches():
    with pytest.raises(QuestionInvalid):
        _normalize_field_answer(
            _choice_spec(multiple=True), {"questionId": "q1", "optionIds": []}
        )
    assert _normalize_field_answer(
        _choice_spec(), {"questionId": "q1", "text": " free "}
    ) == {"questionId": "q1", "text": "free"}
    with pytest.raises(QuestionInvalid):
        _normalize_field_answer(
            {"id": "q1", "type": "text"}, {"questionId": "q1", "optionId": "a"}
        )


def test_normalize_answers_covers_required_and_length_branches():
    specs = [
        {"id": "q1", "type": "text", "required": True},
        {"id": "q2", "type": "text", "required": True},
    ]
    with pytest.raises(QuestionInvalid):
        _normalize_answers(
            specs,
            [{"questionId": "q1"}, {"questionId": "q2"}, {"questionId": "q1"}],
        )
    with pytest.raises(QuestionInvalid):
        _normalize_answers(specs, [{"questionId": "q1"}])


def test_normalized_question_spec_rejects_multiple_on_typed_field():
    with pytest.raises(QuestionInvalid):
        _normalized_question_spec({"prompt": "hi", "multiple": True, "type": "text"}, 0)


def test_question_answer_from_record_promotes_single_text_answer():
    record = {
        "id": "q1",
        "threadId": "t1",
        "stepId": "s1",
        "status": "answered",
        "answer": {"answers": [{"questionId": "q1", "text": "answer"}]},
    }
    answer = _question_answer_from_record(record, None, True)
    assert answer.text == "answer"
