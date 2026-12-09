"""Put the shadow schemas in place of the live ones, with a rename.

Renaming a schema only touches the catalog, so it takes milliseconds. Views refer to each
other by oid, not by name, so the new schema's views keep pointing at each other, and the
old schemas' at each other until they are dropped. Requests already running finish on the
old schema; the next ones read the new one.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from typing import Any

from psycopg import Connection, errors
from psycopg import sql as pg_sql

from pgdevkit.swap.connection import require_autocommit
from pgdevkit.swap.errors import SwapLockError
from pgdevkit.swap.names import OLD_SUFFIX, SHADOW_SUFFIX
from pgdevkit.swap.verify import find_old_schema_dependents

log = logging.getLogger(__name__)


def swap_schemas(
    conn: Connection[Any],
    live_schemas: Sequence[str],
    *,
    lock_timeout: str = "3s",
    attempts: int = 20,
    retry_delay: float = 1.0,
) -> None:
    """In one transaction: each live schema becomes ``<live>__old`` (if it exists) and
    ``<live>__shadow`` becomes the live one.

    A request of the app may hold a lock for a while, and waiting for it would queue every
    other request behind this transaction. So it gives up after `lock_timeout`, and tries again
    (`SwapLockError` after `attempts`). The old schema must not exist yet.
    """
    require_autocommit(conn)
    for attempt in range(1, attempts + 1):
        try:
            with conn.transaction():
                conn.execute(pg_sql.SQL("SET LOCAL lock_timeout = {}").format(pg_sql.Literal(lock_timeout)))
                for live in live_schemas:
                    if _exists(conn, live):
                        _rename(conn, live, live + OLD_SUFFIX)
                    _rename(conn, live + SHADOW_SUFFIX, live)
            log.info("swapped schemas: %s", ", ".join(live_schemas))
            return
        except errors.LockNotAvailable:
            log.info("swap waits for a lock (attempt %d of %d)", attempt, attempts)
            time.sleep(min(attempt, 10) * retry_delay)
    raise SwapLockError(
        f"schemas not swapped: lock not released after {attempts} attempts. The new ones are ready as "
        + ", ".join(live + SHADOW_SUFFIX for live in live_schemas)
        + "; run again."
    )


def drop_old_schemas(
    conn: Connection[Any], live_schemas: Sequence[str], *, lock_timeout: str = "3s", attempts: int = 3
) -> list[str]:
    """Drop ``<live>__old`` for each live schema, last one first (`live_schemas` lists the
    schemas others depend on first). Waits for requests that still read an old schema, but
    blocks nobody: the app no longer reads it. Returns the old schemas it could not drop (still
    read, or still depended on from outside, which a CASCADE would destroy); the next run retries."""
    require_autocommit(conn)
    left: list[str] = []
    for live in reversed(live_schemas):
        old = live + OLD_SUFFIX
        for attempt in range(1, attempts + 1):
            try:
                with conn.transaction():
                    conn.execute(pg_sql.SQL("SET LOCAL lock_timeout = {}").format(pg_sql.Literal(lock_timeout)))
                    # Checked in the transaction that drops, so nothing can slip in between.
                    dependents = [
                        d for d in find_old_schema_dependents(conn, live_schemas) if f"(depends on {old}." in d
                    ]
                    if not dependents:
                        conn.execute(pg_sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(pg_sql.Identifier(old)))
                break
            except errors.LockNotAvailable:
                time.sleep(min(attempt, 10) * 0.1)
        else:
            log.warning("%s not dropped; the next run does that", old)
            left.append(old)
            continue
        if dependents:
            log.warning("%s not dropped, objects outside depend on it: %s", old, "; ".join(dependents))
            left.append(old)
    return left


def _exists(conn: Connection[Any], schema: str) -> bool:
    return conn.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (schema,)).fetchone() is not None


def _rename(conn: Connection[Any], old: str, new: str) -> None:
    conn.execute(pg_sql.SQL("ALTER SCHEMA {} RENAME TO {}").format(pg_sql.Identifier(old), pg_sql.Identifier(new)))
