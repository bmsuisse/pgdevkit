"""Contract tests for pgdevkit.swap.privileges."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tests.swap.conftest import Env, lit


def test_owner_and_schema_acl_are_copied(swap_mod: Callable[[str], Any], env: Env) -> None:
    owner, reader, stranger = env.role("owner"), env.role("reader"), env.role("stranger")
    source, target = env.schema("src"), env.schema("dst")
    env.main.execute(lit(f"CREATE SCHEMA {source} AUTHORIZATION {owner}"))
    env.main.execute(lit(f"GRANT USAGE ON SCHEMA {source} TO {reader}"))
    env.main.execute(lit(f"CREATE SCHEMA {target}"))
    assert env.rows(f"SELECT has_schema_privilege('{reader}', '{target}', 'USAGE')") == [(False,)]

    swap_mod("privileges").copy_schema_privileges(env.main, source, target)

    assert env.rows(f"SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = '{target}'") == [(owner,)]
    assert env.rows(f"SELECT has_schema_privilege('{reader}', '{target}', 'USAGE')") == [(True,)]
    assert env.rows(f"SELECT has_schema_privilege('{reader}', '{target}', 'CREATE')") == [(False,)]
    assert env.rows(f"SELECT has_schema_privilege('{stranger}', '{target}', 'USAGE')") == [(False,)]
