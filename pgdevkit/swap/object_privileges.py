"""Carry the grants on a schema's objects, and its default privileges, over to the schema that replaces it.

Projects often keep these in a separate permissions file (``GRANT ... ON ALL TABLES IN SCHEMA`` and
``ALTER DEFAULT PRIVILEGES``) that is applied to the live schema, not in the files a rebuild runs. A schema
built fresh would start without any of them.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any, LiteralString, cast

from psycopg import Connection
from psycopg import sql as pg_sql

log = logging.getLogger(__name__)

_PRIVILEGES = {
    "SELECT": pg_sql.SQL("SELECT"),
    "INSERT": pg_sql.SQL("INSERT"),
    "UPDATE": pg_sql.SQL("UPDATE"),
    "DELETE": pg_sql.SQL("DELETE"),
    "TRUNCATE": pg_sql.SQL("TRUNCATE"),
    "REFERENCES": pg_sql.SQL("REFERENCES"),
    "TRIGGER": pg_sql.SQL("TRIGGER"),
    "MAINTAIN": pg_sql.SQL("MAINTAIN"),
    "USAGE": pg_sql.SQL("USAGE"),
    "EXECUTE": pg_sql.SQL("EXECUTE"),
}
_RELATION_KINDS = {"r": "TABLE", "p": "TABLE", "v": "TABLE", "m": "TABLE", "f": "TABLE", "S": "SEQUENCE"}
_DEFAULT_OBJECTS = {
    "r": pg_sql.SQL("TABLES"),
    "S": pg_sql.SQL("SEQUENCES"),
    "f": pg_sql.SQL("FUNCTIONS"),
    "T": pg_sql.SQL("TYPES"),
}

_GRANTEE = "CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END"

_RELATIONS = f"""
SELECT c.relname, c.relkind, {_GRANTEE}, a.privilege_type, a.is_grantable
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN LATERAL aclexplode(c.relacl) AS a
WHERE n.nspname = %s AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
"""

_COLUMNS = f"""
SELECT c.relname, t.attname, {_GRANTEE}, a.privilege_type, a.is_grantable
FROM pg_attribute t
JOIN pg_class c ON c.oid = t.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN LATERAL aclexplode(t.attacl) AS a
WHERE n.nspname = %s AND NOT t.attisdropped AND t.attnum > 0
"""

_ROUTINES = f"""
SELECT p.proname, pg_get_function_identity_arguments(p.oid), {_GRANTEE}, a.privilege_type, a.is_grantable
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
CROSS JOIN LATERAL aclexplode(p.proacl) AS a
WHERE n.nspname = %s
"""

_ROUTINE_SIGNATURES = """
SELECT p.proname, pg_get_function_identity_arguments(p.oid)
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = %s
"""

_TYPES = f"""
SELECT t.typname, {_GRANTEE}, a.privilege_type, a.is_grantable
FROM pg_type t
JOIN pg_namespace n ON n.oid = t.typnamespace
CROSS JOIN LATERAL aclexplode(t.typacl) AS a
WHERE n.nspname = %s
"""

_DEFAULTS = f"""
SELECT pg_get_userbyid(d.defaclrole), d.defaclobjtype, {_GRANTEE}, a.privilege_type, a.is_grantable
FROM pg_default_acl d
JOIN pg_namespace n ON n.oid = d.defaclnamespace
CROSS JOIN LATERAL aclexplode(d.defaclacl) AS a
WHERE n.nspname = %s
"""

_EXISTING_RELATIONS = """
SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %s
"""
_EXISTING_TYPES = """
SELECT t.typname FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace WHERE n.nspname = %s
"""


def copy_object_privileges(conn: Connection[Any], source: str, target: str) -> list[str]:
    """Replay the grants on the relations, columns, routines and types of `source` onto the objects of
    `target` with the same name, and the default privileges of `source` onto `target`.

    Objects that exist only in `target` get nothing (they are new: grant them in a file that is part of
    the build, or through default privileges, which are copied). Returns what could not be matched, as
    ``<name> (<kind>)``, so the caller can warn; the grants of objects that no longer exist are dropped
    with the old schema.
    """
    skipped: list[str] = []
    with conn.transaction():
        _copy_relations(conn, source, target, skipped)
        _copy_columns(conn, source, target, skipped)
        _copy_routines(conn, source, target, skipped)
        _copy_types(conn, source, target, skipped)
        _copy_defaults(conn, source, target)
    unmatched = sorted(set(skipped))
    if unmatched:
        log.info("grants of %s not copied to %s, the objects are gone: %s", source, target, ", ".join(unmatched))
    return unmatched


def _option(grantable: bool) -> pg_sql.SQL:
    return pg_sql.SQL(" WITH GRANT OPTION") if grantable else pg_sql.SQL("")


def _role(name: str) -> pg_sql.Composable:
    return pg_sql.SQL("PUBLIC") if name == "PUBLIC" else pg_sql.Identifier(name)


def _names(conn: Connection[Any], query: LiteralString, schema: str) -> set[str]:
    return {str(row[0]) for row in conn.execute(query, (schema,))}


def _copy_relations(conn: Connection[Any], source: str, target: str, skipped: list[str]) -> None:
    present = _names(conn, _EXISTING_RELATIONS, target)
    for name, kind, grantee, privilege, grantable in conn.execute(_RELATIONS, (source,)).fetchall():
        if name not in present:
            skipped.append(f"{name} (relation)")
            continue
        conn.execute(
            pg_sql.SQL("GRANT {} ON {} {} TO {}{}").format(
                _PRIVILEGES[privilege],
                pg_sql.SQL(cast("LiteralString", _RELATION_KINDS[kind])),
                pg_sql.Identifier(target, name),
                _role(grantee),
                _option(grantable),
            )
        )


def _copy_columns(conn: Connection[Any], source: str, target: str, skipped: list[str]) -> None:
    columns = {
        (str(relation), str(column))
        for relation, column in conn.execute(
            """
            SELECT c.relname, t.attname FROM pg_attribute t
            JOIN pg_class c ON c.oid = t.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s AND t.attnum > 0 AND NOT t.attisdropped
            """,
            (target,),
        )
    }
    for relation, column, grantee, privilege, grantable in conn.execute(_COLUMNS, (source,)).fetchall():
        if (relation, column) not in columns:
            skipped.append(f"{relation}.{column} (column)")
            continue
        conn.execute(
            pg_sql.SQL("GRANT {}({}) ON TABLE {} TO {}{}").format(
                _PRIVILEGES[privilege],
                pg_sql.Identifier(column),
                pg_sql.Identifier(target, relation),
                _role(grantee),
                _option(grantable),
            )
        )


def _copy_routines(conn: Connection[Any], source: str, target: str, skipped: list[str]) -> None:
    present = {(str(n), str(args)) for n, args in conn.execute(_ROUTINE_SIGNATURES, (target,))}
    for name, source_arguments, grantee, privilege, grantable in conn.execute(_ROUTINES, (source,)).fetchall():
        # A parameter of a type from the source schema prints with that schema in front.
        arguments = str(source_arguments).replace(f"{source}.", f"{target}.")
        if (name, arguments) not in present:
            skipped.append(f"{name}({arguments}) (routine)")
            continue
        # The argument list comes from the catalog, where identifiers are already quoted.
        signature = pg_sql.SQL("{}({})").format(
            pg_sql.Identifier(target, name), pg_sql.SQL(cast("LiteralString", arguments))
        )
        conn.execute(
            pg_sql.SQL("GRANT {} ON ROUTINE {} TO {}{}").format(
                _PRIVILEGES[privilege], signature, _role(grantee), _option(grantable)
            )
        )


def _copy_types(conn: Connection[Any], source: str, target: str, skipped: list[str]) -> None:
    present = _names(conn, _EXISTING_TYPES, target)
    for name, grantee, privilege, grantable in conn.execute(_TYPES, (source,)).fetchall():
        if name not in present:
            skipped.append(f"{name} (type)")
            continue
        conn.execute(
            pg_sql.SQL("GRANT {} ON TYPE {} TO {}{}").format(
                _PRIVILEGES[privilege], pg_sql.Identifier(target, name), _role(grantee), _option(grantable)
            )
        )


def _copy_defaults(conn: Connection[Any], source: str, target: str) -> None:
    """``ALTER DEFAULT PRIVILEGES IN SCHEMA`` belongs to the schema's oid, so it stays behind with the old one."""
    rows: Iterable[tuple[Any, ...]] = conn.execute(_DEFAULTS, (source,)).fetchall()
    for creator, kind, grantee, privilege, grantable in rows:
        if kind not in _DEFAULT_OBJECTS:
            continue
        conn.execute(
            pg_sql.SQL("ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA {} GRANT {} ON {} TO {}{}").format(
                pg_sql.Identifier(creator),
                pg_sql.Identifier(target),
                _PRIVILEGES[privilege],
                _DEFAULT_OBJECTS[kind],
                _role(grantee),
                _option(grantable),
            )
        )
