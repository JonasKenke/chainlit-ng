import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from starlette.requests import Request

from chainlit.config import config
from chainlit.utils import (
    check_file,
    make_module_getattr,
    mount_chainlit,
    wrap_user_function,
)


@pytest.fixture(autouse=True)
def restore_utils_runtime_state():
    keys = ("CHAINLIT_DEBUG", "CHAINLIT_ROOT_PATH", "CHAINLIT_PARENT_ROOT_PATH")
    env = {key: os.environ.get(key) for key in keys}
    fields = {name: getattr(config.run, name) for name in ("debug", "module_name")}
    yield
    for key, value in env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    for name, value in fields.items():
        setattr(config.run, name, value)


@pytest.mark.asyncio
async def test_wrap_user_function_reports_and_suppresses_callback_errors():
    seen = []

    def failing(value):
        seen.append(value)
        raise RuntimeError("boom")

    with (
        patch(
            "chainlit.utils.context",
            SimpleNamespace(
                session=SimpleNamespace(raise_callback_errors=False),
                emitter=SimpleNamespace(task_start=AsyncMock(), task_end=AsyncMock()),
            ),
        ),
        patch("chainlit.message.ErrorMessage") as error_message,
    ):
        error_message.return_value.send = AsyncMock()
        wrapped = wrap_user_function(failing, with_task=True)
        assert await wrapped(1) is None

    assert seen == [1]
    error_message.assert_called_once()
    assert error_message.call_args.kwargs["content"] == "boom"


@pytest.mark.asyncio
async def test_wrap_user_function_reraises_when_session_requests():
    def failing():
        raise RuntimeError("boom")

    with patch(
        "chainlit.utils.context",
        SimpleNamespace(
            session=SimpleNamespace(raise_callback_errors=True),
            emitter=SimpleNamespace(task_start=AsyncMock(), task_end=AsyncMock()),
        ),
    ):
        with pytest.raises(RuntimeError, match="boom"):
            await wrap_user_function(failing, with_task=True)()


def test_make_module_getattr_rejects_unknown_names():
    getattr_for_module = make_module_getattr({"known": "json"})
    with pytest.raises(AttributeError, match="unknown"):
        getattr_for_module("unknown")


@pytest.mark.parametrize(
    ("target", "message"),
    [
        ("app", "no extension"),
        ("app.js", "not .js"),
    ],
)
def test_check_file_rejects_invalid_targets(tmp_path, target, message):
    path = tmp_path / target
    path.write_text("")
    with pytest.raises(Exception, match=message):
        check_file(str(path))


def test_mount_chainlit_installs_path_middleware(monkeypatch):
    parent = FastAPI()
    monkeypatch.setenv("CHAINLIT_DEBUG", "1")
    with (
        patch("chainlit.server.app.add_middleware") as add_middleware,
        patch("chainlit.utils.check_file") as check_file_mock,
        patch("chainlit.config.load_module") as load_module,
        patch("chainlit.utils.ensure_auth_configuration") as ensure_auth_configuration,
        patch.object(parent, "mount") as mount,
    ):
        mount_chainlit(parent, "app.py", "/ng")

    check_file_mock.assert_called_once_with("app.py")
    load_module.assert_called_once_with("app.py")
    ensure_auth_configuration.assert_called_once()
    mount.assert_called_once()
    assert mount.call_args.args[0] == "/ng"
    middleware = add_middleware.call_args.args[0]
    dispatch = middleware.__dict__["dispatch"]

    async def call_next(request):
        return "ok"

    async def request_for(path):
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": path,
                "headers": [],
                "scheme": "http",
                "server": ("testserver", 80),
                "query_string": b"",
            }
        )
        return await dispatch(SimpleNamespace(), request, call_next)

    assert asyncio.run(request_for("/other")).status_code == 404
    assert asyncio.run(request_for("/ng/thread")) == "ok"


@pytest.mark.asyncio
async def test_wrap_user_function_swallows_cancellation():
    async def cancelled():
        raise asyncio.CancelledError

    with patch(
        "chainlit.utils.context",
        SimpleNamespace(
            session=SimpleNamespace(raise_callback_errors=True),
            emitter=SimpleNamespace(task_start=AsyncMock(), task_end=AsyncMock()),
        ),
    ):
        assert await wrap_user_function(cancelled)() is None


def test_mount_chainlit_uses_parent_root_path(monkeypatch):
    parent = FastAPI()
    parent.root_path = "/api"
    with (
        patch("chainlit.server.app.add_middleware"),
        patch("chainlit.utils.check_file"),
        patch("chainlit.config.load_module"),
        patch("chainlit.utils.ensure_auth_configuration"),
        patch.object(parent, "mount"),
    ):
        mount_chainlit(parent, "app.py", "/ng")
    assert os.environ["CHAINLIT_PARENT_ROOT_PATH"] == "/api"
