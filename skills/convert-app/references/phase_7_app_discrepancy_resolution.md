---
title: "Phase 7: Application Discrepancy Resolution"
---

# Phase 7: Application Discrepancy Resolution

## Goal

Workers capture discrepancies in conformance tests, and resolve them on
PostgreSQL.

## Method

1. Check out `sqlserver_git_branch` or `oracle_git_branch` as a worktree at
   `.scratch/sqlserver` or `.scratch/oracle`.
2. Run a retry loop for detection in this pass. At the start of each round,
   reset and clean `.scratch/sqlserver` or `.scratch/oracle` to
   `sqlserver_git_commit` or `oracle_git_commit` and the working tree to
   `postgresql_git_commit`, copy `.scratch/postgresql_schema.accepted.sql` to
   `.scratch/postgresql_schema.sql` when `postgresql_schema_file` is set, and
   remove `.scratch/discrepancy_failure.txt` when present.
3. Invoke the agent `dms-convert-app-discrepancy-detector` with
   `tests_file`, `scenarios_file`, `sqlserver_schema_file` or
   `oracle_schema_file`, `postgresql_schema_file`, `postgresql_schema_editable`,
   `guidelines_file`, and `".scratch/sqlserver"` as `sqlserver_dir` or
   `".scratch/oracle"` as `oracle_dir`, and wait for its response.
4. When `postgresql_schema_file` is set, confirm that
   `.scratch/postgresql_schema.sql` matches
   `.scratch/postgresql_schema.accepted.sql`. If not, copy
   `.scratch/postgresql_schema.accepted.sql` to
   `.scratch/postgresql_schema.sql`, return the reason as `verdict_reason` to
   the same `dms-convert-app-discrepancy-detector` instance, and
   take another attempt.
5. On an empty `discrepancy_scenarios` list, reset and clean
   `.scratch/sqlserver` or `.scratch/oracle` to `sqlserver_git_commit` or
   `oracle_git_commit` and the working tree to `postgresql_git_commit`, remove
   any `.scratch/*.proposed.*` files and `.scratch/discrepancy_failure.txt` when
   present, force-remove the `.scratch/sqlserver` or `.scratch/oracle` worktree,
   and end the phase.
6. Record the returned discrepancy scenarios in
   `.scratch/discrepancy_scenarios.proposed.json`, as JSON
   `{discrepancy_scenarios: {interface: string, description: string,
   test: string}[]}`.
7. Collect every `test` the returned discrepancy scenarios name, and confirm
   that none repeats or already appears in `.scratch/tests.json`. Record those
   and the tests already in `.scratch/tests.json`, sorted, in
   `.scratch/tests.proposed.json`, as JSON `{tests: string[]}`.
8. List the tests in both trees with the repository's test runner, not by
   searching the source, to confirm that every name in the proposed list
   resolves.
9. Run the whole test suite in `.scratch/sqlserver` or `.scratch/oracle` with
   the repository's test runner, to confirm it passes on SQL Server or Oracle
   with the new tests.
10. Run the whole test suite in the working tree with the repository's test
    runner without stopping on the first failure, saving the output and failure
    details to `.scratch/discrepancy_failure.txt`, to confirm that every
    returned test fails on PostgreSQL, and no other test fails.
11. On a failed check, return the reason as `verdict_reason` to the same
    `dms-convert-app-discrepancy-detector` instance, and take
    another attempt.
12. Stage every unignored change since `sqlserver_git_commit` or
    `oracle_git_commit` in `.scratch/sqlserver` or `.scratch/oracle`, and since
    `postgresql_git_commit` in the working tree.
13. Invoke the agent
    `dms-convert-app-discrepancy-detection-evaluator` with
    `tests_file`, `scenarios_file`, `sqlserver_schema_file` or
    `oracle_schema_file`, `postgresql_schema_file`,
    `postgresql_schema_editable`, `guidelines_file`, `".scratch/sqlserver"` as
    `sqlserver_dir` or `".scratch/oracle"` as `oracle_dir`,
    `".scratch/discrepancy_scenarios.proposed.json"` as
    `proposed_discrepancy_scenarios_file`, `".scratch/discrepancy_failure.txt"`
    as `discrepancy_failure_file`, `sqlserver_git_commit` as
    `sqlserver_base_commit` or `oracle_git_commit` as `oracle_base_commit`, and
    `postgresql_git_commit` as `postgresql_base_commit`, and wait for its
    response.
14. On a `"rejected"` verdict, return the reason as `verdict_reason` to the same
    `dms-convert-app-discrepancy-detector` instance, and take
    another attempt.
15. On an `"accepted"` verdict, move
    `.scratch/discrepancy_scenarios.proposed.json` to
    `.scratch/discrepancy_scenarios.json` and `.scratch/tests.proposed.json` to
    `.scratch/tests.json`, append the returned discrepancy scenarios to
    `.scratch/scenarios.json` replacing any uncovered entry with the same
    `interface` and `description`, record each tree's work as one commit on its
    branch, allowing an empty commit, and set `sqlserver_git_commit` or
    `oracle_git_commit` and `postgresql_git_commit` to the new commits.
16. Run a separate retry loop for resolution in this pass. At the start of each
    round, reset and clean `.scratch/sqlserver` or `.scratch/oracle` to
    `sqlserver_git_commit` or `oracle_git_commit` and the working tree to
    `postgresql_git_commit`, and copy `.scratch/postgresql_schema.accepted.sql`
    to `.scratch/postgresql_schema.sql` when `postgresql_schema_file` is set and
    to `.scratch/postgresql_schema.proposed.sql` when
    `postgresql_schema_editable` is `true`.
17. Invoke the agent `dms-convert-app-discrepancy-resolver` with
    `tests_file`, `sqlserver_schema_file` or `oracle_schema_file`,
    `postgresql_schema_file`, `".scratch/postgresql_schema.proposed.sql"` as
    `proposed_postgresql_schema_file` when `postgresql_schema_editable` is
    `true`, `guidelines_file`, `".scratch/sqlserver"` as `sqlserver_dir` or
    `".scratch/oracle"` as `oracle_dir`, `".scratch/discrepancy_scenarios.json"`
    as `discrepancy_scenarios_file`, and `".scratch/discrepancy_failure.txt"` as
    `discrepancy_failure_file`, and wait for its response.
18. Confirm that `.scratch/sqlserver` or `.scratch/oracle` is clean and at
    `sqlserver_git_commit` or `oracle_git_commit`. If not, reset and clean it to
    that commit and fail the check.
19. When `postgresql_schema_file` is set, confirm that
    `.scratch/postgresql_schema.sql` matches
    `.scratch/postgresql_schema.accepted.sql`, and that
    `.scratch/postgresql_schema.proposed.sql` exists when
    `postgresql_schema_editable` is `true`. If not, copy
    `.scratch/postgresql_schema.accepted.sql` to
    `.scratch/postgresql_schema.sql`, and to
    `.scratch/postgresql_schema.proposed.sql` if missing when
    `postgresql_schema_editable` is `true`, and fail the check.
20. Run the whole test suite in the working tree with the repository's test
    runner, to confirm it passes on PostgreSQL.
21. On a failed check, return the reason as `verdict_reason` to the same
    `dms-convert-app-discrepancy-resolver` instance, and take
    another attempt.
22. Stage every unignored change since `postgresql_git_commit` in the working
    tree.
23. Invoke the agent
    `dms-convert-app-discrepancy-resolution-evaluator` with
    `tests_file`, `sqlserver_schema_file` or `oracle_schema_file`,
    `postgresql_schema_file`, `".scratch/postgresql_schema.proposed.sql"` as
    `proposed_postgresql_schema_file` when `postgresql_schema_editable` is
    `true`, `guidelines_file`, `".scratch/sqlserver"` as `sqlserver_dir` or
    `".scratch/oracle"` as `oracle_dir`, `".scratch/discrepancy_scenarios.json"`
    as `discrepancy_scenarios_file`, `".scratch/discrepancy_failure.txt"` as
    `discrepancy_failure_file`, and `postgresql_git_commit` as `base_commit`,
    and wait for its response.
24. On a `"rejected"` verdict, return the reason as `verdict_reason` to the same
    `dms-convert-app-discrepancy-resolver` instance, and take
    another attempt.
25. On an `"accepted"` verdict, move `.scratch/postgresql_schema.proposed.sql`
    to `.scratch/postgresql_schema.sql` and copy
    `.scratch/postgresql_schema.sql` to
    `.scratch/postgresql_schema.accepted.sql` when `postgresql_schema_editable`
    is `true`, remove `.scratch/discrepancy_scenarios.json` and
    `.scratch/discrepancy_failure.txt`, record the resolution in the working
    tree as one commit, allowing an empty commit, set `postgresql_git_commit` to
    the new commit, and start the next pass from step 2 when fewer than 10
    passes have completed.
26. Force-remove the `.scratch/sqlserver` or `.scratch/oracle` worktree.

## Done

- No discrepancy remains, or 10 passes have completed.
- The evaluators accepted every pass's changes, and they are committed on their
  branches.
- The whole test suite passes on PostgreSQL.
- The `.scratch/sqlserver` or `.scratch/oracle` worktree is removed.

Finding no discrepancy on the first pass is a valid result. The converted
applications may already preserve every behavior.

## Fail

- In any pass, detection spends all 3 rounds of 10 attempts without an empty
  `discrepancy_scenarios` list or an accepted set of tests.
- In any pass, resolution spends all 3 rounds of 10 attempts without an accepted
  resolution.
