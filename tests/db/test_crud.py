from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from typing import cast

import psycopg
import pytest
from psycopg.sql import SQL, Identifier, Placeholder
from psycopg.sql import Literal as SqlLiteral
from pydantic import ConfigDict

from pgdevkit.db import (
    ComplexHelper,
    PgPool,
    PostgresTableModel,
    pg_delete,
    pg_insert,
    pg_insert_many,
    pg_retrieve,
    pg_retrieve_many,
    pg_update,
    pg_update_dict,
    pg_upsert,
    pg_upsert_many,
    pg_upsert_many_dict,
)
from pgdevkit.db.crud import OrderBy
from pgdevkit.testdb import constants
from pgdevkit.testdb.container import ensure_container
from tests.testdb.conftest import RUN_SUFFIX, requires_podman

TEST_DB = f"pgdevkit_db_selftest_{RUN_SUFFIX}"
ENV_PREFIX = "PGDEVKIT_DB_SELFTEST_"


def _admin_dsn() -> str:
    return constants.conninfo("postgres")


class Widget(PostgresTableModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str

    @staticmethod
    def get_table_name() -> tuple[str, str]:
        return ("public", "widget")

    @staticmethod
    def get_primary_key() -> Sequence[str]:
        return ["id"]


class Gizmo(PostgresTableModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    label: dict

    @staticmethod
    def get_table_name() -> tuple[str, str]:
        return ("public", "gizmo")

    @staticmethod
    def get_primary_key() -> Sequence[str]:
        return ["id"]


class Gadget(PostgresTableModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    status: str

    @staticmethod
    def get_table_name() -> tuple[str, str]:
        return ("public", "gadget")

    @staticmethod
    def get_primary_key() -> Sequence[str]:
        return ["id"]


@pytest.fixture
async def pool(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[PgPool]:
    ensure_container()
    with psycopg.connect(_admin_dsn(), autocommit=True) as con:
        con.execute(SQL("DROP DATABASE IF EXISTS {}").format(Identifier(TEST_DB)))
        con.execute(SQL("CREATE DATABASE {}").format(Identifier(TEST_DB)))
    with psycopg.connect(constants.conninfo(TEST_DB), autocommit=True) as con:
        con.execute("CREATE TABLE widget (id serial PRIMARY KEY, name text NOT NULL)")
        con.execute("CREATE TYPE label_pair AS (en text, de text)")
        con.execute("CREATE TABLE gizmo (id serial PRIMARY KEY, label label_pair NOT NULL)")
        con.execute("CREATE TYPE gadget_status AS ENUM ('active', 'inactive')")
        con.execute("CREATE TABLE gadget (id serial PRIMARY KEY, status gadget_status NOT NULL)")

    monkeypatch.setenv(f"{ENV_PREFIX}HOST", constants.HOST)
    monkeypatch.setenv(f"{ENV_PREFIX}PORT", str(constants.PORT))
    monkeypatch.setenv(f"{ENV_PREFIX}DB", TEST_DB)
    monkeypatch.setenv(f"{ENV_PREFIX}USER", constants.USER)
    monkeypatch.setenv(f"{ENV_PREFIX}PASSWORD", constants.PASSWORD)

    p = PgPool(env_prefix=ENV_PREFIX)
    await p.open()
    yield p
    await p.close()
    with psycopg.connect(_admin_dsn(), autocommit=True) as con:
        con.execute(SQL("DROP DATABASE IF EXISTS {}").format(Identifier(TEST_DB)))


@requires_podman
async def test_insert_retrieve_update_upsert_delete_roundtrip(pool: PgPool) -> None:
    async with pool.connection() as con:
        inserted = await pg_insert(con, ("public", "widget"), {"name": "sprocket"})
        assert inserted["name"] == "sprocket"
        widget_id = inserted["id"]

        fetched = await pg_retrieve(con, Widget, {"id": widget_id})
        assert fetched is not None
        assert fetched.name == "sprocket"

        fetched.name = "gadget"
        await pg_update(con, fetched, Widget)
        refetched = await pg_retrieve(con, Widget, {"id": widget_id})
        assert refetched is not None
        assert refetched.name == "gadget"

        many = await pg_retrieve_many(con, Widget, {})
        assert len(many) == 1

        deleted = await pg_delete(con, refetched, Widget)
        assert deleted is not None
        assert await pg_retrieve(con, Widget, {"id": widget_id}) is None


@requires_podman
async def test_upsert_and_upsert_many(pool: PgPool) -> None:
    async with pool.connection() as con:
        inserted = await pg_insert(con, ("public", "widget"), {"name": "sprocket"})
        widget = Widget(id=inserted["id"], name="sprocket")

        widget.name = "renamed"
        upserted = await pg_upsert(con, widget, Widget)
        assert upserted["name"] == "renamed"

        widget2 = Widget(id=widget.id + 1000, name="new-widget")
        await pg_upsert_many(con, [widget2], Widget)
        fetched = await pg_retrieve(con, Widget, {"id": widget2.id})
        assert fetched is not None
        assert fetched.name == "new-widget"


@requires_podman
async def test_upsert_many_dict_must_exist_updates_without_inserting(pool: PgPool) -> None:
    async with pool.connection() as con:
        inserted = await pg_insert(con, ("public", "widget"), {"name": "sprocket"})
        existing_id = inserted["id"]
        missing_id = existing_id + 1000

        await pg_upsert_many_dict(
            con,
            ("public", "widget"),
            [{"id": existing_id, "name": "updated"}, {"id": missing_id, "name": "ghost"}],
            ["id"],
            must_exist=True,
        )

        updated = await pg_retrieve(con, Widget, {"id": existing_id})
        assert updated is not None
        assert updated.name == "updated"
        assert await pg_retrieve(con, Widget, {"id": missing_id}) is None


@requires_podman
async def test_insert_many_accepts_model_instances(pool: PgPool) -> None:
    async with pool.connection() as con:
        await pg_insert_many(
            con,
            ("public", "widget"),
            [Widget(id=5001, name="from-model-a"), Widget(id=5002, name="from-model-b")],
        )
        fetched = await pg_retrieve_many(con, Widget, {})
        names = {w.name for w in fetched}
        assert {"from-model-a", "from-model-b"} <= names


@requires_podman
async def test_insert_retrieve_composite_column_with_normalizer(pool: PgPool) -> None:
    # label_pair mirrors a real project's locale-labels composite type: a
    # normalizer backfills a missing locale before the value is converted
    # into the psycopg composite type for INSERT. Both RETURNING and
    # pg_retrieve select complex columns as to_jsonb(), i.e. a plain dict.
    def backfill_de(value: dict) -> dict:
        if not value.get("de"):
            value = {**value, "de": f"[{value['en']}]"}
        return value

    async with pool.connection() as con:
        helper = ComplexHelper(con, normalizers={"label_pair": backfill_de})
        inserted = await pg_insert(con, ("public", "gizmo"), {"label": {"en": "Hello"}}, complex_helper=helper)
        assert inserted["label"] == {"en": "Hello", "de": "[Hello]"}  # RETURNING: plain values, like pg_retrieve
        gizmo_id = inserted["id"]

        fetched = await pg_retrieve(con, Gizmo, {"id": gizmo_id}, complex_helper=helper)
        assert fetched is not None
        assert fetched.label == {"en": "Hello", "de": "[Hello]"}


@requires_podman
async def test_update_dict_without_complex_helper_still_works_on_plain_columns(pool: PgPool) -> None:
    # complex_helper is a new optional kwarg -- omitting it (the pre-existing call
    # shape) must behave exactly as before for tables with no composite/enum columns.
    async with pool.connection() as con:
        inserted = await pg_insert(con, ("public", "widget"), {"name": "sprocket"})
        widget_id = inserted["id"]

        await pg_update_dict(con, ("public", "widget"), {"id": widget_id, "name": "renamed"}, ["id"])

        fetched = await pg_retrieve(con, Widget, {"id": widget_id})
        assert fetched is not None
        assert fetched.name == "renamed"


@requires_podman
async def test_update_dict_converts_enum_column_with_complex_helper(pool: PgPool) -> None:
    # psycopg already binds a plain str to an enum-typed UPDATE target column
    # fine on its own (Postgres resolves it via the usual assignment cast), so
    # this isn't a failing-without/passing-with case the way composite columns
    # are below -- it just confirms complex_helper doesn't break the enum path
    # and round-trips correctly end to end.
    async with pool.connection() as con:
        helper = ComplexHelper(con)
        inserted = await pg_insert(con, ("public", "gadget"), {"status": "active"}, complex_helper=helper)
        gadget_id = inserted["id"]

        await pg_update_dict(
            con, ("public", "gadget"), {"id": gadget_id, "status": "inactive"}, ["id"], complex_helper=helper
        )
        fetched = await pg_retrieve(con, Gadget, {"id": gadget_id}, complex_helper=helper)
        assert fetched is not None
        assert fetched.status == "inactive"

        # pg_update (typed-model variant) threads complex_helper through the same way.
        fetched.status = "active"
        await pg_update(con, fetched, Gadget, complex_helper=helper)
        refetched = await pg_retrieve(con, Gadget, {"id": gadget_id}, complex_helper=helper)
        assert refetched is not None
        assert refetched.status == "active"


@requires_podman
async def test_update_dict_composite_column_requires_complex_helper(pool: PgPool) -> None:
    # Unlike enums, psycopg has no built-in way to adapt a plain Python dict
    # to a composite column type -- this is the real case pg_update_dict's
    # complex_helper support fixes.
    async with pool.connection() as con:
        helper = ComplexHelper(con)
        inserted = await pg_insert(
            con, ("public", "gizmo"), {"label": {"en": "Hello", "de": "Hallo"}}, complex_helper=helper
        )
        gizmo_id = inserted["id"]

        with pytest.raises(psycopg.ProgrammingError):
            await pg_update_dict(
                con, ("public", "gizmo"), {"id": gizmo_id, "label": {"en": "Bye", "de": "Tschuess"}}, ["id"]
            )

        await pg_update_dict(
            con,
            ("public", "gizmo"),
            {"id": gizmo_id, "label": {"en": "Bye", "de": "Tschuess"}},
            ["id"],
            complex_helper=helper,
        )
        fetched = await pg_retrieve(con, Gizmo, {"id": gizmo_id}, complex_helper=helper)
        assert fetched is not None
        assert fetched.label == {"en": "Bye", "de": "Tschuess"}


@requires_podman
async def test_pg_retrieve_many_where_order_by_and_limit(pool: PgPool) -> None:
    async with pool.connection() as con:
        await pg_insert_many(
            con, ("public", "widget"), [{"name": n} for n in ("cog", "sprocket", "spring", "50% off", "gear")]
        )

        def names(rows: Sequence[Widget]) -> list[str]:
            return [r.name for r in rows]

        # unchanged: equality filters only
        assert names(await pg_retrieve_many(con, Widget, {"name": "cog"})) == ["cog"]

        # order_by: a column, several, a direction, or a composable
        assert names(await pg_retrieve_many(con, Widget, {}, order_by="name")) == [
            "50% off",
            "cog",
            "gear",
            "spring",
            "sprocket",
        ]
        assert names(await pg_retrieve_many(con, Widget, {}, order_by=[("name", "desc")], limit=2)) == [
            "sprocket",
            "spring",
        ]
        assert names(await pg_retrieve_many(con, Widget, {}, order_by=["name"], limit=0)) == []
        by_length = SQL("length(name) DESC, name")
        assert names(await pg_retrieve_many(con, Widget, {}, order_by=by_length, limit=2)) == ["sprocket", "50% off"]

        # where as a t-string: values are bound, a literal % is no problem, filters are ANDed in
        pattern = "sp%"
        assert names(await pg_retrieve_many(con, Widget, {}, where=t"name LIKE {pattern}", order_by="name")) == [
            "spring",
            "sprocket",
        ]
        assert names(await pg_retrieve_many(con, Widget, {"name": "spring"}, where=t"name LIKE {pattern}")) == [
            "spring"
        ]
        assert names(
            await pg_retrieve_many(con, Widget, {}, where=t"name LIKE '50%' OR name = {'cog'}", order_by="name")
        ) == ["50% off", "cog"]
        minimum = 0
        assert len(await pg_retrieve_many(con, Widget, {}, where=t"id > {minimum}", limit=3)) == 3
        assert await pg_retrieve_many(con, Widget, {}, where=t"false") == []

        # where as a composable (+ params), also together with filters
        like = SQL("name LIKE {p}").format(p=Placeholder("pattern"))
        assert names(
            await pg_retrieve_many(con, Widget, {}, where=like, params={"pattern": "sp%"}, order_by="name")
        ) == ["spring", "sprocket"]
        assert names(await pg_retrieve_many(con, Widget, {"name": "cog"}, where=like, params={"pattern": "c%"})) == [
            "cog"
        ]
        literal = SQL("name LIKE {p}").format(p=SqlLiteral("50%"))  # no params at all: % is not parsed
        assert names(await pg_retrieve_many(con, Widget, {}, where=literal)) == ["50% off"]

        with pytest.raises(ValueError, match="collides"):
            await pg_retrieve_many(con, Widget, {"name": "cog"}, where=like, params={"name": "x", "pattern": "x"})
        with pytest.raises(TypeError, match="t-string"):
            await pg_retrieve_many(con, Widget, {}, where=t"true", params={"x": 1})
        with pytest.raises(ValueError, match="use a list"):
            await pg_retrieve_many(con, Widget, {}, order_by=("name", "desc"))  # type: ignore[arg-type]
        # the direction is case-insensitive at runtime, though typed lowercase-only
        desc_upper = cast("OrderBy", [("name", "DESC")])
        assert names(await pg_retrieve_many(con, Widget, {}, order_by=desc_upper, limit=1)) == ["sprocket"]
        # `params` without `where` is simply unused; a missing `where` placeholder is psycopg's error
        assert names(await pg_retrieve_many(con, Widget, {"name": "cog"}, params={"unused": 1})) == ["cog"]
        with pytest.raises(ValueError, match="direction"):
            await pg_retrieve_many(con, Widget, {}, order_by=[("name", "sideways")])  # ty: ignore[invalid-argument-type]
        for bad in (-1, True, "3", 1.5):
            with pytest.raises(ValueError, match="limit"):
                await pg_retrieve_many(con, Widget, {}, limit=bad)  # ty: ignore[invalid-argument-type]
        # a column name is an identifier, never SQL
        with pytest.raises(psycopg.errors.UndefinedColumn):
            await pg_retrieve_many(con, Widget, {}, order_by="name; DROP TABLE widget")
        await con.rollback()


@requires_podman
async def test_pg_retrieve_many_where_with_complex_helper(pool: PgPool) -> None:
    async with pool.connection() as con:
        await pg_insert_many(
            con, ("public", "gadget"), [{"status": "active"}, {"status": "inactive"}, {"status": "active"}]
        )
        rows = await pg_retrieve_many(
            con, Gadget, {"status": "active"}, complex_helper=ComplexHelper(con), order_by=[("id", "desc")], limit=1
        )
        assert [(r.id, r.status) for r in rows] == [(3, "active")]
        status = "inactive"
        rows = await pg_retrieve_many(con, Gadget, {}, complex_helper=ComplexHelper(con), where=t"status = {status}")
        assert [(r.id, r.status) for r in rows] == [(2, "inactive")]


@requires_podman
async def test_pooled_connection_is_unchanged_after_pg_helpers_with_complex_helper(pool: PgPool) -> None:
    # Fixes #54: type registration used to stick to the physical connection and so to the next pool user.
    single = PgPool(env_prefix=ENV_PREFIX, max_size=1, min_size=1)
    await single.open()
    try:
        plain = "SELECT 'active'::gadget_status, ROW('a', 'b')::label_pair"

        async def plain_read() -> tuple[int, tuple]:
            async with single.connection() as con:
                row = await (await con.execute(plain)).fetchone()
                return con.pgconn.backend_pid, row  # ty: ignore[invalid-explicit-return]

        pid, before = await plain_read()
        assert before == ("active", "(a,b)")

        async with single.connection() as con:
            assert con.pgconn.backend_pid == pid  # one physical connection: the next user gets this one again
            helper = ComplexHelper(con)
            await pg_insert(con, ("public", "gadget"), {"status": "active"}, complex_helper=helper)
            await pg_insert(con, ("public", "gizmo"), {"label": {"en": "Hi", "de": "Hallo"}}, complex_helper="auto")
            await pg_upsert_many_dict(
                con, ("public", "gizmo"), [{"id": 1, "label": {"en": "a", "de": "b"}}], ["id"], complex_helper=helper
            )
            assert [g.status for g in await pg_retrieve_many(con, Gadget, {}, complex_helper=helper)] == ["active"]
            assert (await pg_retrieve(con, Gizmo, {"id": 1}, complex_helper="auto")) is not None
            # inside the same checkout, too
            assert await (await con.execute(plain)).fetchone() == before

        assert await plain_read() == (pid, before)  # after release and re-acquire
    finally:
        await single.close()
