"""A small SQL lexer for locating text spans, independent of sqlglot.

sqlglot's tokenizer folds the rest of an unparsed statement (``REFRESH ...``,
``DO ...``) into a single token, and gives no reliable positions for it. The swap
code needs positions for every statement, parsed or not, so this module scans the
text itself: it only distinguishes what matters for schema qualifiers -- comments,
string literals, dollar-quoted bodies, quoted and bare identifiers, dots and
semicolons.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum, auto


class Kind(Enum):
    WORD = auto()
    QUOTED = auto()
    STRING = auto()
    DOLLAR = auto()
    COMMENT = auto()
    DOT = auto()
    SEMICOLON = auto()
    OTHER = auto()


@dataclass(frozen=True)
class Token:
    kind: Kind
    start: int
    end: int  # exclusive

    def text(self, sql: str) -> str:
        return sql[self.start : self.end]


_WORD = re.compile(r"[^\W\d][\w$]*", re.UNICODE)
_DOLLAR_TAG = re.compile(r"\$(?:[^\W\d]\w*)?\$", re.UNICODE)


class SqlLexError(ValueError):
    """The text ends inside a string, comment or quoted identifier."""


def _skip_block_comment(sql: str, i: int) -> int:
    """Postgres block comments nest. `i` is at the opening ``/*``; returns the index after it."""
    depth = 0
    n = len(sql)
    while i < n:
        if sql.startswith("/*", i):
            depth += 1
            i += 2
        elif sql.startswith("*/", i):
            depth -= 1
            i += 2
            if depth == 0:
                return i
        else:
            i += 1
    raise SqlLexError("unterminated block comment")


def _skip_quoted(sql: str, i: int, quote: str, *, backslash: bool = False) -> int:
    """`i` is at the opening quote; a doubled quote is an escaped quote (and with `backslash`, as in an
    ``E'...'`` string, so is a character after a backslash). Returns the index after the closing one."""
    n = len(sql)
    i += 1
    while i < n:
        if backslash and sql[i] == "\\":
            i += 2
            continue
        if sql[i] == quote:
            if i + 1 < n and sql[i + 1] == quote:
                i += 2
                continue
            return i + 1
        i += 1
    raise SqlLexError(f"unterminated {quote} literal")


def tokenize(sql: str) -> list[Token]:
    """Tokens of `sql` in order; whitespace is skipped. Positions are character offsets."""
    tokens: list[Token] = []
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if c.isspace():
            i += 1
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            j = n if j < 0 else j
            tokens.append(Token(Kind.COMMENT, i, j))
            i = j
        elif sql.startswith("/*", i):
            j = _skip_block_comment(sql, i)
            tokens.append(Token(Kind.COMMENT, i, j))
            i = j
        elif c == "'":
            escape = i > 0 and sql[i - 1] in "eE" and (i < 2 or not (sql[i - 2].isalnum() or sql[i - 2] in "_$"))
            j = _skip_quoted(sql, i, "'", backslash=escape)
            tokens.append(Token(Kind.STRING, i, j))
            i = j
        elif c == '"':
            j = _skip_quoted(sql, i, '"')
            tokens.append(Token(Kind.QUOTED, i, j))
            i = j
        elif c == "$" and (m := _DOLLAR_TAG.match(sql, i)):
            tag = m.group(0)
            j = sql.find(tag, m.end())
            if j < 0:
                raise SqlLexError(f"unterminated dollar-quoted string {tag}")
            tokens.append(Token(Kind.DOLLAR, i, j + len(tag)))
            i = j + len(tag)
        elif c == ".":
            tokens.append(Token(Kind.DOT, i, i + 1))
            i += 1
        elif c == ";":
            tokens.append(Token(Kind.SEMICOLON, i, i + 1))
            i += 1
        elif m := _WORD.match(sql, i):
            tokens.append(Token(Kind.WORD, i, m.end()))
            i = m.end()
        else:
            tokens.append(Token(Kind.OTHER, i, i + 1))
            i += 1
    return tokens


def dollar_body(sql: str, token: Token) -> tuple[int, int]:
    """(start, end) of the content of a DOLLAR token, without its ``$tag$`` delimiters."""
    tag = _DOLLAR_TAG.match(sql, token.start)
    assert tag is not None
    return token.start + len(tag.group(0)), token.end - len(tag.group(0))


def split_statements(sql: str, tokens: list[Token] | None = None) -> list[tuple[int, int]]:
    """(start, end) of every statement, the terminating semicolon included. A trailing
    piece with nothing but comments is dropped.

    A SQL-standard function body (``BEGIN ATOMIC ... END``) holds semicolons of its own, so
    it is kept in one piece; ``CASE ... END`` inside it is told apart from its closing END.
    """
    tokens = tokenize(sql) if tokens is None else tokens
    spans: list[tuple[int, int]] = []
    start = 0
    has_code = False
    atomic_depth = 0
    previous = ""
    for t in tokens:
        word = sql[t.start : t.end].lower() if t.kind is Kind.WORD else ""
        if word == "atomic" and previous == "begin" and atomic_depth == 0:
            atomic_depth = 1
        elif atomic_depth and word == "case":
            atomic_depth += 1
        elif atomic_depth and word == "end":
            atomic_depth -= 1
        if t.kind is not Kind.COMMENT:
            previous = word
        if t.kind is Kind.SEMICOLON and atomic_depth == 0:
            if has_code:
                spans.append((start, t.end))
            start, has_code = t.end, False
        elif t.kind not in (Kind.COMMENT, Kind.SEMICOLON):
            has_code = True
    if has_code:
        spans.append((start, len(sql)))
    return spans
