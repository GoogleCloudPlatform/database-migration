---
title: "Phase 8: Application Execution"
---

# Phase 8: Application Execution

## Goal

A worker runs every converted application on PostgreSQL through every start path
it can, smoke tests it, and leaves those paths pointing there.

## Method

1. At the start of each round, reset and clean the working tree to
   `postgresql_git_commit`, and copy `.scratch/postgresql_schema.accepted.sql`
   to `.scratch/postgresql_schema.sql` when `postgresql_schema_file` is set and
   to `.scratch/postgresql_schema.proposed.sql` when
   `postgresql_schema_editable` is `true`.
2. Invoke the agent `dms-convert-app-executor` with `tests_file`,
   `sqlserver_schema_file` or `oracle_schema_file`, `postgresql_schema_file`,
   `".scratch/postgresql_schema.proposed.sql"` as
   `proposed_postgresql_schema_file` when `postgresql_schema_editable` is
   `true`, and `guidelines_file`, and wait for its response.
3. On an `"unverified"` outcome, reset and clean the working tree to
   `postgresql_git_commit`, copy `.scratch/postgresql_schema.accepted.sql` to
   `.scratch/postgresql_schema.sql` when `postgresql_schema_file` is set, remove
   `.scratch/postgresql_schema.proposed.sql` when present, and end the phase.
4. When `postgresql_schema_file` is set, confirm that
   `.scratch/postgresql_schema.sql` matches
   `.scratch/postgresql_schema.accepted.sql`, and that
   `.scratch/postgresql_schema.proposed.sql` exists when
   `postgresql_schema_editable` is `true`. If not, copy
   `.scratch/postgresql_schema.accepted.sql` to
   `.scratch/postgresql_schema.sql`, and to
   `.scratch/postgresql_schema.proposed.sql` if missing when
   `postgresql_schema_editable` is `true`, and fail the check.
5. Run the whole test suite with the repository's test runner, to confirm it
   still passes on PostgreSQL.
6. On a failed check, return the reason as `verdict_reason` to the same
   `dms-convert-app-executor` instance, and take another attempt.
7. Stage every unignored change since `postgresql_git_commit`.
8. Invoke the agent `dms-convert-app-execution-evaluator` with
   `tests_file`, `sqlserver_schema_file` or `oracle_schema_file`,
   `postgresql_schema_file`, `".scratch/postgresql_schema.proposed.sql"` as
   `proposed_postgresql_schema_file` when `postgresql_schema_editable` is
   `true`, `guidelines_file`, and `postgresql_git_commit` as `base_commit`, and
   wait for its response.
9. On a `"rejected"` verdict, return the reason as `verdict_reason` to the same
   `dms-convert-app-executor` instance, and take another attempt.
10. On an `"accepted"` verdict, move `.scratch/postgresql_schema.proposed.sql`
    to `.scratch/postgresql_schema.sql` and copy
    `.scratch/postgresql_schema.sql` to
    `.scratch/postgresql_schema.accepted.sql` when `postgresql_schema_editable`
    is `true`, record the phase's work as one commit, allowing an empty commit,
    and set `postgresql_git_commit` to the new commit.

## Done

- The worker reported `"verified"` or `"partially_verified"`.
- The whole test suite passes on PostgreSQL.
- The evaluator accepted the change.
- The phase's work is recorded as one commit on `postgresql_git_branch`.

Alternatively, an `"unverified"` outcome is a valid result. The applications may
not be runnable in this environment.

## Fail

- All 3 rounds of 10 attempts are spent without an accepted execution.
