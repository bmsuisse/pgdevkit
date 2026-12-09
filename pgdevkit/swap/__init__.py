"""Zero-downtime rebuild of derived schemas (views, materialized views, functions).

The files are built into ``<schema>__shadow`` while the app keeps reading ``<schema>``, then
the schemas are swapped by renaming. See :func:`rebuild_schemas`.
"""

from pgdevkit.swap.errors import (
    ExternalDependentsError,
    InsufficientPrivilegesError,
    RebuildInProgressError,
    SchemaRewriteError,
    StaleReferencesError,
    SwapLockError,
)
from pgdevkit.swap.rebuild import RebuildResult, rebuild_schemas

__all__ = [
    "ExternalDependentsError",
    "InsufficientPrivilegesError",
    "RebuildInProgressError",
    "RebuildResult",
    "SchemaRewriteError",
    "StaleReferencesError",
    "SwapLockError",
    "rebuild_schemas",
]
