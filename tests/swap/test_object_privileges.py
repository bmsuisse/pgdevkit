"""Grants kept outside the build files (a separate permissions file) must survive the swap."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tests.swap.conftest import Env, lit


def _can(env: Env, role: str, obj: str, privilege: str, kind: str = "table") -> bool:
    return bool(env.rows(f"SELECT has_{kind}_privilege('{role}', '{obj}', '{privilege}')")[0][0])


def _two_schemas(env: Env) -> tuple[str, str]:
    source, target = env.schema("src"), env.schema("dst")
    for schema in (source, target):
        env.main.execute(lit(f"CREATE SCHEMA {schema}"))
        env.main.execute(lit(f"CREATE TABLE {schema}.t (id int, secret text)"))
        env.main.execute(lit(f"CREATE VIEW {schema}.v AS SELECT id FROM {schema}.t"))
        env.main.execute(lit(f"CREATE SEQUENCE {schema}.s"))
        env.main.execute(lit(f"CREATE FUNCTION {schema}.f(a int) RETURNS int LANGUAGE sql AS 'SELECT 1'"))
        env.main.execute(lit(f"CREATE TYPE {schema}.mood AS ENUM ('ok')"))
    return source, target


def test_relation_grants_are_copied_to_same_named_objects(swap_mod: Callable[[str], Any], env: Env) -> None:
    reader, writer = env.role("reader"), env.role("writer")
    source, target = _two_schemas(env)
    env.main.execute(lit(f"GRANT SELECT ON {source}.v TO {reader}"))
    env.main.execute(lit(f"GRANT SELECT, INSERT ON {source}.t TO {writer} WITH GRANT OPTION"))
    env.main.execute(lit(f"GRANT USAGE ON SEQUENCE {source}.s TO {writer}"))

    swap_mod("object_privileges").copy_object_privileges(env.main, source, target)

    assert _can(env, reader, f"{target}.v", "SELECT")
    assert not _can(env, reader, f"{target}.t", "SELECT")
    assert _can(env, writer, f"{target}.t", "INSERT")
    assert not _can(env, writer, f"{target}.t", "DELETE")
    assert _can(env, writer, f"{target}.s", "USAGE", "sequence")
    assert _can(env, writer, f"{target}.t", "INSERT WITH GRANT OPTION")  # the grant option is kept


def test_column_function_and_type_grants_are_copied(swap_mod: Callable[[str], Any], env: Env) -> None:
    role = env.role("reader")
    source, target = _two_schemas(env)
    env.main.execute(lit(f"REVOKE EXECUTE ON FUNCTION {source}.f(int) FROM PUBLIC"))
    env.main.execute(lit(f"REVOKE EXECUTE ON FUNCTION {target}.f(int) FROM PUBLIC"))
    env.main.execute(lit(f"GRANT SELECT (id) ON {source}.t TO {role}"))
    env.main.execute(lit(f"GRANT EXECUTE ON FUNCTION {source}.f(int) TO {role}"))
    env.main.execute(lit(f"REVOKE USAGE ON TYPE {source}.mood FROM PUBLIC"))
    env.main.execute(lit(f"REVOKE USAGE ON TYPE {target}.mood FROM PUBLIC"))
    env.main.execute(lit(f"GRANT USAGE ON TYPE {source}.mood TO {role}"))

    swap_mod("object_privileges").copy_object_privileges(env.main, source, target)

    assert env.rows(f"SELECT has_column_privilege('{role}', '{target}.t', 'id', 'SELECT')") == [(True,)]
    assert env.rows(f"SELECT has_column_privilege('{role}', '{target}.t', 'secret', 'SELECT')") == [(False,)]
    assert _can(env, role, f"{target}.f(int)", "EXECUTE", "function")
    assert _can(env, role, f"{target}.mood", "USAGE", "type")


def test_objects_missing_in_the_target_are_reported_not_fatal(swap_mod: Callable[[str], Any], env: Env) -> None:
    role = env.role("reader")
    source, target = _two_schemas(env)
    env.main.execute(lit(f"CREATE TABLE {source}.gone (id int)"))
    env.main.execute(lit(f"GRANT SELECT ON {source}.gone TO {role}"))
    env.main.execute(lit(f"GRANT SELECT ON {source}.t TO {role}"))

    unmatched = swap_mod("object_privileges").copy_object_privileges(env.main, source, target)

    assert unmatched == ["gone (relation)"]
    assert _can(env, role, f"{target}.t", "SELECT")


def test_default_privileges_follow_the_schema(swap_mod: Callable[[str], Any], env: Env) -> None:
    role = env.role("app")
    source, target = _two_schemas(env)
    env.main.execute(lit(f"ALTER DEFAULT PRIVILEGES IN SCHEMA {source} GRANT SELECT ON TABLES TO {role}"))

    swap_mod("object_privileges").copy_object_privileges(env.main, source, target)
    env.main.execute(lit(f"CREATE TABLE {target}.created_later (id int)"))

    assert _can(env, role, f"{target}.created_later", "SELECT")


def test_a_rebuild_keeps_the_access_that_a_permissions_file_gave(
    swap_mod: Callable[[str], Any], env: Env, std_files: Callable[[str], list[Any]]
) -> None:
    """The scenario of a project with `8_permissions.sql`: blanket grants and default privileges on the live schema."""
    role = env.role("app")
    live = env.schema("p")
    env.seed_live(live)
    env.main.execute(lit(f"GRANT USAGE ON SCHEMA {live} TO {role}"))
    env.main.execute(lit(f"GRANT SELECT ON ALL TABLES IN SCHEMA {live} TO {role}"))
    env.main.execute(lit(f"ALTER DEFAULT PRIVILEGES IN SCHEMA {live} GRANT SELECT ON TABLES TO {role}"))
    env.main.execute(lit(f"CREATE TABLE {live}.created_before (id int)"))

    swap_mod("").rebuild_schemas(env.main, std_files(live), [live], tracking_table=env.tracking_table())

    assert _can(env, role, f"{live}.base", "SELECT")  # rebuilt, same name as before the swap
    env.main.execute(lit(f"CREATE TABLE {live}.created_after (id int)"))
    assert _can(env, role, f"{live}.created_after", "SELECT")
