import importlib
import os
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from chainlit.config import config


def _cli():
    return importlib.import_module("chainlit.cli")


@pytest.fixture(autouse=True)
def restore_cli_runtime_state():
    keys = (
        "CHAINLIT_HOST",
        "CHAINLIT_PORT",
        "CHAINLIT_ROOT_PATH",
        "CHAINLIT_SSL_CERT",
        "CHAINLIT_SSL_KEY",
        "OPENAI_API_KEY",
    )
    env = {key: os.environ.get(key) for key in keys}
    fields = {
        name: getattr(config.run, name)
        for name in (
            "host",
            "port",
            "root_path",
            "headless",
            "debug",
            "no_cache",
            "ci",
            "watch",
            "ssl_cert",
            "ssl_key",
            "module_name",
        )
    }
    yield
    for key, value in env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    for name, value in fields.items():
        setattr(config.run, name, value)


def test_assert_app_requires_a_callback():
    module = _cli()
    with (
        pytest.raises(Exception, match="on_chat_start"),
        patch.object(config.code, "on_chat_start", None),
        patch.object(config.code, "on_message", None),
        patch.object(config.code, "on_audio_chunk", None),
    ):
        module.assert_app()

    with patch.object(config.code, "on_message", lambda message: None):
        assert module.assert_app() is None


def test_run_chainlit_builds_uvicorn_config_from_environment(monkeypatch):
    module = _cli()
    monkeypatch.setenv("CHAINLIT_HOST", "127.0.0.1")
    monkeypatch.setenv("CHAINLIT_PORT", "9001")
    monkeypatch.setenv("CHAINLIT_ROOT_PATH", "/app")
    monkeypatch.setenv("CHAINLIT_SSL_CERT", "cert.pem")
    monkeypatch.setenv("CHAINLIT_SSL_KEY", "key.pem")
    monkeypatch.setenv("UVICORN_WS_PER_MESSAGE_DEFLATE", "yes")
    monkeypatch.setenv("UVICORN_WS_PROTOCOL", "websockets")
    monkeypatch.setattr(config.run, "debug", True)

    server = type("Server", (), {"serve": AsyncMock()})()
    with (
        patch.object(module, "check_file") as check_file,
        patch.object(module, "load_module") as load_module,
        patch.object(module, "ensure_auth_configuration") as ensure_auth_configuration,
        patch.object(module, "assert_app") as assert_app,
        patch.object(module, "init_markdown") as init_markdown,
        patch.object(module, "init_lc_cache") as init_lc_cache,
        patch.object(module.uvicorn, "Config") as uvicorn_config,
        patch.object(module.uvicorn, "Server", return_value=server),
    ):
        module.run_chainlit("app.py")

    check_file.assert_called_once_with("app.py")
    load_module.assert_called_once_with("app.py")
    ensure_auth_configuration.assert_called_once()
    assert_app.assert_called_once()
    init_markdown.assert_called_once()
    init_lc_cache.assert_called_once()
    server.serve.assert_awaited_once()
    kwargs = uvicorn_config.call_args.kwargs
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 9001
    assert kwargs["ws"] == "websockets"
    assert kwargs["log_level"] == "debug"
    assert kwargs["ws_per_message_deflate"] is True
    assert kwargs["ssl_certfile"] == "cert.pem"
    assert kwargs["ssl_keyfile"] == "key.pem"


def test_cli_run_sets_options_and_environment(monkeypatch):
    module = _cli()
    runner = CliRunner()
    for key in (
        "CHAINLIT_HOST",
        "CHAINLIT_PORT",
        "CHAINLIT_ROOT_PATH",
        "CHAINLIT_SSL_CERT",
        "CHAINLIT_SSL_KEY",
        "OPENAI_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)

    with patch.object(module, "run_chainlit") as run:
        result = runner.invoke(
            module.cli,
            [
                "run",
                "app.py",
                "--watch",
                "--headless",
                "--debug",
                "--ci",
                "--host",
                "127.0.0.2",
                "--port",
                "8123",
                "--root-path",
                "/ng",
            ],
        )

    assert result.exit_code == 0, result.output
    run.assert_called_once_with("app.py")
    assert os.environ["CHAINLIT_HOST"] == "127.0.0.2"
    assert os.environ["CHAINLIT_PORT"] == "8123"
    assert os.environ["CHAINLIT_ROOT_PATH"] == "/ng"
    assert os.environ["OPENAI_API_KEY"] == "sk-FAKE-OPENAI-API-KEY"
    assert config.run.watch is True
    assert config.run.headless is True
    assert config.run.debug is True
    assert config.run.ci is True
    assert config.run.no_cache is True


def test_cli_run_requires_both_ssl_options():
    module = _cli()
    with patch.object(module, "run_chainlit") as run:
        result = CliRunner().invoke(module.cli, ["run", "app.py", "--ssl-cert", "c"])
    assert result.exit_code != 0
    assert "Both --ssl-cert and --ssl-key" in result.output
    run.assert_not_called()


def test_cli_run_sets_ssl_environment(monkeypatch):
    module = _cli()
    monkeypatch.delenv("CHAINLIT_SSL_CERT", raising=False)
    monkeypatch.delenv("CHAINLIT_SSL_KEY", raising=False)
    with patch.object(module, "run_chainlit") as run:
        result = CliRunner().invoke(
            module.cli,
            ["run", "app.py", "--ssl-cert", "c.pem", "--ssl-key", "k.pem"],
        )
    assert result.exit_code == 0, result.output
    run.assert_called_once_with("app.py")
    assert os.environ["CHAINLIT_SSL_CERT"] == "c.pem"
    assert os.environ["CHAINLIT_SSL_KEY"] == "k.pem"


def test_cli_helper_commands_delegate():
    module = _cli()
    runner = CliRunner()

    with patch.object(module, "run_chainlit") as run:
        assert runner.invoke(module.cli, ["hello"]).exit_code == 0
        run.assert_called_once()
        assert run.call_args.args[0].endswith(os.path.join("sample", "hello.py"))

    with patch.object(module, "init_config") as init_config:
        assert runner.invoke(module.cli, ["init"]).exit_code == 0
        init_config.assert_called_once_with(log=True)

    with patch.object(module, "random_secret", return_value="s3cret"):
        result = runner.invoke(module.cli, ["create-secret"])
    assert result.exit_code == 0
    assert 'CHAINLIT_AUTH_SECRET="s3cret"' in result.output

    with patch.object(module, "lint_translations") as lint_translations:
        assert runner.invoke(module.cli, ["lint-translations"]).exit_code == 0
        lint_translations.assert_called_once()


def test_cli_version_command_reports_package_version():
    module = _cli()
    result = CliRunner().invoke(module.cli, ["--version"])
    assert result.exit_code == 0
    assert "Chainlit NG" in result.output
