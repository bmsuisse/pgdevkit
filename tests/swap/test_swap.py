"""Contract tests for pgdevkit.swap.swap (AC5, AC6). Short lock_timeout values keep these fast."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

from tests.swap.conftest import Env, lit

TIMEOUT = "200ms"


def _hold_catalog_lock(env: Env, live: str) -> Any:
    """Second session with an open transaction that has modified the live schema's catalog row. Renaming
    the schema must wait for it, which is the conflict lock_timeout has to bound."""
    holder = env.connect()
    holder.execute("BEGIN")
    holder.execute(lit(f"GRANT USAGE ON SCHEMA {live} TO PUBLIC"))
    return holder


def _pair(env: Env, label: str = "s") -> tuple[str, str]:
    live = env.schema(label)
    env.make_marked_schema(live, "old")
    env.make_marked_schema(env.shadow(live), "new")
    return live, env.shadow(live)


def test_swap_puts_new_objects_live_and_keeps_old_for_dropping(swap_mod: Callable[[str], Any], env: Env) -> None:
    sw = swap_mod("swap")
    live, shadow = _pair(env)

    sw.swap_schemas(env.main, [live], lock_timeout=TIMEOUT, retry_delay=0.01)

    assert env.marker(live) == "new"
    assert not env.exists(shadow)
    assert env.marker(f"{live}__old") == "old"
    assert (sw.SHADOW_SUFFIX, sw.OLD_SUFFIX) == ("__shadow", "__old")

    assert sw.drop_old_schemas(env.main, [live], lock_timeout=TIMEOUT) == []
    assert not env.exists(f"{live}__old")
    assert env.marker(live) == "new"


def test_swap_works_when_live_schema_does_not_exist_yet(swap_mod: Callable[[str], Any], env: Env) -> None:
    sw = swap_mod("swap")
    live = env.schema("fresh")
    env.make_marked_schema(env.shadow(live), "new")

    sw.swap_schemas(env.main, [live], lock_timeout=TIMEOUT, retry_delay=0.01)

    assert env.marker(live) == "new"
    assert not env.exists(env.shadow(live))
    assert not env.exists(f"{live}__old")


def test_swap_of_several_schemas_is_all_or_nothing(swap_mod: Callable[[str], Any], env: Env) -> None:
    sw = swap_mod("swap")
    a, _ = _pair(env, "a")
    b, _ = _pair(env, "b")
    holder = _hold_catalog_lock(env, b)  # blocks the second schema only

    with pytest.raises(sw.SwapLockError):
        sw.swap_schemas(env.main, [a, b], lock_timeout=TIMEOUT, attempts=2, retry_delay=0.01)
    holder.rollback()

    assert env.marker(a) == "old"  # rolled back together with the failed second rename
    assert env.marker(b) == "old"
    assert env.exists(env.shadow(a))
    assert env.exists(env.shadow(b))


def test_ac5_gives_up_after_lock_timeout_per_attempt_then_raises(swap_mod: Callable[[str], Any], env: Env) -> None:
    sw = swap_mod("swap")
    live, shadow = _pair(env)
    holder = _hold_catalog_lock(env, live)

    started = time.monotonic()
    with pytest.raises(sw.SwapLockError):
        sw.swap_schemas(env.main, [live], lock_timeout=TIMEOUT, attempts=3, retry_delay=0.01)
    elapsed = time.monotonic() - started
    holder.rollback()

    assert 0.4 <= elapsed < 5  # three attempts of ~200ms each, not one long wait and not an instant failure
    assert env.marker(live) == "old"
    assert env.exists(shadow)


def test_ac5_retry_succeeds_once_the_conflicting_lock_is_gone(swap_mod: Callable[[str], Any], env: Env) -> None:
    sw = swap_mod("swap")
    live, _ = _pair(env)
    holder = _hold_catalog_lock(env, live)
    releaser = threading.Timer(0.6, holder.rollback)
    releaser.start()
    try:
        sw.swap_schemas(env.main, [live], lock_timeout=TIMEOUT, attempts=50, retry_delay=0.01)
    finally:
        releaser.join()

    assert env.marker(live) == "new"


def test_ac5_waiting_swap_never_blocks_other_sessions_longer_than_the_timeout(
    swap_mod: Callable[[str], Any], env: Env
) -> None:
    sw = swap_mod("swap")
    live, _ = _pair(env)
    holder = _hold_catalog_lock(env, live)
    outcome: list[BaseException] = []
    swapper_conn = env.connect()

    def run() -> None:
        try:
            sw.swap_schemas(swapper_conn, [live], lock_timeout="300ms", attempts=4, retry_delay=0.01)
        except BaseException as e:
            outcome.append(e)

    probe = env.connect()
    thread = threading.Thread(target=run)
    thread.start()
    latencies: list[float] = []
    while thread.is_alive():
        t0 = time.monotonic()
        probe.execute("BEGIN")
        probe.execute(lit(f"LOCK TABLE {live}.marker IN ACCESS EXCLUSIVE MODE"))
        probe.execute("ROLLBACK")
        latencies.append(time.monotonic() - t0)
        time.sleep(0.02)
    thread.join()
    holder.rollback()

    assert isinstance(outcome[0], sw.SwapLockError)
    assert len(latencies) >= 3
    assert max(latencies) < 0.3 + 1.0  # lock_timeout plus generous scheduling slack


def test_swap_with_non_autocommit_connection_raises_value_error(swap_mod: Callable[[str], Any], env: Env) -> None:
    sw = swap_mod("swap")
    live, shadow = _pair(env)
    with pytest.raises(ValueError, match="autocommit"):
        sw.swap_schemas(env.connect(autocommit=False), [live])
    assert env.marker(live) == "old"
    assert env.exists(shadow)


def test_drop_old_reports_what_it_could_not_drop_and_does_not_raise(swap_mod: Callable[[str], Any], env: Env) -> None:
    sw = swap_mod("swap")
    live = env.schema("d")
    env.make_marked_schema(f"{live}__old", "old")
    reader = env.connect(autocommit=False)
    reader.execute(lit(f"SELECT v FROM {live}__old.marker"))  # open transaction holding a lock on the old table

    left = sw.drop_old_schemas(env.main, [live], lock_timeout=TIMEOUT, attempts=2)

    assert left == [f"{live}__old"]
    assert env.exists(f"{live}__old")

    reader.rollback()
    assert sw.drop_old_schemas(env.main, [live], lock_timeout=TIMEOUT, attempts=2) == []
    assert not env.exists(f"{live}__old")


def test_drop_old_without_old_schema_is_a_noop(swap_mod: Callable[[str], Any], env: Env) -> None:
    sw = swap_mod("swap")
    assert sw.drop_old_schemas(env.main, [env.schema("none")], lock_timeout=TIMEOUT) == []
