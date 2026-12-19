---
title: "Phase 3: Application Scenario Detection"
---

# Phase 3: Application Scenario Detection

## Goal

A worker states the behaviors that the conversion must preserve.

## Method

1. Invoke the agent `dms-convert-app-scenario-detector` with
   `tests_file` and `guidelines_file`, and wait for its response.
2. Record the returned scenarios in `.scratch/scenarios.proposed.json`, as JSON
   `{scenarios: {interface: string, description: string, test?: string}[]}`.
3. Invoke the agent `dms-convert-app-scenario-detection-evaluator`
   with `tests_file`, `guidelines_file`, and
   `".scratch/scenarios.proposed.json"` as `proposed_scenarios_file`, and wait
   for its response.
4. On a `"rejected"` verdict, return the reason as `verdict_reason` to the same
   `dms-convert-app-scenario-detector` instance, and take another
   attempt.
5. On an `"accepted"` verdict, move `.scratch/scenarios.proposed.json` to
   `.scratch/scenarios.json` and set `scenarios_file` to
   `".scratch/scenarios.json"`.

## Done

- The evaluator accepted the proposal.
- `scenarios_file` is set.

## Fail

- All 3 rounds of 10 attempts are spent without an accepted scenario set.
