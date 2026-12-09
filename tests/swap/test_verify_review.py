"""Dependency checks found in review: column dependents, and shadows reading other live schemas."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tests.swap.conftest import Env, lit


def test_an_external_table_column_of_a_live_enum_type_is_an_external_dependent(
    swap_mod: Callable[[str], Any], env: Env
) -> None:
    live, ext = env.schema("v"), env.schema("ext")
    env.main.execute(lit(f"CREATE SCHEMA {live}"))
    env.main.execute(lit(f"CREATE TYPE {live}.mood AS ENUM ('ok', 'bad')"))
    env.main.execute(lit(f"CREATE SCHEMA {ext}"))
    env.main.execute(lit(f"CREATE TABLE {ext}.people (id int, m {live}.mood)"))

    found = swap_mod("verify").find_external_dependents(env.main, [live])

    assert any("people" in f and ext in f for f in found)


def test_a_shadow_object_reading_another_live_schema_of_the_swap_is_a_live_reference(
    swap_mod: Callable[[str], Any], env: Env
) -> None:
    a, b = env.schema("a"), env.schema("b")
    env.seed_live(a)
    env.main.execute(lit(f"CREATE SCHEMA {b}"))
    env.main.execute(lit(f"CREATE SCHEMA {env.shadow(a)}"))
    env.main.execute(lit(f"CREATE SCHEMA {env.shadow(b)}"))
    env.main.execute(lit(f"CREATE VIEW {env.shadow(b)}.v AS SELECT id FROM {a}.base"))

    found = swap_mod("verify").find_live_references(env.main, {a: env.shadow(a), b: env.shadow(b)})

    assert len(found) == 1
    assert "v (depends on" in found[0]


def test_old_schema_dependents_are_found_after_the_check_before_the_build(
    swap_mod: Callable[[str], Any], env: Env
) -> None:
    live, ext = env.schema("v"), env.schema("ext")
    env.make_marked_schema(env.old(live), "old")
    env.main.execute(lit(f"CREATE SCHEMA {ext}"))
    env.main.execute(lit(f"CREATE VIEW {ext}.late AS SELECT v FROM {env.old(live)}.marker"))

    found = swap_mod("verify").find_old_schema_dependents(env.main, [live])

    assert len(found) == 1
    assert "late" in found[0]
