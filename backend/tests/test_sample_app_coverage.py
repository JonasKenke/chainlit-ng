import importlib
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from chainlit.config import config
from chainlit.context import context_var


@pytest.fixture(autouse=True)
def restore_sample_registration():
    fields = {
        name: getattr(config.code, name, None)
        for name in (
            "password_auth_callback",
            "set_starters",
            "on_chat_start",
            "on_message",
        )
    }
    secret = os.environ.get("CHAINLIT_AUTH_SECRET")
    yield
    for name, value in fields.items():
        setattr(config.code, name, value)
    if secret is None:
        os.environ.pop("CHAINLIT_AUTH_SECRET", None)
    else:
        os.environ["CHAINLIT_AUTH_SECRET"] = secret


def _app():
    # The published sdist ships tests but excludes this demo app.
    pytest.importorskip("chainlit.sample.whats_new_after_2_12.app")
    return importlib.import_module("chainlit.sample.whats_new_after_2_12.app")


@pytest.fixture
def messages():
    token = context_var.set(
        SimpleNamespace(
            session=SimpleNamespace(thread_id="thread-1"),
            emitter=SimpleNamespace(open_side_view=AsyncMock()),
        )
    )
    with patch("chainlit.sample.whats_new_after_2_12.app.cl.Message") as message:
        message.return_value.send = AsyncMock()
        yield message
    context_var.reset(token)


def test_release_notes_read_changelog_and_fail_closed(tmp_path):
    app = _app()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## [3.0.0]\n### Added\n- item\n\n## [2.12.0]\nold\n")
    with patch.object(app, "CHANGELOG", changelog):
        assert app._release_notes() == "### Added\n- item"

    with patch.object(app, "CHANGELOG", tmp_path / "missing.md"):
        assert "not reachable" in app._release_notes()


def test_built_ui_detection(tmp_path):
    app = _app()
    root = tmp_path
    (root / "index.html").write_text('<script src="assets/index-abc.js"></script>')
    bundle = root / "assets" / "index-abc.js"
    bundle.parent.mkdir()
    bundle.write_text("approval-card question-card Save & approve Request changes")
    with patch("chainlit.server.build_dir", str(tmp_path)):
        app._built_ui_has_cards.cache_clear()
        assert app._built_ui_has_cards() is True

    bundle.write_text("stale")
    app._built_ui_has_cards.cache_clear()
    with patch("chainlit.server.build_dir", str(tmp_path)):
        assert app._built_ui_has_cards() is False
    app._built_ui_has_cards.cache_clear()


def test_authentication_and_starters():
    app = _app()
    assert asyncio_run(app.authenticate("demo", "demo")).identifier == "demo"
    assert asyncio_run(app.authenticate("demo", "wrong")) is None
    starters = asyncio_run(app.starters(None))
    assert {starter.message for starter in starters} >= {"approval", "ticket", "ask"}


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)


@pytest.mark.asyncio
async def test_on_chat_start_warns_only_for_stale_ui(messages, capsys):
    app = _app()
    with patch.object(app, "_built_ui_has_cards", return_value=True):
        await app.on_chat_start()
    assert "demo / demo" in capsys.readouterr().out
    assert messages.call_count == 0

    with patch.object(app, "_built_ui_has_cards", return_value=False):
        await app.on_chat_start()
    assert "stale" in capsys.readouterr().out.lower()


@pytest.mark.asyncio
async def test_on_message_routes_uploads_known_and_unknown_commands(messages):
    app = _app()
    await app.on_message(
        SimpleNamespace(content="anything", elements=[SimpleNamespace(name="f.txt")])
    )
    assert "Upload received" in messages.call_args.kwargs["content"]

    handler = AsyncMock()
    with patch.dict(app.COMMANDS, {"known": handler}):
        await app.on_message(SimpleNamespace(content=" KNOWN ", elements=[]))
    handler.assert_awaited_once()

    await app.on_message(SimpleNamespace(content="nope", elements=[]))
    assert "Unknown command" in messages.call_args.kwargs["content"]


@pytest.mark.asyncio
async def test_simple_demo_commands(messages):
    app = _app()
    await app.demo_help()
    await app.demo_media()
    await app.demo_changes()
    await app.demo_config()
    assert messages.call_count == 4

    with patch.object(config.features, "latex", False):
        await app.demo_latex()
    with patch.object(config.features, "latex", True):
        await app.demo_latex()
    assert messages.call_count == 6


@pytest.mark.asyncio
async def test_request_command_handles_missing_and_present_request(messages):
    app = _app()
    with patch.object(app.cl, "request", return_value=None):
        await app.demo_request()
    assert "No web request" in messages.call_args.kwargs["content"]

    request = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        url=SimpleNamespace(path="/thread"),
        headers={"user-agent": "test"},
    )
    with patch.object(app.cl, "request", return_value=request):
        await app.demo_request()
    assert "127.0.0.1" in messages.call_args.kwargs["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [None, "sent 'subject' to person"])
async def test_approval_command_handles_tool_results(messages, result):
    app = _app()
    with patch.object(app, "send_email", AsyncMock(return_value=result)):
        await app.demo_approval()
    if result is None:
        assert "did not run" in messages.call_args.kwargs["content"]
    else:
        assert result in messages.call_args.kwargs["content"]


def _approval_decision(**overrides):
    decision = SimpleNamespace(
        decision="approved",
        approved=True,
        comment=None,
        arguments={"memo": "Rent", "amount": 250},
    )
    for key, value in overrides.items():
        setattr(decision, key, value)
    return decision


@pytest.mark.asyncio
async def test_explicit_approval_branches(messages):
    app = _app()
    step_cm = MagicMock()
    step_cm.__aenter__ = AsyncMock(return_value=SimpleNamespace())
    step_cm.__aexit__ = AsyncMock()

    for decision, expected in (
        (
            _approval_decision(decision="request_changes", approved=False),
            "Changes requested",
        ),
        (_approval_decision(), "Executed"),
        (_approval_decision(approved=False, decision="rejected"), "Not executed"),
    ):
        with (
            patch.object(app.cl, "Step", return_value=step_cm),
            patch.object(
                app.cl,
                "Approval",
                return_value=SimpleNamespace(ask=AsyncMock(return_value=decision)),
            ),
        ):
            await app.demo_explicit()
        assert expected in messages.call_args.kwargs["content"]


@pytest.mark.asyncio
async def test_ticket_and_review_approval_branches(messages):
    app = _app()
    step_cm = MagicMock()
    step_cm.__aenter__ = AsyncMock(return_value=SimpleNamespace())
    step_cm.__aexit__ = AsyncMock()

    approved = _approval_decision(
        arguments={
            "project": "Platform",
            "title": "Rate limit",
            "description": "details",
            "priority": "high",
            "assignee": "ana@example.com",
            "labels": ["api"],
        }
    )
    with (
        patch.object(app.cl, "Step", return_value=step_cm),
        patch.object(
            app.cl,
            "Approval",
            return_value=SimpleNamespace(ask=AsyncMock(return_value=approved)),
        ),
    ):
        await app.demo_ticket()
    assert "Created CHAIN-1234" in messages.call_args.kwargs["content"]

    for decision, expected in (
        (_approval_decision(), "Review published"),
        (_approval_decision(approved=False, decision="rejected"), "Not published"),
    ):
        with (
            patch.object(app.cl, "Step", return_value=step_cm),
            patch.object(
                app.cl,
                "Approval",
                return_value=SimpleNamespace(ask=AsyncMock(return_value=decision)),
            ),
        ):
            await app.demo_review()
        assert expected in messages.call_args.kwargs["content"]


@pytest.mark.asyncio
async def test_ask_demo_handles_answer_states(messages):
    app = _app()
    unanswered = SimpleNamespace(answered=False, status="timeout", label=None)
    with patch.object(app.cl, "ask", AsyncMock(return_value=unanswered)):
        await app.demo_ask()
    assert "without an answer" in messages.call_args.kwargs["content"]

    answered = SimpleNamespace(
        answered=True,
        status="answered",
        label="Staging",
        as_tool_result=lambda: {"status": "answered"},
    )
    with patch.object(app.cl, "ask", AsyncMock(return_value=answered)):
        await app.demo_ask()
    assert "You chose" in messages.call_args.kwargs["content"]


def test_built_ui_detection_handles_missing_bundle(tmp_path):
    app = _app()
    (tmp_path / "index.html").write_text("<html></html>")
    app._built_ui_has_cards.cache_clear()
    with patch("chainlit.server.build_dir", str(tmp_path)):
        assert app._built_ui_has_cards() is True
    app._built_ui_has_cards.cache_clear()


@pytest.mark.asyncio
async def test_ask_demo_handles_free_text(messages):
    app = _app()
    answer = SimpleNamespace(
        answered=True,
        status="answered",
        label=None,
        as_tool_result=lambda: {"status": "answered"},
    )
    with patch.object(app.cl, "ask", AsyncMock(return_value=answer)):
        await app.demo_ask()
    assert "free text" in messages.call_args.kwargs["content"]
