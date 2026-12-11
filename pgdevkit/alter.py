"""Alter files: `<name>.alter.sql` (see pgdevkit.envtag) extend a table or enum type that
another file, usually in another database folder, owns. They are how a module or an app adds
columns to a core table or values to a core enum without touching the core folder.

An alter file is deliberately narrow, so that it is safe to apply on top of an existing database
and to re-apply:

- `ALTER TABLE s.t ADD COLUMN IF NOT EXISTS ...`: the column is nullable, or has a default (so rows
  and code that do not know it keep working); no primary key, identity or serial columns. Inline
  `REFERENCES` / `CHECK` / `UNIQUE` / `DEFAULT` are fine (they apply only when the column is added).
- `CREATE [UNIQUE] INDEX IF NOT EXISTS ... ON s.t (...)` on the table of the file.
- `COMMENT ON COLUMN s.t.c IS ...` for a column the file adds.
- `ALTER TYPE s.e ADD VALUE IF NOT EXISTS 'v'` (appended, no BEFORE/AFTER).

Everything else (drop, rename, retype, other creates) is an error, as is a file whose statements
target another object than its name says. Views, functions and procedures have exactly one owner
and no alter form. The data of the added columns is supplied by `<name>.alter.test_data.json`, a
list of objects with the primary key of the owner's rows and the new columns (an update, never an
insert).
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import sqlglot
import sqlglot.expressions as exp

from pgdevkit.dialect import POSTGRES, Dialect
from pgdevkit.envtag import is_alter_file, strip_alter_suffix
from pgdevkit.migrate import _split_sql
from pgdevkit.sql_text import strip_line_comments

_ALTER_TYPE_ADD_VALUE = re.compile(
    r"^ALTER\s+TYPE\s+(?P<schema>\w+)\.(?P<name>\w+)\s+ADD\s+VALUE\s+IF\s+NOT\s+EXISTS\s+'(?P<value>(?:[^']|'')*)'\s*$",
    re.IGNORECASE | re.DOTALL,
)


class AlterError(ValueError):
    """An alter file (or a set of them) breaks the rules in the module docstring."""

    def __init__(self, path: Path | None, message: str) -> None:
        super().__init__(f"{path}: {message}" if path is not None else message)
        self.path = path
        self.message = message


@dataclass(frozen=True)
class AlterStatement:
    sql: str
    columns: tuple[exp.ColumnDef, ...] = ()
    index: exp.Create | None = None
    enum_value: str | None = None
    comment_column: str | None = None


@dataclass(frozen=True)
class AlterFile:
    path: Path
    target: str  # schema.name of the table or enum type
    is_type: bool
    statements: tuple[AlterStatement, ...] = field(default_factory=tuple)

    @property
    def added_columns(self) -> list[str]:
        return [c.name for s in self.statements for c in s.columns]

    @property
    def enum_values(self) -> list[str]:
        return [s.enum_value for s in self.statements if s.enum_value is not None]


def _qualified(table: exp.Table, path: Path, sql: str) -> str:
    db = table.args.get("db")
    if db is None or not table.name:
        raise AlterError(path, f"name the schema of the target: {sql!r}")
    return f"{db.name}.{table.name}"


def _check_column(col: exp.ColumnDef, path: Path) -> None:
    if not col.args.get("exists"):
        raise AlterError(
            path, f"column {col.name!r}: use ADD COLUMN IF NOT EXISTS (alter files are applied repeatedly)"
        )
    if col.kind is None:
        raise AlterError(path, f"column {col.name!r}: give it a type")
    if col.kind.this in (exp.DataType.Type.SERIAL, exp.DataType.Type.SMALLSERIAL, exp.DataType.Type.BIGSERIAL):
        raise AlterError(path, f"column {col.name!r}: serial columns are not allowed, give a plain type and a default")
    not_null = False
    has_default = False
    for constraint in col.constraints:
        kind = constraint.kind
        if isinstance(kind, exp.PrimaryKeyColumnConstraint):
            raise AlterError(path, f"column {col.name!r}: an alter file cannot add a primary key")
        if isinstance(kind, exp.GeneratedAsIdentityColumnConstraint):
            raise AlterError(path, f"column {col.name!r}: identity columns are not allowed")
        if isinstance(kind, exp.NotNullColumnConstraint) and not kind.args.get("allow_null"):
            not_null = True
        if isinstance(kind, exp.DefaultColumnConstraint) and not isinstance(kind.this, exp.Null):
            has_default = True  # DEFAULT NULL fills nothing
        if isinstance(kind, exp.ComputedColumnConstraint):
            has_default = True
    if not_null and not has_default:
        raise AlterError(path, f"column {col.name!r} is NOT NULL without a default: existing rows could not be filled")


def _parse_statement(stmt: str, path: Path, dialect: Dialect) -> tuple[AlterStatement, str, bool]:
    """(statement, target, target_is_type) for one statement of an alter file."""
    m = _ALTER_TYPE_ADD_VALUE.match(strip_line_comments(stmt).strip())
    if m:
        return (
            AlterStatement(sql=stmt, enum_value=m.group("value").replace("''", "'")),
            (f"{m.group('schema')}.{m.group('name')}"),
            True,
        )
    if re.match(r"^\s*ALTER\s+TYPE\b", strip_line_comments(stmt), re.IGNORECASE):
        raise AlterError(
            path, f"only ALTER TYPE s.e ADD VALUE IF NOT EXISTS 'v' (no BEFORE/AFTER) is allowed: {stmt!r}"
        )

    try:
        expr = sqlglot.parse_one(stmt, dialect=dialect.sqlglot_name)
    except sqlglot.errors.ParseError as e:
        raise AlterError(path, f"cannot parse {stmt!r}: {e}") from e

    if isinstance(expr, exp.Alter) and (expr.args.get("kind") or "").upper() == "TABLE":
        target = _qualified(expr.this, path, stmt)
        actions = expr.args.get("actions") or []
        columns = tuple(a for a in actions if isinstance(a, exp.ColumnDef))
        if not actions or len(columns) != len(actions):
            raise AlterError(path, f"only ADD COLUMN IF NOT EXISTS is allowed in ALTER TABLE: {stmt!r}")
        for col in columns:
            _check_column(col, path)
        return AlterStatement(sql=stmt, columns=columns), target, False

    if isinstance(expr, exp.Create) and (expr.args.get("kind") or "").upper() == "INDEX":
        index = expr.this
        table = index.args.get("table") if isinstance(index, exp.Index) else None
        if not isinstance(table, exp.Table):
            raise AlterError(path, f"cannot find the table of the index: {stmt!r}")
        if not expr.args.get("exists"):
            raise AlterError(path, f"use CREATE INDEX IF NOT EXISTS (alter files are applied repeatedly): {stmt!r}")
        return AlterStatement(sql=stmt, index=expr), _qualified(table, path, stmt), False

    if isinstance(expr, exp.Comment) and (expr.args.get("kind") or "").upper() == "COLUMN":
        column = expr.this
        if not isinstance(column, exp.Column) or column.args.get("db") is None or not column.table:
            raise AlterError(path, f"name schema, table and column: {stmt!r}")
        return (
            AlterStatement(sql=stmt, comment_column=column.name),
            f"{column.args['db'].name}.{column.table}",
            False,
        )

    raise AlterError(
        path,
        "not allowed in an alter file (only ADD COLUMN IF NOT EXISTS, CREATE INDEX IF NOT EXISTS, "
        f"COMMENT ON COLUMN and ALTER TYPE ... ADD VALUE IF NOT EXISTS): {stmt!r}",
    )


def parse_alter_file(path: Path, content: str | None = None, dialect: Dialect = POSTGRES) -> AlterFile:
    """Parse and validate one alter file; raises `AlterError` when it breaks a rule."""
    if dialect.name != "postgres":
        raise AlterError(path, f"alter files are only supported for postgres, not {dialect.name}")
    sql = path.read_text(encoding="utf-8") if content is None else content

    statements: list[AlterStatement] = []
    target: str | None = None
    is_type = False
    for stmt in _split_sql(sql):
        if not strip_line_comments(stmt).strip():
            continue
        statement, stmt_target, stmt_is_type = _parse_statement(stmt, path, dialect)
        if target is None:
            target, is_type = stmt_target, stmt_is_type
        elif (stmt_target, stmt_is_type) != (target, is_type):
            raise AlterError(path, f"one alter file alters one object, found {target} and {stmt_target}")
        statements.append(statement)
    if target is None:
        raise AlterError(path, "empty alter file")

    expected = strip_alter_suffix(path)
    if target.split(".", 1)[1].lower() != expected.lower():
        raise AlterError(
            path, f"alters {target} but the file name says {expected!r}: name it {target.split('.', 1)[1]}.alter.sql"
        )

    added = {c.name.lower() for s in statements for c in s.columns}
    for s in statements:
        if s.comment_column is not None and s.comment_column.lower() not in added:
            raise AlterError(path, f"COMMENT ON COLUMN must describe a column this file adds: {s.sql!r}")
    if is_type and any(s.columns or s.index is not None for s in statements):
        raise AlterError(path, "an enum type can only get ADD VALUE statements")
    return AlterFile(path=path, target=target, is_type=is_type, statements=tuple(statements))


def check_location(alter: AlterFile) -> None:
    """An alter file sits where the object it extends sits: `<layer>/tables/` (`<layer>/types/` for
    an enum), in the layer folder of the target's schema (a numeric `1_` prefix does not count)."""
    folder = alter.path.parent
    expected_folder = "types" if alter.is_type else "tables"
    if folder.name != expected_folder:
        raise AlterError(alter.path, f"belongs in a {expected_folder}/ folder, not {folder.name}/")
    schema = re.sub(r"^\d+_", "", folder.parent.name)
    if schema.lower() != alter.target.split(".", 1)[0].lower():
        raise AlterError(
            alter.path, f"alters {alter.target} but sits in the folder of schema {schema!r} ({folder.parent.name}/)"
        )


_OBJECT_FOLDERS = {"types", "tables", "scalar_functions", "functions", "views", "table_functions", "procedures"}


def _object_key(path: Path, base_dir: Path) -> tuple[str, ...]:
    """What a file defines: the same schema, object type and file name, whatever the numeric layer
    prefix of its folder (`1_dim/tables/x.sql` and `dim/tables/x.sql` are the same object)."""
    relative = path.relative_to(base_dir)
    if path.parent.name in _OBJECT_FOLDERS and len(relative.parts) >= 3:
        schema = re.sub(r"^\d+_", "", path.parent.parent.name).lower()
        return (schema, path.parent.name, path.name)
    return relative.parts


def claim_relative_path(seen: dict[tuple[str, ...], Path], base_dir: Path, path: Path) -> None:
    """Database folders are one schema: an object defined in two of them is a clash (a later
    folder extends an object of an earlier one with an alter file, it does not redefine it).
    Objects are told apart by schema, type folder and file name, other files by relative path."""
    if is_alter_file(path):
        return  # several folders may extend the same object; validate_alter_set checks their contents
    key = _object_key(path, base_dir)
    if key in seen:
        raise AlterError(
            path,
            f"{path.relative_to(base_dir)} is also defined in {seen[key]}; a folder can only add objects "
            "or extend one with an alter file (<name>.alter.sql)",
        )
    seen[key] = path


def validate_alter_set(files: Iterable[AlterFile]) -> None:
    """Rules across files: two alter files must not add the same column or the same enum value."""
    seen: dict[tuple[str, str], Path] = {}
    by_target: dict[str, list[AlterFile]] = defaultdict(list)
    for f in files:
        by_target[f.target].append(f)
        for name in [*f.added_columns, *f.enum_values]:
            key = (f.target, name.lower() if not f.is_type else name)
            if key in seen:
                what = "value" if f.is_type else "column"
                by = "the same file" if seen[key] == f.path else str(seen[key])
                raise AlterError(f.path, f"{what} {name!r} of {f.target} is already added by {by}")
            seen[key] = f.path


def read_patch(path: Path) -> list[dict[str, Any]]:
    """Rows of a `<name>.alter.test_data.json`: a list of objects (rows may set different columns)."""
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise AlterError(path, f"not valid JSON: {e}") from e
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise AlterError(path, "a patch is a JSON list of objects")
    return rows
