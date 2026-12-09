"""Rewrite schema qualifiers in SQL text, e.g. ``crm_api.v`` -> ``crm_api__shadow.v``.

The files of a derived layer are plain SQL with real schema names. To build them
into a shadow schema, the qualifiers have to point there instead. sqlglot locates the
qualifiers (tables, functions, types, columns, ``CREATE INDEX ON``, ``COMMENT ON``, ...);
the replacement is spliced into the *original* text by source position, so formatting,
comments and Postgres-specific syntax survive untouched.

Where sqlglot cannot help, the code stays strict instead of guessing:

* a statement sqlglot only keeps as a raw ``Command`` (``REFRESH ...``, a syntax it does
  not know) is rewritten lexically: ``schema.name`` outside strings and comments;
* a function body is stored as text and not rebound after the swap, so rewriting a schema
  inside it would leave it pointing at a schema that no longer exists. A body (any
  language) or ``DO`` block that names a mapped schema in its code raises
  :class:`SchemaRewriteError`; comments inside it do not count. Only schemas that are
  swapped have that problem: a ``static`` rename (permanent, e.g. a name that differs
  per environment) is rewritten inside bodies too;
* a mapped schema inside a string literal is left alone and reported as a warning.
"""

from __future__ import annotations

import itertools
import logging
import re
from collections.abc import Collection, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass

import sqlglot
import sqlglot.errors
import sqlglot.expressions as exp

from pgdevkit.dialect import POSTGRES, Dialect
from pgdevkit.swap import lexer
from pgdevkit.swap.errors import SchemaRewriteError
from pgdevkit.swap.lexer import Kind, Token

SchemaMap = Mapping[str, str]
"""Schema name as written in the files -> schema name to use instead."""

_BARE_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_$]*")


@dataclass(frozen=True)
class RewriteResult:
    sql: str
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class _Edit:
    start: int
    end: int  # exclusive
    text: str


@contextmanager
def _quiet_sqlglot() -> Generator[None]:
    """sqlglot logs a warning for every statement it keeps as a raw Command; handled here."""
    logger = logging.getLogger("sqlglot")
    previous = logger.level
    logger.setLevel(logging.ERROR)
    try:
        yield
    finally:
        logger.setLevel(previous)


def rewrite_schemas(
    sql: str, mapping: SchemaMap, dialect: Dialect = POSTGRES, *, static: Collection[str] = ()
) -> RewriteResult:
    """`sql` with every schema qualifier named in `mapping` replaced. Unqualified names,
    unmapped schemas, comments and aliases are not touched.

    `static` lists the keys of `mapping` whose replacement is permanent (not a shadow schema
    that is renamed away later); only those are rewritten inside function bodies."""
    if dialect.name != "postgres":
        raise ValueError(f"schema rewriting supports Postgres only, not {dialect.name}")
    rewriter = _Rewriter(sql, mapping, dialect, frozenset(static))
    return RewriteResult(*rewriter.run())


class _Rewriter:
    def __init__(self, root: str, mapping: SchemaMap, dialect: Dialect, static: frozenset[str]) -> None:
        self._root = root
        self._mapping = dict(mapping)
        self._dialect = dialect
        names = "|".join(re.escape(name) for name in sorted(self._mapping, key=len, reverse=True))
        # A schema name followed by a dot, as it would appear qualifying something.
        self._qualifier = re.compile(rf'(?<![\w$.])"?(?:{names})"?\s*\.', re.IGNORECASE) if names else None
        self._lowered = tuple(name.lower() for name in self._mapping)
        self._static = static
        transient = "|".join(
            re.escape(name) for name in sorted(self._mapping, key=len, reverse=True) if name not in static
        )
        self._transient_qualifier = (
            re.compile(rf'(?<![\w$.])"?(?:{transient})"?\s*\.', re.IGNORECASE) if transient else None
        )
        self._edits: list[_Edit] = []
        self._explained: set[tuple[int, int]] = set()  # qualifiers the parser knows are not schemas
        self._warnings: list[str] = []

    def run(self) -> tuple[str, tuple[str, ...]]:
        if self._lowered and any(name in self._root.lower() for name in self._lowered):
            self._text(self._root, 0)
        return self._apply(), tuple(self._warnings)

    # -- driving -----------------------------------------------------------------

    def _text(self, text: str, offset: int) -> None:
        """Rewrite every statement of `text`, which starts at absolute position `offset`."""
        try:
            tokens = lexer.tokenize(text)
        except lexer.SqlLexError as e:
            raise SchemaRewriteError(f"line {self._line(offset)}: {e}") from e
        for start, end in lexer.split_statements(text, tokens):
            statement = text[start:end]
            if any(name in statement.lower() for name in self._lowered):
                self._statement(statement, offset + start)

    def _statement(self, text: str, offset: int) -> None:
        tokens = lexer.tokenize(text)
        expr = self._parse(text, offset)
        parsed = expr is not None and expr.find(exp.Command) is None
        if parsed:
            self._ast_edits(expr, offset)
        else:
            self._warn_lexical(text, offset)
            self._lexical_edits(text, tokens, offset)
        self._schema_name_edits(text, tokens, offset)
        if parsed:
            self._warn_uncovered(text, tokens, offset)
        self._strings(text, tokens, expr, offset)

    def _parse(self, text: str, offset: int) -> exp.Expr | None:
        try:
            with _quiet_sqlglot():
                return sqlglot.parse_one(text, read=self._dialect.sqlglot_name, error_level=sqlglot.ErrorLevel.RAISE)
        except (sqlglot.errors.ParseError, sqlglot.errors.TokenError) as e:
            raise SchemaRewriteError(
                f"line {self._line(offset)}: cannot parse a statement naming a mapped schema: {e}"
            ) from e

    # -- qualifiers found by the parser -------------------------------------------

    def _ast_edits(self, expr: exp.Expr, offset: int) -> None:
        for node in expr.walk():
            if isinstance(node, exp.Column) and isinstance(node.args.get("table"), exp.Identifier):
                self._explain(node.args["table"], offset)
            if isinstance(node, (exp.Table, exp.Column)):
                qualifier = node.args.get("db")
            elif isinstance(node, exp.Dot) and (
                isinstance(node.expression, exp.Func) or isinstance(node.parent, exp.DataType)
            ):
                qualifier = node.this
            else:
                continue
            if isinstance(qualifier, exp.Identifier):
                self._identifier_edit(qualifier, offset)

    def _explain(self, ident: exp.Identifier, offset: int) -> None:
        """Remember the span of a table (or alias) qualifier, so it is not mistaken for a schema."""
        start, end = ident.meta.get("start"), ident.meta.get("end")
        if start is not None and end is not None:
            self._explained.add((offset + start, offset + end + 1))

    def _identifier_edit(self, ident: exp.Identifier, offset: int) -> None:
        quoted = bool(ident.args.get("quoted"))
        replacement = self._replacement(ident.name, quoted)
        if replacement is None:
            return
        start, end = ident.meta.get("start"), ident.meta.get("end")
        if start is None or end is None:
            raise SchemaRewriteError(f"line {self._line(offset)}: no source position for {ident.name!r}")
        start += offset
        end += offset + 1  # sqlglot's end is inclusive
        found = self._root[start:end]
        if found.strip('"') != ident.name:
            raise SchemaRewriteError(f"line {self._line(start)}: expected {ident.name!r} at {start}, found {found!r}")
        self._edits.append(_Edit(start, end, replacement))

    # -- qualifiers in statements the parser keeps as raw text --------------------

    def _qualifier_tokens(self, tokens: list[Token]) -> list[Token]:
        """Words and quoted names in code (not comments or strings) followed by a dot and not preceded by one."""
        code = [t for t in tokens if t.kind is not Kind.COMMENT]
        return [
            first
            for i, (first, dot) in enumerate(itertools.pairwise(code))
            if first.kind in (Kind.WORD, Kind.QUOTED)
            and dot.kind is Kind.DOT
            and not (i > 0 and code[i - 1].kind is Kind.DOT)
        ]

    def _lexical_edits(self, text: str, tokens: list[Token], offset: int) -> None:
        """``schema.name`` outside strings and comments, for statements without a parse tree."""
        for token in self._qualifier_tokens(tokens):
            self._token_edit(text, token, offset)

    def _warn_uncovered(self, text: str, tokens: list[Token], offset: int) -> None:
        """A mapped ``schema.`` the parse tree did not lead to an edit for: either a table alias that
        happens to share the schema's name, or a construct the parser does not model. The database
        check before the swap (`find_live_references`) is what catches the latter."""
        covered = {(e.start, e.end) for e in self._edits}
        for token in self._qualifier_tokens(tokens):
            span = (offset + token.start, offset + token.end)
            if span not in covered and span not in self._explained and self._resolves(text, token):
                self._warnings.append(
                    f"line {self._line(span[0])}: {token.text(text)!r} looks like a mapped schema but was not rewritten"
                )

    def _resolves(self, text: str, token: Token) -> bool:
        raw = token.text(text)
        quoted = token.kind is Kind.QUOTED
        return self._replacement(raw[1:-1].replace('""', '"') if quoted else raw, quoted) is not None

    def _warn_lexical(self, text: str, offset: int) -> None:
        self._warnings.append(
            f"line {self._line(offset)}: statement not fully parsed by sqlglot, schemas rewritten lexically"
        )

    # -- schema names that stand alone ---------------------------------------------

    def _schema_name_edits(self, text: str, tokens: list[Token], offset: int) -> None:
        """``SCHEMA name`` (CREATE/ALTER/GRANT ... SCHEMA, IN SCHEMA) and ``SET search_path TO a, b``."""
        code = [t for t in tokens if t.kind is not Kind.COMMENT]
        words = [t.text(text).lower() if t.kind is Kind.WORD else "" for t in code]
        for i, word in enumerate(words):
            if word == "schema":
                j = i + 1
                if words[j : j + 2] == ["if", "not"] and words[j + 2 : j + 3] == ["exists"]:
                    j += 3
                elif words[j : j + 1] == ["if"] and words[j + 1 : j + 2] == ["exists"]:
                    j += 2
                while j < len(code) and code[j].kind in (Kind.WORD, Kind.QUOTED):
                    self._token_edit(text, code[j], offset)
                    if j + 1 < len(code) and code[j + 1].kind is Kind.OTHER and code[j + 1].text(text) == ",":
                        j += 2  # GRANT ... ON SCHEMA a, b
                        continue
                    break
            elif word == "search_path" and words[:1] == ["set"]:
                for token in code[i + 1 :]:
                    if token.kind in (Kind.WORD, Kind.QUOTED):
                        self._token_edit(text, token, offset)

    def _static_body_edits(self, body: str, offset: int) -> None:
        """Permanent renames inside a function body or DO block: ``schema.name`` outside comments and strings."""
        if not self._static:
            return
        try:
            tokens = lexer.tokenize(body)
        except lexer.SqlLexError:
            return
        for token in self._qualifier_tokens(tokens):
            self._token_edit(body, token, offset, only=self._static)

    def _token_edit(self, text: str, token: Token, offset: int, only: Collection[str] | None = None) -> None:
        raw = token.text(text)
        quoted = token.kind is Kind.QUOTED
        name = raw[1:-1].replace('""', '"') if quoted else raw
        if only is not None and (name if quoted else name.lower()) not in only:
            return
        replacement = self._replacement(name, quoted)
        if replacement is not None:
            self._edits.append(_Edit(offset + token.start, offset + token.end, replacement))

    # -- strings and function bodies ------------------------------------------------

    def _strings(self, text: str, tokens: list[Token], expr: exp.Expr | None, offset: int) -> None:
        """Strings naming a mapped schema: in a function body or DO block (stored or run as
        text, never rebound) raise; in any other literal, warn and leave unchanged."""
        if self._qualifier is None:
            return
        tokens = [token for token in tokens if token.kind is not Kind.COMMENT]
        body = self._function_body(text, tokens, expr)
        is_do = bool(tokens) and tokens[0].kind is Kind.WORD and tokens[0].text(text).lower() == "do"
        for token in tokens:
            if token.kind not in (Kind.STRING, Kind.DOLLAR):
                continue
            line = self._line(offset + token.start)
            if token is body or is_do:
                if token.kind is Kind.STRING:
                    if self._qualifier.search(self._without_comments(text[token.start + 1 : token.end - 1])):
                        raise SchemaRewriteError(
                            f"line {line}: a function body or DO block in single quotes names a mapped schema; "
                            "write it with dollar quoting ($$ ... $$) so it can be checked"
                        )
                    continue
                start, end = lexer.dollar_body(text, token)
                inner = text[start:end]
                if self._transient_qualifier and self._transient_qualifier.search(self._without_comments(inner)):
                    raise SchemaRewriteError(
                        f"line {line}: a function body or DO block names a mapped schema. A body is stored as text and "
                        "would keep pointing at the shadow schema after the swap; leave the schema out of the body."
                    )
                self._static_body_edits(inner, offset + start)
            elif self._qualifier.search(token.text(text)):
                self._warnings.append(f"line {line}: a mapped schema is named in a string literal; left unchanged")

    @staticmethod
    def _function_body(text: str, tokens: list[Token], expr: exp.Expr | None) -> Token | None:
        """The string after ``AS`` in CREATE FUNCTION/PROCEDURE."""
        if not isinstance(expr, exp.Create) or str(expr.args.get("kind")).upper() not in ("FUNCTION", "PROCEDURE"):
            return None
        for i, token in enumerate(tokens[:-1]):
            if token.kind is not Kind.WORD or token.text(text).lower() != "as":
                continue
            following = tokens[i + 1]
            if following.kind in (Kind.STRING, Kind.DOLLAR):
                return following
            # E'...' is the word E followed directly by the string.
            if (
                i + 2 < len(tokens)
                and following.text(text) in ("E", "e")
                and tokens[i + 2].start == following.end
                and tokens[i + 2].kind is Kind.STRING
            ):
                return tokens[i + 2]
        return None

    @staticmethod
    def _without_comments(code: str) -> str:
        """`code` with its comments blanked out; unchanged if it cannot be lexed."""
        try:
            comments = [t for t in lexer.tokenize(code) if t.kind is Kind.COMMENT]
        except lexer.SqlLexError:
            return code
        for comment in comments:
            code = code[: comment.start] + " " * (comment.end - comment.start) + code[comment.end :]
        return code

    # -- helpers -------------------------------------------------------------------

    def _replacement(self, name: str, quoted: bool) -> str | None:
        """New text for the identifier `name` as Postgres resolves it, or None if unmapped."""
        target = self._mapping.get(name if quoted else name.lower())
        if target is None:
            return None
        if quoted or not _BARE_IDENTIFIER.fullmatch(target):
            return '"' + target.replace('"', '""') + '"'
        return target

    def _line(self, position: int) -> int:
        return self._root.count("\n", 0, position) + 1

    def _apply(self) -> str:
        edits = sorted(set(self._edits), key=lambda e: (e.start, e.end))
        out: list[str] = []
        last = 0
        for edit in edits:
            if edit.start < last:
                raise SchemaRewriteError(f"line {self._line(edit.start)}: overlapping rewrites")
            out.append(self._root[last : edit.start])
            out.append(edit.text)
            last = edit.end
        out.append(self._root[last:])
        return "".join(out)
