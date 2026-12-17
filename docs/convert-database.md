# Convert Database (`convert-database`)

A skill of the `database-migration` plugin that validates, tests, and fixes
database schema and resident code (stored procedures, functions, triggers,
packages, views, materialized views, and non-code entities with conversion
errors or missing drafts) in a Google Cloud Database Migration Service (DMS)
Conversion Workspace.

It supports heterogeneous database conversions:

*   **Source:** Oracle (PL/SQL), Microsoft SQL Server (T-SQL)
*   **Destination:** Cloud SQL for PostgreSQL, AlloyDB

To create and seed a new DMS Conversion Workspace, use the
`initialize-database-conversion` skill first. To rename entities or columns or
change column data types, define mapping rules directly in DMS.

--------------------------------------------------------------------------------

## Features

*   **Compilation & Static Analysis:** Compiles each entity's DDL and runs
    `plpgsql_check` in isolated temporary PostgreSQL databases (including
    user-edited `USER_EDIT` DDLs and non-code entities with DMS conversion error
    markers or missing drafts).
*   **AI-Assisted Conversion & Repair:** Converts entities missing a DMS draft
    from source SQL, iteratively fixes compilation and behavioral failures, and
    commits accepted fixes back to DMS.
*   **Behavioral Unit Testing:** When `conversion.generate_tests` is enabled
    (default `true`), generates and runs Python unit tests against a local
    source database container and PostgreSQL inside isolated throwaway
    `dms-test-runner` containers, with a judge review to prevent overfitting.
*   **Post-Conversion Workspace Operations:** Applies user-requested PostgreSQL
    code changes across affected entities and their transitive dependents,
    re-validates them as a set, and commits approved changes to DMS.
*   **Database Creation SQL:** Generates dependency-ordered
    `source_creation.sql` automatically and `destination_creation.sql` on
    request (with optional `pre-backfill`/`post-backfill` stage filtering and
    `--reset`).
*   **Conversion Report & Dashboard:** Writes a self-contained
    `conversion_report.html` (executive summary, required actions, unit test
    metrics, complexity analysis, and Refactor tab) alongside
    `logs/migration_progress.md`.

--------------------------------------------------------------------------------

## Prerequisites

### Local Environment Setup

1.  **Google Cloud SDK (`gcloud`):** Ensure you have `gcloud` (version >=
    596.0.0) installed and authenticated.

    ```bash
    gcloud --version
    gcloud auth login
    gcloud config set project <your_project_id>
    ```

2.  **Python 3:** Ensure Python 3.10 or higher is installed.

3.  **Python Dependencies:** Install required libraries (`psycopg[binary]`
    includes `libpq`; source-database drivers live inside the `dms-test-runner`
    container image and are not needed on the host):

    ```bash
    pip install "psycopg[binary]" pyyaml jinja2
    ```

4.  **Container Engine (Docker or Podman):** Installed and running locally (on
    macOS/Windows, ensure Docker Desktop or `podman machine start` is running).
    On Apple Silicon Macs with SQL Server sources and
    `conversion.generate_tests` enabled, Rosetta x86_64 emulation must be
    enabled in the container VM.

When the skill starts, it verifies `python3`, the Python packages, and the
`gcloud` version, and offers to install or update missing items only after your
approval.

### Local MCP Server & Workspace

*   An active Google Cloud project with the **Database Migration Service**
    enabled and an existing Conversion Workspace.
*   The bundled local loop MCP server (`local`) is started automatically by the
    plugin.

--------------------------------------------------------------------------------

## Configuration

Settings are stored in `dms-conversion.yaml` (shared with
`initialize-database-conversion`) in the directory where you launch the CLI.
Before starting a run, the skill displays the full effective configuration and
asks you to approve or edit it.

Example configuration:

```yaml
workspace:
  workspace_id: <your_workspace_id>
  project_id: <your_gcp_project_id>
  location: <your_gcp_region> # e.g., us-central1

conversion:
  helper_model: inherit # or a harness-supported model/tier for helper sub-agents
  generate_tests: true # default: true
  interactive_approval: false # default: false; set true to approve each fix
  stalled_worker_timeout: 900 # seconds
  max_concurrent_entities: 8 # default: 8 with generate_tests, 5 without

test_containers:
  container_engine: docker # or podman (auto-detected if omitted)
  postgres:
    version: latest # or a PostgreSQL major version (e.g., 15, 16, 17)
```

> [!NOTE] The local container password is generated automatically and stored
> separately in `db_temp_password.txt` (owner-only permissions, never in
> `dms-conversion.yaml`). The PostgreSQL validation container binds only to
> `127.0.0.1` and validates DDLs as the non-superuser `dms_validator` role,
> while generated tests run inside isolated throwaway `dms-test-runner`
> containers. Because source database code is untrusted, keep your CLI's
> approval prompts active and do **not** allowlist `docker`, `podman`,
> `python3`, shells (`bash`, `sh`), or wildcard command permissions.

--------------------------------------------------------------------------------

## Usage

Trigger the skill by using `/database-migration:convert-database` or by asking:

*   "Convert and validate my DMS workspace `<workspace_id>` to PostgreSQL."
*   "Fix the failing stored procedures in my conversion workspace
    `<workspace_id>`."
*   "In my workspace `<workspace_id>`, make all payroll procedures raise an
    exception instead of returning -1 on error."
*   "Build the destination database creation SQL for `<workspace_id>`."

The skill handles verifying prerequisites, confirming configuration, starting
the local validation containers, running compilation/static analysis and
optional behavioral unit tests, committing accepted fixes to DMS, and writing
the final report to
`conversion-workspaces/<workspace_id>/conversion_report.html` (with a progress
dashboard in `conversion-workspaces/<workspace_id>/logs/migration_progress.md`).
