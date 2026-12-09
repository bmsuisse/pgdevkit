"""Carry the schema's owner and access over to the schema that replaces it."""

from __future__ import annotations

from typing import Any

from psycopg import Connection
from psycopg import sql as pg_sql

_PRIVILEGES = {"USAGE": pg_sql.SQL("USAGE"), "CREATE": pg_sql.SQL("CREATE")}


def copy_schema_privileges(conn: Connection[Any], source: str, target: str) -> None:
    """Give `target` the owner and the schema-level privileges (USAGE, CREATE) of `source`.

    A renamed schema keeps its own ACL, so without this the app's role would lose access
    when the swap puts the new schema in place. Privileges on the objects inside are not
    copied: they belong in the SQL files. Neither are ``ALTER DEFAULT PRIVILEGES IN SCHEMA``
    settings, which belong to the schema name's old oid.
    """
    owner = conn.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = %s", (source,)).fetchone()
    if owner is None:
        raise ValueError(f"schema {source} does not exist")
    grants = conn.execute(
        """
        SELECT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END,
               a.privilege_type, a.is_grantable
        FROM pg_namespace n, LATERAL aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) AS a
        WHERE n.nspname = %s
        """,
        (source,),
    ).fetchall()
    with conn.transaction():
        conn.execute(
            pg_sql.SQL("ALTER SCHEMA {} OWNER TO {}").format(
                pg_sql.Identifier(target), pg_sql.Identifier(str(owner[0]))
            )
        )
        for grantee, privilege, grantable in grants:
            role = pg_sql.SQL("PUBLIC") if grantee == "PUBLIC" else pg_sql.Identifier(str(grantee))
            conn.execute(
                pg_sql.SQL("GRANT {} ON SCHEMA {} TO {}{}").format(
                    _PRIVILEGES[str(privilege)],
                    pg_sql.Identifier(target),
                    role,
                    pg_sql.SQL(" WITH GRANT OPTION") if grantable else pg_sql.SQL(""),
                )
            )
