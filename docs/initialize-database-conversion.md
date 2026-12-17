# Initialize Database Conversion (`initialize-database-conversion`)

A skill of the `database-migration` plugin that creates and initializes a Google
Cloud Data Migration Service (DMS) Conversion Workspace.

It supports heterogeneous database migrations:

*   **Source:** Oracle, Microsoft SQL Server
*   **Destination:** Cloud SQL for PostgreSQL, AlloyDB

For a 'lift-and-shift' that moves a database to Google Cloud on the same engine
(e.g., SQL Server to Cloud SQL for SQL Server), use the `create-migration` skill
instead.

--------------------------------------------------------------------------------

## Features

*   **Schema Extraction:** Connects to Oracle or SQL Server and extracts
    database metadata to local files.
*   **Automated Upload & Seeding:** Uploads extracted metadata to GCS and
    initializes the DMS Conversion Workspace.
*   **Configuration Management:** Uses a local YAML configuration file
    `dms-conversion.yaml` (shared with `convert-database`) to store and reuse
    settings.
*   **Customization Support:** Supports importing custom conversion rules.
*   **Conversion:** Optionally converts the workspace to the target dialect.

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

2.  **Python 3:** Ensure Python 3 is installed.

3.  **Python Dependencies:** Install required libraries:

    *   For initializing from SQLServer:

        ```bash
        pip install PyYAML keyring pymssql
        ```

    *   For initializing from Oracle:

        ```bash
        pip install PyYAML keyring oracledb
        ```

### Database Connectivity

The machine running these scripts must have network access to the source
database.

The database password **must be provided** in the OS keyring before the CLI is
launched.

For SQLServer: `python3 -m keyring set DMS SQLSERVERPASSWORD`

For Oracle: `python3 -m keyring set DMS ORACLEPASSWORD`

--------------------------------------------------------------------------------

## Configuration

Settings are stored in `dms-conversion.yaml` (shared with `convert-database`).

Example configuration:

```yaml
workspace:
  project_id: <your_gcp_project_id>
  location: <your_gcp_location> # e.g., us-central1
  workspace_id: <your_dms_workspace_id> # Populated automatically when created
  source_database: sqlserver # or oracle
  destination_database: postgresql # or alloydb

init:
  gcs_bucket: <your_gcs_bucket_name>
  customization_files: # Optional, e.g., rules.json
  vertex_location: "" # Global, US or Europe; if empty, the skill asks the user

source_sqlserver:
  host: <your_sqlserver_host>
  port: 1433
  username: <your_sqlserver_username>
  database: <your_sqlserver_database_name>

source_oracle:
  host: <your_oracle_host>
  port: 1521
  username: <your_oracle_username>
  service_name: <your_oracle_service_name>
```

> [!NOTE] Database passwords are **never** saved to the configuration file for
> security reasons. You need to set the appropriate password in the OS keyring
> before running the skill. It is highly recommended that the username used to
> access the database will only have READONLY access to the schema information.
> It **should not** have write access.

--------------------------------------------------------------------------------

## Usage

Trigger the skill by using `/database-migration:initialize-database-conversion`
or by asking:

*   "Help me migrate my SQL Server database to Cloud SQL for PostgreSQL."
*   "Migrate my Oracle database to AlloyDB."
*   "Start a database conversion for my Oracle database."
*   "Create a conversion workspace."

The skill will handle loading config, verifying (and, with your approval,
installing or updating) prerequisites, running extractors, creating resources,
and conversion.
