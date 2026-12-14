"""Stats of a project built from several database folders: each table's stats live in the folder that defines it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from pgdevkit import stats
from pgdevkit.cli import app
from pgdevkit.parser import parse_directory

runner = CliRunner()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _entry(rows: int) -> dict[str, object]:
    return {"row_count": rows, "row_count_exact": True, "table_bytes": 1, "index_bytes": 1, "total_bytes": 2}


@pytest.fixture
def folders(tmp_path: Path) -> tuple[Path, Path]:
    base, module = tmp_path / "base", tmp_path / "module"
    _write(base / "4_editing" / "tables" / "task.sql", "CREATE TABLE editing.task (id int PRIMARY KEY);")
    _write(module / "4_editing" / "tables" / "task_comment.sql", "CREATE TABLE editing.task_comment (id int);")
    return base, module


def test_table_folder_is_the_folder_of_the_layer_file(folders: tuple[Path, Path]) -> None:
    base, module = folders
    parsed = parse_directory([base, module])
    assert parsed.table_folders == {"editing.task": base, "editing.task_comment": module}


def test_a_layer_file_wins_over_a_migration_of_an_earlier_folder(folders: tuple[Path, Path]) -> None:
    base, module = folders
    # The base migration made the table before it moved to the module: history, not ownership.
    _write(
        base / "_migration_scripts" / "2026-07-18_comment.sql",
        "CREATE TABLE IF NOT EXISTS editing.task_comment (id int);",
    )
    _write(base / "_migration_scripts" / "2026-07-19_only_here.sql", "CREATE TABLE editing.only_in_migration (id int);")
    parsed = parse_directory([base, module])
    assert parsed.table_folders["editing.task_comment"] == module
    assert parsed.table_folders["editing.only_in_migration"] == base


def test_first_layer_file_keeps_the_table(folders: tuple[Path, Path]) -> None:
    base, module = folders
    _write(module / "4_editing" / "tables" / "task_copy.sql", "CREATE TABLE editing.task (id int PRIMARY KEY);")
    assert parse_directory([base, module]).table_folders["editing.task"] == base


def test_table_folders_puts_unknown_tables_into_the_base(folders: tuple[Path, Path]) -> None:
    base, module = folders
    got = stats.table_folders([base, module], ["editing.task_comment", "public.by_hand"])
    assert got == {"editing.task_comment": module, "public.by_hand": base}


def test_write_stats_splits_by_owner_and_prunes(folders: tuple[Path, Path]) -> None:
    base, module = folders
    tables = {"editing.task": _entry(1), "editing.task_comment": _entry(2)}
    columns = {
        "editing.task": {"id": {"data_type": "integer"}},
        "editing.task_comment": {"id": {"data_type": "integer"}},
    }
    owners = {"editing.task": base, "editing.task_comment": module}
    # The layout before the split: everything in the base, plus a leftover column file nobody lists.
    _write(base / "_stats" / "_tables.json", json.dumps({**tables, "editing.gone": _entry(9)}))
    _write(base / "_stats" / "editing.task_comment.json", "{}")
    _write(base / "_stats" / "editing.orphan.json", "{}")

    stats.write_stats([base, module], tables, columns, prune=True, owners=owners)

    assert list(json.loads((base / "_stats" / "_tables.json").read_text())) == ["editing.task"]
    assert list(json.loads((module / "_stats" / "_tables.json").read_text())) == ["editing.task_comment"]
    assert sorted(p.name for p in (base / "_stats").glob("*.json")) == ["_tables.json", "editing.task.json"]
    assert json.loads((module / "_stats" / "editing.task_comment.json").read_text()) == columns["editing.task_comment"]


def test_partial_update_moves_the_entry_of_the_table_it_touches(folders: tuple[Path, Path]) -> None:
    base, module = folders
    _write(base / "_stats" / "_tables.json", json.dumps({"editing.task": _entry(1), "editing.task_comment": _entry(5)}))
    _write(base / "_stats" / "editing.task_comment.json", "{}")

    stats.write_stats(
        [base, module],
        {"editing.task_comment": _entry(6)},
        {"editing.task_comment": {"id": {"data_type": "integer"}}},
        owners={"editing.task_comment": module},
    )

    assert list(json.loads((base / "_stats" / "_tables.json").read_text())) == ["editing.task"]  # kept, not touched
    assert not (base / "_stats" / "editing.task_comment.json").exists()
    assert json.loads((module / "_stats" / "_tables.json").read_text())["editing.task_comment"]["row_count"] == 6


def test_a_folder_that_owns_nothing_gets_no_stats_directory(folders: tuple[Path, Path]) -> None:
    base, module = folders
    stats.write_stats(
        [base, module], {"editing.task": _entry(1)}, {"editing.task": {}}, prune=True, owners={"editing.task": base}
    )
    assert not (module / "_stats").exists()


def test_several_folders_need_owners(folders: tuple[Path, Path]) -> None:
    with pytest.raises(ValueError, match="owners"):
        stats.write_stats(list(folders), {}, {})


def test_read_stats_merges_the_folders_and_finds_column_files_of_a_split_in_progress(tmp_path: Path) -> None:
    base, module = tmp_path / "base", tmp_path / "module"
    # What `update-stats <base>` left before the split: the entry in the base, the column file where the table went.
    _write(base / "_stats" / "_tables.json", json.dumps({"editing.task": _entry(1), "editing.task_comment": _entry(2)}))
    _write(base / "_stats" / "editing.task.json", json.dumps({"id": {"data_type": "integer"}}))
    _write(module / "_stats" / "editing.task_comment.json", json.dumps({"note": {"data_type": "text"}}))
    _write(module / "_stats" / "_tables.json", json.dumps({"editing.module_only": _entry(3)}))

    got = stats.read_stats([base, module], [])

    assert list(got) == ["editing.module_only", "editing.task", "editing.task_comment"]
    assert got["editing.task_comment"]["columns"] == {"note": {"data_type": "text"}}
    assert got["editing.task"]["columns"] == {"id": {"data_type": "integer"}}
    assert "columns" not in got["editing.module_only"]
    assert "columns" not in stats.read_stats([base, module], ["editing.task"], columns=False)["editing.task"]
    with pytest.raises(KeyError):
        stats.read_stats([base, module], ["editing.nope"])


def test_get_stats_cli_takes_several_folders_then_tables(tmp_path: Path) -> None:
    base, module = tmp_path / "base", tmp_path / "module"
    _write(base / "_stats" / "_tables.json", json.dumps({"editing.task": _entry(1)}))
    _write(module / "_stats" / "_tables.json", json.dumps({"editing.task_comment": _entry(2)}))
    _write(module / "_stats" / "editing.task_comment.json", json.dumps({"note": {"data_type": "text"}}))

    r = runner.invoke(app, ["get-stats", str(base), str(module), "editing.task_comment"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.stdout)["editing.task_comment"]["columns"] == {"note": {"data_type": "text"}}

    r = runner.invoke(app, ["get-stats", str(base), str(module), "--no-columns"])
    assert list(json.loads(r.stdout)) == ["editing.task", "editing.task_comment"]

    assert runner.invoke(app, ["get-stats", str(base), str(module), "editing.nope"]).exit_code == 2


def test_get_stats_cli_defaults_to_the_folders_of_pyproject(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(tmp_path / "pyproject.toml", '[tool.pgdevkit]\nname = "x"\ndatabase_dirs = ["core/db", "mod/db"]\n')
    _write(tmp_path / "core" / "db" / "_stats" / "_tables.json", json.dumps({"public.a": _entry(1)}))
    _write(tmp_path / "mod" / "db" / "_stats" / "_tables.json", json.dumps({"public.b": _entry(2)}))
    monkeypatch.chdir(tmp_path)

    r = runner.invoke(app, ["get-stats", "--no-columns"])

    assert r.exit_code == 0, r.output
    assert list(json.loads(r.stdout)) == ["public.a", "public.b"]
