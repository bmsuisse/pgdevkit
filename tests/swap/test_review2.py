"""Second review round: resume order, empty plans, tracking table placement, dependent types, locks, E'' bodies."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from pgdevkit.swap.errors import SchemaRewriteError
from pgdevkit.swap.rewrite import rewrite_schemas
from tests.swap.conftest import Env, lit


def _steps(swap_mod: Callable[[str], Any], *names: str) -> list[Any]:
    plan = swap_mod("plan")
    return [plan.BuildStep(name=n, fingerprint=f"fp-{n}", sql="SELECT 1") for n in names]


def test_a_changed_order_of_completed_steps_restarts(swap_mod: Callable[[str], Any], env: Env) -> None:
    progress = swap_mod("progress").BuildProgress(env.tracking_table())
    progress.ensure(env.main)
    a, b, c = _steps(swap_mod, "a", "b", "c")
    progress.record(env.main, a)
    progress.record(env.main, b)

    assert progress.resume_point(env.main, [b, a, c]) == 0
    assert progress.resume_point(env.main, [a, b, c]) == 2


def test_rebuilding_with_no_files_does_not_replace_the_live_schema(swap_mod: Callable[[str], Any], env: Env) -> None:
    live = env.schema("e")
    env.seed_live(live)

    with pytest.raises(ValueError, match="no SQL files"):
        swap_mod("").rebuild_schemas(env.main, [], [live], tracking_table=env.tracking_table())

    assert env.rows(lit(f"SELECT v FROM {live}.base")) == [("old",)]
    assert not env.exists(env.shadow(live))


def test_a_tracking_table_in_a_rebuilt_schema_is_rejected_before_anything_is_touched(
    swap_mod: Callable[[str], Any], env: Env, std_files: Callable[[str], list[Any]]
) -> None:
    live = env.schema("t")
    env.seed_live(live)

    with pytest.raises(ValueError, match="tracking table"):
        swap_mod("").rebuild_schemas(env.main, std_files(live), [live], tracking_table=f"{live}.progress")

    assert not env.exists(env.shadow(live))


def test_an_external_domain_over_a_live_type_is_an_external_dependent(swap_mod: Callable[[str], Any], env: Env) -> None:
    live, ext = env.schema("v"), env.schema("ext")
    env.main.execute(lit(f"CREATE SCHEMA {live}"))
    env.main.execute(lit(f"CREATE TYPE {live}.mood AS ENUM ('ok')"))
    env.main.execute(lit(f"CREATE SCHEMA {ext}"))
    env.main.execute(lit(f"CREATE DOMAIN {ext}.happy AS {live}.mood"))

    found = swap_mod("verify").find_external_dependents(env.main, [live])

    assert any("happy" in f for f in found)


def test_a_new_live_object_that_refers_to_the_old_schema_blocks_its_drop(
    swap_mod: Callable[[str], Any], env: Env
) -> None:
    live = env.schema("n")
    env.make_marked_schema(env.old(live), "old")
    env.make_marked_schema(live, "new")
    env.main.execute(lit(f"CREATE VIEW {live}.peeks AS SELECT v FROM {env.old(live)}.marker"))

    left = swap_mod("swap").drop_old_schemas(env.main, [live])

    assert left == [env.old(live)]
    assert env.rows(lit(f"SELECT v FROM {live}.peeks")) == [("old",)]


def test_runs_for_a_schema_and_its_shadow_name_exclude_each_other(
    swap_mod: Callable[[str], Any], env: Env, std_files: Callable[[str], list[Any]]
) -> None:
    mod = swap_mod("")
    a = env.schema("a")
    other = env.connect()
    other_tracking = env.table("other_progress")  # so only the schema locks can make the runs exclude each other
    seen: list[Exception] = []

    def inner(conn: Any, shadows: Any) -> None:
        try:  # a run whose live schema is the first run's shadow name, with another tracking table
            mod.rebuild_schemas(other, std_files(env.shadow(a)), [env.shadow(a)], tracking_table=other_tracking)
        except Exception as e:  # recorded for the assertion
            seen.append(e)

    mod.rebuild_schemas(env.main, std_files(a), [a], tracking_table=env.tracking_table(), before_swap=inner)

    assert len(seen) == 1
    assert isinstance(seen[0], mod.RebuildInProgressError)


def test_an_escape_string_body_naming_a_mapped_schema_is_rejected() -> None:
    sql = r"CREATE FUNCTION other.f() RETURNS int LANGUAGE sql AS E'SELECT app.g()\n';"

    with pytest.raises(SchemaRewriteError):
        rewrite_schemas(sql, {"app": "app_shadow"})
