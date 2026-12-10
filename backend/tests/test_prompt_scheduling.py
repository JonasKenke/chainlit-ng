"""Prompt scheduling validation, capability, and API tests."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from chainlit.auth import get_current_user
from chainlit.callbacks import after_scheduled_task
from chainlit.config import config
from chainlit.data.base import BaseDataLayer
from chainlit.scheduled_task import next_run_at, validate_cron
from chainlit.server import app
from chainlit.user import PersistedUser


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def user():
    return PersistedUser(id="user-1", identifier="one@example.com", createdAt="now")


@pytest.fixture
def task():
    return {
        "id": "task-1",
        "userId": "user-1",
        "userIdentifier": "one@example.com",
        "prompt": "hello",
        "chatProfile": None,
        "cron": "0 9 * * 1-5",
        "timezone": "UTC",
        "enabled": True,
        "afterHooks": [],
        "nextRunAt": "2099-01-01T09:00:00Z",
        "manualRunRequestedAt": None,
        "lastRunAt": None,
        "lastStatus": None,
        "lastError": None,
        "lastThreadId": None,
        "leaseId": None,
        "leaseUntil": None,
        "createdAt": "now",
        "updatedAt": "now",
    }


def setup(monkeypatch, user, layer):
    monkeypatch.setattr(config.features, "prompt_scheduling", True)
    monkeypatch.setattr("chainlit.server._supports_scheduled_tasks", lambda _: True)
    layer.get_user.return_value = user
    layer.request_scheduled_task_run.return_value = True
    app.dependency_overrides[get_current_user] = lambda: user
    return patch("chainlit.server.get_data_layer", return_value=layer)


def teardown():
    app.dependency_overrides.pop(get_current_user, None)


def test_after_hook_registration_rejects_duplicates(test_config):
    @after_scheduled_task("Notify", default=False)
    async def notify(_result):
        return None

    assert test_config.code.scheduled_task_after_hooks["Notify"]["default"] is False
    with pytest.raises(ValueError, match="already registered"):
        after_scheduled_task("Notify")(notify)


def test_cron_validation_and_timezone():
    assert validate_cron("0 9 * * 1-5") == "0 9 * * 1-5"
    with pytest.raises(ValueError, match="exactly five"):
        validate_cron("0 9 * * 1-5 2025")
    with pytest.raises(ValueError, match="numeric"):
        validate_cron("0 9 * * MON")
    with pytest.raises(ValueError, match="future occurrence"):
        validate_cron("0 0 31 2 *")
    assert next_run_at("0 9 * * 1-5", "America/New_York").tzinfo is not None


def test_dst_gap_moves_forward_and_fold_runs_once():
    spring = next_run_at(
        "30 2 * * *",
        "America/New_York",
        datetime(2025, 3, 8, 12, tzinfo=timezone.utc),
    )
    assert spring == datetime(2025, 3, 9, 7, tzinfo=timezone.utc)

    first = next_run_at(
        "30 1 * * *",
        "America/New_York",
        datetime(2025, 11, 1, 12, tzinfo=timezone.utc),
    )
    second = next_run_at("30 1 * * *", "America/New_York", first)
    assert first == datetime(2025, 11, 2, 5, 30, tzinfo=timezone.utc)
    assert second == datetime(2025, 11, 3, 6, 30, tzinfo=timezone.utc)


def test_disabled_and_unauthenticated(client, monkeypatch):
    monkeypatch.setattr(config.features, "prompt_scheduling", False)
    response = client.get("/project/scheduled-tasks")
    assert response.status_code == 400
    app.dependency_overrides[get_current_user] = lambda: None
    monkeypatch.setattr(config.features, "prompt_scheduling", True)
    try:
        assert client.get("/project/scheduled-tasks").status_code == 401
    finally:
        teardown()


def test_schedule_crud_and_run_now(client, monkeypatch, user, task):
    async def models(_user, _language):
        return ["🔷 Gemini 3.5 Flash"]

    monkeypatch.setattr(config.code, "set_scheduled_task_models", models)
    layer = AsyncMock(spec=BaseDataLayer)
    layer.list_scheduled_tasks.return_value = [task]
    layer.create_scheduled_task.side_effect = lambda value: value
    layer.get_scheduled_task.return_value = task
    layer.update_scheduled_task.side_effect = lambda value: value
    with setup(monkeypatch, user, layer):
        listed = client.get("/project/scheduled-tasks")
        assert listed.headers["cache-control"] == "private, no-store"
        assert listed.json()[0]["id"] == "task-1"
        created = client.post(
            "/project/scheduled-tasks",
            json={
                "prompt": "new",
                "model": "🔷 Gemini 3.5 Flash",
                "cron": "0 9 * * 1-5",
                "timezone": "UTC",
            },
        )
        assert created.status_code == 200
        assert created.json()["userId"] == "user-1"
        assert created.json()["model"] == "🔷 Gemini 3.5 Flash"
        assert (
            client.put(
                "/project/scheduled-tasks/task-1", json={"enabled": False}
            ).status_code
            == 200
        )
        assert client.post("/project/scheduled-tasks/task-1/run").status_code == 202
        assert client.delete("/project/scheduled-tasks/task-1").status_code == 200
    teardown()


def test_owner_and_validation_rejection(client, monkeypatch, user, task):
    layer = AsyncMock(spec=BaseDataLayer)
    layer.get_user.return_value = user
    layer.get_scheduled_task.return_value = {**task, "userId": "other"}
    with setup(monkeypatch, user, layer):
        assert (
            client.put(
                "/project/scheduled-tasks/task-1", json={"prompt": "hack"}
            ).status_code
            == 404
        )
        invalid = client.post(
            "/project/scheduled-tasks",
            json={"prompt": "", "cron": "bad", "timezone": "No/Such"},
        )
        assert invalid.status_code == 422
    teardown()


def test_model_must_be_declared_by_model_callback(client, monkeypatch, user, task):
    async def models(_user, _language):
        return ["allowed"]

    monkeypatch.setattr(config.code, "set_scheduled_task_models", models)
    layer = AsyncMock(spec=BaseDataLayer)
    layer.get_user.return_value = user
    layer.get_scheduled_task.return_value = task
    with setup(monkeypatch, user, layer):
        for response in (
            client.post(
                "/project/scheduled-tasks",
                json={
                    "prompt": "hello",
                    "model": "not-allowed",
                    "cron": "0 9 * * 1-5",
                    "timezone": "UTC",
                },
            ),
            client.put(
                "/project/scheduled-tasks/task-1",
                json={"model": "not-allowed"},
            ),
        ):
            assert response.status_code == 422
            assert response.json()["detail"] == "Unknown scheduled task model"
    teardown()


def test_model_requires_model_callback(client, monkeypatch, user):
    monkeypatch.setattr(config.code, "set_scheduled_task_models", None)
    layer = AsyncMock(spec=BaseDataLayer)
    with setup(monkeypatch, user, layer):
        response = client.post(
            "/project/scheduled-tasks",
            json={
                "prompt": "hello",
                "model": "arbitrary",
                "cron": "0 9 * * 1-5",
                "timezone": "UTC",
            },
        )
    teardown()
    assert response.status_code == 422
    assert response.json()["detail"] == "Unknown scheduled task model"


def test_after_hook_inputs_schema_validation(test_config):
    async def _hook(_result, _inputs=None):
        return None

    with pytest.raises(ValueError, match="invalid scheduled task hook input name"):
        after_scheduled_task("BadSchema", inputs=[{"name": "Not Snake"}])(_hook)
    with pytest.raises(ValueError, match="duplicate"):
        after_scheduled_task(
            "BadSchema",
            inputs=[{"name": "to"}, {"name": "to"}],
        )(_hook)
    with pytest.raises(ValueError, match="unsupported"):
        after_scheduled_task("BadSchema", inputs=[{"name": "to", "type": "password"}])(
            _hook
        )
    with pytest.raises(ValueError, match="requires string options"):
        after_scheduled_task("BadSchema", inputs=[{"name": "mode", "type": "select"}])(
            _hook
        )
    with pytest.raises(ValueError, match="description must be a string"):
        after_scheduled_task("BadSchema", inputs=[{"name": "to", "description": 42}])(
            _hook
        )
    with pytest.raises(ValueError, match="only valid for type select"):
        after_scheduled_task(
            "BadSchema", inputs=[{"name": "to", "type": "text", "options": ["a"]}]
        )(_hook)

    @after_scheduled_task(
        "Alert",
        default=False,
        inputs=[
            {"name": "to", "type": "email", "required": True},
            {"name": "retries", "label": "Retries", "type": "number", "default": 3},
        ],
    )
    async def alert(_result, _inputs):
        return None

    entry = test_config.code.scheduled_task_after_hooks["Alert"]
    assert entry["inputs"] == [
        {
            "name": "to",
            "label": "to",
            "type": "email",
            "required": True,
            "default": None,
            "description": None,
        },
        {
            "name": "retries",
            "label": "Retries",
            "type": "number",
            "required": False,
            "default": 3,
            "description": None,
        },
    ]


def _register_inputs_hook(monkeypatch):
    async def _hook(_result, _inputs=None):
        return None

    entry = {
        "name": "alert",
        "default": False,
        "callback": _hook,
        "inputs": [
            {
                "name": "to",
                "label": "Email recipient",
                "type": "email",
                "required": True,
                "default": None,
            },
            {
                "name": "retries",
                "label": "Retries",
                "type": "number",
                "required": False,
                "default": 3,
            },
            {
                "name": "channel",
                "label": "Channel",
                "type": "select",
                "required": False,
                "default": None,
                "options": ["email", "sms"],
            },
            {
                "name": "urgent",
                "label": "Urgent",
                "type": "boolean",
                "required": False,
                "default": None,
            },
            {
                "name": "note",
                "label": "Note",
                "type": "text",
                "required": False,
                "default": None,
            },
        ],
    }
    monkeypatch.setitem(config.code.scheduled_task_after_hooks, "alert", entry)
    return entry


def _create_payload(**overrides):
    payload = {
        "prompt": "hello",
        "cron": "0 9 * * 1-5",
        "timezone": "UTC",
        "afterHooks": ["alert"],
        "afterHookInputs": {"alert": {"to": "a@b.com"}},
    }
    payload.update(overrides)
    return payload


def test_create_task_with_after_hook_inputs(client, monkeypatch, user):
    _register_inputs_hook(monkeypatch)
    layer = AsyncMock(spec=BaseDataLayer)
    layer.get_user.return_value = user
    layer.create_scheduled_task.side_effect = lambda value: value
    with setup(monkeypatch, user, layer):
        created = client.post("/project/scheduled-tasks", json=_create_payload())
        assert created.status_code == 200
        assert created.json()["afterHookInputs"] == {"alert": {"to": "a@b.com"}}
        stored = layer.create_scheduled_task.await_args.args[0]
        assert stored["afterHookInputs"] == {"alert": {"to": "a@b.com"}}
    teardown()


@pytest.mark.parametrize(
    "inputs",
    [
        {"alert": {}},  # missing required "to"
        {"alert": {"to": "not-an-email"}},
        {"alert": {"to": "a@b.com", "unknown": 1}},
        {"alert": {"to": "a@b.com", "retries": "two"}},
        {"alert": {"to": "a@b.com", "urgent": "yes"}},
        {"alert": {"to": "a@b.com", "channel": "pigeon"}},
        {"alert": {"to": 123}},
        {"alert": {"to": "a@b.com", "note": 42}},
    ],
)
def test_create_task_rejects_invalid_after_hook_inputs(
    client, monkeypatch, user, inputs
):
    _register_inputs_hook(monkeypatch)
    layer = AsyncMock(spec=BaseDataLayer)
    layer.get_user.return_value = user
    with setup(monkeypatch, user, layer):
        response = client.post(
            "/project/scheduled-tasks",
            json=_create_payload(afterHookInputs=inputs),
        )
        assert response.status_code == 422
        layer.create_scheduled_task.assert_not_awaited()
    teardown()


def test_create_task_rejects_inputs_for_unselected_hook(client, monkeypatch, user):
    _register_inputs_hook(monkeypatch)
    layer = AsyncMock(spec=BaseDataLayer)
    layer.get_user.return_value = user
    with setup(monkeypatch, user, layer):
        response = client.post(
            "/project/scheduled-tasks",
            json=_create_payload(afterHooks=[]),
        )
        assert response.status_code == 422
        assert "unselected" in response.json()["detail"]
        layer.create_scheduled_task.assert_not_awaited()
    teardown()


def test_update_task_after_hook_inputs_merge_and_prune(client, monkeypatch, user, task):
    _register_inputs_hook(monkeypatch)
    layer = AsyncMock(spec=BaseDataLayer)
    existing = {
        **task,
        "afterHooks": ["alert"],
        "afterHookInputs": {"alert": {"to": "old@b.com", "retries": 1}},
    }
    layer.get_user.return_value = user
    layer.get_scheduled_task.return_value = existing
    layer.update_scheduled_task.side_effect = lambda value: value
    with setup(monkeypatch, user, layer):
        updated = client.put(
            "/project/scheduled-tasks/task-1",
            json={"afterHookInputs": {"alert": {"to": "new@b.com"}}},
        )
        assert updated.status_code == 200
        stored = layer.update_scheduled_task.await_args.args[0]
        assert stored["afterHookInputs"] == {"alert": {"to": "new@b.com", "retries": 1}}

        layer.update_scheduled_task.reset_mock()
        pruned = client.put("/project/scheduled-tasks/task-1", json={"afterHooks": []})
        assert pruned.status_code == 200
        stored = layer.update_scheduled_task.await_args.args[0]
        assert stored["afterHookInputs"] == {}
    teardown()


def test_update_task_adding_hook_without_required_input_rejected(
    client, monkeypatch, user, task
):
    _register_inputs_hook(monkeypatch)
    layer = AsyncMock(spec=BaseDataLayer)
    layer.get_user.return_value = user
    layer.get_scheduled_task.return_value = {**task, "afterHooks": []}
    with setup(monkeypatch, user, layer):
        response = client.put(
            "/project/scheduled-tasks/task-1", json={"afterHooks": ["alert"]}
        )
        assert response.status_code == 422
        assert "Missing required input to" in response.json()["detail"]
        layer.update_scheduled_task.assert_not_awaited()
    teardown()


def test_settings_expose_after_hook_inputs(client, monkeypatch, user):
    _register_inputs_hook(monkeypatch)
    layer = AsyncMock(spec=BaseDataLayer)
    layer.get_user.return_value = user
    with setup(monkeypatch, user, layer):
        response = client.get("/project/settings")
        assert response.status_code == 200
        hooks = response.json()["scheduledTaskAfterHooks"]
        alert = next(hook for hook in hooks if hook["name"] == "alert")
        assert [field["name"] for field in alert["inputs"]] == [
            "to",
            "retries",
            "channel",
            "urgent",
            "note",
        ]
    teardown()


def test_create_task_required_input_satisfied_by_schema_default(
    client, monkeypatch, user
):
    async def _hook(_result, _inputs=None):
        return None

    monkeypatch.setitem(
        config.code.scheduled_task_after_hooks,
        "alert",
        {
            "name": "alert",
            "default": False,
            "callback": _hook,
            "inputs": [
                {
                    "name": "to",
                    "label": "Email recipient",
                    "type": "email",
                    "required": True,
                    "default": "fallback@example.com",
                }
            ],
        },
    )
    layer = AsyncMock(spec=BaseDataLayer)
    layer.get_user.return_value = user
    layer.create_scheduled_task.side_effect = lambda value: value
    with setup(monkeypatch, user, layer):
        created = client.post(
            "/project/scheduled-tasks",
            json={
                "prompt": "hello",
                "cron": "0 9 * * 1-5",
                "timezone": "UTC",
                "afterHooks": ["alert"],
                "afterHookInputs": {"alert": {}},
            },
        )
        assert created.status_code == 200
    teardown()


def test_create_task_accepts_empty_optional_text_input(client, monkeypatch, user):
    _register_inputs_hook(monkeypatch)
    layer = AsyncMock(spec=BaseDataLayer)
    layer.get_user.return_value = user
    layer.create_scheduled_task.side_effect = lambda value: value
    with setup(monkeypatch, user, layer):
        created = client.post(
            "/project/scheduled-tasks",
            json=_create_payload(
                afterHookInputs={"alert": {"to": "a@b.com", "note": ""}}
            ),
        )
        assert created.status_code == 200
    teardown()
