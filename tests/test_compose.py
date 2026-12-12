from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from pgdevkit.cli import app
from pgdevkit.compose import ComposeError, compose_directories
from pgdevkit.migrate import DuplicateMigrationError, _split_sql

runner = CliRunner()


def _write(root: Path, rel: str, content: str = "select 1;\n") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _tree(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def base(tmp_path: Path) -> Path:
    root = tmp_path / "base"
    _write(root, "01_schema.sql", "create schema app;\n")
    _write(root, "tables/customer.sql", "create table app.customer (id int primary key);\n")
    _write(root, "tables/customer.test_data.json", "[]")
    _write(root, "migrations/2026-01-01_a.sql")
    return root


@pytest.fixture
def module(tmp_path: Path) -> Path:
    root = tmp_path / "module"
    _write(root, "tables/order.sql", "create table app.order (id int primary key);\n")
    _write(root, "tables/customer.alter.sql", "alter table app.customer add column if not exists nick text;\n")
    _write(root, "_migration_scripts/2026-02-01_b.sql")
    return root


def test_copies_all_files_keeping_relative_paths_and_skips_migration_and_ignored_folders(
    base: Path, module: Path, tmp_path: Path
) -> None:
    _write(base, ".worktrees/x/leak.sql")
    _write(base, "node_modules/leak.sql")
    out = tmp_path / "out"

    result = compose_directories([base, module], out)

    assert _tree(out) == {
        "01_schema.sql",
        "tables/customer.sql",
        "tables/customer.test_data.json",
        "tables/customer.alter.sql",
        "tables/order.sql",
    }
    assert sorted(p.as_posix() for p in result.files) == sorted(_tree(out))
    assert result.merged == [] and result.migrations == []
    assert (out / "tables/customer.sql").read_text(encoding="utf-8") == (base / "tables/customer.sql").read_text(
        encoding="utf-8"
    )


def test_merges_migration_folders_of_all_sources_when_asked(base: Path, module: Path, tmp_path: Path) -> None:
    out, mig = tmp_path / "out", tmp_path / "mig"
    result = compose_directories([base, module], out, mig)
    assert _tree(mig) == {"2026-01-01_a.sql", "2026-02-01_b.sql"}
    assert result.migrations == [Path("2026-01-01_a.sql"), Path("2026-02-01_b.sql")]
    assert not (out / "migrations").exists() and not (out / "_migration_scripts").exists()


def test_duplicate_migration_name_is_an_error_and_writes_nothing(base: Path, module: Path, tmp_path: Path) -> None:
    _write(module, "migrations/2026-01-01_a.sql")
    out, mig = tmp_path / "out", tmp_path / "mig"
    with pytest.raises(DuplicateMigrationError):
        compose_directories([base, module], out, mig)
    assert not out.exists() and not mig.exists()


def test_same_path_in_two_folders_is_an_error_naming_both(base: Path, module: Path, tmp_path: Path) -> None:
    _write(module, "tables/customer.sql", "create table app.customer (id int);\n")
    with pytest.raises(ComposeError) as info:
        compose_directories([base, module], tmp_path / "out")
    assert str(base / "tables/customer.sql") in str(info.value)
    assert str(module / "tables/customer.sql") in str(info.value)
    assert not (tmp_path / "out").exists()


def test_alter_files_at_the_same_path_are_concatenated_in_folder_order(
    base: Path, module: Path, tmp_path: Path
) -> None:
    _write(base, "tables/customer.alter.sql", "comment on table app.customer is 'base';\n")
    out = tmp_path / "out"

    result = compose_directories([base, module], out)

    assert result.merged == [Path("tables/customer.alter.sql")]
    assert (out / "tables/customer.alter.sql").read_text(encoding="utf-8") == (
        f"-- from {base.name}\ncomment on table app.customer is 'base';\n\n"
        f"-- from {module.name}\nalter table app.customer add column if not exists nick text;\n"
    )


def test_alter_file_with_env_tag_merges_per_env_path(base: Path, module: Path, tmp_path: Path) -> None:
    _write(base, "tables/customer.alter.prod.sql", "-- p1\n")
    _write(module, "tables/customer.alter.prod.sql", "-- p2\n")
    out = tmp_path / "out"
    compose_directories([base, module], out)
    merged = (out / "tables/customer.alter.prod.sql").read_text(encoding="utf-8")
    assert merged.index("-- p1") < merged.index("-- p2")
    assert (out / "tables/customer.alter.sql").read_text(encoding="utf-8").startswith("alter table")


def test_alter_test_data_patches_are_concatenated_as_one_json_array(base: Path, module: Path, tmp_path: Path) -> None:
    _write(base, "tables/customer.alter.test_data.json", json.dumps([{"id": 1, "nick": "a"}]))
    _write(module, "tables/customer.alter.test_data.json", json.dumps([{"id": 2, "nick": "ü"}]))
    out = tmp_path / "out"
    compose_directories([base, module], out)
    text = (out / "tables/customer.alter.test_data.json").read_text(encoding="utf-8")
    assert json.loads(text) == [{"id": 1, "nick": "a"}, {"id": 2, "nick": "ü"}]
    assert "ü" in text


@pytest.mark.parametrize("bad", ['{"id": 1}', "[1, 2]", "[{]"])
def test_patch_data_must_be_a_json_array_of_objects(base: Path, module: Path, tmp_path: Path, bad: str) -> None:
    _write(base, "tables/customer.alter.test_data.json", "[]")
    _write(module, "tables/customer.alter.test_data.json", bad)
    with pytest.raises(ComposeError, match=r"customer\.alter\.test_data\.json"):
        compose_directories([base, module], tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_plain_test_data_json_at_the_same_path_is_still_a_clash(base: Path, module: Path, tmp_path: Path) -> None:
    _write(module, "tables/customer.test_data.json", "[]")
    with pytest.raises(ComposeError):
        compose_directories([base, module], tmp_path / "out")


def test_output_must_be_new_or_empty_unless_forced(base: Path, module: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    _write(out, "stale.sql")
    with pytest.raises(ComposeError, match="not empty"):
        compose_directories([base, module], out)
    assert _tree(out) == {"stale.sql"}

    compose_directories([base, module], out, force=True)
    assert "stale.sql" not in _tree(out) and "01_schema.sql" in _tree(out)

    empty = tmp_path / "empty"
    empty.mkdir()
    compose_directories([base, module], empty)
    assert "01_schema.sql" in _tree(empty)


def test_migrations_output_must_be_new_or_empty_unless_forced(base: Path, module: Path, tmp_path: Path) -> None:
    mig = tmp_path / "mig"
    _write(mig, "old.sql")
    with pytest.raises(ComposeError, match="migrations output"):
        compose_directories([base, module], tmp_path / "out", mig)
    assert not (tmp_path / "out").exists()
    compose_directories([base, module], tmp_path / "out", mig, force=True)
    assert _tree(mig) == {"2026-01-01_a.sql", "2026-02-01_b.sql"}


def test_output_overlapping_a_source_is_refused_even_with_force(base: Path, module: Path) -> None:
    for out in (base / "composed", base, base.parent):
        with pytest.raises(ComposeError, match="overlap"):
            compose_directories([base, module], out, force=True)
    assert (base / "01_schema.sql").exists()


def test_migrations_output_may_live_inside_the_output_folder(base: Path, module: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    compose_directories([base, module], out, out / "_migration_scripts")
    assert "_migration_scripts/2026-02-01_b.sql" in _tree(out)


def test_missing_source_and_no_source_are_errors(base: Path, tmp_path: Path) -> None:
    with pytest.raises(ComposeError, match="is not a directory"):
        compose_directories([base, tmp_path / "nope"], tmp_path / "out")
    with pytest.raises(ComposeError, match="at least one"):
        compose_directories([], tmp_path / "out")


def test_env_and_schema_filters_select_files(base: Path, module: Path, tmp_path: Path) -> None:
    _write(base, "grants.prod.sql")
    _write(base, "billing.sql", "create table billing.a (id int);\n")
    _write(module, "reporting.sql", "create table reporting.a (id int);\n")
    _write(module, "_migration_scripts/2026-03-01_prod.prod.sql")
    out = tmp_path / "out"

    compose_directories(
        [base, module],
        out,
        tmp_path / "mig",
        env="local_test",
        exclude_schemas=frozenset({"billing"}),
    )

    tree = _tree(out)
    assert "grants.prod.sql" not in tree and "billing.sql" not in tree and "reporting.sql" in tree
    assert "2026-03-01_prod.prod.sql" not in _tree(tmp_path / "mig")


def test_single_source_works_as_a_plain_copy(base: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    compose_directories([base], out)
    assert _tree(out) == {"01_schema.sql", "tables/customer.sql", "tables/customer.test_data.json"}


def test_cli_compose_reports_counts_and_exit_codes(base: Path, module: Path, tmp_path: Path) -> None:
    out, mig = tmp_path / "out", tmp_path / "mig"
    result = runner.invoke(
        app, ["compose", str(base), str(module), "--out", str(out), "--migrations-out", str(mig), "--env", "prod"]
    )
    assert result.exit_code == 0, result.output
    text = " ".join(result.output.split())
    assert "Wrote 5 file(s)" in text and "Wrote 2 migration(s)" in text

    again = runner.invoke(app, ["compose", str(base), str(module), "--out", str(out)])
    assert again.exit_code == 2 and "not empty" in " ".join(again.output.split())
    assert runner.invoke(app, ["compose", str(base), str(module), "--out", str(out), "--force"]).exit_code == 0

    _write(module, "tables/customer.sql")
    clash = runner.invoke(app, ["compose", str(base), str(module), "--out", str(tmp_path / "o2")])
    assert clash.exit_code == 2 and "exists in several folders" in " ".join(clash.output.split())


def test_parts_without_a_final_semicolon_do_not_fuse(tmp_path: Path) -> None:
    base, module, out = tmp_path / "base", tmp_path / "module", tmp_path / "out"
    _write(
        base, "tables/customer.alter.sql", "alter table app.customer add column if not exists a int -- no semicolon\n"
    )
    _write(module, "tables/customer.alter.sql", "alter table app.customer add column if not exists b int")
    compose_directories([base, module], out)
    merged = (out / "tables/customer.alter.sql").read_text(encoding="utf-8")
    statements = [stmt for stmt in _split_sql(merged) if "alter table" in stmt]
    assert len(statements) == 2
    assert all(stmt.count("alter table") == 1 for stmt in statements)
