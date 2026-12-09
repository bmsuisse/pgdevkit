"""Which build steps are already done in the shadow schemas, so a failed run can resume."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from psycopg import Connection
from psycopg import sql as pg_sql

from pgdevkit.migrate import tracking_table_identifier
from pgdevkit.swap.plan import BuildStep

DEFAULT_TRACKING_TABLE = "public.schema_swap_progress"


class BuildProgress:
    """A table with one row per finished step: its name and the fingerprint it was built from."""

    def __init__(self, tracking_table: str = DEFAULT_TRACKING_TABLE) -> None:
        self._table = tracking_table_identifier(tracking_table)
        self._schema = tracking_table.partition(".")[0]

    def ensure(self, conn: Connection[Any]) -> None:
        with conn.transaction():
            conn.execute(pg_sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(pg_sql.Identifier(self._schema)))
            conn.execute(
                pg_sql.SQL(
                    "CREATE TABLE IF NOT EXISTS {} (seq bigint GENERATED ALWAYS AS IDENTITY, step text PRIMARY KEY, "
                    "fingerprint text NOT NULL, "
                    "built_at timestamptz NOT NULL DEFAULT now())"
                ).format(self._table)
            )

    def resume_point(self, conn: Connection[Any], steps: Sequence[BuildStep]) -> int:
        """How many steps are done: the recorded steps, in the order they ran, must be exactly the
        start of `steps` with equal fingerprints. Anything else (a step changed, skipped, unknown or
        moved) means the shadow schemas cannot be trusted, and the answer is 0: start over."""
        rows = conn.execute(pg_sql.SQL("SELECT step, fingerprint FROM {} ORDER BY seq").format(self._table)).fetchall()
        recorded = [(str(step), str(fingerprint)) for step, fingerprint in rows]
        planned = [(step.name, step.fingerprint) for step in steps[: len(recorded)]]
        return len(recorded) if recorded == planned else 0

    def record(self, conn: Connection[Any], step: BuildStep) -> None:
        conn.execute(
            pg_sql.SQL("INSERT INTO {} (step, fingerprint) VALUES (%s, %s)").format(self._table),
            (step.name, step.fingerprint),
        )

    def clear(self, conn: Connection[Any]) -> None:
        with conn.transaction():
            conn.execute(pg_sql.SQL("DELETE FROM {}").format(self._table))
