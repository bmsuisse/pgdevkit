"""Contract tests for pgdevkit.swap.progress (AC4: resume point rules)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tests.swap.conftest import Env


def _steps(swap_mod: Callable[[str], Any], *fingerprints: str) -> list[Any]:
    step = swap_mod("plan").BuildStep
    return [step(name=f"f{i}.sql", fingerprint=fp, sql="SELECT 1") for i, fp in enumerate(fingerprints)]


def test_ensure_creates_the_table_and_is_idempotent(swap_mod: Callable[[str], Any], env: Env) -> None:
    table = env.tracking_table()
    progress = swap_mod("progress").BuildProgress(table)

    progress.ensure(env.main)
    progress.ensure(env.main)

    assert env.rows(f"SELECT to_regclass('{table}') IS NOT NULL") == [(True,)]


def test_nothing_recorded_resumes_at_zero(swap_mod: Callable[[str], Any], env: Env) -> None:
    progress = swap_mod("progress").BuildProgress(env.tracking_table())
    progress.ensure(env.main)
    assert progress.resume_point(env.main, _steps(swap_mod, "a", "b")) == 0


def test_unbroken_prefix_with_equal_fingerprints_is_resumed(swap_mod: Callable[[str], Any], env: Env) -> None:
    progress = swap_mod("progress").BuildProgress(env.tracking_table())
    progress.ensure(env.main)
    steps = _steps(swap_mod, "a", "b", "c")

    progress.record(env.main, steps[0])
    progress.record(env.main, steps[1])

    assert progress.resume_point(env.main, steps) == 2


@pytest.mark.parametrize(
    ("recorded", "planned"),
    [
        pytest.param(("a", "b"), ("a", "CHANGED", "c"), id="second-file-changed"),
        pytest.param(("a", "b"), ("CHANGED", "b", "c"), id="first-file-changed"),
    ],
)
def test_changed_fingerprint_restarts_from_zero(
    swap_mod: Callable[[str], Any], env: Env, recorded: tuple[str, ...], planned: tuple[str, ...]
) -> None:
    progress = swap_mod("progress").BuildProgress(env.tracking_table())
    progress.ensure(env.main)
    for step in _steps(swap_mod, *recorded):
        progress.record(env.main, step)

    assert progress.resume_point(env.main, _steps(swap_mod, *planned)) == 0


def test_gap_in_recorded_steps_restarts_from_zero(swap_mod: Callable[[str], Any], env: Env) -> None:
    progress = swap_mod("progress").BuildProgress(env.tracking_table())
    progress.ensure(env.main)
    steps = _steps(swap_mod, "a", "b", "c")
    progress.record(env.main, steps[0])
    progress.record(env.main, steps[2])

    assert progress.resume_point(env.main, steps) == 0


def test_clear_forgets_everything(swap_mod: Callable[[str], Any], env: Env) -> None:
    progress = swap_mod("progress").BuildProgress(env.tracking_table())
    progress.ensure(env.main)
    steps = _steps(swap_mod, "a", "b")
    for s in steps:
        progress.record(env.main, s)

    progress.clear(env.main)

    assert progress.resume_point(env.main, steps) == 0
