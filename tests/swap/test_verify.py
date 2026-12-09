"""Contract tests for pgdevkit.swap.verify."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tests.swap.conftest import Env, lit


@pytest.mark.parametrize("language", ["plpgsql", "sql"])
def test_function_body_naming_the_shadow_schema_is_stale(
    swap_mod: Callable[[str], Any], env: Env, language: str
) -> None:
    live = env.schema("v")
    shadow = env.shadow(live)
    env.main.execute(lit(f"CREATE SCHEMA {shadow}"))
    env.main.execute(lit(f"CREATE TABLE {shadow}.t (id int)"))
    body = (
        f"SELECT count(*)::int FROM {shadow}.t"
        if language == "sql"
        else f"BEGIN RETURN (SELECT count(*) FROM {shadow}.t); END"
    )
    env.main.execute(lit(f"CREATE FUNCTION {shadow}.stale() RETURNS int LANGUAGE {language} AS $${body}$$"))
    env.main.execute(lit(f"CREATE FUNCTION {shadow}.fine() RETURNS int LANGUAGE sql AS $$SELECT 1$$"))
    env.main.execute(lit(f"CREATE FUNCTION {shadow}.mentions_live() RETURNS text LANGUAGE sql AS $$SELECT '{live}'$$"))

    assert swap_mod("verify").find_stale_references(env.main, [live]) == [f"{shadow}.stale"]


def test_no_stale_references_in_a_clean_shadow(swap_mod: Callable[[str], Any], env: Env) -> None:
    live = env.schema("v")
    env.main.execute(lit(f"CREATE SCHEMA {env.shadow(live)}"))
    env.main.execute(lit(f"CREATE FUNCTION {env.shadow(live)}.f() RETURNS int LANGUAGE sql AS $$SELECT 1$$"))
    assert swap_mod("verify").find_stale_references(env.main, [live]) == []


def test_view_in_another_schema_is_an_external_dependent(swap_mod: Callable[[str], Any], env: Env) -> None:
    live, ext = env.schema("v"), env.schema("ext")
    env.seed_live(live)
    env.main.execute(lit(f"CREATE SCHEMA {ext}"))
    env.main.execute(lit(f"CREATE VIEW {ext}.dependent_view AS SELECT id FROM {live}.base"))

    found = swap_mod("verify").find_external_dependents(env.main, [live])

    assert len(found) == 1
    assert "dependent_view" in found[0]
    assert ext in found[0]


def test_dependents_inside_the_same_schema_are_not_external(swap_mod: Callable[[str], Any], env: Env) -> None:
    live = env.schema("v")
    env.seed_live(live)
    env.main.execute(lit(f"CREATE VIEW {live}.inner_view AS SELECT id FROM {live}.base"))

    assert swap_mod("verify").find_external_dependents(env.main, [live]) == []


def test_dependents_within_the_set_of_swapped_schemas_are_not_external(
    swap_mod: Callable[[str], Any], env: Env
) -> None:
    a, b = env.schema("a"), env.schema("b")
    env.seed_live(a)
    env.main.execute(lit(f"CREATE SCHEMA {b}"))
    env.main.execute(lit(f"CREATE VIEW {b}.v AS SELECT id FROM {a}.base"))

    assert swap_mod("verify").find_external_dependents(env.main, [a, b]) == []


def test_shadow_object_depending_on_a_live_object_is_a_live_reference(swap_mod: Callable[[str], Any], env: Env) -> None:
    live = env.schema("v")
    shadow = env.shadow(live)
    env.seed_live(live)
    env.main.execute(lit(f"CREATE SCHEMA {shadow}"))
    env.main.execute(lit(f"CREATE TABLE {shadow}.t (id int)"))
    env.main.execute(lit(f"CREATE VIEW {shadow}.points_at_live AS SELECT id FROM {live}.base"))
    env.main.execute(lit(f"CREATE VIEW {shadow}.fine AS SELECT id FROM {shadow}.t"))

    found = swap_mod("verify").find_live_references(env.main, {live: shadow})

    assert len(found) == 1
    assert "points_at_live" in found[0]


def test_no_live_references_when_shadow_is_self_contained(swap_mod: Callable[[str], Any], env: Env) -> None:
    live = env.schema("v")
    shadow = env.shadow(live)
    env.seed_live(live)
    env.main.execute(lit(f"CREATE SCHEMA {shadow}"))
    env.main.execute(lit(f"CREATE VIEW {shadow}.fine AS SELECT 1 AS x"))

    assert swap_mod("verify").find_live_references(env.main, {live: shadow}) == []
