from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import psycopg
import pytest

from pgdevkit.alter import AlterError
from pgdevkit.testdb.schema import apply_schema


def _write(root: Path, rel: str, content: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


@pytest.fixture
def folders(tmp_path: Path) -> tuple[Path, Path]:
    base = tmp_path / "base"
    ext = tmp_path / "ext"
    _write(base, "myapp/schema.sql", "create schema if not exists myapp;")
    _write(
        base,
        "myapp/types/status.sql",
        "do $$ begin create type myapp.status as enum ('new'); exception when duplicate_object then null; end $$;",
    )
    _write(
        base,
        "myapp/tables/customer.sql",
        "create table if not exists myapp.customer (id integer primary key, name text not null, status myapp.status);",
    )
    _write(base, "myapp/tables/customer.test_data.json", json.dumps([{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]))
    _write(
        base,
        "myapp/views/customer_v.sql",
        "create or replace view myapp.customer_v as select id, name from myapp.customer;",
    )
    _write(
        ext,
        "myapp/tables/customer.alter.sql",
        "alter table myapp.customer add column if not exists score integer default 0 not null;"
        "alter table myapp.customer add column if not exists tags text[];",
    )
    _write(
        ext,
        "myapp/types/status.alter.sql",
        "alter type myapp.status add value if not exists 'archived';",
    )
    _write(ext, "myapp/tables/customer.alter.test_data.json", json.dumps([{"id": 2, "score": 7, "tags": ["x", "y"]}]))
    return base, ext


async def _rows(dsn: str, sql: str) -> list[Any]:
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as con, con.cursor() as cur:
        await cur.execute(cast(Any, sql))
        return await cur.fetchall()


async def test_alter_adds_columns_values_and_patches_rows(clean_db: str, folders: tuple[Path, Path]) -> None:
    async with await psycopg.AsyncConnection.connect(clean_db, autocommit=True) as con:
        await apply_schema(con, [*folders])
        await apply_schema(con, [*folders])  # repeatable
    assert await _rows(clean_db, "select id, score, tags from myapp.customer order by id") == [
        (1, 0, None),
        (2, 7, ["x", "y"]),
    ]
    assert await _rows(clean_db, "select unnest(enum_range(null::myapp.status))::text") == [("new",), ("archived",)]


async def test_patch_survives_base_data_reload(clean_db: str, folders: tuple[Path, Path]) -> None:
    async with await psycopg.AsyncConnection.connect(clean_db, autocommit=True) as con:
        await apply_schema(con, [*folders])
        await apply_schema(con, [*folders], force_reset=True)
    assert await _rows(clean_db, "select score from myapp.customer order by id") == [(0,), (7,)]


async def test_patch_for_missing_row_is_an_error(clean_db: str, folders: tuple[Path, Path]) -> None:
    _write(folders[1], "myapp/tables/customer.alter.test_data.json", json.dumps([{"id": 99, "score": 1}]))
    async with await psycopg.AsyncConnection.connect(clean_db, autocommit=True) as con:
        with pytest.raises(AlterError, match="no row"):
            await apply_schema(con, [*folders])


async def test_patch_cannot_set_columns_of_the_owner(clean_db: str, folders: tuple[Path, Path]) -> None:
    _write(folders[1], "myapp/tables/customer.alter.test_data.json", json.dumps([{"id": 1, "name": "z"}]))
    async with await psycopg.AsyncConnection.connect(clean_db, autocommit=True) as con:
        with pytest.raises(AlterError, match="can only set the columns"):
            await apply_schema(con, [*folders])


async def test_unknown_target_is_an_error(clean_db: str, folders: tuple[Path, Path]) -> None:
    _write(folders[1], "myapp/tables/ghost.alter.sql", "alter table myapp.ghost add column if not exists a int;")
    async with await psycopg.AsyncConnection.connect(clean_db, autocommit=True) as con:
        with pytest.raises(AlterError, match="not defined"):
            await apply_schema(con, [*folders])


async def test_same_path_in_two_folders_is_an_error(clean_db: str, folders: tuple[Path, Path]) -> None:
    _write(folders[1], "myapp/tables/customer.sql", "create table if not exists myapp.customer (id integer);")
    async with await psycopg.AsyncConnection.connect(clean_db, autocommit=True) as con:
        with pytest.raises(AlterError, match="also defined"):
            await apply_schema(con, [*folders])


async def test_env_tagged_alter_only_applies_in_its_env(clean_db: str, folders: tuple[Path, Path]) -> None:
    _write(
        folders[1],
        "myapp/tables/customer.alter.prod.sql",
        "alter table myapp.customer add column if not exists prod_only text;",
    )
    async with await psycopg.AsyncConnection.connect(clean_db, autocommit=True) as con:
        await apply_schema(con, [*folders])
    cols = await _rows(clean_db, "select column_name from information_schema.columns where table_name = 'customer'")
    assert ("prod_only",) not in cols
    async with await psycopg.AsyncConnection.connect(clean_db, autocommit=True) as con:
        await apply_schema(con, [*folders], env="prod")
    cols = await _rows(clean_db, "select column_name from information_schema.columns where table_name = 'customer'")
    assert ("prod_only",) in cols
