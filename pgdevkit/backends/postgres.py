from __future__ import annotations

from pgdevkit.dialect import POSTGRES, Dialect
from pgdevkit.introspect import introspect_db
from pgdevkit.models import DatabaseSchema


class PostgresBackend:
    dialect: Dialect = POSTGRES

    def introspect(self, conninfo: str) -> DatabaseSchema:
        return introspect_db(conninfo)
