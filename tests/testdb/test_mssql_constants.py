from __future__ import annotations

import importlib

import pytest

from pgdevkit.testdb.mssql import constants
from pgdevkit.testdb.mssql.constants import conninfo, validate_sa_password


def test_validate_sa_password_accepts_complexity_valid_password() -> None:
    validate_sa_password("TestPwd!2026")  # must not raise


def test_validate_sa_password_rejects_too_short() -> None:
    with pytest.raises(ValueError, match="8 characters"):
        validate_sa_password("Ab1!")


def test_validate_sa_password_rejects_containing_login_name() -> None:
    with pytest.raises(ValueError, match="'sa'"):
        validate_sa_password("Sup3rSaPass!")


def test_validate_sa_password_rejects_insufficient_character_classes() -> None:
    with pytest.raises(ValueError, match="3 of"):
        validate_sa_password("alllowercase")


def test_conninfo_omits_driver_and_app_keys() -> None:
    cs = conninfo("mydb")
    assert "Driver=" not in cs
    assert "APP=" not in cs
    assert "Database=mydb" in cs


def test_docker_resource_defaults_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PGDEVKIT_TESTDB_MSSQL_TMPFS", raising=False)
    monkeypatch.delenv("PGDEVKIT_TESTDB_MSSQL_SHM_SIZE", raising=False)
    monkeypatch.delenv("PGDEVKIT_TESTDB_MSSQL_MEM_LIMIT", raising=False)
    monkeypatch.delenv("PGDEVKIT_TESTDB_MSSQL_CPUS", raising=False)
    try:
        importlib.reload(constants)
        assert constants.TMPFS == ""
        assert constants.SHM_SIZE == ""
        assert constants.MEM_LIMIT == ""
        assert constants.CPUS == ""
    finally:
        importlib.reload(constants)


def test_docker_resource_env_vars_override_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PGDEVKIT_TESTDB_MSSQL_TMPFS", "/var/opt/mssql:size=512m")
    monkeypatch.setenv("PGDEVKIT_TESTDB_MSSQL_SHM_SIZE", "256m")
    monkeypatch.setenv("PGDEVKIT_TESTDB_MSSQL_MEM_LIMIT", "4g")
    monkeypatch.setenv("PGDEVKIT_TESTDB_MSSQL_CPUS", "2")
    try:
        importlib.reload(constants)
        assert constants.TMPFS == "/var/opt/mssql:size=512m"
        assert constants.SHM_SIZE == "256m"
        assert constants.MEM_LIMIT == "4g"
        assert constants.CPUS == "2"
    finally:
        monkeypatch.undo()
        importlib.reload(constants)


def test_default_host_is_ipv4_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PGDEVKIT_TESTDB_MSSQL_HOST", raising=False)
    try:
        importlib.reload(constants)
        assert constants.HOST == "127.0.0.1"
    finally:
        importlib.reload(constants)
