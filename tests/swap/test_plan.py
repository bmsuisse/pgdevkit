"""Contract tests for pgdevkit.swap.plan (fingerprint part of AC4). No database."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

MAP = {"app": "app_shadow"}


def _write(directory: Path, name: str, content: str) -> Path:
    p = directory / name
    p.write_text(content, encoding="utf-8")
    return p


def test_steps_follow_given_order_with_rewritten_sql(swap_mod: Callable[[str], Any], tmp_path: Path) -> None:
    b = _write(tmp_path, "b.sql", "CREATE TABLE app.b (id int);\n")
    a = _write(tmp_path, "a.sql", "CREATE VIEW app.a AS SELECT * FROM app.b;\n")

    steps = swap_mod("plan").plan_build([b, a], MAP)

    assert [s.name for s in steps] == [b.as_posix(), a.as_posix()]
    assert steps[0].sql == "CREATE TABLE app_shadow.b (id int);\n"
    assert steps[1].sql == "CREATE VIEW app_shadow.a AS SELECT * FROM app_shadow.b;\n"


def test_fingerprint_is_stable_and_unique_per_file(swap_mod: Callable[[str], Any], tmp_path: Path) -> None:
    f1 = _write(tmp_path, "1.sql", "CREATE TABLE app.a (id int);\n")
    f2 = _write(tmp_path, "2.sql", "CREATE TABLE app.b (id int);\n")
    plan = swap_mod("plan").plan_build

    first = plan([f1, f2], MAP)
    again = plan([f1, f2], {"app": "app_shadow"})

    assert [s.fingerprint for s in first] == [s.fingerprint for s in again]
    assert first[0].fingerprint != first[1].fingerprint


def test_fingerprint_changes_with_file_content_even_for_a_comment(
    swap_mod: Callable[[str], Any], tmp_path: Path
) -> None:
    f = _write(tmp_path, "1.sql", "CREATE TABLE app.a (id int);\n")
    plan = swap_mod("plan").plan_build
    before = plan([f], MAP)[0]

    f.write_text("CREATE TABLE app.a (id int);\n-- edited\n", encoding="utf-8")
    after = plan([f], MAP)[0]

    assert before.fingerprint != after.fingerprint


def test_fingerprint_changes_with_mapping(swap_mod: Callable[[str], Any], tmp_path: Path) -> None:
    f = _write(tmp_path, "1.sql", "CREATE TABLE app.a (id int);\n")
    plan = swap_mod("plan").plan_build

    assert plan([f], {"app": "app_shadow"})[0].fingerprint != plan([f], {"app": "app_tmp"})[0].fingerprint
    assert (
        plan([f], {"app": "app_shadow"})[0].fingerprint
        != plan([f], {"app": "app_shadow", "other": "other_shadow"})[0].fingerprint
    )


def test_fingerprint_ignores_mapping_insertion_order(swap_mod: Callable[[str], Any], tmp_path: Path) -> None:
    f = _write(tmp_path, "1.sql", "CREATE TABLE app.a (id int);\n")
    plan = swap_mod("plan").plan_build

    one = plan([f], {"app": "app_shadow", "b": "b_shadow"})[0].fingerprint
    two = plan([f], {"b": "b_shadow", "app": "app_shadow"})[0].fingerprint
    assert one == two


def test_transform_is_applied_before_rewriting_and_covered_by_the_fingerprint(
    swap_mod: Callable[[str], Any], tmp_path: Path
) -> None:
    plan = swap_mod("plan").plan_build
    placeholder = _write(tmp_path, "1.sql", "CREATE TABLE @S@.a (id int);\n")
    plain = _write(tmp_path, "2.sql", "CREATE TABLE app.a (id int);\n")

    def expand(text: str) -> str:
        return text.replace("@S@", "app")

    step = plan([placeholder], MAP, transform=expand)[0]
    assert step.sql == "CREATE TABLE app_shadow.a (id int);\n"
    # same transformed text -> same fingerprint; a different transform result -> a different one
    assert step.fingerprint == plan([plain], MAP)[0].fingerprint
    assert step.fingerprint != plan([placeholder], MAP, transform=lambda t: t.replace("@S@", "app "))[0].fingerprint
