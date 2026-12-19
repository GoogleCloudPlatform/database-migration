---
title: "Phase 4: Application Test Generation"
---

# Phase 4: Application Test Generation

## Goal

A worker writes a conformance test for every scenario that has none.

## Method

1. Create and check out `sqlserver_git_branch` or `oracle_git_branch` from
   `original_git_commit`, and set `sqlserver_git_commit` or `oracle_git_commit`
   to that commit. At the start of each round, reset and clean the working tree
   to `sqlserver_git_commit` or `oracle_git_commit`.
2. Invoke the agent `dms-convert-app-test-generator` with
   `tests_file`, `scenarios_file`, `sqlserver_schema_file` or
   `oracle_schema_file`, and `guidelines_file`, and wait for its response.
3. Record the returned scenarios in `.scratch/scenarios.proposed.json`, as JSON
   `{scenarios: {interface: string, description: string, test?: string,
   uncovered_reason?: string}[]}`.
4. Collect every `test` the returned scenarios name. Record those and the tests
   already in `.scratch/tests.json`, sorted and without repeats, in
   `.scratch/tests.proposed.json`, as JSON `{tests: string[]}`.
5. List the tests with the repository's test runner, not by searching the
   source, to confirm that every name in the proposed list resolves.
6. Run the whole test suite with the repository's test runner, to confirm it
   passes on SQL Server or Oracle with the new tests.
7. On a failed check, return the reason as `verdict_reason` to the same
   `dms-convert-app-test-generator` instance, and take another
   attempt.
8. Stage every unignored change since `sqlserver_git_commit` or
   `oracle_git_commit`.
9. Invoke the agent `dms-convert-app-test-generation-evaluator`
   with `tests_file`, `scenarios_file`, `sqlserver_schema_file` or
   `oracle_schema_file`, `guidelines_file`, `".scratch/scenarios.proposed.json"`
   as `proposed_scenarios_file`, and `sqlserver_git_commit` or
   `oracle_git_commit` as `base_commit`, and wait for its response.
10. On a `"rejected"` verdict, return the reason as `verdict_reason` to the same
    `dms-convert-app-test-generator` instance, and take another
    attempt.
11. On an `"accepted"` verdict, move `.scratch/tests.proposed.json` to
    `.scratch/tests.json` and `.scratch/scenarios.proposed.json` to
    `.scratch/scenarios.json`, record the phase's work as one commit, allowing
    an empty commit, and set `sqlserver_git_commit` or `oracle_git_commit` to
    the new commit.

## Done

- Every name in the proposed list resolves to a test that exists.
- The whole test suite passes on SQL Server or Oracle.
- The evaluator accepted the change.
- The phase's work is recorded as one commit on `sqlserver_git_branch` or
  `oracle_git_branch`.

An empty change is a valid result. Every scenario may already name a test.

## Fail

- All 3 rounds of 10 attempts are spent without an accepted set of generated
  tests.
