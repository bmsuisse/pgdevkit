"""Rewriter cases found in review: comments in front of DO / AS, single-quoted bodies, escape strings."""

from __future__ import annotations

import pytest

from pgdevkit.swap.errors import SchemaRewriteError
from pgdevkit.swap.rewrite import rewrite_schemas

MAPPING = {"app": "app_shadow"}


def test_a_comment_before_a_do_block_does_not_hide_it() -> None:
    sql = "-- cleanup\nDO $$ BEGIN DELETE FROM app.t; END $$;"

    with pytest.raises(SchemaRewriteError, match="DO block"):
        rewrite_schemas(sql, MAPPING)


def test_a_comment_between_as_and_the_body_does_not_hide_the_body() -> None:
    sql = "CREATE FUNCTION other.f() RETURNS int LANGUAGE sql AS /* note */ $$ SELECT app.g() $$;"

    with pytest.raises(SchemaRewriteError, match="body"):
        rewrite_schemas(sql, MAPPING)


def test_a_single_quoted_body_naming_a_mapped_schema_is_rejected() -> None:
    sql = "CREATE FUNCTION other.f() RETURNS int LANGUAGE sql AS 'SELECT app.g()';"

    with pytest.raises(SchemaRewriteError, match="dollar quoting"):
        rewrite_schemas(sql, MAPPING)


def test_a_single_quoted_body_without_a_mapped_schema_is_left_alone() -> None:
    sql = "CREATE FUNCTION other.f() RETURNS int LANGUAGE sql AS 'SELECT 1';"

    assert rewrite_schemas(sql, MAPPING).sql == sql


def test_an_escaped_quote_in_an_e_string_does_not_derail_the_rewrite() -> None:
    sql = r"CREATE VIEW app.v AS SELECT E'it\'s; app.t' AS s FROM app.t;"

    result = rewrite_schemas(sql, MAPPING)

    assert result.sql == sql.replace("VIEW app.v", "VIEW app_shadow.v").replace("FROM app.t", "FROM app_shadow.t")
    assert len(result.warnings) == 1  # the literal names the schema
