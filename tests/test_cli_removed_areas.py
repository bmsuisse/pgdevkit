from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from pgdevkit.cli import app

runner = CliRunner()


@pytest.mark.parametrize("flag", ["--area", "--exclude-area"])
@pytest.mark.parametrize(
    "command",
    [
        ["compare", "--url", "postgresql://x@localhost/db"],
        ["testdb", "up"],
        ["testdb", "reset"],
        ["migrate", "check", "--url", "postgresql://x@localhost/db"],
        ["migrate", "apply", "--url", "postgresql://x@localhost/db"],
        ["migrate", "baseline", "--url", "postgresql://x@localhost/db"],
        ["compose"],
    ],
)
def test_removed_area_flags_point_to_multiple_folders(tmp_path: Path, command: list[str], flag: str) -> None:
    result = runner.invoke(app, [*command, flag, "billing", str(tmp_path)])
    assert result.exit_code == 2
    assert "database_dirs" in result.output
    assert "several database folders" in " ".join(result.output.split())
