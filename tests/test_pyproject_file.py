from __future__ import annotations

from pathlib import Path

from pgdevkit.migrate import default_tracking_table
from pgdevkit.pyproject_file import find_pyproject
from pgdevkit.testdb.config import load_config


def _workspace(tmp_path: Path) -> Path:
    """repo root with [tool.pgdevkit], and a workspace member whose own pyproject.toml has none."""
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pgdevkit]\nname = "mdm"\ndatabase_dirs = ["database", "app/database"]\n'
        'migrations_table = "dim.migrations"\n',
        encoding="utf-8",
    )
    member = tmp_path / "app"
    (member / "tests").mkdir(parents=True)
    (member / "pyproject.toml").write_text('[project]\nname = "app"\n', encoding="utf-8")
    return member


def test_member_without_section_finds_the_root_configuration(tmp_path: Path) -> None:
    member = _workspace(tmp_path)

    assert find_pyproject(member / "tests") == tmp_path / "pyproject.toml"
    config = load_config(member)
    assert config.root == tmp_path
    assert config.name == "mdm"
    assert config.database_dirs == ("database", "app/database")
    assert default_tracking_table(member) == "dim.migrations"


def test_nearest_section_wins_over_a_farther_one(tmp_path: Path) -> None:
    member = _workspace(tmp_path)
    (member / "pyproject.toml").write_text('[tool.pgdevkit]\nname = "inner"\n', encoding="utf-8")

    assert load_config(member).name == "inner"


def test_without_any_section_the_nearest_pyproject_is_used(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "outer"\n', encoding="utf-8")
    member = tmp_path / "app"
    member.mkdir()
    (member / "pyproject.toml").write_text('[project]\nname = "app"\n', encoding="utf-8")

    assert find_pyproject(member) == member / "pyproject.toml"
    assert load_config(member).root == member


def test_invalid_pyproject_is_skipped_when_looking_for_the_section(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[tool.pgdevkit]\nname = "root"\n', encoding="utf-8")
    member = tmp_path / "app"
    member.mkdir()
    (member / "pyproject.toml").write_text("not = [valid", encoding="utf-8")

    assert find_pyproject(member) == tmp_path / "pyproject.toml"
