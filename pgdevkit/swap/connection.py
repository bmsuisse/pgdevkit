"""Guard shared by the modules that run their own transactions."""

from __future__ import annotations

from typing import Any

from psycopg import Connection


def require_autocommit(conn: Connection[Any]) -> None:
    """Each unit of work runs in its own ``conn.transaction()``. On a connection that is not
    in autocommit mode these would be savepoints inside one long transaction, which holds
    its locks until the very end and defeats the point of building aside."""
    if not conn.autocommit:
        raise ValueError("the connection must be opened with autocommit=True")
