from __future__ import annotations

from pathlib import Path

import pytest

from pgdevkit.testdb.config import load_config


def test_defaults_when_no_pyproject(tmp_path: Path) -> None:
    project = tmp_path / "myproj"
    project.mkdir()
    config = load_config(project)
    assert config.name == "myproj"
    assert config.database_dir == "database"
    assert config.env_prefix == "MYPROJ_"
    assert config.extensions == ()
    assert config.root == project


def test_reads_tool_pgdevkit_section(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        """
[tool.pgdevkit]
name = "mdmapp"
database_dir = "db"
env_prefix = "MDM_"
extensions = ["vector"]
""",
        encoding="utf-8",
    )
    config = load_config(tmp_path)
    assert config.name == "mdmapp"
    assert config.database_dir == "db"
    assert config.env_prefix == "MDM_"
    assert config.extensions == ("vector",)


def test_env_prefix_defaults_from_name(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[tool.pgdevkit]\nname = "ccmt"\n', encoding="utf-8")
    config = load_config(tmp_path)
    assert config.env_prefix == "CCMT_"


def test_searches_upward_for_pyproject(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[tool.pgdevkit]\nname = "root_project"\n', encoding="utf-8")
    subdir = tmp_path / "src" / "nested"
    subdir.mkdir(parents=True)
    config = load_config(subdir)
    assert config.name == "root_project"
    assert config.root == tmp_path


def test_explicit_empty_name_falls_back_to_root_name(tmp_path: Path) -> None:
    project = tmp_path / "myproj"
    project.mkdir()
    (project / "pyproject.toml").write_text('[tool.pgdevkit]\nname = ""\n', encoding="utf-8")
    config = load_config(project)
    assert config.name == "myproj"


def test_extensions_must_be_a_list(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[tool.pgdevkit]\nname = "x"\nextensions = "vector"\n', encoding="utf-8")
    with pytest.raises(TypeError, match="extensions"):
        load_config(tmp_path)


def test_extra_db_suffixes_defaults_empty(tmp_path: Path) -> None:
    project = tmp_path / "myproj"
    project.mkdir()
    config = load_config(project)
    assert config.extra_db_suffixes == ()


def test_reads_extra_db_suffixes(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pgdevkit]\nname = "ccmt"\nextra_db_suffixes = ["_onetrade"]\n', encoding="utf-8"
    )
    config = load_config(tmp_path)
    assert config.extra_db_suffixes == ("_onetrade",)


def test_extra_db_suffixes_must_be_a_list(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pgdevkit]\nname = "x"\nextra_db_suffixes = "_onetrade"\n', encoding="utf-8"
    )
    with pytest.raises(TypeError, match="extra_db_suffixes"):
        load_config(tmp_path)


def test_database_dirs_lists_the_folders_base_first(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pgdevkit]\nname = "app"\ndatabase_dirs = ["core/database", "apps/bms/database"]\n', encoding="utf-8"
    )
    config = load_config(tmp_path)
    assert config.database_dirs == ("core/database", "apps/bms/database")
    assert config.database_dir == "core/database"


def test_database_dir_and_database_dirs_together_are_an_error(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pgdevkit]\nname = "app"\ndatabase_dir = "a"\ndatabase_dirs = ["a"]\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="either"):
        load_config(tmp_path)
