---
title: "Phase 2: Application Test Detection"
---

# Phase 2: Application Test Detection

## Goal

A worker decides which existing tests can serve as conformance tests.

## Method

1. Invoke the agent `dms-convert-app-test-detector` with
   `sqlserver_schema_file` or `oracle_schema_file`, and `guidelines_file`, and
   wait for its response.
2. Record the returned tests in `.scratch/tests.proposed.json`, as JSON
   `{tests: string[]}`.
3. List the tests with the repository's test runner, not by searching the
   source, to confirm that every name in the proposed list resolves.
4. On a failed check, return the unresolved names as `verdict_reason` to the
   same `dms-convert-app-test-detector` instance, and take another
   attempt.
5. On a passing check, move `.scratch/tests.proposed.json` to
   `.scratch/tests.json` and set `tests_file` to `".scratch/tests.json"`.

## Done

- Every name in the proposed list resolves to a test that exists.
- `tests_file` is set.

An empty list is a valid result. The repository may have no test that qualifies.

## Fail

- All 3 rounds of 10 attempts are spent without a list whose names all resolve.
