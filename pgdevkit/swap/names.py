"""The names the swap derives from a live schema, and the checks that they cannot clash."""

from __future__ import annotations

from collections.abc import Sequence

SHADOW_SUFFIX = "__shadow"
OLD_SUFFIX = "__old"

# Postgres truncates longer identifiers (NAMEDATALEN - 1), which can make two names one.
MAX_IDENTIFIER_BYTES = 63


def validate_schema_names(live_schemas: Sequence[str]) -> None:
    """Raise ValueError unless every live schema and the ``__shadow`` / ``__old`` schemas derived from
    it are distinct and short enough: a rebuild drops the shadow and old schemas, so one of them
    being another live schema (``a`` rebuilt together with ``a__shadow``) would destroy it."""
    names = [*live_schemas, *(live + suffix for live in live_schemas for suffix in (SHADOW_SUFFIX, OLD_SUFFIX))]
    too_long = [name for name in names if len(name.encode()) > MAX_IDENTIFIER_BYTES]
    if too_long:
        raise ValueError(f"schema names longer than {MAX_IDENTIFIER_BYTES} bytes once suffixed: {', '.join(too_long)}")
    clashes = sorted({name for name in names if names.count(name) > 1})
    if clashes:
        raise ValueError(f"schema names clash with each other or with a derived shadow/old name: {', '.join(clashes)}")
