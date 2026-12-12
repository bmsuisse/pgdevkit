from __future__ import annotations

from pathlib import Path

import psycopg
import pytest
from psycopg.sql import SQL, Identifier
from typer.testing import CliRunner

from pgdevkit import migrate
from pgdevkit.cli import app
from tests.test_migrate_mssql import FakeConnection

runner = CliRunner()
TRACKING = "public.schema_migrations"


def _write(directory: Path, name: str, content: str | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    stem = name.removesuffix(".sql").replace("-", "_").replace(".", "_")
    path.write_text(content or f"create table public.t_{stem} (id int);\n", encoding="utf-8")
    return path


@pytest.fixture
def dirs(tmp_path: Path) -> list[Path]:
    base, module = tmp_path / "base", tmp_path / "module"
    _write(base, "2026-01-01_a.sql")
    _write(base, "2026-03-01_c.sql")
    _write(module, "2026-02-01_b.sql")
    return [base, module]


def _recorded(dsn: str, table: str = TRACKING) -> list[str]:
    with psycopg.connect(dsn) as con:
        query = SQL("select filename from {} order by filename").format(Identifier(*table.split(".")))
        return [r[0] for r in con.execute(query)]


def _table_exists(dsn: str, name: str) -> bool:
    with psycopg.connect(dsn) as con:
        row = con.execute("select to_regclass(%s)", (name,)).fetchone()
        return bool(row and row[0])


def test_baseline_creates_the_tracking_table_and_records_every_file_without_running_them(
    clean_db: str, dirs: list[Path]
) -> None:
    result = migrate.baseline_migrations(clean_db, dirs, TRACKING)

    assert result.recorded == ["2026-01-01_a.sql", "2026-02-01_b.sql", "2026-03-01_c.sql"]
    assert result.already_recorded == [] and result.tracking_table_created
    assert _recorded(clean_db) == result.recorded
    assert not _table_exists(clean_db, "public.t_2026_01_01_a")
    assert migrate.pending_migrations(dirs, clean_db, TRACKING) == []


def test_baseline_up_to_records_only_names_up_to_and_including_the_given_one(clean_db: str, dirs: list[Path]) -> None:
    result = migrate.baseline_migrations(clean_db, dirs, TRACKING, up_to="2026-02-01_b.sql")

    assert result.recorded == ["2026-01-01_a.sql", "2026-02-01_b.sql"]
    assert [p.name for p in migrate.pending_migrations(dirs, clean_db, TRACKING)] == ["2026-03-01_c.sql"]


def test_baseline_skips_files_already_recorded_and_keeps_an_existing_tracking_table(
    clean_db: str, dirs: list[Path]
) -> None:
    with psycopg.connect(clean_db, autocommit=True) as con:
        con.execute(
            f"create table {TRACKING} (filename text primary key, applied_at timestamptz not null default now(), "
            "applied_by text not null default current_user, note text default 'kept')"
        )
        con.execute(f"insert into {TRACKING} (filename) values ('2026-01-01_a.sql')")

    result = migrate.baseline_migrations(clean_db, dirs, TRACKING)

    assert result.already_recorded == ["2026-01-01_a.sql"]
    assert result.recorded == ["2026-02-01_b.sql", "2026-03-01_c.sql"]
    assert not result.tracking_table_created
    with psycopg.connect(clean_db) as con:
        assert con.execute(f"select count(*) from {TRACKING} where note = 'kept'").fetchone() == (3,)

    again = migrate.baseline_migrations(clean_db, dirs, TRACKING)
    assert again.recorded == [] and len(again.already_recorded) == 3


def test_baseline_creates_a_missing_tracking_schema(clean_db: str, dirs: list[Path]) -> None:
    result = migrate.baseline_migrations(clean_db, dirs, "myapp.migs")
    assert result.tracking_table_created
    assert _recorded(clean_db, "myapp.migs") == ["2026-01-01_a.sql", "2026-02-01_b.sql", "2026-03-01_c.sql"]


def test_baseline_honours_schema_and_env_filters(clean_db: str, tmp_path: Path) -> None:
    _write(tmp_path, "001_common.sql")
    _write(tmp_path, "002_billing.sql", "create table billing.a (id int);\n")
    _write(tmp_path, "003_grants.prod.sql")

    assert migrate.baseline_migrations(
        clean_db, tmp_path, TRACKING, exclude_schemas=frozenset({"billing"}), env="local_test"
    ).recorded == ["001_common.sql"]


def test_baseline_with_nothing_selected_still_creates_the_tracking_table(clean_db: str, tmp_path: Path) -> None:
    result = migrate.baseline_migrations(clean_db, tmp_path, TRACKING)
    assert result.recorded == [] and result.tracking_table_created
    assert _recorded(clean_db) == []


def test_baseline_rejects_a_tracking_table_that_is_not_schema_dot_table(clean_db: str, dirs: list[Path]) -> None:
    with pytest.raises(ValueError, match=r"schema\.table"):
        migrate.baseline_migrations(clean_db, dirs, "x; drop table y")


def test_cli_baseline_then_apply_runs_only_later_migrations(clean_db: str, dirs: list[Path]) -> None:
    result = runner.invoke(
        app, ["migrate", "baseline", *map(str, dirs), "--url", clean_db, "--up-to", "2026-02-01_b.sql", "--yes"]
    )
    assert result.exit_code == 0, result.output
    assert "Recorded 2 migration(s)" in result.output
    assert "Created public.schema_migrations" in result.output

    again = runner.invoke(
        app, ["migrate", "baseline", *map(str, dirs), "--url", clean_db, "--up-to", "2026-02-01_b.sql", "--yes"]
    )
    assert "Recorded 0 migration(s)" in again.output and "2 already recorded" in " ".join(again.output.split())

    applied = runner.invoke(app, ["migrate", "apply", *map(str, dirs), "--url", clean_db, "--yes"])
    assert applied.exit_code == 0, applied.output
    assert _table_exists(clean_db, "public.t_2026_03_01_c")
    assert not _table_exists(clean_db, "public.t_2026_01_01_a")
    assert not _table_exists(clean_db, "public.t_2026_02_01_b")
    assert _recorded(clean_db) == ["2026-01-01_a.sql", "2026-02-01_b.sql", "2026-03-01_c.sql"]


def test_cli_baseline_uses_the_tracking_table_of_the_first_directory(clean_db: str, dirs: list[Path]) -> None:
    (dirs[0] / "pyproject.toml").write_text('[tool.pgdevkit]\nmigrations_table = "myapp.migs"\n', encoding="utf-8")
    result = runner.invoke(app, ["migrate", "baseline", *map(str, dirs), "--url", clean_db, "--yes"])
    assert result.exit_code == 0, result.output
    assert len(_recorded(clean_db, "myapp.migs")) == 3


def test_cli_baseline_asks_for_confirmation_without_yes(clean_db: str, dirs: list[Path]) -> None:
    result = runner.invoke(app, ["migrate", "baseline", *map(str, dirs), "--url", clean_db], input="n\n")
    assert result.exit_code != 0
    assert not _table_exists(clean_db, TRACKING)


def test_mssql_ensure_tracking_table_creates_schema_and_table_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from pgdevkit import migrate_mssql

    con = FakeConnection()
    monkeypatch.setattr(migrate_mssql, "connect", lambda conninfo: con)

    assert migrate.ensure_tracking_table("conn", "ops.schema_migrations", "mssql") is True
    statements = con.sql()
    assert "create schema [ops]" in statements
    create = next(s for s in statements if s.startswith("create table"))
    assert "[ops].[schema_migrations]" in create and "nvarchar(450)" in create and con.commits == 1

    con.objects = {"[ops].[schema_migrations]"}
    assert migrate.ensure_tracking_table("conn", "ops.schema_migrations", "mssql") is False


def test_mssql_baseline_records_without_executing_migrations(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from pgdevkit import migrate_mssql

    con = FakeConnection(objects={"[dbo].[schema_migrations]"}, applied_rows=[("001_a.sql", "2026-01-01", "sa")])
    monkeypatch.setattr(migrate_mssql, "connect", lambda conninfo: con)
    _write(tmp_path, "001_a.sql", "CREATE TABLE app.a (id int)\n")
    _write(tmp_path, "002_b.sql", "CREATE TABLE app.b (id int)\n")

    result = migrate.baseline_migrations("conn", tmp_path, "dbo.schema_migrations", dialect="mssql")

    assert result.already_recorded == ["001_a.sql"] and result.recorded == ["002_b.sql"]
    assert not any("CREATE TABLE app" in s for s in con.sql())
    inserts = [(s, p) for s, p in con.log if "insert into" in s]
    assert len(inserts) == 1 and inserts[0][1] == ("002_b.sql", "002_b.sql")
