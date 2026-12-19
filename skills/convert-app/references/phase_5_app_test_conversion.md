---
title: "Phase 5: Application Test Conversion"
---

# Phase 5: Application Test Conversion

## Goal

A worker points the conformance tests at PostgreSQL.

## Method

1. Create and check out `postgresql_git_branch` from `sqlserver_git_commit` or
   `oracle_git_commit`, and set `postgresql_git_commit` to that commit. At the
   start of each round, reset and clean the working tree to
   `postgresql_git_commit`.
2. Invoke the agent `dms-convert-app-test-converter` with
   `tests_file` and `guidelines_file`, and wait for its response.
3. Build every application with the repository's build tool, to confirm the
   change builds. Do not run the test suite: the applications are not converted
   yet, so the conformance tests will fail.
4. On a failed check, return the reason as `verdict_reason` to the same
   `dms-convert-app-test-converter` instance, and take another
   attempt.
5. Stage every unignored change since `postgresql_git_commit`.
6. Invoke the agent `dms-convert-app-test-conversion-evaluator`
   with `tests_file`, `guidelines_file`, and `postgresql_git_commit` as
   `base_commit`, and wait for its response.
7. On a `"rejected"` verdict, return the reason as `verdict_reason` to the same
   `dms-convert-app-test-converter` instance, and take another
   attempt.
8. On an `"accepted"` verdict, record the phase's work as one commit, allowing
   an empty commit, and set `postgresql_git_commit` to the new commit.

## Done

- Every application builds.
- The evaluator accepted the change.
- The phase's work is recorded as one commit on `postgresql_git_branch`.

## Fail

- All 3 rounds of 10 attempts are spent without an accepted test conversion.
