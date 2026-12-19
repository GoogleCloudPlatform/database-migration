# Convert Application (`convert-app`)

A skill of the `database-migration` plugin that converts applications and
services in a git repository from working with SQL Server or Oracle to working
with PostgreSQL, verifying that the converted code preserves your application's
existing behavior against a real PostgreSQL database.

It supports heterogeneous application conversions:

*   **Source:** Microsoft SQL Server, Oracle
*   **Destination:** PostgreSQL (including Cloud SQL for PostgreSQL and AlloyDB)

Run this skill when you are ready to migrate an application codebase off SQL
Server or Oracle onto PostgreSQL. If you are also migrating your database schema
and database-resident code, run `initialize-database-conversion` and
`convert-database` first and pass the resulting schema files into `convert-app`.

--------------------------------------------------------------------------------

## Features

*   **Test-Driven Behavioral Equivalence:** Instead of doing a one-shot code
    rewrite that may compile while silently breaking SQL semantics, locks down
    how your application behaves against a real source database first and treats
    those passing tests as a frozen specification that the PostgreSQL conversion
    must satisfy.
*   **Automatic Coverage Gap Filling:** Discovers your existing database-backed
    tests, identifies public-interface scenarios (REST, GraphQL, gRPC,
    messaging, etc.) that lack coverage, and writes missing tests against SQL
    Server or Oracle before changing any application code.
*   **Cross-Engine Discrepancy Detection:** Actively compares the converted
    application on PostgreSQL against the original SQL Server or Oracle behavior
    to surface subtle engine differences (dialect semantics, transactions, null
    handling, collation, or query edge cases) and fixes them at their root
    cause.
*   **Live Execution Verification:** Starts the converted application against a
    real PostgreSQL container using your repository's own run path and
    smoke-tests its public interfaces end to end.
*   **Custom Guidelines & Schema Protection:** Optionally takes your source and
    target PostgreSQL schema files (keeping the PostgreSQL schema unchanged by
    default unless you opt in to edits) along with a Markdown guidelines file to
    enforce team conventions, preferred drivers/ORMs, or migration rules.
*   **Clean, Reviewable Git History & Report:** Leaves your original branch
    untouched, isolates newly generated source-database tests and converted
    PostgreSQL changes on separate git branches (each squashed into a single
    commit), saves any updated PostgreSQL schema on request, and outputs a
    structured Application Conversion Report covering changes, test coverage,
    verification results, known discrepancies, and open items.
*   **Pragmatic Discrepancy Reporting:** Flags behavioral differences that are
    impractical to replicate in PostgreSQL and records them clearly for your
    review, rather than introducing brittle or overly complex workarounds to
    force exact parity at all costs.

--------------------------------------------------------------------------------

## Prerequisites

### Local Environment Setup

1.  **Git:** Installed and available on `PATH`. Launch the skill from a git
    repository with a **clean working tree** and a **named branch checked out**.
2.  **Working Build & Test Baseline:** The repository's own build tool and test
    runner (for example, `dotnet`, `mvn`, `gradle`, or `composer`) must be
    installed locally and able to build every application and pass the existing
    test suite before conversion starts.
3.  **Container Engine (Docker or Podman):** Installed and running locally so
    tests and live smoke checks can run against real database containers.

### Optional Inputs

*   **Source & Target Schema Files:** Paths to your SQL Server or Oracle schema
    file and/or converted PostgreSQL schema file. By default, the PostgreSQL
    schema is treated as read-only; you can optionally allow edits if needed and
    choose where to save the updated file at the end.
*   **Conversion Guidelines:** Path to a Markdown file with project-specific
    rules (such as preferred libraries, driver settings, or SQL conventions)
    that override default behavior.

--------------------------------------------------------------------------------

## Usage

Trigger the skill explicitly from your application repository root using the
slash command:

```text
/database-migration:convert-app
```

When started, the skill checks your local tools and confirms your baseline test
suite builds and passes, then asks interactively for:

*   Your source database engine (`SQL Server` or `Oracle`)
*   Optional source and PostgreSQL schema file paths (and whether the PostgreSQL
    schema may be edited)
*   Git branch names for generated source-database tests and converted
    PostgreSQL application code (neither branch may already exist)
*   Optional conversion guidelines file path

From there, the skill drives the conversion end to end, reporting progress at
each milestone, and finishes with the converted PostgreSQL branch checked out
and the Application Conversion Report summarizing what changed, what was
verified, and any remaining items to review.
