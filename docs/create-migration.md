# create-migration

Plans and sets up a migration with Cloud DMS: discovers your source database,
destination environment and connectivity path, then creates the GCP networking
and DMS resources for the migration.

**Prerequisites:** `gcloud` or `terraform` installed and authenticated to your
Google Cloud environment.

**Supported migration paths.** Assisted Configuration is available for:

1.  PostgreSQL to Cloud SQL for PostgreSQL
2.  PostgreSQL to AlloyDB for PostgreSQL

For other migration paths supported by Cloud DMS, the skill provides advisory
assistance to guide you through the process.

**Assisted Configuration** automatically discovers your source databases,
destination environments, and connectivity paths, helping orchestrate the
necessary GCP networking resources for your migration. It supports 3 modes of
infrastructure discovery:

1.  **Local Mode**: Reviews available Terraform files locally in your workspace
    to understand your existing infrastructure.
2.  **Remote Mode**: Reviews remote Terraform files and `.tfstate` to discover
    your environment.
3.  **Manual Mode**: Uses the `gcloud` CLI tool to manually explore your
    existing GCP infrastructure and resources.
