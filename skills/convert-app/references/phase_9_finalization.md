---
title: "Phase 9: Finalization"
---

# Phase 9: Finalization

## Goal

Squash each conversion branch into one commit, save any updated PostgreSQL
schema, and report the conversion.

## Method

1.  Check out `sqlserver_git_branch` or `oracle_git_branch` and soft-reset it to
    `original_git_commit` so its changes stay staged. Record the staged changes
    as one commit without staging untracked files, allowing an empty commit, and
    set `sqlserver_git_commit` or `oracle_git_commit` to the new commit.
2.  Check out `postgresql_git_branch` and soft-reset it to
    `sqlserver_git_commit` or `oracle_git_commit` so its changes stay staged.
    Record the staged changes as one commit without staging untracked files,
    allowing an empty commit, and set `postgresql_git_commit` to the new commit.
3.  When `postgresql_schema_file` is set and the contents of
    `.scratch/postgresql_schema.sql` differ from
    `.scratch/postgresql_schema.original.sql`, ask the user for a path to save
    the updated PostgreSQL schema, and copy `.scratch/postgresql_schema.sql`
    there when given. Use a structured question tool.
4.  Report the conversion in the structure below, replacing each `...`:

        # Application Conversion Report

        ## Summary

        ...

        ## Changes

        ### Database Schema

        ...

        ### Application

        ...

        ### Test Suite

        ...

        ### Configuration

        ...

        ## Known Discrepancies

        ...

        ## Verification

        ### Scenario Coverage

        ...

        ### Live Execution

        ...

        ## Open Items

        ### Decisions

        ...

        ### Remaining Work

        ...

## Done

- `sqlserver_git_branch` or `oracle_git_branch` holds one commit on
  `original_git_branch`.
- `postgresql_git_branch` holds one commit on `sqlserver_git_branch` or
  `oracle_git_branch`, and is checked out.
- Any updated PostgreSQL schema has been saved when the user named a path.
- The conversion has been reported.

## Fail

This phase does not fail.
