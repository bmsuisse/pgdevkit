from __future__ import annotations

from pathlib import Path

from pgdevkit.migrate import list_migration_files


def _write(directory: Path, name: str, content: str) -> Path:
    p = directory / name
    p.write_text(content, encoding="utf-8")
    return p


class TestListMigrationFilesSchemaFiltering:
    def test_no_filters_lists_everything(self, tmp_path: Path) -> None:
        a = _write(tmp_path, "001_a.sql", "CREATE TABLE billing.a (id int);\n")
        b = _write(tmp_path, "002_b.sql", "CREATE TABLE reporting.b (id int);\n")
        assert list_migration_files(tmp_path) == sorted([a, b])

    def test_schemas_filter_keeps_matching(self, tmp_path: Path) -> None:
        billing = _write(tmp_path, "001_billing.sql", "CREATE TABLE billing.a (id int);\n")
        reporting = _write(tmp_path, "002_reporting.sql", "CREATE TABLE reporting.b (id int);\n")

        result = list_migration_files(tmp_path, schemas=frozenset({"billing"}))
        assert result == [billing]
        assert reporting not in result

    def test_exclude_schemas_drops_matching(self, tmp_path: Path) -> None:
        billing = _write(tmp_path, "001_billing.sql", "CREATE TABLE billing.a (id int);\n")
        reporting = _write(tmp_path, "002_reporting.sql", "CREATE TABLE reporting.b (id int);\n")

        result = list_migration_files(tmp_path, exclude_schemas=frozenset({"billing"}))
        assert result == [reporting]
        assert billing not in result

    def test_undetectable_schema_always_kept(self, tmp_path: Path) -> None:
        undetectable = _write(tmp_path, "001_common.sql", "select 1;\n")

        assert list_migration_files(tmp_path, schemas=frozenset({"billing"})) == [undetectable]
        assert list_migration_files(tmp_path, exclude_schemas=frozenset({"billing"})) == [undetectable]
