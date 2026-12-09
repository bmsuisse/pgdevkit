"""Build the steps into the shadow schemas while the live schemas stay untouched."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, LiteralString, cast

from psycopg import Connection
from psycopg import sql as pg_sql

from pgdevkit.swap.connection import require_autocommit
from pgdevkit.swap.plan import BuildStep
from pgdevkit.swap.progress import BuildProgress
from pgdevkit.swap.rewrite import SchemaMap


def build_shadow(
    conn: Connection[Any], steps: Sequence[BuildStep], mapping: SchemaMap, progress: BuildProgress
) -> list[str]:
    """Run the steps in their own transactions, recording each when done; returns the names of the
    steps it ran.

    `mapping` is ``{live: shadow}`` for the swapped schemas. A run that failed halfway
    resumes at the step that failed; if any step or the mapping changed since, or a shadow
    schema is gone, the shadow schemas are dropped and the build starts over. Nothing here
    touches a live schema, so committing per step blocks nobody.
    """
    require_autocommit(conn)
    shadows = list(mapping.values())
    progress.ensure(conn)
    resume = progress.resume_point(conn, steps)
    if resume and not _all_exist(conn, shadows):
        resume = 0
    if resume == 0:
        with conn.transaction():
            for shadow in shadows:
                conn.execute(pg_sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(pg_sql.Identifier(shadow)))
        progress.clear(conn)
    with conn.transaction():
        for shadow in shadows:
            conn.execute(pg_sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(pg_sql.Identifier(shadow)))

    ran: list[str] = []
    for step in steps[resume:]:
        with conn.transaction():
            # A function may call objects that exist only after the swap.
            conn.execute("SET LOCAL check_function_bodies = off")
            conn.execute(cast(LiteralString, step.sql))
            progress.record(conn, step)
        ran.append(step.name)
    return ran


def _all_exist(conn: Connection[Any], schemas: Sequence[str]) -> bool:
    row = conn.execute("SELECT count(*) FROM pg_namespace WHERE nspname = ANY(%s)", (list(schemas),)).fetchone()
    return row is not None and row[0] == len(set(schemas))
