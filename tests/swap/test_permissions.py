"""A runner that cannot swap the schemas is refused before anything is built."""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Any

import pytest

from tests.swap.conftest import Env, lit


@contextmanager
def _as_role(env: Env, role: str) -> Generator[None]:
    env.main.execute(lit(f"SET ROLE {role}"))
    try:
        yield
    finally:
        env.main.execute(lit("RESET ROLE"))


def _runner(env: Env) -> str:
    role = env.role("runner")
    env.main.execute(lit(f"GRANT CREATE ON DATABASE {env.rows('SELECT current_database()')[0][0]} TO {role}"))
    return role


def test_a_superuser_has_no_problems(swap_mod: Callable[[str], Any], env: Env) -> None:
    live = env.schema("a")
    env.seed_live(live)

    assert swap_mod("permissions").find_privilege_problems(env.main, [live]) == []


def test_a_role_that_owns_everything_has_no_problems(swap_mod: Callable[[str], Any], env: Env) -> None:
    runner, live = _runner(env), env.schema("a")
    env.main.execute(lit(f"CREATE SCHEMA {live} AUTHORIZATION {runner}"))
    env.main.execute(lit(f"CREATE TABLE {live}.t (id int)"))
    env.main.execute(lit(f"ALTER TABLE {live}.t OWNER TO {runner}"))

    with _as_role(env, runner):
        assert swap_mod("permissions").find_privilege_problems(env.main, [live]) == []


def test_a_role_that_does_not_own_the_schema_is_named(swap_mod: Callable[[str], Any], env: Env) -> None:
    runner, live = _runner(env), env.schema("a")
    env.seed_live(live)

    with _as_role(env, runner):
        problems = swap_mod("permissions").find_privilege_problems(env.main, [live])

    assert any(live in p and "owned by" in p for p in problems)
    assert any(f"{live}.base" in p for p in problems)


def test_missing_create_on_the_database_is_named(swap_mod: Callable[[str], Any], env: Env) -> None:
    runner = env.role("nocreate")
    env.main.execute(lit(f"REVOKE CREATE ON DATABASE {env.rows('SELECT current_database()')[0][0]} FROM PUBLIC"))
    try:
        with _as_role(env, runner):
            problems = swap_mod("permissions").find_privilege_problems(env.main, [])
    finally:
        env.main.execute(lit(f"GRANT CREATE ON DATABASE {env.rows('SELECT current_database()')[0][0]} TO PUBLIC"))

    assert any("CREATE privilege on the database" in p for p in problems)


def test_rebuild_refuses_before_building_when_the_role_cannot_swap(
    swap_mod: Callable[[str], Any], env: Env, std_files: Callable[[str], list[Any]]
) -> None:
    mod = swap_mod("")
    runner, live = _runner(env), env.schema("a")
    env.seed_live(live)

    with _as_role(env, runner), pytest.raises(mod.InsufficientPrivilegesError, match="owned by"):
        mod.rebuild_schemas(env.main, std_files(live), [live], tracking_table=env.tracking_table())

    assert not env.exists(env.shadow(live))
    assert env.rows(lit(f"SELECT v FROM {live}.base")) == [("old",)]
