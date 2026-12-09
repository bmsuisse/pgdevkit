"""Check, before anything is built, that the role running the rebuild is allowed to swap the schemas."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from psycopg import Connection

_LIMIT = 15

_SCHEMA_OWNERS = """
SELECT n.nspname, pg_get_userbyid(n.nspowner)
FROM pg_namespace n
WHERE n.nspname = ANY(%(schemas)s) AND NOT pg_has_role(current_user, n.nspowner, 'MEMBER')
"""

# Dropping the old schema (CASCADE) needs ownership of everything in it; so does moving the privileges over.
_OBJECT_OWNERS = """
SELECT n.nspname || '.' || c.relname, pg_get_userbyid(c.relowner)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = ANY(%(schemas)s) AND NOT pg_has_role(current_user, c.relowner, 'MEMBER')
UNION ALL
SELECT n.nspname || '.' || p.proname, pg_get_userbyid(p.proowner)
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = ANY(%(schemas)s) AND NOT pg_has_role(current_user, p.proowner, 'MEMBER')
UNION ALL
SELECT n.nspname || '.' || t.typname, pg_get_userbyid(t.typowner)
FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
WHERE n.nspname = ANY(%(schemas)s) AND NOT pg_has_role(current_user, t.typowner, 'MEMBER')
  AND t.typtype IN ('e', 'd', 'r', 'm')
"""


def find_privilege_problems(conn: Connection[Any], live_schemas: Sequence[str]) -> list[str]:
    """Why the current role cannot rebuild and swap `live_schemas`; empty if it can.

    Needs: CREATE on the database (to create the shadow schema and rename), membership in the role that
    owns each live schema (to rename it and give the shadow the same owner) and in the roles that own
    the objects inside (to drop them with the old schema).
    """
    problems: list[str] = []
    can_create = conn.execute("SELECT has_database_privilege(current_database(), 'CREATE')").fetchone()
    if can_create is None or not can_create[0]:
        problems.append("no CREATE privilege on the database (needed to create the shadow schema and to rename)")
    schemas = list(live_schemas)
    for schema, owner in conn.execute(_SCHEMA_OWNERS, {"schemas": schemas}):
        problems.append(f"schema {schema} is owned by {owner}, which this role is not a member of")
    owned = [f"{name} is owned by {owner}" for name, owner in conn.execute(_OBJECT_OWNERS, {"schemas": schemas})]
    problems.extend(owned[:_LIMIT])
    if len(owned) > _LIMIT:
        problems.append(f"... and {len(owned) - _LIMIT} more objects owned by roles this role is not a member of")
    return problems
