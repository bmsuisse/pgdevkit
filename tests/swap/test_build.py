"""Contract tests for pgdevkit.swap.build (AC4: resume and restart, one transaction per file)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import psycopg
import pytest

from tests.swap.conftest import Env, lit


def _setup(swap_mod: Callable[[str], Any], env: Env) -> tuple[Any, Any, str, str, dict[str, str]]:
    build = swap_mod("build")
    progress = swap_mod("progress").BuildProgress(env.tracking_table())
    progress.ensure(env.main)
    live = env.schema("b")
    return build, progress, live, env.shadow(live), {live: env.shadow(live)}


def _step(swap_mod: Callable[[str], Any], name: str, fp: str, sql: str) -> Any:
    return swap_mod("plan").BuildStep(name=name, fingerprint=fp, sql=sql)


def test_fresh_build_creates_shadow_runs_steps_in_order_and_leaves_live_alone(
    swap_mod: Callable[[str], Any], env: Env
) -> None:
    build, progress, live, shadow, mapping = _setup(swap_mod, env)
    env.make_marked_schema(live, "old")
    steps = [
        _step(swap_mod, "1", "f1", f"CREATE TABLE {shadow}.a (id int)"),
        _step(swap_mod, "2", "f2", f"CREATE VIEW {shadow}.v AS SELECT id FROM {shadow}.a"),
    ]

    ran = build.build_shadow(env.main, steps, mapping, progress)

    assert ran == ["1", "2"]
    assert env.rows(f"SELECT count(*) FROM {shadow}.v") == [(0,)]
    assert env.marker(live) == "old"
    assert env.rows(f"SELECT to_regclass('{live}.a')") == [(None,)]


def test_failed_file_keeps_earlier_files_and_next_run_resumes_at_the_failed_file(
    swap_mod: Callable[[str], Any], env: Env
) -> None:
    build, progress, _live, shadow, mapping = _setup(swap_mod, env)
    ext = env.table("ext")  # created only after the first failure
    steps = [
        _step(swap_mod, "1", "f1", f"CREATE TABLE {shadow}.a (id int)"),
        _step(
            swap_mod,
            "2",
            "f2",
            f"CREATE TABLE {shadow}.partial (id int); CREATE TABLE {shadow}.b AS SELECT * FROM {ext}",
        ),
        _step(swap_mod, "3", "f3", f"CREATE TABLE {shadow}.c (id int)"),
    ]

    with pytest.raises(psycopg.Error):
        build.build_shadow(env.main, steps, mapping, progress)

    # file 1 committed on its own; the failed file left nothing behind; file 3 never ran
    assert env.rows(f"SELECT to_regclass('{shadow}.a') IS NOT NULL") == [(True,)]
    assert env.rows(f"SELECT to_regclass('{shadow}.partial')") == [(None,)]
    assert env.rows(f"SELECT to_regclass('{shadow}.c')") == [(None,)]

    env.main.execute(lit(f"CREATE TABLE {ext} (id int)"))
    ran = build.build_shadow(env.main, steps, mapping, progress)

    assert ran == ["2", "3"]  # file 1 was not run again (it would fail: table exists)
    assert env.rows(f"SELECT to_regclass('{shadow}.c') IS NOT NULL") == [(True,)]


@pytest.mark.parametrize("leftover", ["recorded-run", "no-record"])
def test_changed_fingerprint_or_unknown_leftover_restarts_and_drops_shadow(
    swap_mod: Callable[[str], Any], env: Env, leftover: str
) -> None:
    build, progress, _live, shadow, mapping = _setup(swap_mod, env)
    steps = [
        _step(swap_mod, "1", "f1", f"CREATE TABLE {shadow}.a (id int)"),
        _step(swap_mod, "2", "f2", f"CREATE TABLE {shadow}.b (id int)"),
    ]
    if leftover == "recorded-run":
        build.build_shadow(env.main, steps, mapping, progress)
    else:
        env.main.execute(lit(f"CREATE SCHEMA {shadow}"))
    env.main.execute(lit(f"CREATE TABLE {shadow}.sentinel (id int)"))

    changed = [_step(swap_mod, "1", "f1-CHANGED", f"CREATE TABLE {shadow}.a2 (id int)"), steps[1]]
    ran = build.build_shadow(env.main, changed, mapping, progress)

    assert ran == ["1", "2"]
    assert env.rows(f"SELECT to_regclass('{shadow}.sentinel')") == [(None,)]
    assert env.rows(f"SELECT to_regclass('{shadow}.a')") == [(None,)]
    assert env.rows(f"SELECT to_regclass('{shadow}.a2') IS NOT NULL") == [(True,)]


def test_non_autocommit_connection_raises_value_error(swap_mod: Callable[[str], Any], env: Env) -> None:
    build, progress, _live, shadow, mapping = _setup(swap_mod, env)
    conn = env.connect(autocommit=False)
    with pytest.raises(ValueError, match="autocommit"):
        build.build_shadow(conn, [_step(swap_mod, "1", "f1", "SELECT 1")], mapping, progress)
    assert not env.exists(shadow)


def test_build_restarts_when_a_recorded_shadow_schema_no_longer_exists(
    swap_mod: Callable[[str], Any], env: Env
) -> None:
    build, progress, _live, shadow, mapping = _setup(swap_mod, env)
    steps = [
        _step(swap_mod, "1", "f1", f"CREATE TABLE {shadow}.a (id int)"),
        _step(swap_mod, "2", "f2", f"CREATE TABLE {shadow}.b (id int)"),
    ]
    build.build_shadow(env.main, steps, mapping, progress)
    env.main.execute(lit(f"DROP SCHEMA {shadow} CASCADE"))

    ran = build.build_shadow(env.main, steps, mapping, progress)

    assert ran == ["1", "2"]
    assert env.rows(f"SELECT to_regclass('{shadow}.b') IS NOT NULL") == [(True,)]


def test_function_bodies_are_not_validated_while_building(swap_mod: Callable[[str], Any], env: Env) -> None:
    build, progress, _live, shadow, mapping = _setup(swap_mod, env)
    steps = [
        _step(
            swap_mod,
            "1",
            "f1",
            f"CREATE FUNCTION {shadow}.f() RETURNS int LANGUAGE sql AS $$ SELECT {shadow}.not_yet() $$",
        ),
        _step(swap_mod, "2", "f2", f"CREATE FUNCTION {shadow}.not_yet() RETURNS int LANGUAGE sql AS $$ SELECT 1 $$"),
    ]

    assert build.build_shadow(env.main, steps, mapping, progress) == ["1", "2"]
