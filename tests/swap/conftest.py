"""Shared helpers for the pgdevkit.swap contract tests.

The module under test is only imported through the `swap_mod` loader, inside the test body, so a missing module
fails each test individually with ModuleNotFoundError instead of breaking collection.
"""

from __future__ import annotations

import importlib
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, LiteralString, cast

import psycopg
import pytest


def lit(sql: str) -> LiteralString:
    """psycopg types its SQL as LiteralString; these tests build theirs with f-strings."""
    return cast(LiteralString, sql)


@pytest.fixture
def swap_mod() -> Callable[[str], Any]:
    """Return a loader: swap_mod("rewrite") -> pgdevkit.swap.rewrite, swap_mod("") -> pgdevkit.swap."""

    def load(name: str = "") -> Any:
        return importlib.import_module("pgdevkit.swap" + (f".{name}" if name else ""))

    return load


class Env:
    """Uniquely named schemas/tables/roles per test, all removed on teardown."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.uid = "sw" + uuid.uuid4().hex[:8]
        self._conns: list[psycopg.Connection[Any]] = []
        self._schemas: list[str] = []
        self._tables: list[str] = []
        self._roles: list[str] = []
        self.main = self.connect()

    # -- naming -------------------------------------------------------------------------------------------
    def schema(self, label: str = "s") -> str:
        name = f"{self.uid}_{label}"
        self._schemas.append(name)
        return name

    def tracking_table(self) -> str:
        name = f"public.{self.uid}_progress"
        self._tables.append(name)
        return name

    def table(self, label: str) -> str:
        name = f"public.{self.uid}_{label}"
        self._tables.append(name)
        return name

    def role(self, label: str) -> str:
        name = f"{self.uid}_{label}"
        self.main.execute(lit(f"CREATE ROLE {name}"))
        self._roles.append(name)
        return name

    @staticmethod
    def shadow(live: str) -> str:
        return f"{live}__shadow"

    @staticmethod
    def old(live: str) -> str:
        return f"{live}__old"

    # -- connections / queries ----------------------------------------------------------------------------
    def connect(self, *, autocommit: bool = True) -> psycopg.Connection[Any]:
        conn = psycopg.connect(self.dsn, autocommit=autocommit)
        self._conns.append(conn)
        return conn

    def rows(self, sql: str) -> list[tuple[Any, ...]]:
        return self.main.execute(lit(sql)).fetchall()

    def exists(self, schema: str) -> bool:
        return bool(self.rows(f"SELECT 1 FROM pg_namespace WHERE nspname = '{schema}'"))

    def marker(self, schema: str) -> str:
        return str(self.rows(f"SELECT v FROM {schema}.marker")[0][0])

    # -- fixtures of data ---------------------------------------------------------------------------------
    def make_marked_schema(self, schema: str, value: str) -> None:
        """Schema with a table `marker(v)` holding one row."""
        self.main.execute(lit(f"CREATE SCHEMA {schema}"))
        self.main.execute(lit(f"CREATE TABLE {schema}.marker (v text)"))
        self.main.execute(lit(f"INSERT INTO {schema}.marker VALUES ('{value}')"))

    def seed_live(self, live: str) -> None:
        """A live schema with old content that a rebuild must replace."""
        self.main.execute(lit(f"CREATE SCHEMA {live}"))
        self.main.execute(lit(f"CREATE TABLE {live}.base (id int PRIMARY KEY, v text)"))
        self.main.execute(lit(f"INSERT INTO {live}.base VALUES (1, 'old')"))
        self.main.execute(lit(f"CREATE TABLE {live}.legacy (id int)"))

    def close(self) -> None:
        for conn in self._conns:
            try:
                if not conn.closed:
                    conn.rollback()
                    conn.close()
            except psycopg.Error:
                pass
        with psycopg.connect(self.dsn, autocommit=True) as admin:
            for s in self._schemas:
                for name in (s, f"{s}__shadow", f"{s}__old"):
                    admin.execute(lit(f"DROP SCHEMA IF EXISTS {name} CASCADE"))
            for t in self._tables:
                admin.execute(lit(f"DROP TABLE IF EXISTS {t}"))
            for r in self._roles:
                admin.execute(lit(f"DROP OWNED BY {r}"))
                admin.execute(lit(f"DROP ROLE IF EXISTS {r}"))


@pytest.fixture
def env(postgres_dsn: str) -> Iterator[Env]:
    e = Env(postgres_dsn)
    try:
        yield e
    finally:
        e.close()


@pytest.fixture
def std_files(tmp_path: Path) -> Callable[[str], list[Path]]:
    """Three plain-SQL files (real schema names) building tables, a materialized view with an index,
    a view and a SQL-standard (BEGIN ATOMIC, bound by oid) function in schema `live`. They never mention a
    shadow schema."""

    def make(live: str) -> list[Path]:
        files = {
            "01_base.sql": f"CREATE TABLE {live}.base (id int PRIMARY KEY, v text);\n"
            f"INSERT INTO {live}.base VALUES (1, 'new');\n",
            "02_mv.sql": f"CREATE MATERIALIZED VIEW {live}.mv AS SELECT id, v FROM {live}.base;\n"
            f"CREATE INDEX mv_id ON {live}.mv (id);\n",
            "03_api.sql": f"CREATE VIEW {live}.v AS SELECT id, v FROM {live}.mv;\n"
            f"CREATE FUNCTION {live}.cnt() RETURNS bigint LANGUAGE sql "
            f"BEGIN ATOMIC SELECT count(*) FROM {live}.v; END;\n",
        }
        out = []
        for name, content in files.items():
            p = tmp_path / name
            p.write_text(content, encoding="utf-8")
            out.append(p)
        return out

    return make
