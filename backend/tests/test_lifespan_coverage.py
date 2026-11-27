import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI

import chainlit.server as server_module
from chainlit.config import config


@pytest.fixture(autouse=True)
def restore_runtime_config():
    run_fields = {
        name: getattr(config.run, name)
        for name in ("host", "port", "headless", "ssl_cert", "watch", "module_name")
    }
    data_layer_initialized = getattr(config, "_data_layer_initialized", None)
    yield
    for name, value in run_fields.items():
        setattr(config.run, name, value)
    if data_layer_initialized is not None:
        config._data_layer_initialized = data_layer_initialized


async def _run_lifespan(
    app, *, host=None, headless=True, watch=False, settle=0, module_name=None
):
    config.run.host = host or server_module.DEFAULT_HOST
    config.run.port = 8000
    config.run.headless = headless
    config.run.ssl_cert = None
    config.run.watch = watch
    config.run.module_name = module_name

    startup = AsyncMock()
    shutdown = AsyncMock()
    with (
        patch.object(server_module, "load_skills"),
        patch.object(server_module.otel, "init"),
        patch.object(server_module.otel, "shutdown"),
        patch.object(config.code, "on_app_startup", startup),
        patch.object(config.code, "on_app_shutdown", shutdown),
        patch("chainlit.server.get_data_layer", return_value=None),
        patch("chainlit.server.close_state_store", AsyncMock()),
        patch("chainlit.server._cleanup_files_directory"),
        patch("chainlit.server.os._exit"),
    ):
        async with server_module.lifespan(app):
            await asyncio.sleep(settle)
    return startup, shutdown


@pytest.mark.asyncio
async def test_lifespan_runs_startup_and_shutdown_callbacks():
    startup, shutdown = await _run_lifespan(FastAPI())
    startup.assert_awaited_once()
    shutdown.assert_awaited_once()


@pytest.mark.asyncio
async def test_lifespan_uses_custom_host_and_opens_browser():
    with (
        patch("chainlit.server.webbrowser.open") as open_browser,
        patch("chainlit.server.asyncio.sleep", AsyncMock()),
    ):
        await _run_lifespan(FastAPI(), host="0.0.0.0", headless=False)
    open_browser.assert_called_once()


@pytest.mark.asyncio
async def test_lifespan_watch_reloads_config_and_module():
    class Change:
        name = 1

    async def changes():
        # watchfiles yields a set of (change, path) pairs; a bare set of the
        # two values would unpack in hash order and pass a Change as the path.
        yield {(Change(), "/app/main.py")}
        await asyncio.sleep(0)

    with (
        patch("chainlit.server.awatch", return_value=changes()),
        patch("chainlit.server.reload_config") as reload_config,
        patch("chainlit.server.load_module") as load_module,
        patch("chainlit.server.sio.emit", AsyncMock()),
    ):
        await _run_lifespan(FastAPI(), watch=True, settle=0.05, module_name="app.py")
    reload_config.assert_called_once()
    load_module.assert_called_once_with("app.py", force_refresh=True)
