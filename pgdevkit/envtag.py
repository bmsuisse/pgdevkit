"""Optional `<name>.<env>.sql` filename convention: a file whose dot-segment
immediately before `.sql` names a deployment environment (e.g.
`grants.prod.sql`, `seed.staging.sql`) is only in scope when the caller is
targeting that same environment. A plain `<name>.sql` file (no such segment)
is untagged/common and is always in scope, regardless of which environment is
requested — mirroring the untagged-file rule for `-- area:` tags in
areas.py.

This generalizes the older, hardcoded `.prod.sql` convention (still the usual
name for a production-only file — grants, real user accounts — that
`pgdb testdb` should never touch); any string can now be used as an
environment name.

`.init.sql` (one-time setup, see docs/database-layout.md) is reserved and is
never interpreted as an environment tag. So is `.alter.sql`, which marks a file
that alters an object owned by another file or folder (see pgdevkit.alter): it
combines with an environment tag as `<name>.alter.<env>.sql`.
"""

from __future__ import annotations

from pathlib import Path

ALTER_MARKER = "alter"
_RESERVED_SQL_SUFFIXES = {"init", ALTER_MARKER}


def file_env(path: Path) -> str | None:
    """The environment tag from `path`'s name, or None if it's untagged (or
    the suffix is a reserved, non-env one like `.init.sql`). Only `.sql`
    files can carry a tag."""
    if path.suffix != ".sql":
        return None
    stem = path.stem
    _base, dot, suffix = stem.rpartition(".")
    if not dot or suffix in _RESERVED_SQL_SUFFIXES:
        return None
    return suffix


def env_allowed(path: Path, env: str | None) -> bool:
    """Whether `path` is in scope for `env`. `env=None` means no environment
    filtering was requested, so every file (tagged or not) is in scope."""
    if env is None:
        return True
    tag = file_env(path)
    return tag is None or tag == env


def strip_env_suffix(path: Path) -> str:
    """`path.stem` with a trailing `.<tag>` removed, so a tagged file
    resolves to the same logical name as its untagged counterpart would
    (e.g. `grants.prod.sql` -> "grants", same as `grants.sql`)."""
    tag = file_env(path)
    if tag is None:
        return path.stem
    return path.stem[: -(len(tag) + 1)]


def is_alter_file(path: Path) -> bool:
    """Whether `path` is a `<name>.alter.sql` / `<name>.alter.<env>.sql` file:
    it alters an object that another file (usually in another database folder)
    owns, instead of defining it."""
    return path.suffix == ".sql" and strip_env_suffix(path).endswith(f".{ALTER_MARKER}")


def strip_alter_suffix(path: Path) -> str:
    """The logical object name of `path` with the env tag and the `.alter`
    marker removed (`customer.alter.prod.sql` -> "customer"); for a file that is
    not an alter file the same as `strip_env_suffix`."""
    name = strip_env_suffix(path)
    return name.removesuffix(f".{ALTER_MARKER}")
