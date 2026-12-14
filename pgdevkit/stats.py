from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import psycopg
import psycopg.sql
from psycopg.rows import dict_row

from pgdevkit.dialect import resolve_dialect

STATS_DIRNAME = "_stats"
TABLES_FILE = "_tables.json"

_TABLES_SQL = """
SELECT n.nspname AS schema, c.relname AS name,
       c.reltuples::bigint AS estimated_rows,
       pg_table_size(c.oid) AS table_bytes,
       pg_indexes_size(c.oid) AS index_bytes,
       pg_total_relation_size(c.oid) AS total_bytes
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p')
  AND n.nspname NOT LIKE 'pg\\_%' AND n.nspname != 'information_schema'
ORDER BY 1, 2
"""

_COLUMNS_SQL = """
SELECT a.attname AS name,
       format_type(a.atttypid, a.atttypmod) AS data_type,
       s.null_frac, s.n_distinct, s.avg_width
FROM pg_attribute a
LEFT JOIN pg_stats s
  ON s.schemaname = %(schema)s AND s.tablename = %(table)s AND s.attname = a.attname
WHERE a.attrelid = to_regclass(%(qualified)s) AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum, s.inherited NULLS FIRST
"""


def stats_dir(scripts_dir: Path) -> Path:
    return scripts_dir / STATS_DIRNAME


def column_stats_path(scripts_dir: Path, qualified_name: str) -> Path:
    return stats_dir(scripts_dir) / f"{qualified_name}.json"


def _q(conn: Any, sql: Any, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


_MSSQL_TABLES_SQL = """
SELECT s.name AS [schema], t.name AS name,
       SUM(CASE WHEN ps.index_id IN (0, 1) THEN ps.row_count ELSE 0 END) AS estimated_rows,
       SUM(CASE WHEN ps.index_id IN (0, 1) THEN ps.used_page_count ELSE 0 END) * 8192 AS table_bytes,
       SUM(CASE WHEN ps.index_id > 1 THEN ps.used_page_count ELSE 0 END) * 8192 AS index_bytes,
       SUM(ps.used_page_count) * 8192 AS total_bytes
FROM sys.tables t
JOIN sys.schemas s ON s.schema_id = t.schema_id
LEFT JOIN sys.dm_db_partition_stats ps ON ps.object_id = t.object_id
GROUP BY s.name, t.name
ORDER BY 1, 2
"""

_MSSQL_COLUMNS_SQL = """
SELECT c.name AS name, ty.name AS base_type, c.max_length AS max_length,
       c.precision AS precision, c.scale AS scale
FROM sys.columns c
JOIN sys.types ty ON ty.user_type_id = c.user_type_id
WHERE c.object_id = OBJECT_ID(?)
ORDER BY c.column_id
"""

# Types that can't be COUNT(DISTINCT)ed / measured with DATALENGTH.
_MSSQL_UNMEASURABLE = {
    "text",
    "ntext",
    "image",
    "xml",
    "geography",
    "geometry",
    "hierarchyid",
    "sql_variant",
    "json",
    "vector",
}


def _mssql_q(conn: Any, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    cur = conn.cursor()
    try:
        cur.execute(sql, params)
        names = [c[0] for c in cur.description]
        return [dict(zip(names, row, strict=False)) for row in cur.fetchall()]
    finally:
        cur.close()


def _mssql_ident(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def _collect_mssql_stats(
    conninfo: str, only: set[str] | None, exact: bool, analyze: bool
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """MSSQL flavour of collect_stats. Row counts/sizes come from
    sys.dm_db_partition_stats. SQL Server has no pg_stats equivalent, so column
    null_fraction/n_distinct/avg_width are only filled in with exact=True
    (computed by scanning each table); otherwise they are null.
    analyze=True runs UPDATE STATISTICS."""
    # Lazy: the mssql extra isn't required for postgres-only use.
    import mssql_python

    from pgdevkit.mssql_introspect import _format_type, _is_system_schema

    tables: dict[str, dict[str, Any]] = {}
    columns: dict[str, dict[str, Any]] = {}
    conn = mssql_python.connect(conninfo, autocommit=True)
    try:
        rows = [r for r in _mssql_q(conn, _MSSQL_TABLES_SQL) if not _is_system_schema(r["schema"])]
        if only is not None:
            unknown = only - {f"{r['schema']}.{r['name']}" for r in rows}
            if unknown:
                raise KeyError(", ".join(sorted(unknown)))
        for r in rows:
            qn = f"{r['schema']}.{r['name']}"
            if only is not None and qn not in only:
                continue
            ident = f"{_mssql_ident(r['schema'])}.{_mssql_ident(r['name'])}"
            if analyze:
                conn.execute(f"UPDATE STATISTICS {ident}")
            col_defs = _mssql_q(conn, _MSSQL_COLUMNS_SQL, (ident,))
            measured: dict[str, Any] = {}
            if exact:
                # One scan per table, so row and column counts share a snapshot.
                parts = ["COUNT_BIG(*) AS n"]
                for i, c in enumerate(col_defs):
                    if c["base_type"].lower() not in _MSSQL_UNMEASURABLE:
                        col = _mssql_ident(c["name"])
                        parts.append(
                            f"COUNT_BIG({col}) AS nn{i}, COUNT_BIG(DISTINCT {col}) AS nd{i}, "
                            f"AVG(CAST(DATALENGTH({col}) AS float)) AS w{i}"
                        )
                measured = _mssql_q(conn, f"SELECT {', '.join(parts)} FROM {ident}")[0]
                row_count = measured["n"]
            else:
                row_count = r["estimated_rows"]
            tables[qn] = {
                "row_count": row_count,
                "row_count_exact": exact,
                "table_bytes": r["table_bytes"],
                "index_bytes": r["index_bytes"],
                "total_bytes": r["total_bytes"],
            }
            col_stats: dict[str, Any] = {}
            for i, c in enumerate(col_defs):
                entry: dict[str, Any] = {
                    "data_type": _format_type(c["base_type"], c["max_length"], c["precision"], c["scale"]),
                    "null_fraction": None,
                    "n_distinct": None,
                    "avg_width": None,
                }
                if row_count and f"nn{i}" in measured:
                    entry["null_fraction"] = 1 - measured[f"nn{i}"] / row_count
                    entry["n_distinct"] = measured[f"nd{i}"]
                    w = measured[f"w{i}"]
                    entry["avg_width"] = None if w is None else round(w)
                col_stats[c["name"]] = entry
            columns[qn] = col_stats
    finally:
        conn.close()
    return tables, columns


def collect_stats(
    conninfo: str,
    only: set[str] | None = None,
    exact: bool = False,
    analyze: bool = False,
    dialect: str = "postgres",
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Returns (table_stats, column_stats), both keyed by "schema.table".

    Row counts come from pg_class.reltuples (null if the table was never
    analyzed) unless exact=True, which runs count(*). analyze=True runs ANALYZE
    first so column stats (null_frac/n_distinct/avg_width) are populated."""
    if resolve_dialect(dialect).name == "mssql":
        return _collect_mssql_stats(conninfo, only, exact, analyze)
    tables: dict[str, dict[str, Any]] = {}
    columns: dict[str, dict[str, Any]] = {}
    with psycopg.connect(conninfo, autocommit=True) as conn:
        rows = _q(conn, _TABLES_SQL)
        if only is not None:
            unknown = only - {f"{r['schema']}.{r['name']}" for r in rows}
            if unknown:
                raise KeyError(", ".join(sorted(unknown)))
        for r in rows:
            qn = f"{r['schema']}.{r['name']}"
            if only is not None and qn not in only:
                continue
            ident = psycopg.sql.SQL("{}.{}").format(
                psycopg.sql.Identifier(r["schema"]), psycopg.sql.Identifier(r["name"])
            )
            if analyze:
                conn.execute(psycopg.sql.SQL("ANALYZE {}").format(ident))
            if exact:
                row_count = _q(conn, psycopg.sql.SQL("SELECT count(*) AS n FROM {}").format(ident))[0]["n"]
            else:
                row_count = r["estimated_rows"] if r["estimated_rows"] >= 0 else None
            tables[qn] = {
                "row_count": row_count,
                "row_count_exact": exact,
                "table_bytes": r["table_bytes"],
                "index_bytes": r["index_bytes"],
                "total_bytes": r["total_bytes"],
            }
            cols = _q(
                conn,
                _COLUMNS_SQL,
                {"schema": r["schema"], "table": r["name"], "qualified": ident.as_string(conn)},
            )
            columns[qn] = {
                c["name"]: {
                    "data_type": c["data_type"],
                    "null_fraction": c["null_frac"],
                    "n_distinct": c["n_distinct"],
                    "avg_width": c["avg_width"],
                }
                for c in cols
            }
    return tables, columns


def _as_dirs(scripts_dir: Path | Sequence[Path]) -> list[Path]:
    return [scripts_dir] if isinstance(scripts_dir, Path) else list(scripts_dir)


def _read_tables_file(scripts_dir: Path) -> dict[str, Any]:
    path = stats_dir(scripts_dir) / TABLES_FILE
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _column_files(scripts_dir: Path) -> list[Path]:
    folder = stats_dir(scripts_dir)
    if not folder.is_dir():
        return []
    return [p for p in folder.glob("*.json") if p.name != TABLES_FILE]


def table_folders(scripts_dirs: Sequence[Path], names: Sequence[str], dialect: str = "postgres") -> dict[str, Path]:
    """The folder that owns each "schema.table": the one whose scripts define it (see `DatabaseSchema.table_folders`).
    A table no folder defines (made by hand, by an extension) goes to the first folder, the base."""
    from pgdevkit.parser import parse_directory

    defined = parse_directory(list(scripts_dirs), dialect=dialect).table_folders
    return {name: defined.get(name, scripts_dirs[0]) for name in names}


def write_stats(
    scripts_dir: Path | Sequence[Path],
    tables: dict[str, dict[str, Any]],
    columns: dict[str, dict[str, Any]],
    prune: bool = False,
    owners: Mapping[str, Path] | None = None,
) -> Path:
    """Merge into _stats/_tables.json (keys sorted; tables not in `tables` are kept,
    unless prune=True, which drops them and their column files — use for a full run)
    and write one _stats/<schema.table>.json per table for column stats.

    With several folders, `owners` says which folder holds each table (`table_folders`): a folder's `_stats/` has
    only the tables it owns. The entries a table still has in another folder (from before the split) are removed.
    Returns the first folder's `_tables.json`."""
    dirs = _as_dirs(scripts_dir)
    if len(dirs) > 1 and owners is None:
        raise ValueError("several folders need `owners` (see table_folders)")
    owner_of = {qn: (owners[qn] if owners is not None else dirs[0]) for qn in tables}
    for directory in dirs:
        mine = {qn: v for qn, v in tables.items() if owner_of[qn] == directory}
        existing = _read_tables_file(directory)
        if prune:
            for stale in _column_files(directory):
                if stale.stem not in mine:
                    stale.unlink()
            existing = {}
        else:
            # Entries of tables this run puts in another folder are history of an earlier layout.
            for moved in set(existing) & (set(tables) - set(mine)):
                del existing[moved]
                column_stats_path(directory, moved).unlink(missing_ok=True)
        existing.update(mine)
        if existing or stats_dir(directory).is_dir():
            _write_json(stats_dir(directory) / TABLES_FILE, existing)
        for qn in mine:
            _write_json(column_stats_path(directory, qn), columns[qn])
    return stats_dir(dirs[0]) / TABLES_FILE


def read_stats(scripts_dir: Path | Sequence[Path], names: list[str], columns: bool = True) -> dict[str, Any]:
    """Stats for the given "schema.table" names (all tables if empty), read
    from the JSON files of every folder (base first; a table listed by several folders is taken from the first).
    The column stats are looked up in the folder of the entry first, then in the others: a project that split its
    folders before `update-stats` knew them keeps them in the folder that owns the table.
    Unknown tables raise KeyError."""
    dirs = _as_dirs(scripts_dir)
    all_tables: dict[str, tuple[dict[str, Any], Path]] = {}
    for directory in dirs:
        for qn, entry in _read_tables_file(directory).items():
            all_tables.setdefault(qn, (entry, directory))
    if not all_tables and not any((stats_dir(d) / TABLES_FILE).exists() for d in dirs):
        raise FileNotFoundError(f"{stats_dir(dirs[0]) / TABLES_FILE} not found — run `pgdb update-stats` first")
    wanted = names or sorted(all_tables)
    missing = [n for n in wanted if n not in all_tables]
    if missing:
        raise KeyError(", ".join(missing))
    result: dict[str, Any] = {}
    for qn in wanted:
        entry_data, home = all_tables[qn]
        entry = dict(entry_data)
        if columns:
            for directory in [home, *(d for d in dirs if d != home)]:
                cpath = column_stats_path(directory, qn)
                if cpath.exists():
                    entry["columns"] = json.loads(cpath.read_text(encoding="utf-8"))
                    break
        result[qn] = entry
    return result
