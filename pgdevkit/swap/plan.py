"""Turn the files of a derived layer into build steps."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from pathlib import Path

from pgdevkit.swap.rewrite import SchemaMap, rewrite_schemas

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BuildStep:
    name: str
    fingerprint: str
    sql: str  # already rewritten for the shadow schemas


def plan_build(
    files: Sequence[Path],
    mapping: SchemaMap,
    *,
    transform: Callable[[str], str] | None = None,
    static: Collection[str] = (),
) -> list[BuildStep]:
    """One step per file, in the given order.

    `transform` runs on each file's text first (a project's own preprocessing). The
    fingerprint covers that text and the mapping, so a changed file, or the same files
    built for other schemas, is never mistaken for an already built step. `static` is passed on to
    `rewrite_schemas`.
    """
    mapping_key = json.dumps(sorted(mapping.items()))
    steps: list[BuildStep] = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        if transform is not None:
            text = transform(text)
        result = rewrite_schemas(text, mapping, static=static)
        for warning in result.warnings:
            log.warning("%s: %s", path, warning)
        fingerprint = hashlib.sha256(f"{mapping_key}\0{text}".encode()).hexdigest()
        steps.append(BuildStep(path.as_posix(), fingerprint, result.sql))
    return steps
