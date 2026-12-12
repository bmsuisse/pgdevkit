from __future__ import annotations

from pathlib import Path

import psycopg
import pytest
from typer.testing import CliRunner

from pgdevkit.cli import app
from pgdevkit.migrate import (
    DuplicateMigrationError,
    find_migration_file,
    list_migration_files,
    pending_migrations,
)

runner = CliRunner()


def _write(directory: Path, name: str, content: str = "select 1;\n") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(content, encoding="utf-8")
    return path


@pytest.fixture
def two_dirs(tmp_path: Path) -> tuple[Path, Path]:
    base, module = tmp_path / "base", tmp_path / "module"
    _write(base, "2026-01-01_a.sql", "create table public.base_a (id int);\n")
    _write(base, "2026-03-01_c.sql", "create table public.base_c (id int);\n")
    _write(module, "2026-02-01_b.sql", "create table public.module_b (id int);\n")
    return base, module


def test_files_of_all_directories_are_ordered_globally_by_name(two_dirs: tuple[Path, Path]) -> None:
    base, module = two_dirs
    assert [p.name for p in list_migration_files([base, module])] == [
        "2026-01-01_a.sql",
        "2026-02-01_b.sql",
        "2026-03-01_c.sql",
    ]
    assert list_migration_files([module, base]) == list_migration_files([base, module])


def test_one_directory_works_as_path_or_sequence(two_dirs: tuple[Path, Path]) -> None:
    base, _ = two_dirs
    assert list_migration_files(base) == list_migration_files([base]) == sorted(base.glob("*.sql"))


def test_a_missing_directory_contributes_nothing(two_dirs: tuple[Path, Path], tmp_path: Path) -> None:
    base, _ = two_dirs
    assert list_migration_files([base, tmp_path / "nope"]) == list_migration_files(base)


def test_same_name_in_two_directories_is_an_error_naming_both_paths(two_dirs: tuple[Path, Path]) -> None:
    base, module = two_dirs
    _write(module, "2026-01-01_a.sql")
    with pytest.raises(DuplicateMigrationError) as info:
        list_migration_files([base, module])
    assert info.value.first == base / "2026-01-01_a.sql"
    assert info.value.second == module / "2026-01-01_a.sql"
    assert str(base) in str(info.value) and str(module) in str(info.value)


def test_duplicate_is_detected_even_if_a_filter_would_drop_one_of_them(two_dirs: tuple[Path, Path]) -> None:
    base, module = two_dirs
    _write(module, "2026-01-01_a.sql", "create table billing.t (id int);\n")
    with pytest.raises(DuplicateMigrationError):
        list_migration_files([base, module], exclude_schemas=frozenset({"billing"}))


def test_schema_and_env_filters_apply_across_directories(tmp_path: Path) -> None:
    base, module = tmp_path / "base", tmp_path / "module"
    _write(base, "001_common.sql")
    _write(base, "002_billing.sql", "create table billing.a (id int);\n")
    _write(module, "003_reporting.sql", "create table reporting.a (id int);\n")
    _write(module, "004_grants.prod.sql")
    _write(module, "005_other.staging.sql")

    assert [p.name for p in list_migration_files([base, module], schemas=frozenset({"reporting"}))] == [
        "001_common.sql",
        "003_reporting.sql",
        "004_grants.prod.sql",
        "005_other.staging.sql",
    ]
    assert [
        p.name for p in list_migration_files([base, module], exclude_schemas=frozenset({"billing"}), env="prod")
    ] == [
        "001_common.sql",
        "003_reporting.sql",
        "004_grants.prod.sql",
    ]


def test_find_migration_file_looks_in_every_directory(two_dirs: tuple[Path, Path]) -> None:
    base, module = two_dirs
    assert find_migration_file([base, module], "2026-02-01_b.sql") == module / "2026-02-01_b.sql"
    with pytest.raises(FileNotFoundError, match=r"nope\.sql"):
        find_migration_file([base, module], "nope.sql")


def test_pending_migrations_merges_directories(clean_db: str, two_dirs: tuple[Path, Path]) -> None:
    base, module = two_dirs
    with psycopg.connect(clean_db, autocommit=True) as con:
        con.execute(
            "create table public.schema_migrations (filename text primary key, "
            "applied_at timestamptz not null default now(), applied_by text not null default current_user)"
        )
        con.execute("insert into public.schema_migrations (filename) values ('2026-01-01_a.sql')")
    pending = pending_migrations([base, module], clean_db, "public.schema_migrations")
    assert [p.name for p in pending] == ["2026-02-01_b.sql", "2026-03-01_c.sql"]


def test_cli_rejects_duplicates_and_missing_directories_before_connecting(
    two_dirs: tuple[Path, Path], tmp_path: Path
) -> None:
    base, module = two_dirs
    _write(module, "2026-01-01_a.sql")
    for command in ("check", "apply", "baseline"):
        result = runner.invoke(app, ["migrate", command, str(base), str(module), "--url", "postgresql://x/y"])
        assert result.exit_code == 2, command
        assert "2026-01-01_a.sql" in result.output

    result = runner.invoke(app, ["migrate", "check", str(base), str(tmp_path / "nope"), "--url", "postgresql://x/y"])
    assert result.exit_code == 2
    assert "is not a directory" in " ".join(result.output.split())


def test_cli_apply_runs_pending_files_of_all_directories_in_order(clean_db: str, two_dirs: tuple[Path, Path]) -> None:
    base, module = two_dirs
    _write(base, "000_tracking.sql", _TRACKING)
    result = runner.invoke(app, ["migrate", "apply", str(base), str(module), "--url", clean_db, "--yes"])
    assert result.exit_code == 0, result.output

    with psycopg.connect(clean_db) as con:
        rows = con.execute("select filename from public.schema_migrations order by applied_at, filename").fetchall()
        tables = {r[0] for r in con.execute("select tablename from pg_tables where schemaname = 'public'")}
    assert [r[0] for r in rows] == [
        "000_tracking.sql",
        "2026-01-01_a.sql",
        "2026-02-01_b.sql",
        "2026-03-01_c.sql",
    ]
    assert {"base_a", "module_b", "base_c"} <= tables

    result = runner.invoke(app, ["migrate", "check", str(base), str(module), "--url", clean_db])
    assert result.exit_code == 0 and "0 pending" in result.output


def test_cli_apply_file_matches_a_name_across_directories(clean_db: str, two_dirs: tuple[Path, Path]) -> None:
    base, module = two_dirs
    _write(base, "000_tracking.sql", _TRACKING)
    runner.invoke(app, ["migrate", "apply", str(base), "--file", "000_tracking.sql", "--url", clean_db, "--yes"])

    result = runner.invoke(
        app, ["migrate", "apply", str(base), str(module), "--file", "2026-02-01_b.sql", "--url", clean_db, "--yes"]
    )
    assert result.exit_code == 0, result.output
    with psycopg.connect(clean_db) as con:
        names = [r[0] for r in con.execute("select filename from public.schema_migrations order by filename")]
        assert names == ["000_tracking.sql", "2026-02-01_b.sql"]
        assert con.execute("select to_regclass('public.module_b')").fetchone() == ("module_b",)
        assert con.execute("select to_regclass('public.base_a')").fetchone() == (None,)

    missing = runner.invoke(
        app, ["migrate", "apply", str(base), str(module), "--file", "nope.sql", "--url", clean_db, "--yes"]
    )
    assert missing.exit_code == 2 and "nope.sql" in missing.output


_TRACKING = """\
create table public.schema_migrations (
    filename text primary key,
    applied_at timestamptz not null default now(),
    applied_by text not null default current_user
);
"""
