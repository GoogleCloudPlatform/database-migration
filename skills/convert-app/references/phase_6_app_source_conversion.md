---
title: "Phase 6: Application Source Conversion"
---

# Phase 6: Application Source Conversion

## Goal

A worker converts every application to PostgreSQL, until the conformance tests
pass again.

## Method

1. At the start of each round, reset and clean the working tree to
   `postgresql_git_commit`, and copy `.scratch/postgresql_schema.accepted.sql`
   to `.scratch/postgresql_schema.sql` when `postgresql_schema_file` is set and
   to `.scratch/postgresql_schema.proposed.sql` when
   `postgresql_schema_editable` is `true`.
2. Invoke the agent `dms-convert-app-source-converter` with
   `tests_file`, `sqlserver_schema_file` or `oracle_schema_file`,
   `postgresql_schema_file`, `".scratch/postgresql_schema.proposed.sql"` as
   `proposed_postgresql_schema_file` when `postgresql_schema_editable` is
   `true`, and `guidelines_file`, and wait for its response.
3. When `postgresql_schema_file` is set, confirm that
   `.scratch/postgresql_schema.sql` matches
   `.scratch/postgresql_schema.accepted.sql`, and that
   `.scratch/postgresql_schema.proposed.sql` exists when
   `postgresql_schema_editable` is `true`. If not, copy
   `.scratch/postgresql_schema.accepted.sql` to
   `.scratch/postgresql_schema.sql`, and to
   `.scratch/postgresql_schema.proposed.sql` if missing when
   `postgresql_schema_editable` is `true`, and fail the check.
4. Run the whole test suite with the repository's test runner, to confirm it
   passes on PostgreSQL.
5. On a failed check, return the reason as `verdict_reason` to the same
   `dms-convert-app-source-converter` instance, and take another
   attempt.
6. Stage every unignored change since `postgresql_git_commit`.
7. Invoke the agent `dms-convert-app-source-conversion-evaluator`
   with `tests_file`, `sqlserver_schema_file` or `oracle_schema_file`,
   `postgresql_schema_file`, `".scratch/postgresql_schema.proposed.sql"` as
   `proposed_postgresql_schema_file` when `postgresql_schema_editable` is
   `true`, `guidelines_file`, and `postgresql_git_commit` as `base_commit`, and
   wait for its response.
8. On a `"rejected"` verdict, return the reason as `verdict_reason` to the same
   `dms-convert-app-source-converter` instance, and take another
   attempt.
9. On an `"accepted"` verdict, move `.scratch/postgresql_schema.proposed.sql` to
   `.scratch/postgresql_schema.sql` and copy `.scratch/postgresql_schema.sql` to
   `.scratch/postgresql_schema.accepted.sql` when `postgresql_schema_editable`
   is `true`, record the phase's work as one commit, allowing an empty commit,
   and set `postgresql_git_commit` to the new commit.

## Done

- The whole test suite passes on PostgreSQL.
- The evaluator accepted the change.
- The phase's work is recorded as one commit on `postgresql_git_branch`.

## Fail

- All 3 rounds of 10 attempts are spent without an accepted source conversion.
