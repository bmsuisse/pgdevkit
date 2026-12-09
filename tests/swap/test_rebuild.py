"""End-to-end contract tests for pgdevkit.swap.rebuild_schemas (AC4, AC5, AC6)."""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg
import pytest

from tests.swap.conftest import Env, lit


def test_non_autocommit_connection_raises_value_error(
    swap_mod: Callable[[str], Any], env: Env, std_files: Callable[[str], list[Path]]
) -> None:
    live = env.schema("r")
    with pytest.raises(ValueError, match="autocommit"):
        swap_mod("").rebuild_schemas(
            env.connect(autocommit=False), std_files(live), [live], tracking_table=env.tracking_table()
        )
    assert not env.exists(env.shadow(live))


def test_ac6_rebuild_replaces_live_schema_and_leaves_no_shadow_or_old(
    swap_mod: Callable[[str], Any], env: Env, std_files: Callable[[str], list[Path]]
) -> None:
    live = env.schema("r")
    env.seed_live(live)
    files = std_files(live)

    result = swap_mod("").rebuild_schemas(
        env.main, files, [live], tracking_table=env.tracking_table(), lock_timeout="200ms"
    )

    assert result.built == [f.as_posix() for f in files]
    assert result.resumed_from == 0
    assert result.not_dropped == []
    assert env.rows(f"SELECT id, v FROM {live}.mv") == [(1, "new")]
    assert env.rows(f"SELECT {live}.cnt()") == [(1,)]
    assert env.rows(f"SELECT to_regclass('{live}.legacy')") == [(None,)]
    assert env.rows(f"SELECT indexname FROM pg_indexes WHERE schemaname = '{live}' AND tablename = 'mv'") == [
        ("mv_id",)
    ]
    assert not env.exists(env.shadow(live))
    assert not env.exists(env.old(live))
    assert "_shadow" not in env.rows(f"SELECT pg_get_viewdef('{live}.v'::regclass)")[0][0]
    assert "_shadow" not in env.rows(f"SELECT pg_get_functiondef('{live}.cnt()'::regprocedure)")[0][0]


def test_rebuild_works_when_live_schema_does_not_exist_yet(
    swap_mod: Callable[[str], Any], env: Env, std_files: Callable[[str], list[Path]]
) -> None:
    live = env.schema("r")
    swap_mod("").rebuild_schemas(env.main, std_files(live), [live], tracking_table=env.tracking_table())
    assert env.rows(f"SELECT count(*) FROM {live}.v") == [(1,)]
    assert not env.exists(env.old(live))


def test_second_rebuild_after_success_builds_everything_again(
    swap_mod: Callable[[str], Any], env: Env, std_files: Callable[[str], list[Path]]
) -> None:
    live = env.schema("r")
    files = std_files(live)
    table = env.tracking_table()
    rebuild = swap_mod("").rebuild_schemas

    rebuild(env.main, files, [live], tracking_table=table)
    again = rebuild(env.main, files, [live], tracking_table=table)

    assert again.resumed_from == 0
    assert again.built == [f.as_posix() for f in files]
    assert env.rows(f"SELECT count(*) FROM {live}.v") == [(1,)]


def test_several_schemas_are_built_and_swapped_together(
    swap_mod: Callable[[str], Any], env: Env, tmp_path: Path
) -> None:
    a, b = env.schema("a"), env.schema("b")
    f1 = tmp_path / "1.sql"
    f1.write_text(f"CREATE TABLE {a}.t (id int); INSERT INTO {a}.t VALUES (7);\n")
    f2 = tmp_path / "2.sql"
    f2.write_text(f"CREATE VIEW {b}.v AS SELECT id FROM {a}.t;\n")
    seen: list[dict[str, str]] = []

    swap_mod("").rebuild_schemas(
        env.main, [f1, f2], [a, b], tracking_table=env.tracking_table(), before_swap=lambda c, m: seen.append(dict(m))
    )

    assert env.rows(f"SELECT id FROM {b}.v") == [(7,)]
    assert seen == [{a: env.shadow(a), b: env.shadow(b)}]
    assert not any(env.exists(s) for s in (env.shadow(a), env.shadow(b), env.old(a), env.old(b)))


def test_failed_run_resumes_at_failed_file_and_changed_file_restarts(
    swap_mod: Callable[[str], Any], env: Env, tmp_path: Path
) -> None:
    live = env.schema("r")
    ext = env.table("ext")
    table = env.tracking_table()
    rebuild = swap_mod("").rebuild_schemas
    f1 = tmp_path / "1.sql"
    f1.write_text(f"CREATE TABLE {live}.a (id int);\n")
    f2 = tmp_path / "2.sql"
    f2.write_text(f"CREATE TABLE {live}.b AS SELECT * FROM {ext};\n")
    f3 = tmp_path / "3.sql"
    f3.write_text(f"CREATE TABLE {live}.c (id int);\n")

    with pytest.raises(psycopg.Error):
        rebuild(env.main, [f1, f2, f3], [live], tracking_table=table)
    assert not env.exists(live)  # nothing was swapped

    env.main.execute(lit(f"CREATE TABLE {ext} (id int)"))
    resumed = rebuild(env.main, [f1, f2, f3], [live], tracking_table=table)
    assert resumed.resumed_from == 1
    assert resumed.built == [f2.as_posix(), f3.as_posix()]
    assert env.rows(f"SELECT to_regclass('{live}.c') IS NOT NULL") == [(True,)]

    # a failure followed by an edited earlier file restarts from the beginning
    env.main.execute(lit(f"DROP TABLE {ext}"))
    with pytest.raises(psycopg.Error):
        rebuild(env.main, [f1, f2, f3], [live], tracking_table=table)
    env.main.execute(lit(f"CREATE TABLE {ext} (id int)"))
    f1.write_text(f"CREATE TABLE {live}.a (id int, extra int);\n")
    restarted = rebuild(env.main, [f1, f2, f3], [live], tracking_table=table)
    assert restarted.resumed_from == 0
    assert restarted.built == [f.as_posix() for f in (f1, f2, f3)]


def test_before_swap_hook_gets_mapping_and_runs_before_the_swap(
    swap_mod: Callable[[str], Any], env: Env, std_files: Callable[[str], list[Path]]
) -> None:
    live = env.schema("r")
    env.seed_live(live)
    observed: dict[str, Any] = {}

    def hook(conn: Any, mapping: Any) -> None:
        observed["mapping"] = dict(mapping)
        observed["live_v"] = conn.execute(lit(f"SELECT v FROM {live}.base")).fetchone()[0]
        observed["shadow_v"] = conn.execute(lit(f"SELECT v FROM {env.shadow(live)}.base")).fetchone()[0]

    swap_mod("").rebuild_schemas(
        env.main, std_files(live), [live], tracking_table=env.tracking_table(), before_swap=hook
    )

    assert observed == {"mapping": {live: env.shadow(live)}, "live_v": "old", "shadow_v": "new"}
    assert env.rows(f"SELECT v FROM {live}.base") == [("new",)]


def test_failing_before_swap_hook_prevents_the_swap(
    swap_mod: Callable[[str], Any], env: Env, std_files: Callable[[str], list[Path]]
) -> None:
    live = env.schema("r")
    env.seed_live(live)

    def hook(conn: Any, mapping: Any) -> None:
        raise RuntimeError("data sync failed")

    with pytest.raises(RuntimeError, match="data sync failed"):
        swap_mod("").rebuild_schemas(
            env.main, std_files(live), [live], tracking_table=env.tracking_table(), before_swap=hook
        )

    assert env.rows(f"SELECT v FROM {live}.base") == [("old",)]


def test_concurrent_run_raises_rebuild_in_progress_and_lock_is_released_afterwards(
    swap_mod: Callable[[str], Any], env: Env, std_files: Callable[[str], list[Path]]
) -> None:
    mod = swap_mod("")
    live = env.schema("r")
    files = std_files(live)
    table = env.tracking_table()
    first_conn, second_conn = env.connect(), env.connect()
    entered, release = threading.Event(), threading.Event()
    outcome: list[Any] = []

    def hook(conn: Any, mapping: Any) -> None:
        entered.set()
        release.wait(20)

    def run_first() -> None:
        try:
            outcome.append(mod.rebuild_schemas(first_conn, files, [live], tracking_table=table, before_swap=hook))
        except BaseException as e:
            outcome.append(e)

    thread = threading.Thread(target=run_first)
    thread.start()
    try:
        assert entered.wait(20), "first run never reached before_swap"
        with pytest.raises(mod.RebuildInProgressError):
            mod.rebuild_schemas(second_conn, files, [live], tracking_table=table)
    finally:
        release.set()
        thread.join(30)

    assert isinstance(outcome[0], mod.RebuildResult)
    again = mod.rebuild_schemas(second_conn, files, [live], tracking_table=table)
    assert again.not_dropped == []


def test_external_dependents_abort_before_anything_is_built(
    swap_mod: Callable[[str], Any], env: Env, std_files: Callable[[str], list[Path]]
) -> None:
    mod = swap_mod("")
    live, ext = env.schema("r"), env.schema("ext")
    env.seed_live(live)
    env.main.execute(lit(f"CREATE SCHEMA {ext}"))
    env.main.execute(lit(f"CREATE VIEW {ext}.dependent_view AS SELECT id FROM {live}.base"))

    with pytest.raises(mod.ExternalDependentsError, match="dependent_view"):
        mod.rebuild_schemas(env.main, std_files(live), [live], tracking_table=env.tracking_table())

    assert not env.exists(env.shadow(live))
    assert env.rows(f"SELECT v FROM {live}.base") == [("old",)]
    assert env.rows(f"SELECT count(*) FROM {ext}.dependent_view") == [(1,)]


def test_stale_reference_to_the_shadow_schema_aborts_before_the_swap(
    swap_mod: Callable[[str], Any], env: Env, tmp_path: Path
) -> None:
    mod = swap_mod("")
    live = env.schema("r")
    env.seed_live(live)
    f = tmp_path / "1.sql"
    f.write_text(
        f"CREATE FUNCTION {live}.stale_fn() RETURNS int LANGUAGE plpgsql AS $$\n"
        f"BEGIN PERFORM 1 FROM {env.shadow(live)}.nothing; RETURN 1; END $$;\n"
    )

    with pytest.raises(mod.StaleReferencesError, match="stale_fn"):
        mod.rebuild_schemas(env.main, [f], [live], tracking_table=env.tracking_table())

    assert env.rows(f"SELECT v FROM {live}.base") == [("old",)]


def test_ac6_open_reader_transaction_is_not_broken_and_leftover_old_schema_is_removed_next_run(
    swap_mod: Callable[[str], Any], env: Env, std_files: Callable[[str], list[Path]]
) -> None:
    mod = swap_mod("")
    live = env.schema("r")
    env.seed_live(live)
    files = std_files(live)
    table = env.tracking_table()
    reader = env.connect(autocommit=False)
    reader.execute(lit(f"SELECT v FROM {live}.base"))  # open transaction on the old schema

    result = mod.rebuild_schemas(env.main, files, [live], tracking_table=table, lock_timeout="200ms")

    seen = reader.execute(lit(f"SELECT v FROM {live}.base")).fetchall()  # old or new, never an error
    assert seen in ([("old",)], [("new",)])
    assert result.not_dropped == [env.old(live)]  # the reader pins the old tables, so dropping is deferred
    assert env.rows(f"SELECT id, v FROM {live}.mv") == [(1, "new")]
    reader.rollback()

    second = mod.rebuild_schemas(env.main, files, [live], tracking_table=table, lock_timeout="200ms")

    assert second.not_dropped == []
    assert not env.exists(env.old(live))
    assert not env.exists(env.shadow(live))
    assert env.rows(f"SELECT id, v FROM {live}.mv") == [(1, "new")]


def test_unrewritten_reference_to_the_live_schema_aborts_and_keeps_shadow_for_inspection(
    swap_mod: Callable[[str], Any], env: Env, tmp_path: Path
) -> None:
    mod = swap_mod("")
    written, live = env.schema("w"), env.schema("r")
    env.seed_live(live)
    f = tmp_path / "1.sql"
    # `live` is the deployed name, not the name as written, so the rewriter leaves it alone
    f.write_text(f"CREATE VIEW {written}.v AS SELECT id FROM {live}.base;\n")

    with pytest.raises(mod.StaleReferencesError, match="v"):
        mod.rebuild_schemas(env.main, [f], [written], rename={written: live}, tracking_table=env.tracking_table())

    assert env.exists(env.shadow(live))
    assert env.rows(f"SELECT v FROM {live}.base") == [("old",)]


def test_rename_maps_names_as_written_to_deployed_names_for_swapped_and_other_schemas(
    swap_mod: Callable[[str], Any], env: Env, tmp_path: Path
) -> None:
    mod = swap_mod("")
    written, live = env.schema("w"), env.schema("r")
    other_written, other_deployed = env.schema("pw"), env.schema("pd")
    env.main.execute(lit(f"CREATE SCHEMA {other_deployed}"))
    env.main.execute(lit(f"CREATE TABLE {other_deployed}.ref (id int); INSERT INTO {other_deployed}.ref VALUES (3)"))
    f = tmp_path / "1.sql"
    f.write_text(f"CREATE VIEW {written}.v AS SELECT id FROM {other_written}.ref;\n")
    seen: list[dict[str, str]] = []

    mod.rebuild_schemas(
        env.main,
        [f],
        [written],
        rename={written: live, other_written: other_deployed},
        tracking_table=env.tracking_table(),
        before_swap=lambda c, m: seen.append(dict(m)),
    )

    assert env.rows(f"SELECT id FROM {live}.v") == [(3,)]
    assert not env.exists(written)
    assert not env.exists(other_written)
    assert seen == [{live: env.shadow(live)}]


def test_transform_is_applied_to_file_text_before_rewriting(
    swap_mod: Callable[[str], Any], env: Env, tmp_path: Path
) -> None:
    mod = swap_mod("")
    live = env.schema("r")
    f = tmp_path / "1.sql"
    f.write_text("CREATE TABLE @SCHEMA@.t (id int);\n")

    mod.rebuild_schemas(
        env.main,
        [f],
        [live],
        tracking_table=env.tracking_table(),
        transform=lambda text: text.replace("@SCHEMA@", live),
    )

    assert env.rows(f"SELECT to_regclass('{live}.t') IS NOT NULL") == [(True,)]
