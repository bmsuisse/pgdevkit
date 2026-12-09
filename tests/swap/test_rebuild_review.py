"""Orchestration cases found in review."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tests.swap.conftest import Env, lit


def test_clashing_schema_names_are_rejected_before_anything_is_touched(
    swap_mod: Callable[[str], Any], env: Env, std_files: Callable[[str], list[Any]]
) -> None:
    live = env.schema("c")
    env.make_marked_schema(live, "live")
    env.make_marked_schema(env.shadow(live), "precious")  # would be dropped as the shadow of `live`

    with pytest.raises(ValueError, match="clash"):
        swap_mod("").rebuild_schemas(
            env.main, std_files(live), [live, env.shadow(live)], tracking_table=env.tracking_table()
        )

    assert env.marker(env.shadow(live)) == "precious"
    assert env.marker(live) == "live"


def test_a_dependency_created_while_the_shadow_was_built_aborts_before_the_swap(
    swap_mod: Callable[[str], Any], env: Env, std_files: Callable[[str], list[Any]]
) -> None:
    mod = swap_mod("")
    live, ext = env.schema("d"), env.schema("ext")
    env.seed_live(live)
    env.main.execute(lit(f"CREATE SCHEMA {ext}"))

    def late_dependent(conn: Any, shadows: Any) -> None:
        conn.execute(lit(f"CREATE VIEW {ext}.late AS SELECT id FROM {live}.base"))

    with pytest.raises(mod.ExternalDependentsError, match="late"):
        mod.rebuild_schemas(
            env.main, std_files(live), [live], tracking_table=env.tracking_table(), before_swap=late_dependent
        )

    assert env.rows(lit(f"SELECT v FROM {live}.base")) == [("old",)]  # the live schema was never swapped out
    assert env.exists(env.shadow(live))


def test_old_schema_with_an_outside_dependent_is_not_dropped(swap_mod: Callable[[str], Any], env: Env) -> None:
    live, ext = env.schema("o"), env.schema("ext")
    env.make_marked_schema(env.old(live), "old")
    env.main.execute(lit(f"CREATE SCHEMA {ext}"))
    env.main.execute(lit(f"CREATE VIEW {ext}.late AS SELECT v FROM {env.old(live)}.marker"))

    left = swap_mod("swap").drop_old_schemas(env.main, [live])

    assert left == [env.old(live)]
    assert env.exists(env.old(live))
    assert env.rows(lit(f"SELECT v FROM {ext}.late")) == [("old",)]


def test_runs_with_overlapping_schemas_exclude_each_other_even_with_different_tracking_tables(
    swap_mod: Callable[[str], Any], env: Env, std_files: Callable[[str], list[Any]]
) -> None:
    mod = swap_mod("")
    a, b = env.schema("a"), env.schema("b")
    other = env.connect()
    seen: list[Exception] = []

    def inner_run(conn: Any, shadows: Any) -> None:
        try:
            mod.rebuild_schemas(other, std_files(b), [a, b], tracking_table=env.tracking_table())
        except Exception as e:  # recorded for the assertion; the outer run must not be affected
            seen.append(e)

    mod.rebuild_schemas(env.main, std_files(a), [a], tracking_table=env.tracking_table(), before_swap=inner_run)

    assert len(seen) == 1
    assert isinstance(seen[0], mod.RebuildInProgressError)
