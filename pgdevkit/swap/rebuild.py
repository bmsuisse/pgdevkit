"""Rebuild derived schemas aside and swap them in; the entry point of the package."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from psycopg import Connection

from pgdevkit.swap.build import build_shadow
from pgdevkit.swap.connection import require_autocommit
from pgdevkit.swap.errors import (
    ExternalDependentsError,
    InsufficientPrivilegesError,
    RebuildInProgressError,
    StaleReferencesError,
    SwapLockError,
)
from pgdevkit.swap.names import OLD_SUFFIX, SHADOW_SUFFIX, validate_schema_names
from pgdevkit.swap.object_privileges import copy_object_privileges
from pgdevkit.swap.permissions import find_privilege_problems
from pgdevkit.swap.plan import plan_build
from pgdevkit.swap.privileges import copy_schema_privileges
from pgdevkit.swap.progress import DEFAULT_TRACKING_TABLE, BuildProgress
from pgdevkit.swap.rewrite import SchemaMap
from pgdevkit.swap.swap import drop_old_schemas, swap_schemas
from pgdevkit.swap.verify import find_external_dependents, find_live_references, find_stale_references

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RebuildResult:
    built: list[str]  # names of the steps this run built
    resumed_from: int  # steps taken over from an earlier, failed run
    not_dropped: list[str]  # old schemas still in use; the next run drops them


def rebuild_schemas(
    conn: Connection[Any],
    files: Sequence[Path],
    schemas: Sequence[str],
    *,
    rename: SchemaMap | None = None,
    transform: Callable[[str], str] | None = None,
    tracking_table: str = DEFAULT_TRACKING_TABLE,
    lock_timeout: str = "3s",
    before_swap: Callable[[Connection[Any], SchemaMap], None] | None = None,
) -> RebuildResult:
    """Build `files` (in the given order) into shadow schemas and swap them in for `schemas`.

    `schemas` are the swapped schemas as written in the files, dependencies first (a schema
    that others read comes before them). `rename` maps any schema as written in the files to
    the name it has in this database, for schemas that differ per environment; the live name
    of a swapped schema is `rename.get(name, name)`. `before_swap(conn, {live: shadow})` runs
    on the finished shadow schemas, e.g. to ANALYZE them. The connection must be in
    autocommit mode.
    """
    require_autocommit(conn)
    renames = dict(rename or {})
    live = [renames.get(name, name) for name in schemas]
    validate_schema_names(live)
    shadow_map = {name: name + SHADOW_SUFFIX for name in live}
    static = {name: target for name, target in renames.items() if name not in schemas and name != target}
    rewrite_map = {**static, **{name: shadow_map[renames.get(name, name)] for name in schemas}}
    steps = plan_build(files, rewrite_map, transform=transform, static=static)
    if not steps:
        raise ValueError(
            "no SQL files to build: rebuilding with nothing would replace the live schemas with empty ones"
        )
    _check_tracking_table(tracking_table, live)
    progress = BuildProgress(tracking_table)

    with _single_run(conn, tracking_table, live):
        if problems := find_privilege_problems(conn, live):
            raise InsufficientPrivilegesError(problems)
        if drop_old_schemas(conn, live, lock_timeout=lock_timeout):
            raise SwapLockError("old schemas of an earlier run are still in use; try again later")
        if dependents := find_external_dependents(conn, live):
            raise ExternalDependentsError(dependents)

        built = build_shadow(conn, steps, shadow_map, progress)

        if problems := find_stale_references(conn, live) + find_live_references(conn, shadow_map):
            raise StaleReferencesError(problems)
        for name in live:
            if _exists(conn, name):
                copy_schema_privileges(conn, name, shadow_map[name])
                copy_object_privileges(conn, name, shadow_map[name])
        if before_swap is not None:
            before_swap(conn, shadow_map)
            if problems := find_live_references(conn, shadow_map):
                raise StaleReferencesError(problems)
        # Something may have started to depend on the live schemas while the shadow was built.
        if dependents := find_external_dependents(conn, live):
            raise ExternalDependentsError(dependents)

        swap_schemas(conn, live, lock_timeout=lock_timeout)
        not_dropped = drop_old_schemas(conn, live, lock_timeout=lock_timeout)
        progress.clear(conn)
    return RebuildResult(built=built, resumed_from=len(steps) - len(built), not_dropped=not_dropped)


@contextmanager
def _single_run(conn: Connection[Any], tracking_table: str, live: Sequence[str]) -> Generator[None]:
    """Session advisory locks on the tracking table and on each schema: two runs sharing either
    would build into the same shadow schemas or overwrite each other's progress."""
    names = sorted({n for schema in live for n in (schema, schema + SHADOW_SUFFIX, schema + OLD_SUFFIX)})
    keys = [_lock_key(f"table:{tracking_table}"), *(_lock_key(f"schema:{name}") for name in names)]
    held: list[int] = []
    try:
        for key in keys:
            row = conn.execute("SELECT pg_try_advisory_lock(%s)", (key,)).fetchone()
            if row is None or not row[0]:
                raise RebuildInProgressError(f"another rebuild using {tracking_table} or {', '.join(live)} is running")
            held.append(key)
        yield
    finally:
        for key in held:
            conn.execute("SELECT pg_advisory_unlock(%s)", (key,))


def _check_tracking_table(tracking_table: str, live: Sequence[str]) -> None:
    """The progress table must outlive the swap, so it cannot sit in a schema that is swapped away."""
    schema = tracking_table.split(".")[0].strip('"') if "." in tracking_table else "public"
    derived = {n for name in live for n in (name, name + SHADOW_SUFFIX, name + OLD_SUFFIX)}
    if schema in derived:
        raise ValueError(f"tracking table {tracking_table} is in a schema that is rebuilt; use another schema")


def _lock_key(name: str) -> int:
    return int.from_bytes(hashlib.sha256(name.encode()).digest()[:8], "big", signed=True)


def _exists(conn: Connection[Any], schema: str) -> bool:
    return conn.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (schema,)).fetchone() is not None
