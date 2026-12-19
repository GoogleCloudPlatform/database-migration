---
title: "Phase 1: Initialization"
---

# Phase 1: Initialization

## Goal

Confirm that the workspace can support the conversion, and gather the inputs the
later phases need.

## Method

1. Run every tool the conversion needs, and confirm each reports success. They
   are version control, the repository's build and test tooling, and a container
   engine.
2. Force-remove any worktree in `.scratch/`, recreate an empty `.scratch/`
   directory, prune stale worktree entries, and exclude `.scratch/` in the
   repository's shared `info/exclude` file without changing tracked files.
3. Confirm that the working tree is clean and that a named branch is checked
   out.
4. Set `original_git_branch` to the checked-out branch and `original_git_commit`
   to its current commit.
5. Ask the user which database engine is in use, SQL Server or Oracle. Use a
   structured question tool.
6. Ask the user for the path to the database schema on SQL Server or Oracle,
   matching the chosen engine, copy the file to `.scratch/sqlserver_schema.sql`
   or `.scratch/oracle_schema.sql`, and set `sqlserver_schema_file` to
   `".scratch/sqlserver_schema.sql"` or `oracle_schema_file` to
   `".scratch/oracle_schema.sql"`. Use a structured question tool. Leave the
   value empty when the user names no path.
7. Ask the user for the path to the database schema on PostgreSQL, copy the file
   to `.scratch/postgresql_schema.sql`,
   `.scratch/postgresql_schema.accepted.sql`, and
   `.scratch/postgresql_schema.original.sql`, and set `postgresql_schema_file`
   to `".scratch/postgresql_schema.sql"`. Use a structured question tool. Leave
   the value empty when the user names no path.
8. When `postgresql_schema_file` is set, ask the user whether the PostgreSQL
   schema must stay unchanged or may be edited as needed, and set
   `postgresql_schema_editable` to `false` or `true`. Use a structured question
   tool. Offer keeping it unchanged as the default.
9. Ask the user which branch will hold the generated tests, and set
   `sqlserver_git_branch` or `oracle_git_branch` to the answer, matching the
   chosen engine. Use a structured question tool. Offer
   `"database-migration-sqlserver"` or `"database-migration-oracle"`, matching
   the chosen engine, as the default.
10. Ask the user which branch will hold the converted applications, and set
    `postgresql_git_branch` to the answer. Use a structured question tool. Offer
    `"database-migration-postgresql"` as the default.
11. Confirm that neither conversion branch exists yet.
12. Ask the user for the path to guidelines for the conversion, copy the file to
    `.scratch/guidelines.md`, and set `guidelines_file` to
    `".scratch/guidelines.md"`. Use a structured question tool. Leave the value
    empty when the user names no path.
13. When `guidelines_file` is set, read `.scratch/guidelines.md`. Follow what it
    says about running the phases, and ignore the rest.
14. Build every application with the repository's build tool, to confirm they
    build.
15. List the tests with the repository's test runner, not by searching the
    source, to confirm the runner can list them.
16. Run the whole test suite with the repository's test runner, to confirm it
    passes. This is the baseline.
17. If building or running the tests created untracked files or directories,
    exclude their name patterns in the repository's shared `info/exclude` file
    and remove them so the working tree stays clean.
18. On a failed check, fail the workflow.

## Done

- Every tool is present and reports success.
- The working tree is clean and a named branch is checked out.
- The database engine is SQL Server or Oracle.
- Neither conversion branch exists.
- Every input value is set or is deliberately empty.
- Every application builds.
- The tests can be listed.
- The whole test suite passes.

## Fail

- A required tool is missing.
- The working tree is dirty, or no branch is checked out.
- The database engine is not SQL Server or Oracle.
- A conversion branch already exists. The user must delete it, or name another
  branch.
- An application does not build.
- The tests cannot be listed.
- The whole test suite does not pass.
