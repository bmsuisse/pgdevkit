"""The lexer behind statement splitting and the lexical fallback."""

from __future__ import annotations

from pgdevkit.swap import lexer
from pgdevkit.swap.lexer import Kind


def _kinds(sql: str) -> list[Kind]:
    return [t.kind for t in lexer.tokenize(sql)]


def test_a_backslash_escape_in_an_e_string_does_not_end_the_string() -> None:
    sql = r"SELECT E'it\'s app.t' AS x; SELECT 2;"

    assert len(lexer.split_statements(sql)) == 2
    assert _kinds(sql).count(Kind.STRING) == 1


def test_a_backslash_in_a_plain_string_is_just_a_character() -> None:
    sql = r"SELECT 'a\' AS x; SELECT 'b';"

    assert len(lexer.split_statements(sql)) == 2


def test_a_word_ending_in_e_before_a_quote_is_not_an_escape_string() -> None:
    sql = r"SELECT name'a\' ; SELECT 1;"  # `name` is a word, not the E prefix

    assert len(lexer.split_statements(sql)) == 2


def test_begin_atomic_body_is_one_statement_even_with_case_end() -> None:
    sql = (
        "CREATE FUNCTION a.f() RETURNS int LANGUAGE sql BEGIN ATOMIC "
        "SELECT CASE WHEN true THEN 1 ELSE 2 END; SELECT 3; END; SELECT 4;"
    )

    spans = lexer.split_statements(sql)

    assert len(spans) == 2
    assert sql[spans[1][0] : spans[1][1]].strip() == "SELECT 4;"


def test_semicolons_in_comments_and_dollar_strings_do_not_split() -> None:
    sql = "SELECT $$a;b$$ /* ; */ ; -- ;\nSELECT 2;"

    assert len(lexer.split_statements(sql)) == 2


def test_a_trailing_comment_is_not_a_statement() -> None:
    assert len(lexer.split_statements("SELECT 1;\n-- done\n")) == 1
