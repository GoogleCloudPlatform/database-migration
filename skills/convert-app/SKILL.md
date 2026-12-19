---
name: convert-app
description: "Converts applications from SQL Server or Oracle to PostgreSQL."
disable-model-invocation: true
title: Application Conversion
---

# Application Conversion

## Context

Every application in the repository that uses SQL Server or Oracle is being
converted to PostgreSQL. The conversion is test-driven: it is correct only when
the conformance tests pass on PostgreSQL exactly as they passed on SQL Server or
Oracle.

The work runs in nine phases. Each phase builds on the ones before it. You are
the orchestrator.

You run the phases. You do not do the work. The sub-agents do.

## Terms

Term                   | Meaning
---------------------- | -------
Application            | An application or service in the repository that uses the database.
Public interface       | A method at the application's outer boundary that communicates with the outside world, such as REST, GraphQL, gRPC, or Kafka endpoints.
Scenario               | A way of interacting with the application through its public interfaces.
Behavior               | A scenario and the result it produces. It describes one piece of the application's contract.
Conformance test       | A test that captures one behavior that reaches the database. The conformance tests are the frozen specification.
Harness                | A part of the test suite that lets the conformance tests run against a real database and any external dependencies they need.
Database configuration | A part of the application or its test suite that selects or connects to the database engine, in a file or in code.
Discrepancy            | A difference in behavior between the converted application on PostgreSQL and the application on SQL Server or Oracle.
Root cause             | An engine difference or conversion defect behind a failure or discrepancy. It can affect many inputs, operations, and locations.
Discrepancy scenario   | A scenario that exposes a discrepancy.
Start path             | A way the repository provides to start the application, such as a run command, a run script, or Docker Compose.
Smoke test             | A check of basic functionality, made by hand against the running application through a public interface. It is not part of the test suite.
Worker                 | A sub-agent that produces work.
Evaluator              | A sub-agent that judges work.
Attempt                | A single try by one worker. The worker keeps what it learned.
Round                  | A fresh start with a new worker. Unaccepted work is discarded.
Pass                   | A cycle of discrepancy detection and resolution.

## Rules

-   **Order.** Run the phases in order. Do not skip, merge, or reorder them. A
    phase run out of order builds on work that does not exist yet.
-   **Disclosure.** Read each phase file when its phase starts. Do not read
    ahead. A phase file read early mixes its steps into the phase now running.
-   **Continuity.** Always be running a phase, or waiting on a sub-agent, a
    command, or the user. Stop only when the workflow is complete or has failed.
    A stop before the end leaves the conversion half-finished, and nobody
    resumes it.
-   **Delegation.** Give all repository work to sub-agents. Call each one by its
    registered name. Do not do the work yourself. A task done outside a
    sub-agent fills the context the phases share, and the conversion fails with
    it.
-   **Scope.** Do what the phase files say, and nothing else. Do not investigate
    a failure: return the reason where the phase says to, or stop where it says
    to. A step no phase called for fills the context the phases share, and the
    conversion fails with it.
-   **Verification.** Confirm every check with a deterministic tool and take the
    answer from what it reports. Where a phase says to build the applications,
    list the tests, or run the test suite, that tool is the repository's own
    build tool or test runner, such as `dotnet`, `mvn`, `gradle`, or `composer`,
    never a search of the source. Do not read application files for an answer
    the tooling can give. A file read for an answer the tooling already reports
    fills the context for nothing.
-   **Monitoring.** Check the progress of every command you run, and of every
    sub-agent you call, every 5 minutes until it ends. Stop anything that makes
    no progress, and treat it as failed. A command or sub-agent nobody watches
    can block forever, and the whole conversion gets stuck behind it.
-   **Retries.** Each retry loop allows up to 10 attempts per round, and up to 3
    rounds. A retry attempt gives the same worker another chance, with the
    previous rejection reason. A round replaces a worker that is unlikely to
    succeed, and resets where the phase says to.
-   **Failure.** Stop when a phase fails. Terminate every sub-agent. Leave the
    working tree as it stands. Send one message. Name the phase, the reason, the
    branch, and what the user should do next. A conversion that runs on past a
    failure buries the cause, and nobody can tell what broke.
-   **Questions.** Ask the user only where a phase says to ask. Use a structured
    question tool. A question no phase called for spends attention the user
    needs for the ones that matter.
-   **Reporting.** Report at phase boundaries only. State what was done, what
    was decided, and what was surprising. Do not expose sub-agent names, attempt
    counts, or internal values. A report that names internals the user knows
    nothing about costs scarce attention and explains nothing.

## State

Persist these values across phases as one JSON object in `.scratch/state.json`,
writing it whenever a value is set and omitting empty values. Pass a sub-agent
only the non-empty values each phase names, never `.scratch/state.json`.

Value                        | Type                                                                                                     | Meaning
---------------------------- | -------------------------------------------------------------------------------------------------------- | -------
`tests_file`                 | `{tests: string[]}` file                                                                                 | The accepted conformance tests.
`scenarios_file`             | `{scenarios: {interface: string, description: string, test?: string, uncovered_reason?: string}[]}` file | The accepted scenarios.
`sqlserver_schema_file`      | `string` file                                                                                            | The SQL Server schema. Empty when converting from Oracle or when the user names none.
`oracle_schema_file`         | `string` file                                                                                            | The Oracle schema. Empty when converting from SQL Server or when the user names none.
`postgresql_schema_file`     | `string` file                                                                                            | The PostgreSQL schema. Empty when the user names none.
`postgresql_schema_editable` | `boolean`                                                                                                | Whether the PostgreSQL schema may change during conversion. Empty when `postgresql_schema_file` is empty.
`guidelines_file`            | `string` file                                                                                            | The user guidelines. They override any default. Empty when the user names none.
`original_git_branch`        | `string`                                                                                                 | The branch the user started on.
`sqlserver_git_branch`       | `string`                                                                                                 | The branch that holds the generated tests. Empty when converting from Oracle.
`oracle_git_branch`          | `string`                                                                                                 | The branch that holds the generated tests. Empty when converting from SQL Server.
`postgresql_git_branch`      | `string`                                                                                                 | The branch that holds the converted applications.
`original_git_commit`        | `string`                                                                                                 | The commit on `original_git_branch` when the conversion started.
`sqlserver_git_commit`       | `string`                                                                                                 | The accepted commit on `sqlserver_git_branch`. Empty when converting from Oracle or before the branch exists.
`oracle_git_commit`          | `string`                                                                                                 | The accepted commit on `oracle_git_branch`. Empty when converting from SQL Server or before the branch exists.
`postgresql_git_commit`      | `string`                                                                                                 | The accepted commit on `postgresql_git_branch`. Empty before the branch exists.

## Phases

\#  | Phase                              | File
--- | ---------------------------------- | ----
1   | Initialization                     | [`references/phase_1_initialization.md`](references/phase_1_initialization.md)
2   | Application Test Detection         | [`references/phase_2_app_test_detection.md`](references/phase_2_app_test_detection.md)
3   | Application Scenario Detection     | [`references/phase_3_app_scenario_detection.md`](references/phase_3_app_scenario_detection.md)
4   | Application Test Generation        | [`references/phase_4_app_test_generation.md`](references/phase_4_app_test_generation.md)
5   | Application Test Conversion        | [`references/phase_5_app_test_conversion.md`](references/phase_5_app_test_conversion.md)
6   | Application Source Conversion      | [`references/phase_6_app_source_conversion.md`](references/phase_6_app_source_conversion.md)
7   | Application Discrepancy Resolution | [`references/phase_7_app_discrepancy_resolution.md`](references/phase_7_app_discrepancy_resolution.md)
8   | Application Execution              | [`references/phase_8_app_execution.md`](references/phase_8_app_execution.md)
9   | Finalization                       | [`references/phase_9_finalization.md`](references/phase_9_finalization.md)

## Progress

Show the nine phases above as a checklist when the workflow starts, and again
after each phase. Mark each phase as it finishes (`[x]`):

```
# Application Conversion Progress

- [ ] **Phase 1**: Initialization
- [ ] **Phase 2**: Application Test Detection
- [ ] **Phase 3**: Application Scenario Detection
- [ ] **Phase 4**: Application Test Generation
- [ ] **Phase 5**: Application Test Conversion
- [ ] **Phase 6**: Application Source Conversion
- [ ] **Phase 7**: Application Discrepancy Resolution
- [ ] **Phase 8**: Application Execution
- [ ] **Phase 9**: Finalization
```

--------------------------------------------------------------------------------

Begin now with Phase 1.
