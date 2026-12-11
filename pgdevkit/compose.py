"""Combine several database folders (a base plus the folders of modules/apps) into one
merged folder that `pgdb testdb` and `pgdb compare` can use as their single
database_dir, and merge their migration files into one directory.

Files keep their relative path. The same relative path in two folders is an error,
except for the files that exist to be combined: `<name>.alter.sql` (and its
`.alter.<env>.sql` variants) and the `<name>.alter.test_data.json` test-data patches.
Those are concatenated in folder order (see `pgdevkit.alter` for what an alter file may
contain).
"""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from pgdevkit.areas import filter_by_area
from pgdevkit.envtag import ALTER_MARKER, env_allowed, is_alter_file
from pgdevkit.migrate import list_migration_files
from pgdevkit.parser import IGNORED_DIR_NAMES
from pgdevkit.schemas import filter_by_schema
from pgdevkit.sql_text import strip_line_comments

MIGRATION_DIR_NAMES = ("_migration_scripts", "migrations")
_ALTER_PATCH_SUFFIX = f".{ALTER_MARKER}.test_data.json"


class ComposeError(ValueError):
    """The folders cannot be combined (clashing files, bad patch data, unsafe output path)."""


@dataclass
class ComposeResult:
    files: list[Path] = field(default_factory=list)
    merged: list[Path] = field(default_factory=list)
    migrations: list[Path] = field(default_factory=list)


def _is_alter_patch(path: Path) -> bool:
    return path.name.endswith(_ALTER_PATCH_SUFFIX)


def _is_mergeable(path: Path) -> bool:
    return is_alter_file(path) or _is_alter_patch(path)


def _is_within(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def _check_output(path: Path, label: str, sources: Sequence[Path], force: bool) -> None:
    resolved = path.resolve()
    for source in sources:
        if _is_within(resolved, source) or _is_within(source, resolved):
            raise ComposeError(f"{label} {path} must not overlap the source folder {source}")
    if path.exists() and not path.is_dir():
        raise ComposeError(f"{label} {path} exists and is not a directory")
    if path.is_dir() and any(path.iterdir()) and not force:
        raise ComposeError(f"{label} {path} is not empty (use force to wipe it)")


def _wipe(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)


def _collect(sources: Sequence[Path]) -> dict[Path, list[Path]]:
    """Relative path -> the files at that path, one per source folder, in folder order."""
    found: dict[Path, list[Path]] = {}
    for source in sources:
        for root, dirs, names in os.walk(source):
            skip = IGNORED_DIR_NAMES | set(MIGRATION_DIR_NAMES) if Path(root) == source else IGNORED_DIR_NAMES
            dirs[:] = sorted(d for d in dirs if d not in skip)
            for name in sorted(names):
                path = Path(root) / name
                found.setdefault(path.relative_to(source), []).append(path)
    return found


def _filtered(
    found: dict[Path, list[Path]],
    *,
    env: str | None,
    areas: frozenset[str] | None,
    exclude_areas: frozenset[str] | None,
    schemas: frozenset[str] | None,
    exclude_schemas: frozenset[str] | None,
) -> dict[Path, list[Path]]:
    sql_files = [p for paths in found.values() for p in paths if p.suffix == ".sql" and env_allowed(p, env)]
    sql_files = filter_by_area(sql_files, only=areas, exclude=exclude_areas)
    kept = set(filter_by_schema(sql_files, only=schemas, exclude=exclude_schemas))
    result: dict[Path, list[Path]] = {}
    for rel, paths in found.items():
        remaining = [p for p in paths if p.suffix != ".sql" or p in kept]
        if remaining:
            result[rel] = remaining
    return result


def _terminated(sql: str) -> str:
    """`sql` with a final `;`, so that the next part cannot fuse into its last statement."""
    text = sql.strip()
    return text if strip_line_comments(text).rstrip().endswith(";") else f"{text}\n;"


def _merge_sql(parts: Sequence[tuple[str, Path]]) -> str:
    return "\n".join(
        f"-- from {Path(label).name}\n{_terminated(path.read_text(encoding='utf-8'))}\n" for label, path in parts
    )


def _merge_patches(paths: Sequence[Path]) -> str:
    rows: list[object] = []
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise ComposeError(f"{path} is not valid JSON: {e}") from e
        if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
            raise ComposeError(f"{path} must be a JSON array of objects")
        rows.extend(data)
    return json.dumps(rows, indent=2, ensure_ascii=False) + "\n"


def compose_directories(
    dirs: Sequence[Path],
    out: Path,
    migrations_out: Path | None = None,
    *,
    force: bool = False,
    env: str | None = None,
    areas: frozenset[str] | None = None,
    exclude_areas: frozenset[str] | None = None,
    schemas: frozenset[str] | None = None,
    exclude_schemas: frozenset[str] | None = None,
) -> ComposeResult:
    """Write one merged database folder to `out` from `dirs` (first = base).

    Every file is copied to the same relative path. A relative path present in several
    folders is a `ComposeError`, except alter files and `*.alter.test_data.json` patches,
    whose contents are concatenated in folder order (SQL: each part preceded by a
    `-- from <folder>` comment and separated by a blank line; JSON: the arrays joined).
    `IGNORED_DIR_NAMES` folders are skipped. The top-level `_migration_scripts` and
    `migrations` folders of every source are not copied into `out`; with `migrations_out`
    their files are merged into that directory instead (the same file name twice raises
    `DuplicateMigrationError`). `env` and the area/schema filters select files the way
    they do for `pgdb testdb`. `out` and `migrations_out` must not exist or be empty,
    unless `force` wipes them."""
    if not dirs:
        raise ComposeError("at least one source folder is needed")
    for directory in dirs:
        if not directory.is_dir():
            raise ComposeError(f"{directory} is not a directory")
    sources = [d.resolve() for d in dirs]

    def label(path: Path) -> str:
        return next(str(d) for d, s in zip(dirs, sources, strict=True) if s in path.parents)

    _check_output(out, "output folder", sources, force)
    if migrations_out is not None:
        _check_output(migrations_out, "migrations output folder", sources, force)
        if _is_within(out.resolve(), migrations_out.resolve()):
            raise ComposeError("the migrations output folder must not contain the output folder")

    migration_files = (
        list_migration_files(
            [s / name for s in sources for name in MIGRATION_DIR_NAMES],
            env=env,
            areas=areas,
            exclude_areas=exclude_areas,
            schemas=schemas,
            exclude_schemas=exclude_schemas,
        )
        if migrations_out is not None
        else []
    )
    found = _filtered(
        _collect(sources),
        env=env,
        areas=areas,
        exclude_areas=exclude_areas,
        schemas=schemas,
        exclude_schemas=exclude_schemas,
    )
    for rel, paths in found.items():
        if len(paths) > 1 and not _is_mergeable(rel):
            raise ComposeError(f"{rel} exists in several folders: " + ", ".join(str(p) for p in paths))
    patches = {rel: _merge_patches(paths) for rel, paths in found.items() if len(paths) > 1 and _is_alter_patch(rel)}

    if force:
        _wipe(out)
        if migrations_out is not None:
            _wipe(migrations_out)
    result = ComposeResult()
    for rel, paths in found.items():
        target = out / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if len(paths) == 1:
            shutil.copy2(paths[0], target)
        elif rel in patches:
            target.write_text(patches[rel], encoding="utf-8")
            result.merged.append(rel)
        else:
            target.write_text(_merge_sql([(label(p), p) for p in paths]), encoding="utf-8")
            result.merged.append(rel)
        result.files.append(rel)
    out.mkdir(parents=True, exist_ok=True)
    if migrations_out is not None:
        migrations_out.mkdir(parents=True, exist_ok=True)
        for path in migration_files:
            shutil.copy2(path, migrations_out / path.name)
            result.migrations.append(Path(path.name))
    return result
