# migrate-users

Extracts and migrates database users, role definitions, password hashes, role
hierarchies and permissions from a source PostgreSQL database to **Cloud SQL for
PostgreSQL** or **AlloyDB for PostgreSQL**.

It runs standalone, or continues a `create-migration` session: it reads the
shared `~/.google-database-migration/state.json` (session ID, engines, IaC mode,
discovered instances) and offers to chain into it.

## Capabilities & Feature Coverage

*   **Global Roles & Role Memberships**: Extracts role attributes, login
    privileges, superuser flags, connection limits, and group inheritance trees.
*   **Object-Level DCL Migration**: Captures and migrates permissions across 14
    database object categories:
    *   Databases, Schemas, Tables, Partitioned Tables, Views, Materialized
        Views, Sequences, Functions, Stored Procedures, Custom Types, Enums,
        Domains, Range Types, and Default ACLs (`ALTER DEFAULT PRIVILEGES`).
*   **Managed Platform Normalization**:
    *   Maps source superusers to managed destination administrator roles
        (`cloudsqlsuperuser` for Cloud SQL, `postgres` for AlloyDB).
*   **Credential Security & Password Handling**:
    *   Transfers portable `SCRAM-SHA-256` password hashes directly.
    *   Detects incompatible hashes (e.g. legacy MD5 on SCRAM-enforced targets)
        and generates actionable DBA Reset Manifests with copy-pasteable CLI
        commands (`gcloud sql users set-password`,
        `gcloud alloydb users set-password`).
    *   Enforces a zero-plaintext credential policy.
*   **Cloud IAM Database Authentication**:
    *   On request, converts designated source users to Cloud IAM database
        users, created through `gcloud` or Terraform rather than `CREATE ROLE`,
        and reapplies their grants.
    *   Supports CLI connections using ephemeral OAuth tokens (`PGPASSWORD`).
*   **Infrastructure as Code**: When you manage the destination with Terraform
    (local or remote state), also generates Terraform user and database-flag
    resources; otherwise uses `gcloud`.
*   **DMS Replication User Protection**:
    *   Discovers the destination replication user from DMS Destination
        Connection Profiles and guarantees it retains full administrative grants
        so CDC data replication is never blocked.
*   **Schema & Object Readiness Check**:
    *   Verifies that target database schemas, tables, and routines exist on the
        destination before applying object grants to prevent runtime
        relation-not-found errors.

## Operational Modes

### 1. Assessment & Planning (Dry-Run)

*   Scans source catalogs across all non-system databases to extract complete
    role hierarchies and object-level grants.
*   Prepares target-ready DCL statements by mapping administrative privileges
    and normalizing managed platform rules.
*   Generates standalone, reviewable DCL alignment scripts (`global_roles.sql`,
    `<dbname>_permissions.sql`) for inspection without modifying the destination
    database.

### 2. End-to-End Migration

*   Extracts source catalogs and handles destination role collisions (`SKIP` by
    default).
*   Runs pre-flight schema and object readiness checks against the target
    database catalog.
*   Presents generated scripts for interactive review and approval.
*   Executes DCL in ordered batches (Roles -> Schemas -> Relations/Routines ->
    Default ACLs) and outputs a post-migration parity summary report.

## Supported Connection Setups

The skill supports connecting to source and target databases through any of the
following client environments:

1.  **Direct CLI Client (`psql`)**:
    *   Connects directly using native CLI binaries.
    *   Enforces SSL encryption (`sslmode=require`).
2.  **Containerized Client (Docker)**:
    *   Uses an isolated container (e.g.
        `docker run --rm -i postgres:alpine psql ...`) when local database
        binaries are not installed on the host.
3.  **Remote Managed MCP Servers (`cloud-sql`, `alloydb`)**:
    *   Uses Google Cloud's remote Model Context Protocol (MCP) servers
        (`execute_sql`) authenticating via Google Application Default
        Credentials (ADC).
4.  **Local / Third-Party MCP Servers**:
    *   Supports custom or cloud provider MCP servers (e.g. AWS Postgres MCP
        server) configured in the agent's MCP settings.

## Prerequisites & Credentials

### 1. Remote MCP Authentication (ADC)

When using remote MCP tools (`cloud-sql`, `alloydb`), ensure Application Default
Credentials are configured:

```bash
gcloud auth application-default login
```

*Note: If using MCP tools, ensure the database MCP server (e.g. `cloud-sql` or a
custom MCP server) is registered in your agent's MCP configuration.*

### 2. CLI / Docker Non-Interactive Credentials

For `psql` or Docker, export the database credentials before you start your
agent. Set **one** of the following for each database:

*   Password authentication:

    ```bash
    export SRC_DB_PASSWORD="<source_password>"
    export DEST_DB_PASSWORD="<destination_password>"
    ```

*   Cloud IAM database authentication (Cloud SQL or AlloyDB destination):

    ```bash
    export DEST_DB_PASSWORD=$(gcloud auth print-access-token)
    ```

*   AWS RDS IAM database authentication (source):

    ```bash
    export SRC_DB_PASSWORD=$(aws rds generate-db-auth-token \
        --hostname <HOST> --port 5432 --username <IAM_USER>)
    ```

*   Azure Database for PostgreSQL access token (source):

    ```bash
    export SRC_DB_PASSWORD=$(az account get-access-token \
        --resource-type oss-rdbms --query accessToken -o tsv)
    ```

### 3. Required Database Flags (Optional / Platform-Specific)

*   **Cloud SQL Source (Password Hash Extraction)**: Set
    `cloudsql.pg_authid_select_role=auth_viewer` and
    `cloudsql.pg_shadow_select_role=auth_viewer`, and grant `auth_viewer` to the
    connecting user. Don't start the role name with `pg_`: names with that
    prefix are reserved in PostgreSQL 15+, so `CREATE ROLE pg_...` fails.
*   **Cloud IAM Database Authentication**: Set
    `cloudsql.iam_authentication = on` (Cloud SQL) or
    `alloydb.iam_authentication = on` (AlloyDB).

## Example Prompts

*   *"Migrate all users, roles, and object grants from my PostgreSQL database to
    my Cloud SQL instance."*
*   *"Assess and generate the DCL scripts for my PostgreSQL database permissions
    without applying them."*
*   *"Export my PostgreSQL database users and convert designated application
    users to Cloud IAM database authentication on AlloyDB."*
