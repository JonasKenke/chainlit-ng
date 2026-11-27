import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import chainlit.skill as skill_module
from chainlit.config import config
from chainlit.context import context_var


def test_parse_scalar_handles_quotes_and_rejects_block_scalars(tmp_path):
    assert skill_module._parse_scalar("  'value'  ", tmp_path) == "value"
    assert skill_module._parse_scalar('"value"', tmp_path) == "value"
    with pytest.raises(skill_module.SkillError, match="block scalars"):
        skill_module._parse_scalar("|", tmp_path)


def test_parse_inline_metadata_validation(tmp_path):
    parsed = skill_module._parse_inline_metadata(
        tmp_path, "{ owner: 'alice', tier: \"gold\" }"
    )
    assert parsed == {"owner": "alice", "tier": "gold"}
    with pytest.raises(skill_module.SkillError, match="must be a mapping"):
        skill_module._parse_inline_metadata(tmp_path, "owner: alice")
    with pytest.raises(skill_module.SkillError, match="invalid metadata entry"):
        skill_module._parse_inline_metadata(tmp_path, "{ owner }")


def test_parse_frontmatter_errors_and_sections(tmp_path):
    with pytest.raises(skill_module.SkillError, match="missing frontmatter"):
        skill_module._parse_frontmatter(tmp_path, "no frontmatter")
    with pytest.raises(skill_module.SkillError, match="terminator"):
        skill_module._parse_frontmatter(tmp_path, "---\nname: test\n")

    with pytest.raises(skill_module.SkillError, match="nested frontmatter"):
        skill_module._parse_frontmatter(tmp_path, "---\n  nested: value\n---\nbody")
    with pytest.raises(skill_module.SkillError, match="invalid frontmatter line"):
        skill_module._parse_frontmatter(tmp_path, "---\ninvalid\n---\nbody")

    values, metadata, body = skill_module._parse_frontmatter(
        tmp_path,
        "---\nname: test\ndescription: Demo\nmetadata:\n  owner: alice\n---\nbody",
    )
    assert values == {"name": "test", "description": "Demo"}
    assert metadata == {"owner": "alice"}
    assert body == "body"


def test_load_skill_rejects_unsafe_paths(tmp_path):
    with pytest.raises(skill_module.SkillError, match="absolute skill paths"):
        skill_module._load_skill(tmp_path, "/etc/passwd")
    with pytest.raises(skill_module.SkillError, match="path traversal"):
        skill_module._load_skill(tmp_path, "../secret.md")
    with pytest.raises(skill_module.SkillError, match="not a file"):
        skill_module._load_skill(tmp_path, "missing.md")

    link = tmp_path / "linked.md"
    link.symlink_to(tmp_path / "target.md")
    with pytest.raises(skill_module.SkillError, match="symlinks"):
        skill_module._load_skill(tmp_path, "linked.md")


def test_build_skill_validates_identity_and_limits(tmp_path):
    payload = "---\nname: test\ndescription: Demo\n---\nbody"
    skill = skill_module._build_skill(tmp_path / "test.md", payload, skill_id="test")
    assert skill.name == "test"
    assert skill.body == "body"

    with pytest.raises(skill_module.SkillError, match="missing required"):
        skill_module._build_skill(
            tmp_path / "test.md", "---\ndescription: Demo\n---\nbody", skill_id="test"
        )
    with pytest.raises(skill_module.SkillError, match="invalid skill name"):
        skill_module._build_skill(
            tmp_path / "test.md",
            payload.replace("name: test", "name: Bad_Name"),
            skill_id="test",
        )


def test_relative_skill_paths_ignores_hidden_and_includes_directories(tmp_path):
    assert skill_module._relative_skill_paths(tmp_path / "missing") == []
    (tmp_path / "visible.md").write_text("x")
    (tmp_path / ".hidden.md").write_text("x")
    package = tmp_path / "nested"
    package.mkdir()
    (package / "SKILL.md").write_text("x")
    assert skill_module._relative_skill_paths(tmp_path) == [
        "nested/SKILL.md",
        "visible.md",
    ]


def test_load_user_skills_requires_feature_and_layer():
    assert asyncio.run(skill_module.load_user_skills("u1")) == []

    with patch.object(config.features, "skills", True):
        with patch("chainlit.data.get_data_layer", return_value=None):
            assert asyncio.run(skill_module.load_user_skills("u1")) == []

        layer = MagicMock()
        layer.list_skills = AsyncMock(return_value=[])
        with patch("chainlit.data.get_data_layer", return_value=layer):
            assert asyncio.run(skill_module.load_user_skills("u1")) == []
            layer.list_skills.assert_awaited_once_with("u1")

        layer.list_skills.side_effect = NotImplementedError
        with patch("chainlit.data.get_data_layer", return_value=layer):
            assert asyncio.run(skill_module.load_user_skills("u1")) == []


def test_load_user_skills_resolves_session_user():
    prompt = {
        "id": "s1",
        "title": "helper",
        "description": "Helpful skill",
        "content": "body",
        "enabled": True,
    }
    layer = MagicMock()
    layer.list_skills = AsyncMock(return_value=[prompt])
    token = context_var.set(
        SimpleNamespace(
            session=SimpleNamespace(user=SimpleNamespace(id="u1", identifier="alice"))
        )
    )
    try:
        with (
            patch.object(config.features, "skills", True),
            patch("chainlit.data.get_data_layer", return_value=layer),
        ):
            skills = asyncio.run(skill_module.load_user_skills())
    finally:
        context_var.reset(token)
    assert [skill.id for skill in skills] == ["s1"]


def test_load_user_skills_returns_empty_without_context():
    layer = MagicMock()
    layer.list_skills = AsyncMock(return_value=[])
    with (
        patch.object(config.features, "skills", True),
        patch("chainlit.data.get_data_layer", return_value=layer),
    ):
        assert asyncio.run(skill_module.load_user_skills()) == []


def test_relative_skill_paths_rejects_symlink_and_file_root(tmp_path):
    link = tmp_path / "skills-link"
    link.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(skill_module.SkillError, match="must not be a symlink"):
        skill_module._relative_skill_paths(link)

    file_root = tmp_path / "skills.txt"
    file_root.write_text("x")
    with pytest.raises(skill_module.SkillError, match="not a directory"):
        skill_module._relative_skill_paths(file_root)


def test_load_skill_wraps_read_errors(tmp_path):
    path = tmp_path / "broken.md"
    path.write_text("---\nname: test\ndescription: Demo\n---\nbody")
    with patch.object(Path, "read_text", side_effect=OSError("bad")):
        with pytest.raises(skill_module.SkillError, match="cannot read skill file"):
            skill_module._load_skill(tmp_path, "broken.md")
