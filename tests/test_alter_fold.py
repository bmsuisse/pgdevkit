from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from pgdevkit.alter import AlterError
from pgdevkit.cli import app
from pgdevkit.parser import parse_directory


def _write(root: Path, rel: str, content: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


@pytest.fixture
def folders(tmp_path: Path) -> tuple[Path, Path]:
    base, ext = tmp_path / "base", tmp_path / "ext"
    _write(base, "1_dim/types/status.sql", "create type dim.status as enum ('new');")
    _write(base, "1_dim/tables/customer.sql", "create table dim.customer (id integer primary key, name text);")
    _write(
        ext,
        "1_dim/tables/customer.alter.sql",
        """
        alter table dim.customer add column if not exists score integer default 0 not null;
        create index if not exists ix_customer_score on dim.customer (score);
    """,
    )
    _write(ext, "1_dim/types/status.alter.sql", "alter type dim.status add value if not exists 'archived';")
    return base, ext


def test_alter_files_fold_into_the_base_objects(folders: tuple[Path, Path]) -> None:
    parsed = parse_directory(list(folders))
    assert [c.name for c in parsed.tables["dim.customer"].columns] == ["id", "name", "score"]
    score = parsed.tables["dim.customer"].columns[2]
    assert (score.data_type, score.is_nullable, score.default) == ("int", False, "0")
    assert "dim.ix_customer_score" in parsed.indexes or any("ix_customer_score" in k for k in parsed.indexes)
    assert parsed.enums["dim.status"].values == ["new", "archived"]


def test_base_alone_is_unchanged(folders: tuple[Path, Path]) -> None:
    assert [c.name for c in parse_directory(folders[0]).tables["dim.customer"].columns] == ["id", "name"]


def test_unknown_target_is_an_error_unless_filtered(folders: tuple[Path, Path]) -> None:
    with pytest.raises(AlterError, match="defined by the scripts"):
        parse_directory([folders[1]])
    parse_directory([folders[1]], schemas=frozenset({"other"}))  # filters may have dropped the owner


def test_existing_column_is_an_error(folders: tuple[Path, Path]) -> None:
    _write(
        folders[1],
        "1_dim/tables/customer.alter.sql",
        "alter table dim.customer add column if not exists name text;",
    )
    with pytest.raises(AlterError, match="already exists"):
        parse_directory(list(folders))


def test_cli_check(folders: tuple[Path, Path]) -> None:
    runner = CliRunner()
    ok = runner.invoke(app, ["check", *map(str, folders)])
    assert ok.exit_code == 0, ok.output
    assert "OK" in ok.output
    bad = runner.invoke(app, ["check", str(folders[1])])
    assert bad.exit_code == 1
    assert "defined by the scripts" in bad.output.replace("\n", "")


def test_two_folders_can_extend_the_same_table(folders: tuple[Path, Path], tmp_path: Path) -> None:
    third = tmp_path / "third"
    _write(third, "1_dim/tables/customer.alter.sql", "alter table dim.customer add column if not exists region text;")
    parsed = parse_directory([*folders, third])
    assert [c.name for c in parsed.tables["dim.customer"].columns] == ["id", "name", "score", "region"]


def test_all_sql_and_permissions_files_do_not_clash(folders: tuple[Path, Path]) -> None:
    for folder in folders:
        _write(folder, "all.sql", "select 1;")
        _write(folder, "100_permissions.sql", "select 1;")
    parse_directory(list(folders))


def test_env_filter_drops_other_environments_alter_files(folders: tuple[Path, Path]) -> None:
    _write(
        folders[1], "1_dim/tables/customer.alter.dev.sql", "alter table dim.customer add column if not exists x int;"
    )
    _write(
        folders[1], "1_dim/tables/customer.alter.prod.sql", "alter table dim.customer add column if not exists x text;"
    )
    with pytest.raises(AlterError, match="already added"):
        parse_directory(list(folders))
    parsed = parse_directory(list(folders), env="prod")
    assert [c.data_type for c in parsed.tables["dim.customer"].columns if c.name == "x"] == ["text"]


def test_a_string_path_is_one_folder(folders: tuple[Path, Path]) -> None:
    assert "dim.customer" in parse_directory(str(folders[0])).tables  # ty: ignore[invalid-argument-type]


def test_same_object_under_a_different_layer_prefix_is_a_clash(folders: tuple[Path, Path]) -> None:
    _write(folders[1], "dim/tables/customer.sql", "create table dim.customer (id integer);")
    with pytest.raises(AlterError, match="also defined"):
        parse_directory(list(folders))
