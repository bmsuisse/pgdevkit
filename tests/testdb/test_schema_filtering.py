from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import pgdevkit.testdb.schema as schema_mod
from pgdevkit.testdb.schema import _iter_sql_files


def _write(base: Path, rel: str, content: str) -> Path:
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


def _names(base: Path, **kwargs: Any) -> set[Path]:
    return {f.relative_to(base) for f, _ in _iter_sql_files(base, **kwargs)}


class TestIterSqlFilesSchemaFiltering:
    def test_schemas_filter_keeps_matching(self, tmp_path: Path) -> None:
        _write(tmp_path, "billing/tables/x.sql", "CREATE TABLE billing.x (id int);\n")
        _write(tmp_path, "reporting/tables/y.sql", "CREATE TABLE reporting.y (id int);\n")

        result = _names(tmp_path, schemas=frozenset({"billing"}))
        assert result == {Path("billing/tables/x.sql")}

    def test_exclude_schemas_drops_matching(self, tmp_path: Path) -> None:
        _write(tmp_path, "billing/tables/x.sql", "CREATE TABLE billing.x (id int);\n")
        _write(tmp_path, "reporting/tables/y.sql", "CREATE TABLE reporting.y (id int);\n")

        result = _names(tmp_path, exclude_schemas=frozenset({"billing"}))
        assert result == {Path("reporting/tables/y.sql")}


class TestIterSqlFilesLaziness:
    """Same guarantee as parse_directory's (see test_parser_schemas.py): schema detection
    must run only when a schema filter is active."""

    def test_no_filters_never_detects_schemas(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _write(tmp_path, "tables/x.sql", "CREATE TABLE billing.x (id int);\n")
        calls = 0

        def counting_sql_schemas(content: str, dialect: object) -> frozenset[str]:
            nonlocal calls
            calls += 1
            return frozenset()

        monkeypatch.setattr(schema_mod, "sql_schemas", counting_sql_schemas)

        list(_iter_sql_files(tmp_path))

        assert calls == 0
