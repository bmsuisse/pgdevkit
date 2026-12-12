"""Locating the `pyproject.toml` that configures pgdevkit."""

from __future__ import annotations

import tomllib
from pathlib import Path


def find_pyproject(start: Path) -> Path | None:
    """The `pyproject.toml` at or above `start` that has a `[tool.pgdevkit]` section; failing that, the nearest
    `pyproject.toml` (its defaults then apply).

    The section wins over proximity so that a command run from inside a workspace member (e.g. `app/`, which has
    its own pyproject.toml without the section) still finds the repo root's configuration instead of silently
    building an empty schema from defaults."""
    nearest: Path | None = None
    for directory in [start, *start.parents]:
        candidate = directory / "pyproject.toml"
        if not candidate.exists():
            continue
        nearest = nearest or candidate
        try:
            data = tomllib.loads(candidate.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError:
            continue
        if "pgdevkit" in data.get("tool", {}):
            return candidate
    return nearest
