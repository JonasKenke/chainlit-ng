from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import BaseModel

import chainlit.langchain.callbacks as lc
from chainlit.context import context_var as real_context_var


def test_final_stream_helper_tracks_prefix_tokens():
    helper = lc.FinalStreamHelper()
    assert helper.answer_prefix_tokens == lc.DEFAULT_ANSWER_PREFIX_TOKENS
    assert helper.last_tokens == [""] * len(lc.DEFAULT_ANSWER_PREFIX_TOKENS)
    assert helper._check_if_answer_reached() is False

    for token in lc.DEFAULT_ANSWER_PREFIX_TOKENS:
        helper._append_to_last_tokens(f" {token} ")
    assert helper._check_if_answer_reached() is True

    helper = lc.FinalStreamHelper([" A ", "B"], strip_tokens=False)
    assert helper.answer_prefix_tokens_stripped == [" A ", "B"]
    helper._append_to_last_tokens("A")
    assert helper.last_tokens_stripped[-1] == "A"


class _Payload(BaseModel):
    value: int


def test_generation_helper_serializes_values():
    helper = lc.GenerationHelper()
    opaque = object()
    assert helper.ensure_values_serializable(
        {"a": [1, (2, 3), {4}, _Payload(value=5)], "b": opaque}
    ) == {"a": [1, [2, 3], [4], {"value": 5}], "b": str(opaque)}
    assert helper.ensure_values_serializable("text") == "text"
    assert helper.ensure_values_serializable(None) is None


@pytest.mark.parametrize(
    ("role", "expected"),
    [
        ("Human", "user"),
        ("system", "system"),
        ("function", "function"),
        ("tool", "tool"),
        ("ai", "assistant"),
    ],
)
def test_convert_message_role(role, expected):
    helper = lc.GenerationHelper()
    assert helper._convert_message_role(role) == expected


def test_convert_message_dict_handles_names_calls_and_parts():
    helper = lc.GenerationHelper()
    human = helper._convert_message_dict(
        {
            "id": ["langchain", "schema", "messages", "HumanMessage"],
            "kwargs": {"content": "hello", "name": "Alice"},
        }
    )
    assert human == {"role": "user", "content": "hello", "name": "Alice"}

    function_call = {"name": "f", "arguments": "{}"}
    called = helper._convert_message_dict(
        {
            "id": ["langchain", "schema", "messages", "AIMessage"],
            "kwargs": {"additional_kwargs": {"function_call": function_call}},
        }
    )
    assert called["function_call"] == function_call

    parts = helper._convert_message_dict(
        {
            "id": ["langchain", "schema", "messages", "AIMessage"],
            "kwargs": {
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "tool", "input": {"a": 1}},
                    {"type": "text", "text": "result"},
                ]
            },
        }
    )
    assert parts["tool_calls"][0]["id"] == "t1"
    assert parts["content"] == [{"type": "text", "text": "result"}]


def test_convert_message_handles_langchain_messages():
    helper = lc.GenerationHelper()
    message = HumanMessage(content="hello", name="Alice")
    assert helper._convert_message(message) == {
        "role": "user",
        "content": "hello",
        "name": "Alice",
    }

    ai = AIMessage(
        content=[
            "ignored",
            {"type": "tool_use", "id": "t1", "name": "tool", "input": {"a": 1}},
            {"type": "text", "text": "done"},
        ],
        additional_kwargs={"uuid": "u1"},
    )
    converted = helper._convert_message(ai)
    assert converted["uuid"] == "u1"
    assert converted["templated"] is True
    assert converted["tool_calls"][0]["function"]["name"] == "tool"
    assert converted["content"] == [{"type": "text", "text": "done"}]


def test_build_llm_settings_filters_keys_and_normalizes_model():
    helper = lc.GenerationHelper()
    assert helper._build_llm_settings({}) == (None, None)

    provider, model, tools, settings = helper._build_llm_settings(
        {"kwargs": {"model": "gpt-5"}},
        {
            "_type": "openai",
            "model_kwargs": {"deployment_name": "models/dep"},
            "openai_api_key": "secret",
            "functions": [{"name": "f"}],
            "tools": [{"type": "function", "function": {"name": "t"}}, {"name": "u"}],
        },
    )
    assert provider == "openai"
    assert model == "dep"
    assert "openai_api_key" not in settings
    assert tools[0]["function"]["name"] == "t"
    assert tools[1]["type"] == "function"


def test_process_content_variants():
    assert lc.process_content(None) == ({}, None)
    assert lc.process_content("hello") == ({"content": "hello"}, "text")
    assert lc.process_content({"a": 1}) == ('{"a": 1}', "json")


def _tracer(monkeypatch):
    context = SimpleNamespace(current_step=SimpleNamespace(id="root-step"))
    monkeypatch.setattr(
        lc, "context_var", SimpleNamespace(get=lambda: context, set=lambda value: None)
    )
    with patch.object(lc.AsyncBaseTracer, "__init__", return_value=None):
        tracer = lc.LangchainTracer()
    tracer.steps = {}
    tracer.parent_id_map = {}
    tracer.ignored_runs = set()
    return tracer


def _run(run_id="run-1", parent=None, name="Chain", run_type="chain", **overrides):
    run = MagicMock()
    run.id = run_id
    run.parent_run_id = parent
    run.name = name
    run.run_type = run_type
    run.inputs = {"q": "value"}
    run.outputs = {}
    run.tags = ["tag"]
    run.serialized = {}
    run.extra = {}
    run.start_time = None
    run.end_time = None
    run.error = None
    for key, value in overrides.items():
        setattr(run, key, value)
    return run


def test_tracer_parent_resolution_and_ignore_rules(monkeypatch):
    tracer = _tracer(monkeypatch)
    assert tracer._get_run_parent_id(_run(parent="p1")) == "p1"
    assert tracer._get_run_parent_id(_run()) == "root-step"
    assert tracer._get_non_ignored_parent_id(None) == "root-step"
    assert tracer._get_non_ignored_parent_id("unknown") is None

    tracer.parent_id_map = {"ignored": "root-step", "kept": "ignored"}
    tracer.ignored_runs = {"ignored"}
    assert tracer._get_non_ignored_parent_id("kept") == "kept"

    ignored, parent = tracer._should_ignore_run(_run(name="RunnableLambda"))
    assert ignored is True
    assert parent == "root-step"

    kept, parent = tracer._should_ignore_run(
        _run(name="Child", run_type="tool", parent="ignored")
    )
    assert kept is False
    assert parent == "root-step"


@pytest.mark.asyncio
async def test_tracer_start_trace_creates_steps(monkeypatch):
    tracer = _tracer(monkeypatch)
    token = real_context_var.set(
        SimpleNamespace(session=SimpleNamespace(thread_id="thread-1"))
    )
    try:
        with (
            patch.object(lc.AsyncBaseTracer, "_start_trace", AsyncMock()),
            patch.object(lc.Step, "send", AsyncMock()),
        ):
            await tracer._start_trace(_run(run_type="llm"))
            await tracer._start_trace(_run(run_id="ignored", name="RunnableLambda"))
            await tracer._start_trace(_run(run_id="agent", run_type="agent"))
            await tracer._start_trace(_run(run_id="retriever", run_type="retriever"))
            await tracer._start_trace(_run(run_id="embed", run_type="embedding"))
    finally:
        real_context_var.reset(token)
    assert set(tracer.steps) == {"run-1", "agent", "retriever", "embed"}
    assert tracer.steps["agent"].type == "run"
    assert tracer.steps["retriever"].type == "tool"
    assert tracer.steps["run-1"].show_input == "json"
    assert "ignored" in tracer.ignored_runs


@pytest.mark.asyncio
async def test_tracer_run_update_and_error_are_total(monkeypatch):
    tracer = _tracer(monkeypatch)
    step = SimpleNamespace(update=AsyncMock())
    tracer.steps = {"run-1": step}
    tracer.completion_generations = {
        "run-1": {"prompt": "p", "start": 0, "token_count": 2}
    }
    run = _run(run_type="llm")
    run.outputs = {"generations": [[{"text": "done"}]]}
    with (
        patch.object(lc.AsyncBaseTracer, "_on_run_update", AsyncMock()),
        patch.object(
            tracer, "_build_llm_settings", return_value=(None, "model", None, {})
        ),
    ):
        assert await tracer._on_run_update(run) is None

    await tracer._on_error(RuntimeError("bad"), run_id=run.id)
    assert step.is_error is True
    assert step.output == "bad"
