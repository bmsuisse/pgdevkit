from __future__ import annotations

from pathlib import Path

import pytest

import pgdevkit.parser as parser_mod
from pgdevkit.parser import parse_directory


def _write(directory: Path, name: str, content: str) -> Path:
    p = directory / name
    p.write_text(content, encoding="utf-8")
    return p


class TestParseDirectorySchemaFiltering:
    def test_no_filters_parses_everything(self, tmp_path: Path) -> None:
        _write(tmp_path, "billing.sql", "CREATE TABLE billing.a (id int);\n")
        _write(tmp_path, "reporting.sql", "CREATE TABLE reporting.b (id int);\n")
        schema = parse_directory(tmp_path)
        assert set(schema.tables) == {"billing.a", "reporting.b"}

    def test_schemas_filter_keeps_matching_and_undetectable(self, tmp_path: Path) -> None:
        _write(tmp_path, "billing.sql", "CREATE TABLE billing.a (id int);\n")
        _write(tmp_path, "reporting.sql", "CREATE TABLE reporting.b (id int);\n")

        schema = parse_directory(tmp_path, schemas=frozenset({"billing"}))
        assert set(schema.tables) == {"billing.a"}

    def test_exclude_schemas_drops_matching(self, tmp_path: Path) -> None:
        _write(tmp_path, "billing.sql", "CREATE TABLE billing.a (id int);\n")
        _write(tmp_path, "reporting.sql", "CREATE TABLE reporting.b (id int);\n")

        schema = parse_directory(tmp_path, exclude_schemas=frozenset({"billing"}))
        assert set(schema.tables) == {"reporting.b"}


class TestParseDirectoryLaziness:
    """Schema detection is a full sqlglot parse per file, on top of the parse parse_directory
    needs anyway -- so it must run only when a schema filter is actually active."""

    def test_no_filters_never_detects_schemas(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _write(tmp_path, "a.sql", "CREATE TABLE billing.a (id int);\n")
        calls = 0

        def counting_sql_schemas(content: str, dialect: object) -> frozenset[str]:
            nonlocal calls
            calls += 1
            return frozenset()

        monkeypatch.setattr(parser_mod, "sql_schemas", counting_sql_schemas)

        parse_directory(tmp_path)

        assert calls == 0
