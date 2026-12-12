from __future__ import annotations

from pgdevkit.dialect import MSSQL, Dialect
from pgdevkit.models import DatabaseSchema


class MssqlBackend:
    dialect: Dialect = MSSQL

    def introspect(self, conninfo: str) -> DatabaseSchema:
        # Imported lazily so `import pgdevkit.backends` (and thus
        # `pgdevkit.cli`) doesn't require mssql-python/the mssql extra to
        # be installed unless a caller actually asks for the mssql backend.
        from pgdevkit.mssql_introspect import introspect_mssql_db

        return introspect_mssql_db(conninfo)
