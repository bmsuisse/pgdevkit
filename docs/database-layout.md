# `database/` folder layout

The Postgres schema is versioned as plain `.sql` files under a `database/`
folder in the repo — that folder *is* the source of truth for the schema.
`pgdb testdb` (see [`pgdevkit/testdb/schema.py`](../pgdevkit/testdb/schema.py))
applies it to a local test database; a human applies the same files to
production.

This is the single source for the convention — don't duplicate this table or
these rules elsewhere; link here instead.

---

## Layer directories

Top-level directories group tables/objects by conceptual layer — one
directory per Postgres schema, or per logical grouping within one schema.
Names and count are entirely per-project; a generic example:

```
database/
├── schema.sql            # CREATE SCHEMA statements
├── 0_public/              # shared types/functions usable from anywhere
├── 1_reference_data/      # dimension / reference tables
├── 2_transactional/       # fact / transactional tables
├── 3_app/                 # user-editable, app-owned tables
├── 4_reporting/           # aggregated / statistics tables
├── permissions.sql        # grants
```

The leading number is a **display/sort aid only** — it groups related
folders together in a file listing so a human can scan them top-to-bottom in
a sensible order. It does not control apply order: `pgdb testdb` applies
files by object-type priority (below) and resolves cross-file dependencies
itself, regardless of which numbered folder a file sits in. Feel free to
renumber layers for readability without worrying about breaking anything.

---

## Object-type subfolders, in apply order

Within a layer directory, group files by object type. This is what actually
controls apply order, across all layer directories — cross-file dependencies
between objects of the same type (e.g. one view selecting from another) are
resolved automatically; this table only fixes the order *between* types.
This table must match `_TYPE_ORDER` / `_SCHEMA_QUALIFIED_TYPES` in
[`pgdevkit/testdb/schema.py`](../pgdevkit/testdb/schema.py) exactly — update
both together.

| Priority | Directory | Object type |
|---|---|---|
| 1 | `schema` | `CREATE SCHEMA` |
| 2 | `types` | Custom types / enums |
| 3 | `tables` | Tables |
| 4 | `scalar_functions` | Scalar functions |
| 5 | `functions` | Functions |
| 6 | `views` | Views |
| 7 | `table_functions` | Table functions |
| 8 | `procedures` | Procedures |
| 100 | `permissions` | Grants |
| 101 | `indexes` | Indexes |

One object per file: `tables/user.sql`, `views/all_edits.sql`,
`types/measurement_unit.sql`.

**`permissions` files always apply last, genuinely.** A blanket `GRANT ...
ON ALL TABLES IN SCHEMA x TO role;` only covers what exists at the moment it
runs — so if a table with a cross-file dependency that isn't resolved on the
first pass (e.g. an FK to a table in another layer directory whose filename
happens to sort later) got created *after* a `permissions` file, that grant
would silently never cover it. `pgdb testdb` holds every `permissions` file
back unconditionally and applies it only once the whole rest of the tree
(delayed-retry resolution included) has actually finished — so write
`permissions` files as if every table/view they reference is guaranteed to
already exist, because it is.

---

## File-naming conventions

| Suffix | Meaning |
|---|---|
| `<name>.sql` | The object's live definition (`CREATE TABLE`, `CREATE OR REPLACE VIEW`, ...) |
| `<name>.test_data.json` | Seed rows for a table — a JSON array of row objects, loaded after the table is created |
| `<name>.alter.sql` | Adds columns / indexes to a table, or values to an enum, that another file owns, usually in another database folder (see [Several folders](#several-folders-and-alter-files)). `alter` is reserved like `init`: never an environment tag |
| `<name>.alter.test_data.json` | Values for the columns of `<name>.alter.sql`, by primary key of the owner's rows |
| `<name>.init.sql` | One-time setup for an object (e.g. a backfill), run once, kept separate from the reusable definition — `init` is reserved and is never treated as an environment tag |
| `<name>.<env>.sql` | Only applied when targeting environment `<env>` (any name you like — `prod`, `staging`, ...); a file with no such suffix is untagged and always applies, regardless of environment |
| `all.sql` | Generated concatenation of the whole tree — not hand-edited, not committed |

`pgdb testdb up`/`pgdb testdb reset` apply the `--env` they're given (default
`local_test`) — so an untagged `grants.sql` always applies, but
`grants.prod.sql` is skipped unless you pass `--env prod`. `pgdb migrate
check`/`pgdb migrate apply` accept the same `--env`, but it's optional with no
default: omit it and every file is a candidate regardless of its tag (today's
behavior); pass it to restrict to files tagged for that environment plus
untagged ones.

---

## Several folders and alter files

A project can be built from several database folders — a base (e.g. a shared core) and one or more
extensions (modules, per-customer apps). List them, base first, in `pyproject.toml`:

```toml
[tool.pgdevkit]
database_dirs = ["core/database", "modules/infomanager/database", "apps/bms/database"]
```

(`database_dir = "database"` is still the one-folder spelling; set one of the two.) The folders are
**one schema**: they use the same layer/object-type layout, a later folder may add new objects, and the
same relative path in two folders is an error (alter files are the exception: several folders may
extend the same table, as long as they do not add the same column). To extend an object it does not own, a folder adds an
**alter file** next to where the object lives (`<layer>/tables/<name>.alter.sql`, or
`<layer>/types/<name>.alter.sql` for an enum):

```sql
-- modules/infomanager/database/1_dim/tables/customer.alter.sql
ALTER TABLE dim.customer ADD COLUMN IF NOT EXISTS im_segment text;
ALTER TABLE dim.customer ADD COLUMN IF NOT EXISTS im_score integer NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS ix_customer_im_segment ON dim.customer (im_segment);
COMMENT ON COLUMN dim.customer.im_segment IS 'Segment assigned by Infomanager';
```

```sql
-- .../1_dim/types/visit_kind.alter.sql
ALTER TYPE dim.visit_kind ADD VALUE IF NOT EXISTS 'infomanager_call';
```

What an alter file may contain, so that it is safe to re-apply and to run against an existing database:

- `ALTER TABLE s.t ADD COLUMN IF NOT EXISTS ...`: nullable, or with a default (existing rows and code that
  do not know the column keep working). No primary key, identity or serial columns.
- `CREATE [UNIQUE] INDEX IF NOT EXISTS ... ON s.t (...)`, `COMMENT ON COLUMN` for a column it adds.
- `ALTER TYPE s.e ADD VALUE IF NOT EXISTS 'v'` (appended; no `BEFORE`/`AFTER`).
- One object per file, and the file name is the object name. Nothing else: no drop, rename or retype, no
  `CREATE`. Two alter files must not add the same column or value.
- **Views, functions and procedures cannot be extended**: they have exactly one owner. If an extension
  must contribute rows to something a view unions today, build the union in application code.
- Postgres only.

`pgdb testdb` applies alter files right after the `tables` (enum alters, then table alters), before
functions and views, one statement at a time. A `<name>.alter.<env>.sql` is applied only for that
`--env`, like any env-tagged file (`customer.alter.sql` and `customer.alter.prod.sql` can both exist).
An alter file whose target does not exist is an error, unless a `--schema` filter may have
dropped the target.

**Values for the new columns** come from `<name>.alter.test_data.json`: a list of objects with the primary
key of the owner's rows plus the new columns. It is applied last, on every run, as an `UPDATE ... WHERE
pk = ...`, so it survives the owner's fixture being reloaded. It can only set columns the alter files add (a column that does not exist, e.g. from an
env-tagged alter file not applied here, is ignored), rows may set different columns,
and a row that the owner's test data does not have is an error — a patch never inserts.

Other commands take the same folders: `pgdb compare [--env E] dir1 dir2 ...` folds the alter files into the objects
before comparing; `pgdb check [--env E] dir1 dir2 ...` validates the folders without a database; `pgdb update-stats dir1 dir2 ...` and
`pgdb get-stats dir1 dir2 ...` keep each table's stats in the `_stats/` of the folder that defines it; `pgdb migrate
check|apply dir1 dir2 ...` merges migration folders; `pgdb migrate baseline` records migrations as
applied; `pgdb compose dir1 dir2 --out dir` writes the merged folder (see the README).

---

## Migrations

One-off, non-idempotent changes (rename/drop column, backfill, data fix) go
in a `migrations/` (or `_migration_scripts/`) folder — one file per change,
named by date:

```
database/migrations/2026-07-10_customer_geocode.sql
```

Rules:

- Skipped by `pgdb testdb` — it only applies the layer directories above.
- Update the corresponding table/view `.sql` file in the same change so its
  definition already reflects the new shape — the migration and the
  source-of-truth file must never drift apart.
- Applied to production manually, once, by a human, after being verified
  locally.
- Never edited after being applied — a further change gets a new dated file.

---

## Derived layers (views, materialized views)

A schema that holds only derived objects needs no migrations: it is rebuilt from its files. `pgdb swap build`
builds it into `<schema>__shadow` and swaps it in by renaming, so the app is never blocked (see the README,
"`pgdb swap`"). Keep the files plain SQL with real schema names; the tool rewrites the qualifiers.

---

## `COMMENT ON` — document schema in the object's own file

Add a `COMMENT ON` for every table, and for any column whose purpose isn't
obvious from its name and type (flags, status codes, denormalized fields,
units). Put it directly in the table's `.sql` file, right after the
`CREATE TABLE` — not in a migration, wiki, or README. It lives with the
definition it describes and survives `\d+` / `pg_catalog` inspection.

```sql
-- database/1_reference_data/tables/user.sql
create table dim.user (
    id bigint generated always as identity primary key,
    email text not null,
    is_active boolean not null default true
);

comment on table dim.user is 'End-user accounts; one row per registered person.';
comment on column dim.user.is_active is 'False once a user is soft-deleted; keep for audit trail.';
```

---

## MSSQL projects (`engine = "mssql"`)

Everything above is engine-agnostic *as a folder/apply-order convention*,
with two exceptions:

- `types/` (custom types / enums) has no direct T-SQL equivalent -- MSSQL
  has neither a native enum type nor composite types, so a `CREATE TYPE ...
  AS ENUM`/composite `.sql` file is a Postgres-only construct. `pgdb compare`
  reports every such object as missing on an MSSQL database (correctly --
  it genuinely doesn't exist there), rather than erroring.
- T-SQL scripts conventionally separate batches with a standalone `GO` line
  (an `sqlcmd`/SSMS scripting convention, not valid inside a single
  driver `execute()` call). `pgdb testdb` splits on these automatically when
  applying a file; hand-written `.sql` files may use `GO` freely.

## Backfilling untracked objects

If a table, scalar function, or table function was created directly on the
database and never got a `.sql` file, use `pgdb fetch-missing` to find it and
generate one — see `pgdb fetch-missing --help`. It connects to Postgres,
diffs the live schema against what's already tracked under `database/`, and
for each object you select, reverse-engineers its DDL into the matching
layer folder's `tables/`, `views/`, `scalar_functions/`, or
`table_functions/` subfolder. The layer folder is matched by schema name
against the existing top-level directories under `database/`, ignoring their
leading sort number.

---

## Quick checklist

- [ ] New table/view/function/type gets its own `.sql` file under the right layer + object-type folder
- [ ] Object-type folder (`tables`, `views`, ...) matches the apply-order table above — that's what governs ordering, not the layer's leading number
- [ ] One-off changes go in `migrations/`, dated, never edited after applying
- [ ] The live `.sql` file is updated in the same change as any migration touching that object
- [ ] An extension folder adds columns/enum values with `<name>.alter.sql` (nullable or defaulted), never by redefining the owner's file
- [ ] `.<env>.sql` files (e.g. `.prod.sql`) are skipped by `pgdb testdb` unless it's run with a matching `--env`
- [ ] Every table (and non-obvious column) has a `COMMENT ON`, placed in the object's own `.sql` file
