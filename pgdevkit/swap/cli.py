"""``pgdb swap``: rebuild derived schemas aside and swap them in."""

from __future__ import annotations

from pathlib import Path

import psycopg
import typer
from rich.console import Console
from rich.markup import escape

from pgdevkit.connection import build_conninfo
from pgdevkit.swap import (
    ExternalDependentsError,
    RebuildInProgressError,
    SchemaRewriteError,
    StaleReferencesError,
    SwapLockError,
    rebuild_schemas,
)
from pgdevkit.swap.names import SHADOW_SUFFIX
from pgdevkit.swap.plan import plan_build
from pgdevkit.swap.progress import DEFAULT_TRACKING_TABLE

swap_app = typer.Typer(name="swap", help="Rebuild derived schemas (views, materialized views) aside and swap them in")
console = Console()
err_console = Console(stderr=True)


_PATHS_ARGUMENT = typer.Argument(..., exists=True, help="SQL files, or directories of them, in build order")
_SCHEMA_OPTION = typer.Option(
    ..., "--schema", help="A schema the files define, as written in them (repeatable, dependencies first)"
)
_URL_OPTION = typer.Option(None, "--url", help="PostgreSQL DSN; required unless --dry-run")
_ENTRA_USER_OPTION = typer.Option(None, "--entra-user", help="Azure Entra user (triggers token auth)")
_TRACKING_TABLE_OPTION = typer.Option(
    DEFAULT_TRACKING_TABLE, "--tracking-table", help="schema.table recording the built files of a running build"
)
_LOCK_TIMEOUT_OPTION = typer.Option(
    "3s", "--lock-timeout", help="How long the swap waits for a lock before it gives up and tries again"
)
_DRY_RUN_OPTION = typer.Option(False, "--dry-run", help="Print the SQL as it would be built; touch no database")


def _expand(paths: list[Path]) -> list[Path]:
    """The files in the order given; a directory contributes its .sql files sorted by name."""
    files: list[Path] = []
    for path in paths:
        files.extend(sorted(path.glob("*.sql")) if path.is_dir() else [path])
    return files


@swap_app.command("build")
def build(
    paths: list[Path] = _PATHS_ARGUMENT,
    schema: list[str] = _SCHEMA_OPTION,
    url: str | None = _URL_OPTION,
    entra_user: str | None = _ENTRA_USER_OPTION,
    tracking_table: str = _TRACKING_TABLE_OPTION,
    lock_timeout: str = _LOCK_TIMEOUT_OPTION,
    dry_run: bool = _DRY_RUN_OPTION,
) -> None:
    """Build the files into <schema>__shadow, then swap them in for <schema>.

    The live schema keeps serving until the swap, which is a rename and takes milliseconds.
    A build that fails halfway resumes at the file that failed.
    """
    files = _expand(paths)
    if dry_run:
        try:
            steps = plan_build(files, {name: name + SHADOW_SUFFIX for name in schema})
        except SchemaRewriteError as e:
            err_console.print(f"[red]Error:[/red] {escape(str(e))}")
            raise typer.Exit(1) from e
        for step in steps:
            typer.echo(f"-- {step.name}\n{step.sql}")
        return
    if url is None:
        raise typer.BadParameter("--url is required unless --dry-run", param_hint="--url")

    try:
        with psycopg.connect(build_conninfo(url, entra_user), autocommit=True) as conn:
            result = rebuild_schemas(conn, files, schema, tracking_table=tracking_table, lock_timeout=lock_timeout)
    except (
        SchemaRewriteError,
        ExternalDependentsError,
        StaleReferencesError,
        RebuildInProgressError,
        SwapLockError,
    ) as e:
        err_console.print(f"[red]Error:[/red] {escape(str(e))}")
        raise typer.Exit(1) from e
    console.print(f"[green]Swapped in {', '.join(schema)}[/green]: built {len(result.built)} of {len(files)} files")
    if result.resumed_from:
        console.print(f"Resumed an earlier run: {result.resumed_from} files were already built")
    if result.not_dropped:
        console.print(f"[yellow]Not dropped yet (still in use):[/yellow] {', '.join(result.not_dropped)}")
