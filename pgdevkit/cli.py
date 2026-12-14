from __future__ import annotations

import json
import os
import queue
import threading
from pathlib import Path

import psycopg
import typer
from rich import box
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from tqdm import tqdm

from pgdevkit import compose as compose_lib
from pgdevkit import migrate, migrate_mssql, stats, testdb
from pgdevkit.alter import AlterError
from pgdevkit.backends import get_backend
from pgdevkit.connection import build_conninfo, build_mssql_conninfo
from pgdevkit.diff import DiffKind, compute_diff
from pgdevkit.fetch_missing import SUBFOLDER, find_missing_objects, layer_folder_for, reconstruct_ddl
from pgdevkit.parser import parse_directory
from pgdevkit.swap.cli import swap_app
from pgdevkit.testdb.config import load_config

app = typer.Typer(name="pgdb", help="PostgreSQL database schema tools")
console = Console()
err_console = Console(stderr=True)

_AREAS_REMOVED = (
    "area filtering ('-- area:' tags, --area, --exclude-area) was removed in pgdevkit 1.0. "
    "Split the project into several database folders instead (one per area) and list them in "
    "[tool.pgdevkit].database_dirs in pyproject.toml, or pass the folders you need as arguments."
)


def _reject_area(value: list[str]) -> list[str]:
    if value:
        err_console.print(f"[red]Error:[/red] {escape(_AREAS_REMOVED)}")
        raise typer.Exit(2)
    return value


# Kept only so that the removed flags fail with a pointer to the replacement instead of "no such option".
_AREA_OPTION = typer.Option([], "--area", hidden=True, callback=_reject_area)
_EXCLUDE_AREA_OPTION = typer.Option([], "--exclude-area", hidden=True, callback=_reject_area)
_SCHEMA_OPTION = typer.Option(
    [],
    "--schema",
    help="Restrict to files referencing this DB schema (repeatable); "
    "files with no detectable schema reference always stay in scope",
)
_EXCLUDE_SCHEMA_OPTION = typer.Option(
    [],
    "--exclude-schema",
    help="Skip files referencing this DB schema (repeatable); "
    "files with no detectable schema reference are never excluded",
)
_TESTDB_ENV_OPTION = typer.Option(
    "local_test",
    "--env",
    help="Environment to apply: skips any <name>.<other-env>.sql file (e.g. grants.prod.sql); "
    "untagged files always apply",
)
_MIGRATE_DIALECT_OPTION = typer.Option(
    "postgres",
    "--dialect",
    help="postgres (default) or mssql; mssql needs the mssql extra and uses --url as an ODBC connection string",
)
_MIGRATE_ENV_OPTION = typer.Option(
    None,
    "--env",
    help="Restrict to files tagged for this environment (e.g. <name>.prod.sql); untagged files always apply; "
    "omit to apply every file regardless of its env tag",
)


_COMPARE_SCRIPTS_DIR_ARGUMENT = typer.Argument(
    ...,
    help="Directory containing SQL scripts; give several (base folder first, then modules/apps) to compare "
    "their combination, with the <name>.alter.sql files of the later ones folded into the base objects",
)
_FETCH_MISSING_SCRIPTS_DIR_ARGUMENT = typer.Argument(..., help="The database/ folder to compare against and write into")
_FETCH_MISSING_ONLY_OPTION = typer.Option(
    [], "--only", help="Only fetch schema.name (repeatable); default is everything"
)
_UPDATE_STATS_SCRIPTS_DIR_ARGUMENT = typer.Argument(
    None,
    help="The database/ folder; stats are written to <folder>/_stats/. Give several (base first, the same list as "
    "[tool.pgdevkit].database_dirs; default: that list) and each table's stats go to the folder that defines it",
)
_UPDATE_STATS_TABLE_OPTION = typer.Option(
    [], "--table", help="Only update schema.name (repeatable); default is every table"
)
_GET_STATS_ARGUMENT = typer.Argument(
    None,
    help="Database folders (existing directories, base first; default: [tool.pgdevkit].database_dirs) "
    "followed by the schema.name of the tables (default: all)",
)
_TESTDB_RUN_SQL_FILE_ARGUMENT = typer.Argument(None, help="Path to a .sql file")
_CHECK_DIRS_ARGUMENT = typer.Argument(
    ..., help="Database folders, base first (the same list as [tool.pgdevkit].database_dirs)"
)
_MIGRATIONS_DIRS_ARGUMENT = typer.Argument(
    ...,
    help="Directory of numbered .sql migration files; give several to merge the migrations of a base "
    "folder and its modules (ordered by file name across all of them, the same name twice is an error)",
)
_COMPOSE_DIRS_ARGUMENT = typer.Argument(
    ..., help="Database folders to combine; the first is the base, the others come from modules/apps"
)
_COMPOSE_OUT_OPTION = typer.Option(..., "--out", help="Merged database folder to write (must not exist or be empty)")
_COMPOSE_MIGRATIONS_OUT_OPTION = typer.Option(
    None,
    "--migrations-out",
    help="Also merge the migration files (each folder's _migration_scripts/ and migrations/) into this "
    "directory; the same file name twice is an error",
)
_COMPOSE_FORCE_OPTION = typer.Option(False, "--force", help="Wipe --out and --migrations-out if they are not empty")


def _as_set(values: list[str]) -> frozenset[str] | None:
    return frozenset(values) if values else None


testdb_app = typer.Typer(name="testdb", help="Manage the shared local Postgres test container")
app.add_typer(testdb_app, name="testdb")

migrate_app = typer.Typer(
    name="migrate", help="Apply numbered, forward-only SQL migration files, tracked in a DB table"
)
app.add_typer(migrate_app, name="migrate")
app.add_typer(swap_app, name="swap")


@app.command()
def compare(
    url: str = typer.Option(..., "--url", help="PostgreSQL DSN (postgresql://user:pass@host:port/db)"),
    entra_user: str | None = typer.Option(
        None,
        "--entra-user",
        help="Azure Entra user (triggers token auth); with --dialect mssql this adds "
        "Authentication=ActiveDirectoryDefault and the value itself is not used",
    ),
    databricks_workspace_host: str | None = typer.Option(
        None,
        "--databricks-workspace-host",
        help="Databricks workspace URL, e.g. https://adb-....azuredatabricks.net (required for Lakebase hosts)",
    ),
    databricks_instance: str | None = typer.Option(
        None, "--databricks-instance", help="Lakebase instance name (required for Lakebase hosts)"
    ),
    report_extra_db: bool = typer.Option(False, "--report-extra-db", help="Report objects in DB but not in scripts"),
    dialect: str = typer.Option("postgres", "--dialect", help="postgres (default) or mssql"),
    area: list[str] = _AREA_OPTION,
    exclude_area: list[str] = _EXCLUDE_AREA_OPTION,
    schema: list[str] = _SCHEMA_OPTION,
    exclude_schema: list[str] = _EXCLUDE_SCHEMA_OPTION,
    env: str | None = typer.Option(
        None, "--env", help="Only count files tagged for this environment (plus untagged ones); default: all files"
    ),
    scripts_dirs: list[Path] = _COMPARE_SCRIPTS_DIR_ARGUMENT,
) -> None:
    """Compare SQL scripts to a live database and report differences."""
    for scripts_dir in scripts_dirs:
        if not scripts_dir.is_dir():
            err_console.print(f"[red]Error:[/red] {scripts_dir} is not a directory")
            raise typer.Exit(2)
    if report_extra_db and (schema or exclude_schema):
        console.print(
            "[yellow]⚠[/yellow]  --report-extra-db with --schema/--exclude-schema will "
            'report every DB object outside the filtered schema(s) as "missing in scripts", since the '
            "live database isn't itself filtered by --schema — only the scripts side is."
        )

    try:
        backend = get_backend(dialect)
    except ValueError as e:
        err_console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(2) from e

    try:
        if backend.dialect.name == "mssql":
            conninfo = build_mssql_conninfo(url, entra_user)
        else:
            conninfo = build_conninfo(
                url,
                entra_user,
                databricks_workspace_host=databricks_workspace_host,
                databricks_instance=databricks_instance,
            )
    except ValueError as e:
        err_console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(2) from e

    with console.status("Parsing SQL scripts..."):
        try:
            scripts_schema = parse_directory(
                scripts_dirs,
                dialect=backend.dialect,
                schemas=_as_set(schema),
                exclude_schemas=_as_set(exclude_schema),
                env=env,
            )
        except AlterError as e:
            err_console.print(f"[red]Error:[/red] {e}")
            raise typer.Exit(2) from e

    with console.status("Introspecting database..."):
        db_schema = backend.introspect(conninfo)

    diffs = compute_diff(scripts_schema, db_schema, report_extra_db=report_extra_db, dialect=backend.dialect)

    if not diffs:
        console.print("[green]No differences found.[/green]")
        return

    table = Table(box=box.SIMPLE, show_header=True, header_style="bold")
    table.add_column("Kind", style="cyan", min_width=20)
    table.add_column("Type", style="magenta", min_width=15)
    table.add_column("Object")
    table.add_column("Detail", style="dim")

    kind_style = {
        DiffKind.MISSING_IN_DB: "[yellow]missing in DB[/yellow]",
        DiffKind.MISSING_IN_SCRIPTS: "[blue]missing in scripts[/blue]",
        DiffKind.MISMATCH: "[red]mismatch[/red]",
    }
    for d in diffs:
        table.add_row(kind_style[d.kind], d.object_type, d.object_name, d.detail)

    console.print(table)
    console.print(f"\n[bold red]{len(diffs)} difference(s) found.[/bold red]")
    raise typer.Exit(1)


@app.command()
def check(
    env: str | None = typer.Option(
        None, "--env", help="Only count files tagged for this environment (plus untagged ones); default: all files"
    ),
    database_dirs: list[Path] = _CHECK_DIRS_ARGUMENT,
) -> None:
    """Validate database folders without a database: alter files follow their rules, no two folders
    define the same path, every alter file extends something that exists."""
    for directory in database_dirs:
        if not directory.is_dir():
            err_console.print(f"[red]Error:[/red] {directory} is not a directory")
            raise typer.Exit(2)
    try:
        parsed = parse_directory(database_dirs, env=env)
    except AlterError as e:
        err_console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1) from e
    console.print(
        f"[green]OK[/green]: {len(parsed.tables)} tables, {len(parsed.views)} views, "
        f"{len(parsed.functions)} functions, {len(parsed.enums)} enums in {len(database_dirs)} folder(s)."
    )


@app.command("fetch-missing")
def fetch_missing(
    scripts_dir: Path = _FETCH_MISSING_SCRIPTS_DIR_ARGUMENT,
    url: str = typer.Option(..., "--url", help="PostgreSQL DSN (postgresql://user:pass@host:port/db)"),
    entra_user: str | None = typer.Option(None, "--entra-user", help="Azure Entra user (triggers token auth)"),
    write: bool = typer.Option(False, "--write", help="Write the reconstructed .sql files (default: dry run)"),
    only: list[str] = _FETCH_MISSING_ONLY_OPTION,
) -> None:
    """Find tables/views/functions that exist in the database but aren't
    tracked under scripts_dir, and reverse-engineer their DDL into new files.

    No --schema/--exclude-schema here (unlike compare/migrate): this diffs the
    full live database against scripts, so filtering the scripts side by
    schema would misreport objects tracked under other schemas as missing."""
    if not scripts_dir.is_dir():
        err_console.print(f"[red]Error:[/red] {scripts_dir} is not a directory")
        raise typer.Exit(2)

    conninfo = build_conninfo(url, entra_user)

    with console.status("Comparing database/ against the live schema..."):
        missing = find_missing_objects(scripts_dir, conninfo)

    if only:
        wanted = set(only)
        missing = [m for m in missing if m.qualified_name in wanted]

    if not missing:
        console.print("[green]No missing objects.[/green]")
        return

    table = Table(box=box.SIMPLE, show_header=True, header_style="bold")
    table.add_column("Type", style="magenta")
    table.add_column("Object")
    table.add_column("Destination", style="dim")
    for m in missing:
        dest = layer_folder_for(scripts_dir, m.schema) / SUBFOLDER[m.object_type] / f"{m.name}.sql"
        table.add_row(m.object_type, m.qualified_name, str(dest))
    console.print(table)

    if not write:
        console.print("\n[yellow]Dry run[/yellow] — pass --write to create these files.")
        return

    written = 0
    with psycopg.connect(conninfo) as conn:
        for m in missing:
            dest_dir = layer_folder_for(scripts_dir, m.schema) / SUBFOLDER[m.object_type]
            dest = dest_dir / f"{m.name}.sql"
            if dest.exists():
                console.print(f"  [yellow]SKIP[/yellow] {dest} (already exists)")
                continue
            try:
                ddl = reconstruct_ddl(conn, m)
            except Exception as e:
                err_console.print(f"[red]Error[/red] reconstructing {m.qualified_name}: {e}")
                continue
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest.write_text(ddl, encoding="utf-8")
            console.print(f"  [green]WROTE[/green] {dest}")
            written += 1

    console.print(f"\nWrote {written} file(s).")


def _stats_default_dirs() -> list[Path]:
    config = load_config()
    return [config.root / d for d in config.database_dirs]


@app.command("update-stats")
def update_stats(
    scripts_dirs: list[Path] = _UPDATE_STATS_SCRIPTS_DIR_ARGUMENT,
    url: str = typer.Option(..., "--url", help="PostgreSQL DSN (postgresql://user:pass@host:port/db)"),
    entra_user: str | None = typer.Option(None, "--entra-user", help="Azure Entra user (triggers token auth)"),
    table: list[str] = _UPDATE_STATS_TABLE_OPTION,
    exact: bool = typer.Option(False, "--exact", help="Use count(*) for row counts instead of the planner estimate"),
    analyze: bool = typer.Option(False, "--analyze", help="Run ANALYZE first so column stats are fresh"),
    dialect: str = typer.Option("postgres", "--dialect", help="postgres (default) or mssql"),
) -> None:
    """Store table stats in _stats/_tables.json (keyed by schema.name, sorted)
    and column stats in _stats/<schema.name>.json. With several folders every table goes to the
    folder whose scripts define it (a table no folder defines goes to the first)."""
    dirs = scripts_dirs or _stats_default_dirs()
    for directory in dirs:
        if not directory.is_dir():
            err_console.print(f"[red]Error:[/red] {directory} is not a directory")
            raise typer.Exit(2)
    try:
        dialect = get_backend(dialect).dialect.name
    except ValueError as e:
        err_console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(2) from e
    conninfo = build_conninfo(url, entra_user)
    try:
        with console.status("Collecting stats..."):
            tables, columns = stats.collect_stats(
                conninfo, set(table) or None, exact=exact, analyze=analyze, dialect=dialect
            )
    except KeyError as e:
        err_console.print(f"[red]Error:[/red] unknown table(s): {e.args[0]}")
        raise typer.Exit(2) from e
    owners = None
    if len(dirs) > 1:
        try:
            owners = stats.table_folders(dirs, list(tables), dialect=dialect)
        except AlterError as e:
            err_console.print(f"[red]Error:[/red] {e}")
            raise typer.Exit(1) from e
    path = stats.write_stats(dirs, tables, columns, prune=not table, owners=owners)
    where = ", ".join(sorted({str(stats.stats_dir(d)) for d in owners.values()})) if owners else str(path.parent)
    console.print(f"Updated stats for {len(tables)} table(s) in {where}")


@app.command("get-stats")
def get_stats(
    targets: list[str] = _GET_STATS_ARGUMENT,
    no_columns: bool = typer.Option(False, "--no-columns", help="Omit column stats"),
) -> None:
    """Print stored stats (read from the _stats JSON files of every folder, no DB access) as JSON."""
    dirs = [Path(t) for t in targets or [] if Path(t).is_dir()]
    tables = [t for t in targets or [] if not Path(t).is_dir()]
    try:
        result = stats.read_stats(dirs or _stats_default_dirs(), tables, columns=not no_columns)
    except (FileNotFoundError, KeyError) as e:
        err_console.print(f"[red]Error:[/red] {e.args[0]}")
        raise typer.Exit(2) from e
    typer.echo(json.dumps(result, indent=2, sort_keys=True))


@testdb_app.command("up")
def testdb_up(
    env: str = _TESTDB_ENV_OPTION,
    area: list[str] = _AREA_OPTION,
    exclude_area: list[str] = _EXCLUDE_AREA_OPTION,
    schema: list[str] = _SCHEMA_OPTION,
    exclude_schema: list[str] = _EXCLUDE_SCHEMA_OPTION,
) -> None:
    """Ensure the container is running, the workspace DB exists, and schema is applied."""
    testdb.ensure_testdb(
        env=env,
        schemas=_as_set(schema),
        exclude_schemas=_as_set(exclude_schema),
    )
    info = testdb.status()
    console.print(f"[green]Test DB ready:[/green] {info['database']} ({info['dsn']})")


@testdb_app.command("reset")
def testdb_reset(
    env: str = _TESTDB_ENV_OPTION,
    area: list[str] = _AREA_OPTION,
    exclude_area: list[str] = _EXCLUDE_AREA_OPTION,
    schema: list[str] = _SCHEMA_OPTION,
    exclude_schema: list[str] = _EXCLUDE_SCHEMA_OPTION,
) -> None:
    """Drop and recreate only this workspace's database, then reapply schema + seed data."""
    testdb.reset_testdb(
        env=env,
        schemas=_as_set(schema),
        exclude_schemas=_as_set(exclude_schema),
    )
    info = testdb.status()
    console.print(f"[green]Test DB reset:[/green] {info['database']}")


@testdb_app.command("run-sql")
def testdb_run_sql(
    file: Path | None = _TESTDB_RUN_SQL_FILE_ARGUMENT,
    sql: str | None = typer.Option(None, "--sql", help="Inline SQL string"),
    results: bool = typer.Option(False, "--results", help="Print query results as a table"),
) -> None:
    """Run SQL against this workspace's database."""
    if (file is None) == (sql is None):
        err_console.print("[red]Error:[/red] pass exactly one of FILE or --sql")
        raise typer.Exit(2)
    statement = file.read_text(encoding="utf-8") if file else sql
    assert statement is not None
    rows = testdb.run_sql(statement)

    if rows is None:
        console.print("OK")
        return
    if not results:
        console.print(f"OK — {len(rows)} row(s)")
        return
    if not rows:
        console.print("(0 row(s))")
        return
    table = Table(box=box.SIMPLE, show_header=True, header_style="bold")
    for col in rows[0]:
        table.add_column(col)
    for row in rows:
        table.add_row(*(str(v) for v in row.values()))
    console.print(table)
    console.print(f"({len(rows)} row(s))")


@testdb_app.command("status")
def testdb_status() -> None:
    """Show container state, this workspace's database name, and DSN."""
    for key, value in testdb.status().items():
        console.print(f"{key}: {value}")


@testdb_app.command("shell")
def testdb_shell() -> None:
    """Drop into an interactive shell (psql, or sqlcmd for MSSQL) against
    this workspace's database."""
    binary, argv = testdb.shell_argv()
    os.execvp(binary, argv)


@testdb_app.command("clean")
def testdb_clean(
    all: bool = typer.Option(False, "--all", help="Drop every database belonging to this project"),
    orphaned: bool = typer.Option(
        False,
        "--orphaned",
        help="Drop only databases whose git worktree no longer exists (see `testdb list-orphaned`)",
    ),
) -> None:
    """Drop this workspace's database (or every database of this project with --all,
    or only its orphaned ones with --orphaned)."""
    if all and orphaned:
        err_console.print("[red]Error:[/red] pass at most one of --all, --orphaned")
        raise typer.Exit(2)
    testdb.clean_testdb(all=all, orphaned=orphaned)
    console.print("[green]Cleaned.[/green]")


@testdb_app.command("list-orphaned")
def testdb_list_orphaned() -> None:
    """List this project's databases whose git worktree no longer exists,
    without dropping them."""
    names = testdb.find_orphaned_dbs()
    if not names:
        console.print("No orphaned databases.")
        return
    for name in names:
        console.print(name)


def _describe_target(url: str, dialect: str) -> str:
    """Where a migrate command points, without credentials: host/db for a Postgres URL,
    Server/Database only for an MSSQL connection string (never UID/PWD)."""
    if dialect == "mssql":
        parts = {k.strip().lower(): v.strip() for k, _, v in (p.partition("=") for p in url.split(";")) if k.strip()}
        server = parts.get("server") or parts.get("data source") or "?"
        database = parts.get("database") or parts.get("initial catalog")
        return f"{server}/{database}" if database else server
    return url.rsplit("@", 1)[-1] if "@" in url else url


def _require_migration_dirs(migrations_dirs: list[Path]) -> None:
    for directory in migrations_dirs:
        if not directory.is_dir():
            err_console.print(f"[red]Error:[/red] {directory} is not a directory")
            raise typer.Exit(2)
    try:
        migrate.list_migration_files(migrations_dirs)
    except migrate.DuplicateMigrationError as e:
        err_console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(2) from e


def _migrate_target(
    url: str, entra_user: str | None, dialect: str, tracking_table: str | None, migrations_dirs: list[Path]
) -> tuple[str, str, str]:
    """Resolve (conninfo, dialect name, tracking table) for a migrate command; the
    tracking table default is looked up from the first migrations directory."""
    try:
        resolved = get_backend(dialect).dialect
    except ValueError as e:
        err_console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(2) from e
    if resolved.name == "mssql":
        try:
            migrate_mssql.require_driver()
        except ImportError as e:
            err_console.print(f"[red]Error:[/red] {escape(str(e))}")
            raise typer.Exit(2) from e
    try:
        conninfo = (build_mssql_conninfo if resolved.name == "mssql" else build_conninfo)(url, entra_user)
    except ValueError as e:
        err_console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(2) from e
    tracking_table = tracking_table or migrate.default_tracking_table(migrations_dirs[0], dialect=resolved)
    return conninfo, resolved.name, tracking_table


@migrate_app.command("check")
def migrate_check(
    migrations_dirs: list[Path] = _MIGRATIONS_DIRS_ARGUMENT,
    url: str = typer.Option(
        ...,
        "--url",
        help="PostgreSQL DSN (postgresql://user:pass@host:port/db), or with --dialect mssql "
        "a connection string (Server=host,1433;Database=db;UID=user;PWD=pass)",
    ),
    entra_user: str | None = typer.Option(
        None,
        "--entra-user",
        help="Azure Entra user (triggers token auth); with --dialect mssql this adds "
        "Authentication=ActiveDirectoryDefault and the value itself is not used",
    ),
    tracking_table: str | None = typer.Option(
        None,
        "--tracking-table",
        help="schema.table recording applied migrations "
        "(default: tool.pgdevkit.migrations_table in pyproject.toml, else public.schema_migrations "
        "-- dbo.schema_migrations with --dialect mssql)",
    ),
    area: list[str] = _AREA_OPTION,
    exclude_area: list[str] = _EXCLUDE_AREA_OPTION,
    schema: list[str] = _SCHEMA_OPTION,
    exclude_schema: list[str] = _EXCLUDE_SCHEMA_OPTION,
    env: str | None = _MIGRATE_ENV_OPTION,
    dialect: str = _MIGRATE_DIALECT_OPTION,
) -> None:
    """List which migration files under the migrations dirs are applied vs. pending."""
    _require_migration_dirs(migrations_dirs)

    conninfo, dialect, tracking_table = _migrate_target(url, entra_user, dialect, tracking_table, migrations_dirs)
    local_files = migrate.list_migration_files(
        migrations_dirs,
        schemas=_as_set(schema),
        exclude_schemas=_as_set(exclude_schema),
        env=env,
    )
    try:
        applied = migrate.applied_migrations(conninfo, tracking_table, dialect)
    except migrate.TrackingTableMissing:
        err_console.print(f"[yellow]⚠[/yellow]  {tracking_table} not found — nothing recorded as applied yet")
        applied = {}

    table = Table(box=box.SIMPLE, show_header=True, header_style="bold")
    table.add_column("File")
    table.add_column("Status")
    table.add_column("Applied at", style="dim")
    pending = []
    for f in local_files:
        if f.name in applied:
            applied_at, applied_by = applied[f.name]
            table.add_row(f.name, "[green]applied[/green]", f"{applied_at:%Y-%m-%d %H:%M} ({applied_by})")
        else:
            table.add_row(f.name, "[yellow]pending[/yellow]", "")
            pending.append(f.name)
    console.print(table)
    console.print(f"\n{len(pending)} pending, {len(applied)} applied, {len(local_files)} total")


@migrate_app.command("apply")
def migrate_apply(
    migrations_dirs: list[Path] = _MIGRATIONS_DIRS_ARGUMENT,
    url: str = typer.Option(
        ...,
        "--url",
        help="PostgreSQL DSN (postgresql://user:pass@host:port/db), or with --dialect mssql "
        "a connection string (Server=host,1433;Database=db;UID=user;PWD=pass)",
    ),
    entra_user: str | None = typer.Option(
        None,
        "--entra-user",
        help="Azure Entra user (triggers token auth); with --dialect mssql this adds "
        "Authentication=ActiveDirectoryDefault and the value itself is not used",
    ),
    tracking_table: str | None = typer.Option(
        None,
        "--tracking-table",
        help="schema.table recording applied migrations "
        "(default: tool.pgdevkit.migrations_table in pyproject.toml, else public.schema_migrations "
        "-- dbo.schema_migrations with --dialect mssql)",
    ),
    file: str | None = typer.Option(
        None, "--file", help="Apply only this one file name (looked up in all migrations dirs) instead of all pending"
    ),
    ask: bool = typer.Option(False, "--ask", help="Show and confirm each migration before running it"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirm-target prompt"),
    area: list[str] = _AREA_OPTION,
    exclude_area: list[str] = _EXCLUDE_AREA_OPTION,
    schema: list[str] = _SCHEMA_OPTION,
    exclude_schema: list[str] = _EXCLUDE_SCHEMA_OPTION,
    env: str | None = _MIGRATE_ENV_OPTION,
    dialect: str = _MIGRATE_DIALECT_OPTION,
) -> None:
    """Apply pending migration files, in filename order, tracking each in tracking_table."""
    _require_migration_dirs(migrations_dirs)

    conninfo, dialect, tracking_table = _migrate_target(url, entra_user, dialect, tracking_table, migrations_dirs)
    schemas, exclude_schemas = _as_set(schema), _as_set(exclude_schema)
    target_desc = _describe_target(url, dialect)
    if not yes:
        typer.confirm(f"About to run migrations against {target_desc}. Continue?", abort=True)

    if file:
        try:
            targets = [migrate.find_migration_file(migrations_dirs, file)]
        except FileNotFoundError as e:
            err_console.print(f"[red]Error:[/red] {e}")
            raise typer.Exit(2) from e
    else:
        try:
            targets = migrate.pending_migrations(
                migrations_dirs,
                conninfo,
                tracking_table,
                schemas=schemas,
                exclude_schemas=exclude_schemas,
                env=env,
                dialect=dialect,
            )
        except migrate.TrackingTableMissing:
            err_console.print(f"[yellow]⚠[/yellow]  {tracking_table} not found — treating every migration as pending")
            targets = migrate.list_migration_files(
                migrations_dirs,
                schemas=schemas,
                exclude_schemas=exclude_schemas,
                env=env,
            )

    if not targets:
        console.print("No pending migrations.")
        return

    # A single background worker applies queued migrations in file order (each still waits
    # for the previous one to land) while --ask keeps prompting for the *next* file, instead
    # of the review blocking on every execution.
    work_q: queue.Queue[tuple[Path, bool] | None] = queue.Queue()
    failure: Exception | None = None
    stop = threading.Event()
    outcomes: list[tuple[str, str]] = []
    bar = tqdm(total=len(targets), unit="migration", desc="Applying")
    # tqdm isn't guaranteed thread-safe without an explicit lock, and both the worker
    # thread and this (the main/--ask) thread call bar.update()/bar.write().
    bar_lock = threading.Lock()

    def bar_write(msg: str) -> None:
        with bar_lock:
            bar.write(msg)

    def bar_step() -> None:
        with bar_lock:
            bar.update(1)

    def worker() -> None:
        nonlocal failure
        for path, already_done in iter(work_q.get, None):
            if not stop.is_set():
                try:
                    result = migrate.apply_migration(
                        conninfo, path, tracking_table, already_done=already_done, dialect=dialect
                    )
                except Exception as e:
                    failure = e
                    stop.set()
                    bar_write(f"FAILED {path.name}: {e}")
                    outcomes.append((path.name, "failed"))
                else:
                    if result.executed:
                        for tbl in result.verified_tables:
                            bar_write(f"  table {tbl} exists")
                        bar_write(f"Applied {path.name}")
                        outcomes.append((path.name, "applied"))
                    else:
                        bar_write(f"Recorded {path.name} as already applied (not executed)")
                        outcomes.append((path.name, "recorded"))
            bar_step()
            work_q.task_done()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()

    quit_requested = False
    for path in targets:
        if stop.is_set():
            break
        already_done = False
        if ask:
            already_done = migrate.already_fully_applied(conninfo, path, dialect)
            if already_done:
                bar_write(f"Auto: {path.name} is already fully present in the database — marking as already done")
            else:
                # Hold the lock across the whole show-file+prompt step (not just each write) so
                # the worker's bar_write() calls block until the question is answered instead
                # of interleaving with the prompt or the migration text while it's being read.
                with bar_lock:
                    bar.write(f"\n=== {path.name} ===")
                    bar.write(path.read_text(encoding="utf-8"))
                    answer = (
                        typer.prompt("[Y]es execute / [n]o skip / [a]lready done / [q]uit", default="y").strip().lower()
                    )
                if answer in ("q", "quit"):
                    quit_requested = True
                    break
                if answer in ("n", "no"):
                    bar_write(f"Skipped {path.name}")
                    outcomes.append((path.name, "skipped"))
                    bar_step()
                    continue
                if answer in ("a", "already", "already done"):
                    already_done = True
                elif answer not in ("", "y", "yes"):
                    bar_write(f"Skipped {path.name}")
                    outcomes.append((path.name, "skipped"))
                    bar_step()
                    continue

        work_q.put((path, already_done))

    work_q.put(None)
    thread.join()
    bar.close()

    processed = {name for name, _ in outcomes}
    outcomes.extend(
        (path.name, "not run (stopped after earlier failure)")
        for path in targets
        if stop.is_set() and path.name not in processed
    )

    table = Table(box=box.SIMPLE, show_header=True, header_style="bold")
    table.add_column("File")
    table.add_column("Result")
    status_style = {
        "applied": "[green]applied[/green]",
        "recorded": "[green]recorded (already done)[/green]",
        "skipped": "[yellow]skipped[/yellow]",
        "failed": "[red]failed[/red]",
    }
    for name, status in outcomes:
        table.add_row(name, status_style.get(status, status))
    console.print(table)

    if quit_requested:
        console.print("Aborted.")
        raise typer.Exit(1)
    if failure is not None:
        err_console.print(f"[red]✗[/red] {failure}")
        raise typer.Exit(1)


@migrate_app.command("baseline")
def migrate_baseline(
    migrations_dirs: list[Path] = _MIGRATIONS_DIRS_ARGUMENT,
    url: str = typer.Option(
        ...,
        "--url",
        help="PostgreSQL DSN (postgresql://user:pass@host:port/db), or with --dialect mssql "
        "a connection string (Server=host,1433;Database=db;UID=user;PWD=pass)",
    ),
    entra_user: str | None = typer.Option(
        None,
        "--entra-user",
        help="Azure Entra user (triggers token auth); with --dialect mssql this adds "
        "Authentication=ActiveDirectoryDefault and the value itself is not used",
    ),
    tracking_table: str | None = typer.Option(
        None,
        "--tracking-table",
        help="schema.table recording applied migrations; created if missing "
        "(default: tool.pgdevkit.migrations_table in pyproject.toml, else public.schema_migrations "
        "-- dbo.schema_migrations with --dialect mssql)",
    ),
    up_to: str | None = typer.Option(
        None,
        "--up-to",
        help="Only record files whose name sorts <= this file name (e.g. the last migration the "
        "declarative files already reflect); default is every file",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirm-target prompt"),
    area: list[str] = _AREA_OPTION,
    exclude_area: list[str] = _EXCLUDE_AREA_OPTION,
    schema: list[str] = _SCHEMA_OPTION,
    exclude_schema: list[str] = _EXCLUDE_SCHEMA_OPTION,
    env: str | None = _MIGRATE_ENV_OPTION,
    dialect: str = _MIGRATE_DIALECT_OPTION,
) -> None:
    """Record migration files as applied without running them, for a database built from the
    declarative folders, so that only later migrations run."""
    _require_migration_dirs(migrations_dirs)

    conninfo, dialect, tracking_table = _migrate_target(url, entra_user, dialect, tracking_table, migrations_dirs)
    if not yes:
        typer.confirm(
            f"About to record migrations as applied (without running them) in {_describe_target(url, dialect)}. "
            "Continue?",
            abort=True,
        )
    result = migrate.baseline_migrations(
        conninfo,
        migrations_dirs,
        tracking_table,
        up_to=up_to,
        schemas=_as_set(schema),
        exclude_schemas=_as_set(exclude_schema),
        env=env,
        dialect=dialect,
    )
    if result.tracking_table_created:
        console.print(f"Created {tracking_table}")
    skipped = f", {len(result.already_recorded)} already recorded" if result.already_recorded else ""
    console.print(f"Recorded {len(result.recorded)} migration(s) as applied in {tracking_table}{skipped}")


@app.command("compose")
def compose(
    dirs: list[Path] = _COMPOSE_DIRS_ARGUMENT,
    out: Path = _COMPOSE_OUT_OPTION,
    migrations_out: Path | None = _COMPOSE_MIGRATIONS_OUT_OPTION,
    force: bool = _COMPOSE_FORCE_OPTION,
    env: str | None = _MIGRATE_ENV_OPTION,
    area: list[str] = _AREA_OPTION,
    exclude_area: list[str] = _EXCLUDE_AREA_OPTION,
    schema: list[str] = _SCHEMA_OPTION,
    exclude_schema: list[str] = _EXCLUDE_SCHEMA_OPTION,
) -> None:
    """Merge several database folders into one folder usable as the single database_dir of
    `pgdb testdb` and `pgdb compare`. Alter files (<name>.alter.sql, <name>.alter.test_data.json)
    at the same path are concatenated in folder order; any other file at the same path is an error."""
    try:
        result = compose_lib.compose_directories(
            dirs,
            out,
            migrations_out,
            force=force,
            env=env,
            schemas=_as_set(schema),
            exclude_schemas=_as_set(exclude_schema),
        )
    except (compose_lib.ComposeError, migrate.DuplicateMigrationError) as e:
        err_console.print(f"[red]Error:[/red] {escape(str(e))}")
        raise typer.Exit(2) from e
    console.print(f"Wrote {len(result.files)} file(s) to {out} ({len(result.merged)} merged from several folders)")
    if migrations_out is not None:
        console.print(f"Wrote {len(result.migrations)} migration(s) to {migrations_out}")
