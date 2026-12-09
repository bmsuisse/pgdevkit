"""Checks run before the swap, on the database itself rather than on the SQL text.

They back up the rewriter: whatever it missed shows up here as a dependency between the
wrong schemas.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from psycopg import Connection

from pgdevkit.swap.names import OLD_SUFFIX, SHADOW_SUFFIX
from pgdevkit.swap.rewrite import SchemaMap

# (referenced schema, referenced name, dependent schema, dependent name) for everything that
# depends on a table, view, function or type in %(schemas)s: views and materialized views
# (through their rule), functions, tables and their columns, column defaults, constraints and triggers.
_DEPENDENCIES = """
WITH refs AS (
    SELECT 'pg_class'::regclass AS classid, c.oid, n.nspname AS schema, c.relname AS name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = ANY(%(schemas)s)
    UNION ALL
    SELECT 'pg_proc'::regclass, p.oid, n.nspname, p.proname
    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = ANY(%(schemas)s)
    UNION ALL
    SELECT 'pg_type'::regclass, t.oid, n.nspname, t.typname
    FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
    WHERE n.nspname = ANY(%(schemas)s)
), deps AS (
    SELECT refs.schema AS ref_schema, refs.name AS ref_name, d.classid, d.objid
    FROM pg_depend d JOIN refs ON refs.classid = d.refclassid AND refs.oid = d.refobjid
    WHERE d.deptype IN ('n', 'a')
)
SELECT deps.ref_schema, deps.ref_name, n.nspname, c.relname
FROM deps
JOIN pg_rewrite r ON deps.classid = 'pg_rewrite'::regclass AND r.oid = deps.objid
JOIN pg_class c ON c.oid = r.ev_class
JOIN pg_namespace n ON n.oid = c.relnamespace
UNION ALL
SELECT deps.ref_schema, deps.ref_name, n.nspname, c.relname
FROM deps
JOIN pg_class c ON deps.classid = 'pg_class'::regclass AND c.oid = deps.objid
JOIN pg_namespace n ON n.oid = c.relnamespace
UNION ALL
SELECT deps.ref_schema, deps.ref_name, n.nspname, ty.typname
FROM deps
JOIN pg_type ty ON deps.classid = 'pg_type'::regclass AND ty.oid = deps.objid
JOIN pg_namespace n ON n.oid = ty.typnamespace
WHERE ty.typrelid = 0 AND ty.typcategory <> 'A'
UNION ALL
SELECT deps.ref_schema, deps.ref_name, n.nspname, p.proname
FROM deps
JOIN pg_proc p ON deps.classid = 'pg_proc'::regclass AND p.oid = deps.objid
JOIN pg_namespace n ON n.oid = p.pronamespace
UNION ALL
SELECT deps.ref_schema, deps.ref_name, n.nspname, c.relname
FROM deps
JOIN pg_attrdef a ON deps.classid = 'pg_attrdef'::regclass AND a.oid = deps.objid
JOIN pg_class c ON c.oid = a.adrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
UNION ALL
SELECT deps.ref_schema, deps.ref_name, n.nspname, c.relname
FROM deps
JOIN pg_constraint k ON deps.classid = 'pg_constraint'::regclass AND k.oid = deps.objid
JOIN pg_class c ON c.oid = k.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
UNION ALL
SELECT deps.ref_schema, deps.ref_name, n.nspname, c.relname
FROM deps
JOIN pg_trigger t ON deps.classid = 'pg_trigger'::regclass AND t.oid = deps.objid
JOIN pg_class c ON c.oid = t.tgrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
"""


def _dependencies(conn: Connection[Any], referenced_schemas: Sequence[str]) -> list[tuple[str, str, str, str]]:
    rows = conn.execute(_DEPENDENCIES, {"schemas": list(referenced_schemas)}).fetchall()
    return [(str(a), str(b), str(c), str(d)) for a, b, c, d in rows if (a, b) != (c, d)]


def find_stale_references(conn: Connection[Any], live_schemas: Sequence[str]) -> list[str]:
    """``<live>__shadow.<function>`` for each function in a shadow schema whose body names the shadow
    schema. A body is stored as text and not rebound by the swap, so it would then point at
    a schema that no longer exists."""
    shadows = [live + SHADOW_SUFFIX for live in live_schemas]
    rows = conn.execute(
        """
        SELECT DISTINCT n.nspname || '.' || p.proname
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = ANY(%(shadows)s)
          AND EXISTS (SELECT 1 FROM unnest(%(shadows)s::text[]) AS s WHERE position(s IN p.prosrc) > 0)
        ORDER BY 1
        """,
        {"shadows": shadows},
    ).fetchall()
    return [str(r[0]) for r in rows]


def find_external_dependents(conn: Connection[Any], live_schemas: Sequence[str]) -> list[str]:
    """Objects outside the swapped schemas that depend on objects inside them. Dependencies are
    bound by oid, so after the swap they would point at the old schemas, and dropping those
    (CASCADE) would drop them with it."""
    inside = {name for live in live_schemas for name in (live, live + SHADOW_SUFFIX, live + OLD_SUFFIX)}
    return _external(conn, live_schemas, inside)


def find_old_schema_dependents(conn: Connection[Any], live_schemas: Sequence[str]) -> list[str]:
    """Objects that depend on the ``<live>__old`` schemas about to be dropped, other than those schemas'
    own objects: something created a dependency after the check before the build, or the schema that
    replaced the live one still refers to the old one."""
    old = [live + OLD_SUFFIX for live in live_schemas]
    return _external(conn, old, set(old))


def _external(conn: Connection[Any], referenced: Sequence[str], inside: set[str]) -> list[str]:
    return sorted(
        f"{dep_schema}.{dep_name} (depends on {ref_schema}.{ref_name})"
        for ref_schema, ref_name, dep_schema, dep_name in _dependencies(conn, referenced)
        if dep_schema not in inside
    )


def find_live_references(conn: Connection[Any], mapping: SchemaMap) -> list[str]:
    """Objects in a shadow schema that depend on an object in any live schema of the swap: a qualifier
    the rewriter did not catch. `mapping` is ``{live: shadow}``."""
    shadows = set(mapping.values())
    return sorted(
        f"{dep_schema}.{dep_name} (depends on {ref_schema}.{ref_name})"
        for ref_schema, ref_name, dep_schema, dep_name in _dependencies(conn, list(mapping))
        if dep_schema in shadows
    )
