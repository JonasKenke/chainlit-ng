import importlib
import json
import os
import sys
import types
from unittest.mock import MagicMock, patch

import pytest

config_module = importlib.import_module("chainlit.config")


@pytest.fixture
def isolated_config_paths(tmp_path, monkeypatch):
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    package_dir = tmp_path / "package"
    package_dir.mkdir()
    (package_dir / "en-US.json").write_text(json.dumps({"a": {"b": 1}}))

    monkeypatch.setattr(config_module, "config_dir", str(app_dir))
    monkeypatch.setattr(config_module, "config_file", str(app_dir / "config.toml"))
    monkeypatch.setattr(config_module, "config_translation_dir", str(app_dir / "i18n"))
    monkeypatch.setattr(config_module, "TRANSLATIONS_DIR", str(package_dir))
    return app_dir


def test_init_config_creates_and_merges_translations(isolated_config_paths):
    app_dir = isolated_config_paths
    config_module.init_config(log=True)
    config_file = app_dir / "config.toml"
    translation = app_dir / "i18n" / "en-US.json"
    assert config_file.exists()
    assert json.loads(translation.read_text()) == {"a": {"b": 1}}

    config_module.init_config()
    current = json.loads(translation.read_text())
    current["a"]["c"] = 2
    translation.write_text(json.dumps(current))
    config_module.init_config()
    assert json.loads(translation.read_text()) == {"a": {"b": 1, "c": 2}}


def test_load_module_imports_a_target_and_preserves_path():
    target = os.path.join(os.path.dirname(__file__), "fixtures", "irrelevant.py")
    module = types.ModuleType("load_module_target")
    loader = MagicMock()
    spec = types.SimpleNamespace(loader=loader)
    path_length = len(sys.path)

    with (
        patch.object(
            config_module.util, "spec_from_file_location", return_value=spec
        ) as spec_from_file_location,
        patch.object(config_module.util, "module_from_spec", return_value=module),
    ):
        config_module.load_module(target, force_refresh=True)

    spec_from_file_location.assert_called_once_with(target, target)
    loader.exec_module.assert_called_once_with(module)
    assert sys.modules[target] is module
    assert len(sys.path) == path_length
    sys.modules.pop(target, None)


@pytest.mark.parametrize("spec", [None, types.SimpleNamespace(loader=None)])
def test_load_module_handles_unusable_spec(spec):
    target = os.path.join(os.path.dirname(__file__), "irrelevant.py")
    path_length = len(sys.path)
    with patch.object(config_module.util, "spec_from_file_location", return_value=spec):
        assert config_module.load_module(target) is None
    assert len(sys.path) == path_length


@pytest.mark.parametrize(
    ("mcp", "raises"),
    [
        ({"enabled": False, "sse": {}}, False),
        ({"enabled": True}, False),
        ({"enabled": True, "sse": {}}, True),
        (
            {
                "enabled": True,
                "allowed_executables": ["node"],
                "stdio": {"allowed_executables": ["python"]},
            },
            True,
        ),
    ],
)
def test_check_legacy_mcp_config(mcp, raises):
    with patch.object(config_module, "config_file", "/tmp/config.toml"):
        if raises:
            with pytest.raises(ValueError, match="legacy format"):
                config_module._check_legacy_mcp_config({"mcp": mcp})
        else:
            assert config_module._check_legacy_mcp_config({"mcp": mcp}) is None

    assert config_module._check_legacy_mcp_config({}) is None
    assert config_module._check_legacy_mcp_config({"mcp": "invalid"}) is None


def test_reload_config_preserves_module_name():
    new_cfg = types.SimpleNamespace(
        root="/root",
        chainlit_server="",
        run=types.SimpleNamespace(module_name=None),
        features=object(),
        ui=object(),
        project=object(),
        code=object(),
    )
    patched_config = types.SimpleNamespace(
        root="",
        chainlit_server="",
        run=types.SimpleNamespace(module_name="app.py"),
        features=None,
        ui=None,
        project=None,
        code=None,
    )
    with (
        patch.object(config_module, "config", patched_config),
        patch.object(config_module, "load_settings", return_value={}),
        patch.object(config_module, "ChainlitConfig", return_value=new_cfg),
    ):
        config_module.reload_config()

    assert patched_config.run.module_name == "app.py"
    assert patched_config.root == "/root"
    assert patched_config.features is new_cfg.features


def test_user_server_settings_rejects_invalid_allowlist():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        config_module.McpUserServersFeature(allowed_urls=["javascript:alert(1)"])


def test_lint_translations_calls_linter_for_each_local_file(isolated_config_paths):
    app_dir = isolated_config_paths
    translations = app_dir / "i18n"
    translations.mkdir()
    (translations / "de.json").write_text(json.dumps({"a": {"b": 1}}))
    with patch.object(config_module, "lint_translation_json") as lint:
        config_module.lint_translations()
    lint.assert_called_once()
    assert lint.call_args.args[0] == "de.json"


def test_reload_config_ignores_missing_config():
    with patch.object(config_module, "config", None):
        assert config_module.reload_config() is None


def test_load_module_handles_missing_module_from_spec():
    target = os.path.join(os.path.dirname(__file__), "irrelevant.py")
    spec = types.SimpleNamespace(loader=MagicMock())
    path_length = len(sys.path)
    with (
        patch.object(config_module.util, "spec_from_file_location", return_value=spec),
        patch.object(config_module.util, "module_from_spec", return_value=None),
    ):
        assert config_module.load_module(target) is None
    assert len(sys.path) == path_length
