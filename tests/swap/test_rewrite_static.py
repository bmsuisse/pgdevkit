"""Static renames (permanent, e.g. a schema name that differs per environment) versus swapped schemas
(renamed to a shadow that is renamed away again): only the latter must stay out of function bodies."""

from __future__ import annotations

import pytest

from pgdevkit.swap.errors import SchemaRewriteError
from pgdevkit.swap.rewrite import rewrite_schemas

MAPPING = {"ext": "ext_prod", "app": "app_shadow"}
STATIC = ["ext"]


def test_static_schema_is_rewritten_inside_a_function_body() -> None:
    sql = "CREATE FUNCTION other.f() RETURNS int LANGUAGE plpgsql AS $$ BEGIN RETURN (SELECT 1 FROM ext.t); END $$;"

    result = rewrite_schemas(sql, MAPPING, static=STATIC)

    assert result.sql == sql.replace("ext.t", "ext_prod.t")


def test_static_schema_is_rewritten_inside_a_do_block() -> None:
    sql = "DO $$ BEGIN PERFORM ext.f(); END $$;"

    assert rewrite_schemas(sql, MAPPING, static=STATIC).sql == "DO $$ BEGIN PERFORM ext_prod.f(); END $$;"


def test_comments_and_strings_inside_a_body_stay_untouched() -> None:
    sql = "CREATE FUNCTION other.f() RETURNS text LANGUAGE sql AS $$ SELECT 'ext.x' -- ext.y\n $$;"

    assert rewrite_schemas(sql, MAPPING, static=STATIC).sql == sql


def test_a_swapped_schema_in_a_body_still_raises_when_static_ones_are_present() -> None:
    sql = "CREATE FUNCTION other.f() RETURNS int LANGUAGE sql AS $$ SELECT ext.a() + app.b() $$;"

    with pytest.raises(SchemaRewriteError, match="body"):
        rewrite_schemas(sql, MAPPING, static=STATIC)


def test_without_static_every_mapped_schema_raises_in_a_body() -> None:
    sql = "CREATE FUNCTION other.f() RETURNS int LANGUAGE sql AS $$ SELECT ext.a() $$;"

    with pytest.raises(SchemaRewriteError):
        rewrite_schemas(sql, MAPPING)


def test_static_schema_outside_bodies_is_rewritten_like_any_other() -> None:
    sql = "CREATE VIEW app.v AS SELECT * FROM ext.t;"

    assert rewrite_schemas(sql, MAPPING, static=STATIC).sql == "CREATE VIEW app_shadow.v AS SELECT * FROM ext_prod.t;"
