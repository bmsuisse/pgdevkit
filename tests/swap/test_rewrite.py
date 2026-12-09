"""Contract tests for pgdevkit.swap.rewrite (AC1, AC2, AC3). Pure functions, no database."""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable
from typing import Any

import pytest

MAP = {"app": "app_shadow"}


def _rewrite(swap_mod: Callable[[str], Any], sql: str, mapping: dict[str, str] | None = None) -> Any:
    return swap_mod("rewrite").rewrite_schemas(sql, mapping or MAP)


# --- AC1: what is rewritten ---------------------------------------------------------------------------------
REWRITTEN = [
    pytest.param("CREATE TABLE app.t (id int);", "CREATE TABLE app_shadow.t (id int);", id="create-table"),
    pytest.param(
        "CREATE VIEW app.v AS SELECT a.id FROM app.t a;",
        "CREATE VIEW app_shadow.v AS SELECT a.id FROM app_shadow.t a;",
        id="view-and-from",
    ),
    pytest.param(
        "SELECT app.f(1), app.g(id) FROM app.t;",
        "SELECT app_shadow.f(1), app_shadow.g(id) FROM app_shadow.t;",
        id="function-calls",
    ),
    pytest.param(
        "CREATE TABLE other.t (c app.mytype);",
        "CREATE TABLE other.t (c app_shadow.mytype);",
        id="column-type",
    ),
    pytest.param(
        "SELECT '1'::app.mytype, CAST(a AS app.mytype) FROM t;",
        "SELECT '1'::app_shadow.mytype, CAST(a AS app_shadow.mytype) FROM t;",
        id="casts",
    ),
    pytest.param("CREATE INDEX ix ON app.t (a);", "CREATE INDEX ix ON app_shadow.t (a);", id="create-index-on"),
    pytest.param(
        "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS ix ON app.t USING btree (a);",
        "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS ix ON app_shadow.t USING btree (a);",
        id="create-index-variants",
    ),
    pytest.param(
        "COMMENT ON TABLE app.t IS 'a table';", "COMMENT ON TABLE app_shadow.t IS 'a table';", id="comment-table"
    ),
    pytest.param(
        "COMMENT ON COLUMN app.t.c IS 'a column';",
        "COMMENT ON COLUMN app_shadow.t.c IS 'a column';",
        id="comment-column",
    ),
    pytest.param(
        "COMMENT ON FUNCTION app.f(int) IS 'a function';",
        "COMMENT ON FUNCTION app_shadow.f(int) IS 'a function';",
        id="comment-function",
    ),
    pytest.param("SELECT app.t.c FROM app.t;", "SELECT app_shadow.t.c FROM app_shadow.t;", id="three-part-column"),
    pytest.param('SELECT * FROM "app"."t";', 'SELECT * FROM "app_shadow"."t";', id="quoted-both"),
    pytest.param('SELECT * FROM "app".t;', 'SELECT * FROM "app_shadow".t;', id="quoted-schema-only"),
    pytest.param('SELECT * FROM app."T";', 'SELECT * FROM app_shadow."T";', id="unquoted-schema-quoted-table"),
    pytest.param(
        "SELECT 1 FROM app.t -- from app.t\n;",
        "SELECT 1 FROM app_shadow.t -- from app.t\n;",
        id="code-rewritten-trailing-comment-kept",
    ),
]


@pytest.mark.parametrize(("sql", "expected"), REWRITTEN)
def test_ac1_mapped_qualifiers_are_rewritten(swap_mod: Callable[[str], Any], sql: str, expected: str) -> None:
    result = _rewrite(swap_mod, sql)
    assert result.sql == expected
    assert result.warnings == ()


UNTOUCHED = [
    pytest.param("SELECT * FROM other.t;", id="unmapped-schema"),
    pytest.param("-- app.t is described here\nSELECT 1;", id="line-comment"),
    pytest.param("/* app.t */ SELECT 1;", id="block-comment"),
    pytest.param("SELECT app.id FROM t AS app;", id="alias-with-as"),
    pytest.param("SELECT app.id FROM t app;", id="alias-without-as"),
    pytest.param("SELECT * FROM t;", id="unqualified"),
    pytest.param('SELECT * FROM "APP".t;', id="quoted-different-case-is-another-schema"),
]


@pytest.mark.parametrize("sql", UNTOUCHED)
def test_ac1_everything_else_is_untouched(swap_mod: Callable[[str], Any], sql: str) -> None:
    result = _rewrite(swap_mod, sql)
    assert result.sql == sql
    assert result.warnings == ()


def test_ac1_several_schemas_are_mapped_independently(swap_mod: Callable[[str], Any]) -> None:
    mapping = {"a": "a_shadow", "b": "b_shadow"}
    sql = "SELECT * FROM a.t JOIN b.u ON a.t.id = b.u.id JOIN c.w ON true;"
    expected = "SELECT * FROM a_shadow.t JOIN b_shadow.u ON a_shadow.t.id = b_shadow.u.id JOIN c.w ON true;"
    assert _rewrite(swap_mod, sql, mapping).sql == expected


# --- AC2: output differs from input only inside the replaced spans -------------------------------------------
AC2_TEXT = (
    "-- Übersicht für Größe ✓ (app.t in a comment stays)\r\n"
    "CREATE TABLE app.t (naïve text DEFAULT 'é');\r\n"
    '\tCREATE   VIEW  app.v AS SELECT  app.t.naïve, "Ünï" FROM app.t ;\n'
    "COMMENT ON TABLE app.t IS 'ø';\n"
)


@pytest.mark.parametrize("target", ["app_shadow", "a", "x_much_longer_replacement_name"])
def test_ac2_only_identifier_spans_change(swap_mod: Callable[[str], Any], target: str) -> None:
    out = _rewrite(swap_mod, AC2_TEXT, {"app": target}).sql

    # Independent oracle: replace every `app.` qualifier outside the leading comment line by hand.
    head, _, rest = AC2_TEXT.partition("\r\n")
    expected = head + "\r\n" + re.sub(r"\bapp\.", f"{target}.", rest)
    assert out == expected

    # Generic oracle: after removing the replacement text, nothing else differs.
    matcher = difflib.SequenceMatcher(a=AC2_TEXT, b=out, autojunk=False)
    changed_src = [AC2_TEXT[i1:i2] for tag, i1, i2, _, _ in matcher.get_opcodes() if tag in ("replace", "delete")]
    assert all(set(chunk) <= set("app") for chunk in changed_src)
    assert out.count("\r\n") == AC2_TEXT.count("\r\n")
    assert out.startswith(head + "\r\n")


# --- AC3: bodies and literals -------------------------------------------------------------------------------
# A body is stored as text and is not rebound after the rename, so a mapped schema in the code of ANY body
# (including LANGUAGE sql) or a DO block raises instead of being rewritten.
BODIES_NAMING_MAPPED_SCHEMA = [
    pytest.param(
        "CREATE FUNCTION other.f() RETURNS bigint LANGUAGE sql AS $$ SELECT count(*) FROM app.t $$;", id="sql-dollar"
    ),
    pytest.param(
        "CREATE FUNCTION other.f() RETURNS bigint AS $body$ SELECT count(*) FROM app.t $body$ LANGUAGE SQL;",
        id="sql-tagged-language-last",
    ),
    pytest.param(
        "CREATE FUNCTION other.f() RETURNS bigint AS 'SELECT count(*) FROM app.t' LANGUAGE sql;", id="sql-quoted"
    ),
    pytest.param(
        "CREATE FUNCTION other.f() RETURNS int LANGUAGE plpgsql "
        "AS $$ BEGIN RETURN (SELECT count(*) FROM app.t); END $$;",
        id="plpgsql",
    ),
    pytest.param(
        "CREATE FUNCTION other.f() RETURNS int LANGUAGE plpython3u AS $$ plpy.execute('select 1 from app.t') $$;",
        id="plpython",
    ),
    pytest.param("CREATE PROCEDURE other.p() LANGUAGE sql AS $$ DELETE FROM app.t $$;", id="procedure"),
    pytest.param("DO $$ BEGIN PERFORM 1 FROM app.t; END $$;", id="do-block"),
]


@pytest.mark.parametrize("sql", BODIES_NAMING_MAPPED_SCHEMA)
def test_ac3_mapped_schema_in_a_body_raises(swap_mod: Callable[[str], Any], sql: str) -> None:
    rw = swap_mod("rewrite")
    with pytest.raises(rw.SchemaRewriteError, match="app"):
        rw.rewrite_schemas(sql, MAP)


BODIES_THAT_ARE_FINE = [
    pytest.param(
        "CREATE FUNCTION other.f() RETURNS int LANGUAGE plpgsql AS $$ BEGIN RETURN (SELECT count(*) FROM t); END $$;",
        id="no-schema",
    ),
    pytest.param(
        "CREATE FUNCTION other.f() RETURNS int LANGUAGE sql AS $$ SELECT count(*) FROM keep.t $$;", id="unmapped"
    ),
    pytest.param(
        "CREATE FUNCTION other.f() RETURNS int LANGUAGE sql AS $$ SELECT 1 -- app.x\n /* app.x */ $$;",
        id="mapped-name-only-in-comments",
    ),
]


@pytest.mark.parametrize("sql", BODIES_THAT_ARE_FINE)
def test_ac3_bodies_without_mapped_schema_in_code_stay_byte_identical(swap_mod: Callable[[str], Any], sql: str) -> None:
    assert _rewrite(swap_mod, sql).sql == sql


def test_ac3_schema_in_string_literal_warns_and_is_not_rewritten(swap_mod: Callable[[str], Any]) -> None:
    result = _rewrite(swap_mod, "SELECT 'app.t' AS name FROM app.t;")
    assert result.sql == "SELECT 'app.t' AS name FROM app_shadow.t;"
    assert len(result.warnings) == 1
    assert "app" in result.warnings[0]


def test_ac3_literal_without_schema_gives_no_warning(swap_mod: Callable[[str], Any]) -> None:
    assert _rewrite(swap_mod, "SELECT 'hello' FROM app.t;").warnings == ()


def test_ac3_unparseable_statement_mentioning_mapped_schema_raises(swap_mod: Callable[[str], Any]) -> None:
    rw = swap_mod("rewrite")
    with pytest.raises(rw.SchemaRewriteError):
        rw.rewrite_schemas("SELECT 1;\nSELECT FROM WHERE app.t ((;\n", MAP)


def test_ac3_unparseable_statement_without_mapped_schema_passes_through(swap_mod: Callable[[str], Any]) -> None:
    sql = "SELECT FROM WHERE other.t ((;"
    assert _rewrite(swap_mod, sql).sql == sql


def test_replacement_that_is_not_a_bare_identifier_is_quoted(swap_mod: Callable[[str], Any]) -> None:
    mapping = {"app": "My Shadow"}
    assert _rewrite(swap_mod, "SELECT * FROM app.t;", mapping).sql == 'SELECT * FROM "My Shadow".t;'
    assert _rewrite(swap_mod, 'SELECT * FROM "app".t;', mapping).sql == 'SELECT * FROM "My Shadow".t;'


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        pytest.param(
            "REFRESH MATERIALIZED VIEW CONCURRENTLY app.m;",
            "REFRESH MATERIALIZED VIEW CONCURRENTLY app_shadow.m;",
            id="refresh-concurrently",
        ),
        pytest.param(
            "CREATE UNIQUE INDEX ON app.v (c) NULLS NOT DISTINCT;",
            "CREATE UNIQUE INDEX ON app_shadow.v (c) NULLS NOT DISTINCT;",
            id="nulls-not-distinct",
        ),
    ],
)
def test_raw_command_statements_are_rewritten_lexically_with_one_warning(
    swap_mod: Callable[[str], Any], sql: str, expected: str
) -> None:
    result = _rewrite(swap_mod, sql)
    assert result.sql == expected
    assert len(result.warnings) == 1


def test_lexical_rewrite_skips_strings_and_comments(swap_mod: Callable[[str], Any]) -> None:
    sql = "REFRESH MATERIALIZED VIEW CONCURRENTLY app.m; -- app.m\n"
    assert _rewrite(swap_mod, sql).sql == "REFRESH MATERIALIZED VIEW CONCURRENTLY app_shadow.m; -- app.m\n"
