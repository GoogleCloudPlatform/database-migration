# Validating PostgreSQL Code

How the Developer and Operation Worker validate PostgreSQL code: an entity's
`pg.sql` or `candidate.sql` (the code under test; the Entity Worker runs
baseline `pg_syntax_test` directly per
[entity_worker_instructions.md](entity_worker_instructions.md)).

## 1. Mandatory: `pg_syntax_test`

Every validation **must** run the `pg_syntax_test` MCP tool (local MCP server)
on the code under test:

```json
{
  "workspace_dir": "{workspace_dir}",
  "workspace_id": "{workspace_id}",
  "entity_path": "{entity_path}",
  "ddl_type": "PG"
}
```

Use `"ddl_type": "PG"` for `pg.sql` and `"ddl_type": "CANDIDATE"` for
`candidate.sql`. In an isolated temporary database (created and dropped by the
tool), it applies the entity's dependencies in order, applies the code under
test, fails on DMS conversion error markers (`ERROR_TYPE(`,
`ERROR_UNIMPLEMENTED(`, `ERROR_UNSUPPORTED(`), and runs `plpgsql_check` on every
PL/pgSQL routine the code created. It also fails (`SYNTAX_ERROR`) when the DDL
under test creates nothing: a DDL with only comments (the placeholder DMS writes
for an object it could not convert, e.g.
`--DMS could not convert the object at this time, please edit manually`), or an
entity DDL that defines no matching PostgreSQL object (routine, trigger, view,
materialized view, table, index, constraint/default, sequence, type/domain, or
schema). Such an entity is not converted at all; it must be converted from
`source.sql`.

During the conversion (entity not `DONE`), the tool also fails with
`DEPENDENCY_ERROR` (`failed_stage` `DEPENDENCY_STATE`; before applying anything,
or once an error names such a dependency) when a dependency ended blocked or
failed, listing them in `failed_dependencies`: those dependencies must be fixed
or retried first, so do not try to resolve the error here.

Its result is authoritative: the code under test is valid only if
`overall_status` is `"SUCCESS"`. No other test can make a failing
`pg_syntax_test` acceptable (the only narrow exceptions are the documented
post-conversion Workspace Operation cases in
[operation_worker_instructions.md](operation_worker_instructions.md) Section 5).

**Missing dependencies are handled automatically.** The dependency information
from DMS can be incomplete (e.g. procedures called with `EXEC`, dynamic SQL).
When a step fails because an object does not exist and an entity of the tree
creates it (as an entity of its own, or inside another entity's DDL, e.g. a
routine created in a table's or schema's DDL), `pg_syntax_test` adds that entity
and retries by itself; confirmed dependencies are saved in
`discovered_dependencies.json` and used by every later check. The result then
includes:

-   `discovered_dependencies`: the entities added, the reference that required
    each one, and whether it was confirmed and saved;
-   `pending_dependencies`: discovered dependencies that are not yet `DONE` and
    have no verified `pg.sql` yet (their own worker has not finished converting
    them). The discovered edge has already been saved: **do not** mark the
    entity `BLOCKED_MISSING_OBJECTS` — defer it back to `INIT` via
    `update_status(status="INIT")` so the Orchestrator re-dispatches it once
    those dependencies finish;
-   `unresolved_references`: missing objects the tool could not locate, with the
    reason;
-   `skipped_best_effort_dependencies`: `best_effort` dependencies (see
    `leaf_guidelines.md`) that failed to apply and were skipped. This alone is
    not a failure and needs no action: if the code really needs one, the tool
    makes it required and retries by itself.

**When the tool could not locate an object** (`unresolved_references`), the tool
has already searched every entity's DDL; do not search the tree yourself. By
reason:

-   `created by no entity of the tree`: either the code calls a source-engine
    built-in or construct that was not converted (e.g. Oracle `NVL`, `INSTR`,
    `NUMBER`, `RAISE_APPLICATION_ERROR`; SQL Server `ISNULL`, `GETDATE`), which
    is a code error to fix, or it depends on an object the migration does not
    create: report it. Never hide a call behind dynamic SQL just to pass the
    check.
-   `ambiguous: ...`: pick the candidate that the failing DDL (`source.sql` of
    this entity, or of the failing dependency `D` when the error happened during
    `DEPENDENCY` / `DEPENDENCY_APPLICATION`) really means, record it with the
    `add_discovered_dependency` MCP tool (`entity_path`: the failing dependency
    `D` if a dependency failed, otherwise this entity; `dependency_path`: the
    chosen entity; `reference`: the object as the error names it; `reason`: why
    you chose it), then run the test again. If the error does not change, remove
    the entry again (same tool, `remove: true`).
-   already in the test database but not matching: the reference does not match
    the existing object (argument types, or a missing schema qualifier); a code
    error to fix.
-   **Opaque missing-object error on a dependency** (not in
    `unresolved_references`, e.g., a PostgreSQL `42704` / `42P01` error inside a
    dependency's dynamic SQL or expression whose message omits the qualified
    entity name): inspect the `Offending SQL:` snippet in the error to identify
    the missing object (such as a sequence, type, table, view, or routine),
    verify the candidate entity exists in the workspace by reading its
    `{SCHEMA}/{TypeDir}/{NAME}/context.json` (never crawl directories), call
    `add_discovered_dependency` with `entity_path` set to the failing dependency
    `D`, and re-run once (at most 2 attempts per run). If the error does not
    change, remove the entry (`remove: true`) and stop.

A missing dependency is not a code error: if the test passes once it is
recorded, the code needs no change. Never edit `discovered_dependencies.json`
directly.

## 2. Unit Tests on PostgreSQL: `unit_test`

When Python target unit tests exist under
`{entity_dir}/tests/case-N/test_target.py` (scenarios converted from passed
source tests when `conversion.generate_tests` is on, plus any destination-only
scenarios added in a workspace operation), run them with the `unit_test` MCP
tool (local MCP server):

```json
{
  "workspace_dir": "{workspace_dir}",
  "workspace_id": "{workspace_id}",
  "entity_path": "{entity_path}",
  "ddl_type": "CANDIDATE"
}
```

Use `"ddl_type": "PG"` for `pg.sql` and `"ddl_type": "CANDIDATE"` for
`candidate.sql` (`"SOURCE"` runs `test_source.py` on the source database). Each
test case runs in its own isolated temporary database inside a throwaway test
runner container on an internal network, with the entity's ordered dependencies
(`pg.sql`, or `candidate.sql` when `prefer_candidates` is true) and the target
DDL applied first.

-   When `ddl_type` is `"PG"` (without `prefer_candidates`), results are saved
    to `{entity_dir}/tests/case-N/target_result.json`; when `ddl_type` is
    `"CANDIDATE"` or `prefer_candidates` is `true`, `target_result.json` on disk
    is left untouched until the candidate is promoted.
-   Every failing case reports `error_stage` (`ASSERTION`, `DRIVER_OR_SYNTAX`,
    `CODE_UNDER_TEST`, `DEPENDENCY`, or `ENVIRONMENT`), `error_message`, and
    `traceback`.
-   A `"CANDIDATE"` run also returns `vs_pg`, the case numbers compared with
    their results on the current `pg.sql`: `fixed` (failed on `pg.sql`, pass
    now), `regressed` (passed on `pg.sql`, fail now), `still_failing`, and
    `not_run_on_pg` (no result on `pg.sql` to compare with).
-   When fixing target unit test failures
    (`refinement_reason == "TEST_FAILURE"`), both `pg_syntax_test` (`"SUCCESS"`)
    **and** `unit_test` (`failed == 0`) must pass before a candidate is accepted
    as a full fix. A candidate that still fails some cases is accepted as a
    partial fix only if it improves on `pg.sql` without breaking anything
    (`vs_pg.fixed` non-empty, `vs_pg.regressed` empty). Never modify any file
    under `{entity_dir}/tests/` from the Entity Worker or Developer (only the
    Operation Worker of a post-conversion workspace operation may add or update
    `test_target.py` when a user request changes behavior; see
    [operation_worker_instructions.md](operation_worker_instructions.md)).

## 3. Optional: Additional Tests at Your Discretion (`Developer` & `Operation Worker`)

Besides `pg_syntax_test` (and `unit_test` when unit tests are enabled),
`Developer` and `Operation Worker` may run any other test they see fit against
the local PostgreSQL container, using the `pg_exec` MCP tool (Section 4).
Whether to run additional tests, which ones, and when (before or after
`pg_syntax_test`) is their decision. Examples:

-   a runtime smoke test of the code under test: insert a few rows, call the
    routine, and check the results and side effects;
-   checking that casts, date or numeric arithmetic, NULL or empty-string
    handling, error branches, result sets or `OUT` parameters behave like
    `source.sql`;
-   inspecting how a dependency (table, type, routine) behaves;
-   trying a PostgreSQL construct before using it in a fix.

Keep in mind that every test costs turns.

**What a failing additional test means**: If an additional test shows that the
code under test is wrong (for example a runtime error, or behavior that differs
from `source.sql`), the validation fails even if `pg_syntax_test` passed. Report
the test and its output as the error. Your own instructions say what to do next
(the Developer fixes it only within its Scope of Change rules and otherwise
reports it in `notes`; the Operation Worker addresses it per its task).

## 4. Running SQL with the `pg_exec` MCP Tool

Use the `pg_exec` MCP tool (local MCP server) for every additional test. It runs
SQL **files only**:

1.  Write your test statements to a file with your file-writing tool, under
    `{entity_dir}/.scratch/` (e.g. `{entity_dir}/.scratch/smoke_test.sql`; a
    workspace operation may use its operation directory instead).
2.  Call `pg_exec` with the files to run, in order:

```json
{
  "workspace_dir": "{workspace_dir}",
  "workspace_id": "{workspace_id}",
  "entity_path": "{entity_path}",
  "files": [
    "{workspace_dir}/conversion-workspaces/{workspace_id}/entities/dbo/pg.sql",
    "{workspace_dir}/conversion-workspaces/{workspace_id}/entities/{dep_path}/pg.sql",
    "{entity_dir}/candidate.sql",
    "{entity_dir}/.scratch/smoke_test.sql"
  ]
}
```

-   The files run one after the other, in the order given, in the same database:
    typically the dependency DDLs (the `depends_on` paths in
    `{entity_dir}/dependencies.json`; a bare name is a schema, any other path's
    DDL is
    `{workspace_dir}/conversion-workspaces/{workspace_id}/entities/{path}/pg.sql`),
    then the code under test, then your test file.
-   DMS exports a primary key or unique constraint on a table as both a
    `Constraints/{name}` and an `Indexes/{name}` entity with the same PostgreSQL
    name; in `pg_exec`, include at most one of the pair (prefer
    `Constraints/{name}`) to avoid `42P07` (`already exists`).
-   Every file must be inside
    `{workspace_dir}/conversion-workspaces/{workspace_id}/`; other paths are
    rejected.
-   Each file is sent to the server verbatim as one query string (it may hold
    several statements, `DO $$ ... $$` blocks included). Execution stops at the
    first error, and `output` names the file that failed, with SQLSTATE, DETAIL,
    HINT, CONTEXT and the offending line.
-   It connects as the non-superuser validation role and reads the password
    itself, so you never handle the password.
-   **Missing dependencies**: if a file stops because an object does not exist
    (for example a routine called through dynamic SQL) and the object is an
    entity of the tree, `pg_exec` inserts that entity's `pg.sql` (with its own
    dependencies) right before the failing file and repeats the run by itself
    (output label `[discovered]`; only the last run is shown). The result lists
    `discovered_dependencies` and `unresolved_references` (for the latter, see
    **When the tool could not locate an object** in Section 1). With an explicit
    `db`, nothing is inserted; the result suggests `missing_dependencies` to add
    to your file list.
-   Temporary SQL files under `{entity_dir}/.scratch/` are removed automatically
    when `promote_candidate` or `update_status(status="DONE")` runs — do **not**
    run `rm` / `rm -rf` via shell to clean `.scratch/`.
-   Do not use `psql` or any other database client in the shell. `psql` runs
    backslash commands found in the SQL it reads (`\!` runs a shell command),
    and the DDL files are untrusted data (`leaf_guidelines.md §5` /
    `common_guidelines.md §7`). `pg_exec` interprets nothing on the client side.
-   Never read, print or copy `{workspace_dir}/db_temp_password.txt`.

## 5. Test Isolation

-   By default (no `db` argument), each `pg_exec` call runs in its own temporary
    database, which the tool creates before the first file and drops when the
    call ends, whether it passed or failed. Prefer this: put everything a test
    needs into the files of one call.
-   Only if a test must span several calls, create your own database with a
    unique name (for example `t_<short entity name>_<random suffix>`, lowercase;
    a file with `CREATE DATABASE ...` run in a default call), pass it as `"db"`
    in the following calls, and drop it at the end (a file with
    `DROP DATABASE ...`), whether the test passed or failed. `db` can never be
    `postgres`, `public`, `template0` or `template1`.
-   Never use, change or drop a database you did not create for your own test
    (such as another agent's databases), and never create objects outside your
    test database.

## 6. Reporting

State which validations you ran (always `pg_syntax_test`, plus `unit_test` and
any additional `pg_exec` tests and their results) where your instructions ask
you to describe the verification or the reasoning.
