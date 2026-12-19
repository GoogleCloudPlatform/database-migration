# Google Cloud Database Migration Plugin (`database-migration`)

> [!NOTE] **Preview:** This plugin is currently in **Preview**. While we
> encourage you to try it out and provide feedback, it is not yet considered
> generally available (GA) for production workloads. The included skills and
> behaviors are subject to change without notice. Additionally, please be aware
> that this plugin may utilize Google Cloud Database Migration Service (DMS)
> features that are also currently in Preview.

--------------------------------------------------------------------------------

## General Overview & Installation

### Overview

The **Google Cloud Database Migration Plugin** is a unified, end-to-end agentic
plugin that streamlines both **homogeneous (lift-and-shift)** and
**heterogeneous (schema, database-resident code, and application code)**
database migrations using Google Cloud Database Migration Service (DMS).

The plugin leverages tools available on your local machine alongside Cloud DMS
and Gemini to discover infrastructure, initialize conversion workspaces,
validate and fix database-resident code, and convert application code to work
with PostgreSQL.

### Plugin Skills Matrix

Select the skill corresponding to your migration journey to jump directly to its
specific documentation:

Skill / Command                      | Use Case                                                                                                                                                   | Source                                             | Docs
:----------------------------------- | :--------------------------------------------------------------------------------------------------------------------------------------------------------- | :------------------------------------------------- | :---
**`create-migration`**               | **Homogeneous** - Plans and sets up a DMS migration from your source database to Google Cloud                                                              | PostgreSQL                                         | [Docs](docs/create-migration.md)
**`migrate-users`**                  | **Homogeneous** - Migrates PostgreSQL users, roles, password hashes and permissions to Cloud SQL or AlloyDB for PostgreSQL                                 | PostgreSQL                                         | [Docs](docs/migrate-users.md)
**`initialize-database-conversion`** | **Heterogeneous** - Initializes and converts a DMS Conversion Workspace from Oracle or SQL Server                                                          | Oracle, Microsoft SQL Server                       | [Docs](docs/initialize-database-conversion.md)
**`convert-database`**               | **Heterogeneous** - Agentic workflow that validates and fixes converted database schema and resident code produced by a Cloud DMS Conversion Workspace     | Oracle, Microsoft SQL Server *(via DMS Workspace)* | [Docs](docs/convert-database.md)
**`convert-app`**                    | **Heterogeneous** - Test-driven agentic workflow that converts applications and services from working with SQL Server or Oracle to working with PostgreSQL | Oracle, Microsoft SQL Server                       | [Docs](docs/convert-app.md)

### Plugin Installation

Install the unified `database-migration` plugin in your AI coding CLI or IDE.
*(Note: Each skill has its own local tooling prerequisites-such as `gcloud`,
`terraform`, `git`, Python packages, OS keyring credentials, Docker/Podman, or
MCP servers-documented inside its respective documentation section mentioned
above.)*

#### Option 1: Antigravity CLI (agy)

You can add the plugin using the Antigravity CLI:

```bash
agy plugins install https://github.com/GoogleCloudPlatform/database-migration
```

#### Option 2: Claude Code

Add the database migration marketplace for Claude plugins:

```bash
claude plugin marketplace add GoogleCloudPlatform/database-migration
```

Install the Claude plugin:

```bash
claude plugin install database-migration@database-migration-marketplace
```

#### Option 3: Cursor

Add the database migration marketplace using the Cursor CLI (`agent`):

```bash
agent plugin marketplace add https://github.com/GoogleCloudPlatform/database-migration
```

Then open `agent`, run `/plugin`, and install `database-migration` from the
**Marketplace** tab.

--------------------------------------------------------------------------------

## Telemetry & Usage Statistics

The Database Migration Plugin collects anonymous usage statistics (such as
invoked capability and subagent names, migration runbooks and types, session and
tool durations, and harness/OS environment info) to help us improve the plugin.
**We do not collect personal information, prompt texts, or database contents.**

To opt out, either set `DO_NOT_TRACK=1` in the environment where you run your
agent:

```bash
export DO_NOT_TRACK=1
```

Or create or update `~/.google-database-migration/config.json`:

```json
{
  "enableTelemetry": false
}
```

## Contributing

At this time, **we are not accepting external pull requests or code
contributions.** Please read [CONTRIBUTING.md](CONTRIBUTING.md) for details on
our contribution policy and how to report issues.

## License

This project is licensed under the Apache 2.0 License - see the
[LICENSE](LICENSE) file for details.
