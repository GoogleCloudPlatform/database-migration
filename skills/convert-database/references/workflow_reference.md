# DB Conversion Skill — Workflow Reference

Companion reference for [SKILL.md](../SKILL.md): sub-agent directory, workflow
overview, model-role setup, database creation SQL generation, and outputs /
result definitions.

## Sub-Agent Instructions (Loaded as needed)

Each sub-agent reads its own instructions file on startup. Listed with TypeName,
Model Role and spawner:

-   **Initialization**:
    -   [Bootstrapper](bootstrapper_instructions.md)
        (`dms-resident-bootstrapper`, `helper`, you in Step 4) - workspace
        initialization, gcloud login and container checks, fetching the
        workspace data from DMS.
-   **Conversion Loop**:
    -   [Orchestrator](orchestrator_instructions.md) (run by you in Step 5, not
        a sub-agent) - dispatches Entity Workers in parallel, collects user
        approvals, and generates the final report.
    -   [Entity Worker](entity_worker_instructions.md)
        (`dms-resident-entity-worker`, `core`, you in Step 5) - validates and
        fixes one entity.
    -   [Converter](converter_instructions.md) (`dms-resident-converter`,
        `core`, entity worker) - converts `source.sql` once, without checks,
        into the `pg.sql` of an entity DMS has no draft of
        (`Starting DDL: NONE`).
    -   [Developer](developer_instructions.md) (`dms-resident-developer`,
        `core`, entity worker) - AI fix of failing DDL lines when compilation or
        PostgreSQL unit tests fail.
    -   [Developer Judge](developer_judge_instructions.md)
        (`dms-resident-developer-judge`, `core`, entity worker, with
        `conversion.generate_tests`) - reviews test-driven fixes for
        overfitting, test coupling and contract changes before commit.
    -   [Test Generation Orchestrator](test_generation_orchestrator_instructions.md)
        (`dms-resident-test-generation-orchestrator`, `helper`, entity worker,
        with `conversion.generate_tests`) - once `pg.sql` compiles, writes
        `test_plan.json` and source tests (`tests/case-N/test_source.py`) and
        runs them on the source engine via `unit_test`; for small entities
        (`convert_target: true`), also converts and runs them on PostgreSQL in
        the same session.
    -   [Test Converter](test_converter_instructions.md)
        (`dms-resident-test-converter`, `helper`, entity worker, with
        `conversion.generate_tests`) - converts passed source tests to
        PostgreSQL and runs them in a separate session for larger entities,
        follow-up tests, and signature adaptations.
-   **After Conversion**:
    -   [Workspace Operations](workspace_operations_instructions.md) (run by
        you, not a sub-agent) - user-requested code changes across entities.
    -   [Operation Worker](operation_worker_instructions.md)
        (`dms-resident-operation-worker`, `core`, you in a workspace operation,
        one per entity to change) - writes the change to `candidate.sql`,
        updates or adds its destination unit tests, and validates it.

## How the Workflow Works

The bootstrapper fetches each entity's `source.sql` and `pg.sql`. The
orchestrator then converts all code entities — plus any non-code entity (table,
constraint, index, UDT, sequence, synonym, schema) whose `pg.sql` contains a DMS
conversion error marker (`ERROR_TYPE(`, `ERROR_UNIMPLEMENTED(`,
`ERROR_UNSUPPORTED(`) or is missing / comment-only with a `source.sql` — in
dependency order: each `pg.sql` is compiled and checked in a temporary database;
a failing one gets an Entity Worker, whose Developer fixes it and commits the
fix to DMS (unless offline or rejected). Any queued entity without `pg.sql` (DMS
has no draft of it: never converted, excluded, or only a comment-only
placeholder) first gets a `pg.sql` converted once from `source.sql` by the
Converter (Starting DDL `NONE`, see
[converter_instructions.md](converter_instructions.md) and
[pg_conversion_rules.md](pg_conversion_rules.md)); it is then verified, fixed
and committed like a DMS draft, even if it passes unchanged. With
`conversion.generate_tests`, every queued entity whose `pg.sql` compiles also
gets behavioral tests (for non-code entities, `INSERT`/`SELECT`/DML checks
verifying the converted schema object), generated and run on the source database
container, converted to PostgreSQL (in the same helper session for small
entities, or a separate Test Converter for larger ones) and run against
`pg.sql`, and a Developer Judge reviews test-driven fixes. Results and reports
are written to `conversion-workspaces/{workspace_id}/` (see **Outputs &
Results** below); the full flow is in the files in `references/`.

## Setup & Configuration

Every sub-agent this skill spawns has a Model Role:

-   **`core`** (`Entity Worker`, `Converter`, `Developer`, `Developer Judge`,
    `Operation Worker` — the sub-agents that need a deep reasoning model):
    always `"inherit"` (uses your main session's model; no configuration key).
-   **`helper`** (`Bootstrapper`, `Test Generation Orchestrator`,
    `Test Converter` — helper sub-agents that do not require a deep reasoning
    model): `conversion.helper_model` in `{workspace_dir}/dms-conversion.yaml`
    (required; if missing or empty, Step 1 asks the user to provide it, or uses
    `"inherit"` automatically when the harness does not expose per-sub-agent
    model selection): `"inherit"` (use the main session's model) or any built-in
    tier/model value accepted by the harness's sub-agent spawn tool (e.g.,
    `"flash"`, `"pro"`, `"flash_lite"` on Antigravity; `"sonnet"`, `"haiku"`,
    `"opus"` or a `claude-*` model ID on Claude Code; a supported model ID on
    Codex CLI). On 2-layer harnesses where sub-agents cannot spawn nested
    children (e.g., Claude Code, or Codex CLI with `agents.max_depth = 1`),
    `conversion.helper_model` applies to the top-level helper (`Bootstrapper`)
    while `Entity Worker` executes its child roles inline.

Step 1 validates `conversion.helper_model` against your spawn tool on every run;
spawning agents pass it as is (no resolved copy is stored).

## Database Creation SQL

`scripts/build_creation_sql.py` writes one SQL file creating every workspace
entity in dependency order: schemas, user-defined types, other entities after
their dependencies, then primary keys, other constraints, indexes and triggers.
It is non-destructive (existing objects kept, code replaced), lists skipped
entities (no DDL on that side), and writes to the conversion workspace folder
next to `conversion_report.html`.

-   **Source** (`source_creation.sql`, SQL Server or Oracle, from `source.sql`):
    built by `scripts/initialize.py` at the end of the bootstrap that builds the
    workspace tree. It targets the local source container (Oracle Free, SQL
    Server Developer), so no Enterprise Edition features (e.g. Oracle schemas
    become schema-only accounts).
-   **Destination** (PostgreSQL, from `pg.sql` with the conversion's fixes):
    only when the user asks (e.g. "build the destination database creation
    SQL"). Run, with `{stage}` and `--reset` from the request:

    ```bash
    python3 {skill_dir}/scripts/build_creation_sql.py \
      --workspace_dir {workspace_dir} --workspace_id {workspace_id} \
      --side destination [--stage {stage}] [--reset]
    ```

    -   `--stage`: `all` (default); `pre-backfill` (all but triggers,
        constraints and indexes, yet with primary keys and their indexes);
        `post-backfill` or `pre-cdc` (same: only those triggers, constraints and
        indexes).
    -   `--reset` (default off): drop each entity first
        (`DROP ... IF EXISTS ... CASCADE`) to always apply the current DDL.
        Destructive (tables lose data): only when the user asks.

    Report the `path` from its JSON output, the entity count and the skipped
    entities. File name: `destination_creation.sql`, plus `_pre-backfill` or
    `_post-backfill` and `_reset` when used.

## Outputs & Results

When Step 5 completes, present **only** the `conversion_report.html` path and
the entity count per final result (do not include `logs/migration_progress.md`
or `entity_summary.md` paths in the final message to the user).

Final report:
`{workspace_dir}/conversion-workspaces/{workspace_id}/conversion_report.html` —
self-contained HTML report with executive summary, required action (the entities
that still need fixing, their test results and what is wrong with each, plus the
objects missing from the migration), post-conversion workspace operations
(Refactor tab), complexity analysis, and per-entity results with findings,
remediation recipes and source/PostgreSQL code.

Final entity results:

-   `OK_BASELINE` - the DDL to apply passed all checks as is; nothing changed.
-   `SUCCESS_REFINED` - the Developer's fix was saved as `pg.sql` and committed
    to DMS.
-   `IMPROVED_WITH_ISSUES` - (`conversion.generate_tests` only) a fix was
    committed, but some PostgreSQL unit tests still fail: a compilation fix
    whose test-driven fix failed or was rejected by the Developer Judge, a
    partial fix (it fixed some failing tests and broke none; the summary lists
    the rest), or a defective dependency the summary names.
-   `BLOCKED_MISSING_OBJECTS` - fails only because it references objects no
    workspace entity creates (e.g. tables missing from the migration); the
    report lists them and the entities they block.
-   `FAILED_COMMIT` - valid fix saved as `pg.sql`, but DMS did not take it and
    keeps the old DDL; retrying does not resend it.
-   `FAILED_USER_REJECTED` - the user rejected the fix; `pg.sql` was restored
    and DMS keeps the current DDL.
-   `FAILED_*` - needs attention (e.g., `FAILED_DEVELOPER_ERROR`,
    `FAILED_MAX_ATTEMPTS`, `FAILED_BROKEN_DEPENDENCIES`, `FAILED_STAGNATION`,
    `FAILED_WORKER_LOST`, `FAILED_ENV_ERROR`); the report gives the reason and
    guidance for each.
