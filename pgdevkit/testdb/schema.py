from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, cast

import psycopg
import sqlglot
import sqlglot.expressions as exp
from psycopg.rows import dict_row
from psycopg.sql import SQL, Identifier, Placeholder

from pgdevkit.alter import (
    AlterError,
    AlterFile,
    check_location,
    claim_relative_path,
    parse_alter_file,
    read_patch,
    validate_alter_set,
)
from pgdevkit.areas import area_allowed, parse_areas
from pgdevkit.db.complex_types import ComplexHelper
from pgdevkit.dialect import POSTGRES, SYSTEM_SCHEMAS, Dialect
from pgdevkit.envtag import env_allowed, is_alter_file, strip_env_suffix
from pgdevkit.parser import IGNORED_DIR_NAMES
from pgdevkit.schemas import schema_allowed, sql_schemas

logger = logging.getLogger(__name__)
logging.getLogger("sqlglot").setLevel(logging.ERROR)

# The `database/` folder convention (layer dirs, object-type subfolders and
# their apply order, file-naming rules) is documented in
# docs/database-layout.md — keep that table in sync with this dict.
_TYPE_ORDER = {
    "schema": 1,
    "types": 2,
    "tables": 3,
    "scalar_functions": 4,
    "functions": 5,
    "views": 6,
    "table_functions": 7,
    "procedures": 8,
    "permissions": 100,
    "indexes": 101,
}


# Alter files (pgdevkit.alter) apply right after the `tables` objects: first the enum types they
# extend, then the tables, so that a table alter can use an enum value an alter file added.
_ALTER_TYPE_ORDER = 3.4
_ALTER_TABLE_ORDER = 3.5


def _get_type_order(path: Path) -> float:
    if is_alter_file(path):
        return _ALTER_TYPE_ORDER if path.parent.name == "types" else _ALTER_TABLE_ORDER
    filename = re.sub(r"^\d+(\.\d+)?", "", strip_env_suffix(path)).removeprefix("_")
    if filename in _TYPE_ORDER:
        return _TYPE_ORDER[filename]
    if path.parent.name in _TYPE_ORDER:
        return _TYPE_ORDER[path.parent.name]
    raise ValueError(f"Unknown SQL type for {path.name} in {path.parent.name}")


def _strip_layer_prefix(schema_name: str) -> str:
    """Strip a leading numeric layer prefix (e.g. "1_dim" -> "dim") so it
    matches the unprefixed schema name used in SQL identifiers."""
    if re.match(r"^\d+_", schema_name):
        return schema_name.split("_", 1)[1]
    return schema_name


_SCHEMA_QUALIFIED_TYPES = {
    "types",
    "tables",
    "scalar_functions",
    "functions",
    "views",
    "table_functions",
    "procedures",
}


# SYSTEM_SCHEMAS (see dialect.py) matters most here for T-SQL, where
# "IF NOT EXISTS (SELECT ... FROM sys.schemas/sys.tables/sys.objects ...)
# BEGIN CREATE ... END" is the idiomatic idempotency-guard pattern (T-SQL has
# no native "CREATE TABLE IF NOT EXISTS"/"CREATE SCHEMA IF NOT EXISTS"), so
# without this exclusion nearly every T-SQL file would pick up a spurious,
# never-resolvable dependency on "sys.*" and get shuffled into the
# delayed-retry path, whose reverse-order resolution can then apply files
# out of their intended order.

_DECLARE_RE = re.compile(
    r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:TABLE|VIEW|FUNCTION|PROCEDURE|TYPE|SCHEMA)\s+(\w+\.\w+)", re.IGNORECASE
)
_DEPEND_RE = re.compile(r"(?:FROM|JOIN|INTO|UPDATE|TABLE|ON)\s+(\w+\.\w+)", re.IGNORECASE)


def _get_sql_deps_regex_fallback(sql: str) -> set[str]:
    """Crude regex scan used when sqlglot can't parse a statement even with
    error_level=IGNORE. This only feeds dependency *ordering* (which file to
    apply first), not execution, so an imprecise-but-safe approximation here
    is fine."""
    declares = set(_DECLARE_RE.findall(sql))
    deps = set(_DEPEND_RE.findall(sql))
    deps = {d for d in deps if d.split(".", 1)[0].lower() not in SYSTEM_SCHEMAS}
    return deps - declares


def _get_sql_deps(sql: str, dialect: Dialect = POSTGRES) -> set[str]:
    try:
        # error_level=IGNORE lets sqlglot recover from statements it can't
        # fully parse (e.g. a schema-qualified `DROP TRIGGER ... ON
        # schema.table`) and keep going, instead of raising and losing every
        # other statement's dependency info in the same file.
        exprs = sqlglot.parse(sql, dialect=dialect.sqlglot_name, error_level=sqlglot.ErrorLevel.IGNORE)
    except Exception:
        return _get_sql_deps_regex_fallback(sql)
    deps: set[str] = set()
    for e in exprs:
        if e is None:
            continue
        for t in e.find_all(exp.Table):
            db_node = t.args.get("db")
            if t.args.get("this") is not None and db_node is not None:
                if db_node.name.lower() in SYSTEM_SCHEMAS:
                    continue
                # The raw identifier parts joined with ".", not str(t) (which
                # includes " AS alias" for an aliased reference, e.g. "FROM
                # editing.visit v") nor exp.table_name(t) (which re-quotes a
                # name like [Company$Cust Ledger Entry] as dbo."Company$..."):
                # neither would match the plain name a dependent file's own
                # CREATE target is recorded under (its file name).
                deps.add(".".join(part for part in (t.catalog, t.db, t.name) if part))
    return deps


def _as_dirs(database_dir: Path | str | Sequence[Path]) -> list[Path]:
    return [Path(database_dir)] if isinstance(database_dir, (str, os.PathLike)) else list(database_dir)


def _iter_sql_files_lazy(
    database_dir: Path | Sequence[Path],
    dialect: Dialect = POSTGRES,
    *,
    env: str = "local_test",
    areas: frozenset[str] | None = None,
    exclude_areas: frozenset[str] | None = None,
    schemas: frozenset[str] | None = None,
    exclude_schemas: frozenset[str] | None = None,
) -> Iterator[tuple[Path, str]]:
    """Yield (Path, sql_content) pairs in dependency-safe execution order.

    Every `permissions`-type file (see `_TYPE_ORDER`) is held back
    unconditionally and yielded only after every other file -- including
    anything resolved via the delayed-retry loop below -- has actually been
    delivered. A blanket "grant ... on all tables in schema X" has no real
    per-object dependency of its own to track, but it still must apply
    *after* every table/view it's meant to cover; a table whose own creation
    got deferred to the retry loop (e.g. an FK to a same-type file that
    happens to sort later) would otherwise silently miss that grant, since
    a schema-wide GRANT is a one-time snapshot of whatever exists when it
    runs. Nothing ever legitimately depends on a permissions file (it
    creates no table/view/schema of its own), so holding every one back is
    always safe.

    A file tagged for another environment (see pgdevkit.envtag) is dropped
    during the initial file walk, before dependency ordering even sees it.

    A file dropped by the area/schema filter is skipped entirely -- as if it
    didn't exist -- so it never delivers a dependency another (in-scope)
    file waits on; that's the same tradeoff `list_migration_files`/
    `parse_directory` make for migrations/database code files.

    `database_dir` may be several folders (base first, see `[tool.pgdevkit].database_dirs`). They
    are one schema: the same relative path in two of them is an error, and a later folder extends
    objects of an earlier one only through alter files (pgdevkit.alter), which are validated up
    front and apply right after the tables."""
    files: list[Path] = []
    seen_relative: dict[tuple[str, ...], Path] = {}
    for base_dir in _as_dirs(database_dir):
        for root, dirs, dbfiles in os.walk(base_dir):
            dirs[:] = [d for d in dirs if d not in IGNORED_DIR_NAMES]
            relative_root = str(Path(root).relative_to(base_dir))
            if "_migration_scripts" in relative_root or "migrations" in relative_root:
                continue
            for file in dbfiles:
                if file in ("all.sql", "100_permissions.sql"):
                    continue
                path = Path(root) / file
                if not (file.endswith(".sql") and env_allowed(path, env)):
                    continue
                claim_relative_path(seen_relative, base_dir, path)
                files.append(path)

    # Like every other file, an alter file the area/schema filter drops is not looked at any further:
    # only the ones that stay are parsed and validated (a broken one outside the scope is not our problem).
    alters: dict[Path, AlterFile] = {}
    for path in files:
        if not is_alter_file(path):
            continue
        text = path.read_text(encoding="utf-8")
        if (areas or exclude_areas) and not area_allowed(parse_areas(text), only=areas, exclude=exclude_areas):
            continue
        if (schemas or exclude_schemas) and not schema_allowed(
            sql_schemas(text, dialect), only=schemas, exclude=exclude_schemas
        ):
            continue
        alters[path] = parse_alter_file(path, text, dialect)
        check_location(alters[path])
    validate_alter_set(alters.values())
    filters_active = bool(areas or exclude_areas or schemas or exclude_schemas)
    declared_by_lower: dict[str, str] = {}

    delivered: set[str] = set()
    delayed: list[tuple[str | None, Path, str]] = []
    all_declared: set[str] = set()
    permissions_files: list[tuple[Path, str]] = []

    for file in sorted(files, key=lambda p: (_get_type_order(p), p.name)):
        content = file.read_text(encoding="utf-8")
        if (areas or exclude_areas) and not area_allowed(parse_areas(content), only=areas, exclude=exclude_areas):
            continue
        if (schemas or exclude_schemas) and not schema_allowed(
            sql_schemas(content, dialect), only=schemas, exclude=exclude_schemas
        ):
            continue
        if _get_type_order(file) == _TYPE_ORDER["permissions"]:
            permissions_files.append((file, content))
            continue
        if file in alters:
            alter = alters[file]
            owner = declared_by_lower.get(alter.target.lower())
            if owner is None:
                if filters_active:
                    continue  # its target was filtered out, so it is not part of this schema
                raise AlterError(file, f"{alter.target} is not defined by any file of the database folders")
            deps = _get_sql_deps(content, dialect) | {owner}
            if all(d in delivered for d in deps):
                yield file, content
            else:
                delayed.append((None, file, content))
            continue
        deps = _get_sql_deps(content, dialect)
        if file.parent.name in _SCHEMA_QUALIFIED_TYPES:
            schema = _strip_layer_prefix(file.parent.parent.name)
            full_name = f"{schema}.{_strip_layer_prefix(strip_env_suffix(file))}"
            deps.discard(full_name)  # the file's own CREATE target is not a real dependency
            all_declared.add(full_name)
            declared_by_lower[full_name.lower()] = full_name
            if not deps or all(d in delivered for d in deps):
                delivered.add(full_name)
                yield file, content
            else:
                delayed.append((full_name, file, content))
            continue
        if not deps or all(d in delivered for d in deps):
            yield file, content
        else:
            delayed.append((None, file, content))

    while delayed:
        progressed = False
        for i in range(len(delayed) - 1, -1, -1):
            declared_name, file, content = delayed[i]
            deps = _get_sql_deps(content, dialect)
            if declared_name:
                deps.discard(declared_name)
            if all(d in delivered or d not in all_declared for d in deps):
                if declared_name:
                    delivered.add(declared_name)
                yield file, content
                delayed.pop(i)
                progressed = True
        if not progressed:
            raise ValueError(f"Circular or missing SQL dependencies: {[f[1] for f in delayed]}")

    yield from permissions_files


def _iter_sql_files(
    database_dir: Path | Sequence[Path],
    dialect: Dialect = POSTGRES,
    *,
    env: str = "local_test",
    areas: frozenset[str] | None = None,
    exclude_areas: frozenset[str] | None = None,
    schemas: frozenset[str] | None = None,
    exclude_schemas: frozenset[str] | None = None,
) -> Iterator[tuple[Path, str]]:
    """The files in execution order (see `_iter_sql_files_lazy`). The order is worked out completely
    first, so a broken alter file or an unknown alter target fails before anything is executed."""
    return iter(
        list(
            _iter_sql_files_lazy(
                database_dir,
                dialect,
                env=env,
                areas=areas,
                exclude_areas=exclude_areas,
                schemas=schemas,
                exclude_schemas=exclude_schemas,
            )
        )
    )


async def _convert_complex_values(
    rows: list[dict[str, Any]],
    col_names: list[str],
    complex_types: dict[str, Any],
    cur: psycopg.AsyncCursor[Any],
    con: psycopg.AsyncConnection,
    complex_helper: ComplexHelper,
) -> None:
    """Turn the JSON of composite/enum/JSONB columns into the Python objects `cur` adapts."""
    for col in col_names:
        # registered on this cursor only, never on the (possibly pooled) connection
        await complex_helper.register_on(cur, complex_types.get(col))
    for row in rows:
        for col in col_names:
            info = complex_types.get(col)
            if info is not None and isinstance(row[col], (dict, list)):
                # composite/enum/JSONB: needs conversion to the Python objects registered on `cur`
                # above. Anything else (plain scalars, and native Postgres arrays like text[], which
                # aren't "complex" -- psycopg already adapts a Python list to those natively) is
                # left untouched.
                row[col] = await complex_helper.recursive_convert(row[col], info, con)


async def _insert_test_data(
    json_file: Path,
    table: str,
    force_reset: bool,
    con: psycopg.AsyncConnection,
    complex_helper: ComplexHelper,
) -> None:
    if not await asyncio.to_thread(json_file.exists):
        return
    rows: list[dict[str, Any]] = json.loads(await asyncio.to_thread(json_file.read_text, encoding="utf-8"))
    if not rows:
        return

    schema, table_name = table.split(".")
    async with con.cursor(row_factory=dict_row) as cur:
        if not force_reset:
            await cur.execute(SQL("SELECT count(*) AS cnt FROM {t}").format(t=Identifier(schema, table_name)))
            row = await cur.fetchone()
            if row and row["cnt"] == len(rows):
                return

        complex_types = await complex_helper.load_all_complex_types((schema, table_name))
        # Silently drop JSON keys that don't correspond to a real column —
        # e.g. a stale fixture left over from a since-renamed/removed column.
        col_names = [c for c in rows[0] if c in complex_types]
        has_complex_col = any(complex_types.get(col) is not None for col in col_names)

        await cur.execute(SQL("DELETE FROM {t}").format(t=Identifier(schema, table_name)))

        if not has_complex_col:
            # No composite/enum/JSONB column on this table -- every value is a
            # plain scalar or a native Postgres array, so COPY can take the
            # rows as-is. COPY sends the whole batch as one stream instead of
            # a parse/bind/execute round trip per row, which matters a lot for
            # fixtures with tens of thousands of rows.
            copy_sql = SQL("COPY {t} ({cols}) FROM STDIN").format(
                t=Identifier(schema, table_name),
                cols=SQL(", ").join(Identifier(c) for c in col_names),
            )
            async with cur.copy(copy_sql) as copy:
                for row in rows:
                    await copy.write_row(tuple(row[c] for c in col_names))
            return

        await _convert_complex_values(rows, col_names, complex_types, cur, con, complex_helper)

        insert_sql = SQL("INSERT INTO {t} ({cols}) VALUES ({vals})").format(
            t=Identifier(schema, table_name),
            cols=SQL(", ").join(Identifier(c) for c in col_names),
            vals=SQL(", ").join(Placeholder(c) for c in col_names),
        )
        await cur.executemany(insert_sql, rows)


async def _apply_alter_patch(
    alters: list[AlterFile],
    patch_file: Path,
    con: psycopg.AsyncConnection,
    complex_helper: ComplexHelper,
) -> None:
    """Set the columns the alter files of `patch_file` added (`<name>.alter.sql` and its env-tagged
    siblings that apply) from `<name>.alter.test_data.json`, by primary key of the owner's rows.
    Update only: a row the owner does not have is an error, never an insert."""
    alter = alters[0]
    rows = await asyncio.to_thread(read_patch, patch_file)
    if not rows:
        return
    if alter.is_type:
        raise AlterError(patch_file, "an enum type has no rows to patch")
    schema, table_name = alter.target.split(".", 1)
    async with con.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT a.attname AS name
            FROM pg_index i
            JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey)
            WHERE i.indrelid = to_regclass(%s) AND i.indisprimary
            ORDER BY array_position(i.indkey::int2[], a.attnum)
            """,
            (str(Identifier(schema, table_name).as_string(con)),),
        )
        pk_cols = [r["name"] for r in await cur.fetchall()]
        if not pk_cols:
            raise AlterError(patch_file, f"{alter.target} has no primary key to match the rows on")

        added = {c.lower() for a in alters for c in a.added_columns}
        # The DDL just ran: forget the column types cached while loading the owner's fixture.
        complex_helper.clear_cache()
        complex_types = await complex_helper.load_all_complex_types((schema, table_name))

        # Rows may set different columns: one UPDATE per distinct set of keys.
        groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
        for row in rows:
            # A column that does not exist (e.g. from an env-tagged alter file that is not applied here) is
            # dropped, like in the owner's fixtures; a column of the owner itself is an error.
            keys = tuple(k for k in row if k in complex_types)
            missing_pk = [c for c in pk_cols if c not in keys]
            if missing_pk:
                raise AlterError(patch_file, f"rows need the primary key of {alter.target}: missing {missing_pk}")
            foreign = [k for k in keys if k not in pk_cols and k.lower() not in added]
            if foreign:
                raise AlterError(
                    patch_file, f"can only set the columns the alter file adds ({sorted(added)}), not {foreign}"
                )
            groups.setdefault(keys, []).append(row)

        for keys, group in groups.items():
            set_cols = [k for k in keys if k not in pk_cols]
            if not set_cols:
                continue
            await _convert_complex_values(group, list(keys), complex_types, cur, con, complex_helper)
            update = SQL("UPDATE {t} SET {sets} WHERE {where}").format(
                t=Identifier(schema, table_name),
                sets=SQL(", ").join(SQL("{} = %s").format(Identifier(c)) for c in set_cols),
                where=SQL(" AND ").join(SQL("{} = %s").format(Identifier(c)) for c in pk_cols),
            )
            for row in group:
                await cur.execute(update, [row[c] for c in set_cols] + [row[c] for c in pk_cols])
                if cur.rowcount == 0:
                    key = {c: row[c] for c in pk_cols}
                    raise AlterError(
                        patch_file,
                        f"{alter.target} has no row {key}: a patch only updates rows of the owner's test data",
                    )


async def apply_schema(
    con: psycopg.AsyncConnection,
    database_dir: Path | Sequence[Path],
    extensions: tuple[str, ...] = (),
    force_reset: bool = False,
    *,
    dialect: Dialect = POSTGRES,
    env: str = "local_test",
    areas: frozenset[str] | None = None,
    exclude_areas: frozenset[str] | None = None,
    schemas: frozenset[str] | None = None,
    exclude_schemas: frozenset[str] | None = None,
) -> None:
    """Apply every .sql file under database_dir (in dependency-safe order)
    and seed any matching .test_data.json files. Safe to call repeatedly.

    Every `permissions`-type file (see `_TYPE_ORDER`) is guaranteed to apply
    after every table/view it's meant to cover, including anything resolved
    via delayed-retry -- see `_iter_sql_files()`'s docstring.

    A file tagged for another environment (e.g. `grants.prod.sql` when
    `env="local_test"`) is skipped — see pgdevkit.envtag.

    `migrations/` subdirectories are never applied here — they're for
    one-time manual application against real (already-provisioned)
    databases, not for building a fresh schema. The base object files under
    `database_dir` must reflect the current, final schema on their own.

    `areas`/`exclude_areas` and `schemas`/`exclude_schemas` restrict which
    files get applied, the same as `pgdevkit migrate`/`compare` — handy for
    standing up a test DB scoped to one area or schema instead of the whole
    project."""
    await con.set_autocommit(True)
    for extension in extensions:
        await con.execute(SQL("CREATE EXTENSION IF NOT EXISTS {e}").format(e=Identifier(extension)))

    complex_helper = ComplexHelper(con)

    alters: dict[Path, list[AlterFile]] = {}

    async def _apply(file: Path, sql: str) -> None:
        table_stem = strip_env_suffix(file)
        if is_alter_file(file):
            # One statement at a time (autocommit): ALTER TYPE ... ADD VALUE and the statements
            # after it must not share a transaction.
            alter = parse_alter_file(file, sql, dialect)
            for statement in alter.statements:
                await con.execute(cast(Any, statement.sql))
            patch_file = file.parent / f"{table_stem}.test_data.json"
            if patch_file.exists():
                known = alters.setdefault(patch_file, [])
                known[:] = [a for a in known if a.path != alter.path] + [alter]
            return
        await con.execute(cast(Any, sql))
        json_file = file.parent / f"{table_stem}.test_data.json"
        if json_file.exists():
            schema_name = _strip_layer_prefix(file.parent.parent.name)
            await _insert_test_data(
                json_file, f"{schema_name}.{_strip_layer_prefix(table_stem)}", force_reset, con, complex_helper
            )

    failures: list[tuple[Path, str]] = []
    for file, sql in _iter_sql_files(
        database_dir,
        dialect,
        env=env,
        areas=areas,
        exclude_areas=exclude_areas,
        schemas=schemas,
        exclude_schemas=exclude_schemas,
    ):
        try:
            await _apply(file, sql)
        except Exception as e:
            logger.warning("Error executing %s (will retry): %s", file, e)
            failures.append((file, sql))

    # Retry the whole failed set, not just once: a single extra pass in
    # original order can still raise on an item whose dependency is later
    # in the same list and hasn't had its own retry yet. Every CREATE here
    # is idempotent, so looping until a full pass makes no progress
    # converges on any resolvable ordering without re-doing finished work.
    while failures:
        still_failing: list[tuple[Path, str]] = []
        last_error: Exception | None = None
        for file, sql in failures:
            try:
                await _apply(file, sql)
            except Exception as e:
                still_failing.append((file, sql))
                last_error = e
        if len(still_failing) == len(failures):
            assert last_error is not None
            raise last_error
        failures = still_failing

    # Patches go last and on every run: a base table's fixture is deleted and re-inserted when its
    # row count changes, which would leave the alter-added columns empty.
    for patch_file, patched in alters.items():
        await _apply_alter_patch(patched, patch_file, con, complex_helper)
