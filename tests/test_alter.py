from __future__ import annotations

from pathlib import Path

import pytest

from pgdevkit.alter import AlterError, AlterFile, check_location, parse_alter_file, read_patch, validate_alter_set


def _parse(tmp_path: Path, name: str, sql: str, folder: str = "1_dim/tables") -> AlterFile:
    path = tmp_path / folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(sql, encoding="utf-8")
    return parse_alter_file(path)


def test_columns_index_and_comment(tmp_path: Path) -> None:
    alter = _parse(
        tmp_path,
        "customer.alter.sql",
        """
        ALTER TABLE dim.customer ADD COLUMN IF NOT EXISTS im_score integer DEFAULT 0 NOT NULL;
        ALTER TABLE dim.customer ADD COLUMN IF NOT EXISTS im_note text REFERENCES dim.note (id);
        CREATE INDEX IF NOT EXISTS ix_customer_im ON dim.customer (im_score);
        COMMENT ON COLUMN dim.customer.im_score IS 'score';
        """,
    )
    assert alter.target == "dim.customer"
    assert alter.added_columns == ["im_score", "im_note"]
    check_location(alter)


def test_enum_values(tmp_path: Path) -> None:
    alter = _parse(
        tmp_path,
        "status.alter.sql",
        "ALTER TYPE dim.status ADD VALUE IF NOT EXISTS 'archived';",
        folder="1_dim/types",
    )
    assert alter.is_type
    assert alter.enum_values == ["archived"]
    check_location(alter)


@pytest.mark.parametrize(
    "sql",
    [
        "ALTER TABLE dim.customer ADD COLUMN im_score integer;",
        "ALTER TABLE dim.customer ADD COLUMN IF NOT EXISTS im_score integer NOT NULL;",
        "ALTER TABLE dim.customer ADD COLUMN IF NOT EXISTS id serial;",
        "ALTER TABLE dim.customer ADD COLUMN IF NOT EXISTS id integer PRIMARY KEY;",
        "ALTER TABLE dim.customer DROP COLUMN name;",
        "ALTER TABLE dim.other ADD COLUMN IF NOT EXISTS x integer;",
        "ALTER TABLE customer ADD COLUMN IF NOT EXISTS x integer;",
        "CREATE TABLE dim.customer (id int);",
        "CREATE INDEX ix ON dim.customer (id);",
        "COMMENT ON COLUMN dim.customer.name IS 'x';",
        "ALTER TYPE dim.customer ADD VALUE 'x';",
        "ALTER TYPE dim.customer ADD VALUE IF NOT EXISTS 'x' BEFORE 'y';",
        "",
    ],
)
def test_rejects(tmp_path: Path, sql: str) -> None:
    with pytest.raises(AlterError):
        _parse(tmp_path, "customer.alter.sql", sql)


def test_one_object_per_file(tmp_path: Path) -> None:
    with pytest.raises(AlterError, match="one alter file alters one object"):
        _parse(
            tmp_path,
            "customer.alter.sql",
            "ALTER TABLE dim.customer ADD COLUMN IF NOT EXISTS a int;"
            "ALTER TABLE dim.item ADD COLUMN IF NOT EXISTS b int;",
        )


def test_location(tmp_path: Path) -> None:
    sql = "ALTER TABLE dim.customer ADD COLUMN IF NOT EXISTS a int;"
    with pytest.raises(AlterError, match="belongs in a tables/"):
        check_location(_parse(tmp_path, "customer.alter.sql", sql, folder="1_dim/views"))
    with pytest.raises(AlterError, match="schema"):
        check_location(_parse(tmp_path, "customer.alter.sql", sql, folder="2_fact/tables"))


def test_duplicate_column_across_files(tmp_path: Path) -> None:
    sql = "ALTER TABLE dim.customer ADD COLUMN IF NOT EXISTS a int;"
    one = _parse(tmp_path / "m1", "customer.alter.sql", sql)
    two = _parse(tmp_path / "m2", "customer.alter.sql", sql)
    with pytest.raises(AlterError, match="already added"):
        validate_alter_set([one, two])


def test_patch_rows_may_set_different_columns(tmp_path: Path) -> None:
    patch = tmp_path / "customer.alter.test_data.json"
    patch.write_text('[{"id": 1, "a": 2}, {"id": 2, "b": 3}]', encoding="utf-8")
    assert read_patch(patch) == [{"id": 1, "a": 2}, {"id": 2, "b": 3}]
    patch.write_text('{"id": 1}', encoding="utf-8")
    with pytest.raises(AlterError, match="list of objects"):
        read_patch(patch)


def test_duplicate_column_in_one_file(tmp_path: Path) -> None:
    alter = _parse(
        tmp_path,
        "customer.alter.sql",
        "ALTER TABLE dim.customer ADD COLUMN IF NOT EXISTS a int;"
        "ALTER TABLE dim.customer ADD COLUMN IF NOT EXISTS a text;",
    )
    with pytest.raises(AlterError, match="the same file"):
        validate_alter_set([alter])


def test_not_null_with_default_null_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(AlterError, match="NOT NULL without a default"):
        _parse(
            tmp_path,
            "customer.alter.sql",
            "ALTER TABLE dim.customer ADD COLUMN IF NOT EXISTS x integer NOT NULL DEFAULT NULL;",
        )
