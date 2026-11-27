import pytest

import chainlit.callbacks as cb
from chainlit.config import config

HOOK_FIELDS = (
    "scheduled_task_after_hooks",
    "oauth_callback",
    "on_logout",
    "on_window_message",
    "set_scheduled_task_models",
    "on_audio_start",
    "on_audio_chunk",
    "on_audio_end",
    "on_mcp_connect",
    "on_mcp_disconnect",
    "on_mode_update",
    "on_settings_edit",
    "on_feedback",
    "on_slack_reaction_added",
)


@pytest.fixture(autouse=True)
def restore_callbacks():
    values = {name: getattr(config.code, name, None) for name in HOOK_FIELDS}
    yield
    for name, value in values.items():
        setattr(config.code, name, value)


def test_after_scheduled_task_validates_and_registers():
    with pytest.raises(ValueError, match="must not be empty"):
        cb.after_scheduled_task(" ")

    def hook(result):
        return result

    assert cb.after_scheduled_task("notify")(hook) is hook
    registered = config.code.scheduled_task_after_hooks["notify"]
    assert registered["name"] == "notify"
    assert registered["default"] is True
    assert registered["callback"] is not None

    with pytest.raises(ValueError, match="already registered"):
        cb.after_scheduled_task("notify")(hook)


def test_oauth_callback_requires_configured_provider():
    with patch("chainlit.callbacks.get_configured_oauth_providers", return_value=[]):
        with pytest.raises(ValueError, match="at least one oauth provider"):
            cb.oauth_callback(lambda *args: None)


@pytest.mark.parametrize(
    ("decorator", "field"),
    [
        (cb.on_logout, "on_logout"),
        (cb.on_window_message, "on_window_message"),
        (cb.set_scheduled_task_models, "set_scheduled_task_models"),
        (cb.on_audio_start, "on_audio_start"),
        (cb.on_audio_chunk, "on_audio_chunk"),
        (cb.on_audio_end, "on_audio_end"),
        (cb.on_mcp_connect, "on_mcp_connect"),
        (cb.on_mcp_disconnect, "on_mcp_disconnect"),
        (cb.on_mode_update, "on_mode_update"),
        (cb.on_settings_edit, "on_settings_edit"),
        (cb.on_feedback, "on_feedback"),
        (cb.on_slack_reaction_added, "on_slack_reaction_added"),
    ],
)
def test_callback_decorators_register_wrapped_function(decorator, field):
    def callback(*args, **kwargs):
        return "ok"

    assert decorator(callback) is callback
    assert getattr(config.code, field) is not None


def patch(target, **kwargs):
    from unittest.mock import patch as mock_patch

    return mock_patch(target, **kwargs)
