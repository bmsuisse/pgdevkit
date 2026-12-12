from __future__ import annotations

import pytest

from pgdevkit.dialect import MSSQL, POSTGRES, resolve_dialect


def test_resolve_dialect_defaults_to_postgres() -> None:
    assert resolve_dialect() is POSTGRES


def test_resolve_dialect_by_name() -> None:
    assert resolve_dialect("postgres") is POSTGRES
    assert resolve_dialect("mssql") is MSSQL


def test_resolve_dialect_passes_through_a_dialect_instance() -> None:
    assert resolve_dialect(MSSQL) is MSSQL


def test_resolve_dialect_rejects_unknown_name() -> None:
    with pytest.raises(ValueError, match="Unknown dialect"):
        resolve_dialect("oracle")
