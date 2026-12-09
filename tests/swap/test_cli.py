"""Contract tests for `pgdb swap build` (AC7 for existing commands)."""

from __future__ import annotations

import re
from pathlib import Path

from typer.testing import CliRunner

from pgdevkit.cli import app
from tests.swap.conftest import Env

runner = CliRunner()


def _plain(output: str) -> str:
    """CI forces colour, and rich then puts escape codes inside an option name."""
    return re.sub(r"\x1b\[[0-9;]*m", "", output)


def _dir_with_sql(tmp_path: Path) -> Path:
    d = tmp_path / "sql"
    d.mkdir()
    # created in reverse name order on purpose; "02_a" sorts before "10_b"
    (d / "10_b.sql").write_text("CREATE TABLE app.bbb (id int);\n")
    (d / "notes.txt").write_text("CREATE TABLE app.ignored (id int);\n")
    (d / "02_a.sql").write_text("CREATE TABLE app.aaa (id int);\n")
    return d


def test_dry_run_prints_rewritten_sql_in_name_order_without_connecting(tmp_path: Path) -> None:
    d = _dir_with_sql(tmp_path)

    result = runner.invoke(
        app,
        ["swap", "build", str(d), "--schema", "app", "--dry-run", "--url", "postgresql://nobody@127.0.0.1:1/none"],
    )

    assert result.exit_code == 0, result.output
    out = result.output
    assert "app__shadow.aaa" in out
    assert "app__shadow.bbb" in out
    assert out.index("app__shadow.aaa") < out.index("app__shadow.bbb")
    assert "app.aaa" not in out
    assert "ignored" not in out


def test_dry_run_needs_no_url(tmp_path: Path) -> None:
    result = runner.invoke(app, ["swap", "build", str(_dir_with_sql(tmp_path)), "--schema", "app", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "app__shadow.aaa" in result.output


def test_paths_keep_the_given_order_and_directories_expand_in_place(tmp_path: Path) -> None:
    d = _dir_with_sql(tmp_path)
    z = tmp_path / "z.sql"
    z.write_text("CREATE TABLE app.zzz (id int);\n")

    result = runner.invoke(app, ["swap", "build", str(z), str(d), "--schema", "app", "--dry-run"])

    assert result.exit_code == 0, result.output
    positions = [result.output.index(f"app__shadow.{n}") for n in ("zzz", "aaa", "bbb")]
    assert positions == sorted(positions)


def test_several_schema_options_are_all_mapped(tmp_path: Path) -> None:
    f = tmp_path / "1.sql"
    f.write_text("CREATE VIEW b.v AS SELECT * FROM a.t;\n")

    result = runner.invoke(app, ["swap", "build", str(f), "--schema", "a", "--schema", "b", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "b__shadow.v" in result.output
    assert "a__shadow.t" in result.output


def test_missing_url_without_dry_run_is_an_error(tmp_path: Path) -> None:
    result = runner.invoke(app, ["swap", "build", str(_dir_with_sql(tmp_path)), "--schema", "app"])
    assert result.exit_code != 0
    assert "--url" in _plain(result.output)


def test_schema_option_is_required(tmp_path: Path) -> None:
    result = runner.invoke(app, ["swap", "build", str(_dir_with_sql(tmp_path)), "--dry-run"])
    assert result.exit_code == 2
    assert "--schema" in _plain(result.output)


def test_build_against_a_database_swaps_the_schema_in(env: Env, postgres_dsn: str, tmp_path: Path) -> None:
    live = env.schema("cli")
    env.make_marked_schema(live, "old")
    f = tmp_path / "1.sql"
    f.write_text(f"CREATE TABLE {live}.fresh (id int); INSERT INTO {live}.fresh VALUES (5);\n")

    result = runner.invoke(
        app,
        [
            "swap",
            "build",
            str(f),
            "--schema",
            live,
            "--url",
            postgres_dsn,
            "--tracking-table",
            env.tracking_table(),
            "--lock-timeout",
            "200ms",
        ],
    )

    assert result.exit_code == 0, result.output
    assert env.rows(f"SELECT id FROM {live}.fresh") == [(5,)]
    assert env.rows(f"SELECT to_regclass('{live}.marker')") == [(None,)]
    assert not env.exists(env.shadow(live))
    assert not env.exists(env.old(live))


def test_ac7_existing_commands_are_still_listed() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "migrate" in result.output
    assert "compare" in result.output
