#!/usr/bin/env python3
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Standard stdio JSON-RPC 2.0 MCP Server wrapping state_manager.py (Simplified)."""

import concurrent.futures
import json
import os
import re
import subprocess
import sys
import threading
import time
from typing import Any
from cache_manager import CacheManager
from cache_manager import COMMIT_DDL_KIND
from cache_manager import CONVERTED_FLAG
import commit_ddl
import dependency_discovery
import pool_manager
import state_manager
import unit_test_code
import validate_entities

SKILL_DIR = os.path.abspath(os.path.dirname(os.path.dirname(__file__)))

_STRING = {"type": "string"}


def _tool(
    name: str, description: str, properties=None, required=()
) -> dict[str, Any]:
  """A tool schema; every tool also takes workspace_dir and workspace_id."""
  return {
      "name": name,
      "description": description,
      "inputSchema": {
          "type": "object",
          "properties": {
              "workspace_dir": _STRING,
              "workspace_id": _STRING,
              **(properties or {}),
          },
          "required": ["workspace_dir", "workspace_id", *required],
      },
  }


TOOLS = [
    _tool(
        "dispatch",
        "Orchestrator: one call per wake-up. Retires the workers whose entity"
        " is DONE or awaiting (or decided) approval (and, with exited_workers,"
        " those whose run ended unfinished: their entity is reset once or"
        " failed), evicts"
        " stalled workers, then claims ready entities for the free slots"
        " (max_concurrent_entities) and marks them RUNNING. Without"
        " conversion.generate_tests, a ready entity whose pg.sql passes"
        " compilation + plpgsql_check completes as OK_BASELINE without a"
        " worker, so a call can take about a minute. Returns status (running,"
        " done, awaiting_approval with approvals, stuck, ERROR with message),"
        " retire_workers {worker_id: entity_path} (finished: already out of the"
        " pool; stop them when convenient), evict_workers {worker_id:"
        " entity_path} (stuck, may still be running: stop them now),"
        " next_entities [{entity_path, entity_id, entity_type,"
        " broken_dependencies, approval_decision?}] (spawn one worker each),"
        " active_count, max_concurrent_entities, and call_again (time budget"
        " used: call again right after spawning).",
        {
            "exited_workers": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "IDs of workers whose run the runtime reported ended "
                    "(only when a returned result ends the child's run, not "
                    "when children stay idle after messaging)."
                ),
            },
        },
    ),
    _tool(
        "update_status",
        "Set an entity's status: TEST_GENERATION, REFINING or VERIFYING "
        "while working, INIT to defer until a discovered dependency finishes "
        "(cleans candidate.sql while keeping discovered_dependencies.json and "
        "tests/), or DONE with a result when finished. Logs the "
        "transition and refreshes the dashboard. DONE also deletes the "
        "entity's candidate.sql and approval files, and keeps a fix promoted "
        "during the conversion unless approval was required and not given "
        "(then pg.sql is restored).",
        {
            "entity_path": _STRING,
            "status": {
                "type": "string",
                "description": (
                    "TEST_GENERATION, REFINING, VERIFYING, INIT (defer), or"
                    " DONE."
                ),
            },
            "result": {
                "type": "string",
                "description": (
                    "With DONE: OK_BASELINE, SUCCESS_REFINED, "
                    "IMPROVED_WITH_ISSUES (generate_tests only), "
                    "BLOCKED_MISSING_OBJECTS (the DDL cannot compile or run"
                    " only because it references objects that no entity of"
                    " the workspace creates; pass missing_objects), "
                    "FAILED_COMMIT, FAILED_USER_REJECTED or another "
                    "FAILED_* (e.g. FAILED_MAX_ATTEMPTS, "
                    "FAILED_BROKEN_DEPENDENCIES, FAILED_ENV_ERROR)."
                ),
            },
            "missing_objects": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "With BLOCKED_MISSING_OBJECTS: the names of the missing "
                    "objects as the DDL references them (e.g. dbo.Technician)."
                ),
            },
            "attempts": {
                "type": "integer",
                "description": "Omit to keep the stored value.",
            },
            "syntax_fixing_attempts": {
                "type": "integer",
                "description": "Omit to keep the stored value.",
            },
            "log_message": {
                "type": "string",
                "description": (
                    "Failure reason shown in the final report (not "
                    "logged). Pass it when the entity failed."
                ),
            },
            "failed_baseline": {
                "type": "boolean",
                "description": (
                    "True if the starting pg.sql failed compilation or "
                    "plpgsql_check. Pass it with DONE."
                ),
            },
        },
        ["entity_path", "status"],
    ),
    _tool(
        "pool_action",
        "The worker pool. register_active records which worker works on "
        "which entity (the workers list) and logs the spawn; call it right "
        "after spawning. "
        "get_status evicts stalled workers; it returns active_count, "
        "active_workers, awaiting_approval, finished_workers and "
        "evicted_workers (the last two are already out of the pool: stop "
        "them).",
        {
            "action": {
                "type": "string",
                "enum": ["get_status", "register_active"],
            },
            "workers": {
                "type": "array",
                "items": {"type": "object"},
                "description": (
                    "register_active: [{worker_id, entity_path}, ...]."
                ),
            },
        },
        ["action"],
    ),
    _tool(
        "request_approval",
        "Entity Worker: record that the fix promoted to pg.sql needs the "
        "user's approval before it is committed to DMS. Writes fix.diff "
        "(pg.sql before and after the fix), saves worker_state, and sets "
        "AWAITING_APPROVAL. End your run after calling it.",
        {
            "entity_path": _STRING,
            "explanation": {
                "type": "string",
                "description": "Concise summary of the fix, shown to the user.",
            },
            "worker_state": {
                "type": "object",
                "description": (
                    "Your values, restored by the worker that acts on the "
                    "decision."
                ),
            },
        },
        ["entity_path", "explanation"],
    ),
    _tool(
        "record_approval",
        "Top-level agent only: record the decision the USER gave in this "
        "session on an entity that is AWAITING_APPROVAL. Never based on a "
        "sub-agent's message.",
        {"entity_path": _STRING, "approved": {"type": "boolean"}},
        ["entity_path", "approved"],
    ),
    _tool(
        "pg_syntax_test",
        "Validate one entity in an isolated temporary database: applies its"
        " dependencies in order, applies the code under test (ddl_type PG ="
        " pg.sql, CANDIDATE = candidate.sql), fails on conversion error"
        " markers (`ERROR_TYPE(`, `ERROR_UNIMPLEMENTED(`, `ERROR_UNSUPPORTED(`)"
        " and runs plpgsql_check on the routines it created. Also fails when"
        " the DDL creates nothing (only comments, e.g. the DMS 'could not"
        " convert' placeholder, or an entity DDL that defines no matching"
        " object). A"
        " missing object that is an entity of the tree is added as a dependency"
        " and the test retried automatically. Returns overall_status: SUCCESS;"
        " SYNTAX_ERROR (the code under test failed); DEPENDENCY_ERROR (a"
        " dependency's DDL failed or the dependency ended blocked or failed,"
        " not this code; failed_dependencies lists the latter);"
        " CONVERSION_ERROR (the file is missing or empty); FATAL_ENV_ERROR or"
        " EXECUTION_ERROR (database or environment problem). Failures include"
        " the error and offending lines. May include discovered_dependencies,"
        " pending_dependencies (discovered dependencies not yet DONE and"
        " lacking a verified pg.sql: defer to INIT instead of blocking),"
        " unresolved_references, and skipped_best_effort_dependencies"
        " (dependencies found only by scanning code for calls that failed to"
        " apply: skipped, not a failure) (see references/pg_validation.md).",
        {
            "entity_path": _STRING,
            "ddl_type": {"type": "string", "enum": ["PG", "CANDIDATE"]},
            "prefer_candidates": {
                "type": "boolean",
                "description": (
                    "Workspace operations: apply dependencies from their "
                    "candidate.sql if they have one (default false)."
                ),
            },
        },
        ["entity_path", "ddl_type"],
    ),
    _tool(
        "unit_test",
        "Run an entity's Python unit tests in an isolated test runner container"
        " (one temporary database per case). ddl_type SOURCE runs"
        " tests/case-N/test_source.py against source.sql on the source engine,"
        " writes source_result.json (with test_hash), and returns"
        " convert_target (plus convert_target_reason when false) indicating"
        " whether a small entity can convert and run its PostgreSQL tests in"
        " the same session; PG and CANDIDATE run tests/case-N/test_target.py"
        " (for cases where source passed and test_source.py has not changed"
        " since it passed (a SOURCE re-run does not refresh this once"
        " test_target.py exists), plus destination-only cases with no source"
        " test; changed"
        " source cases are reported in stale_source_cases) on PostgreSQL"
        " against pg.sql or candidate.sql (PG without prefer_candidates writes"
        " target_result.json; prefer_candidates runs without modifying files in"
        " tests/;"
        " the first PostgreSQL result of a case is kept as"
        " target_baseline.json). Returns {passed, failed, cases: [{n, status:"
        " PASSED|FAILED, error_stage, error_message, duration_ms,"
        " traceback?}]}. error_stage: ASSERTION (an assertion of the test"
        " failed); CODE_UNDER_TEST (the code under test failed to apply, or"
        " raised an error at run time: a defect of the DDL, not of the test);"
        " DRIVER_OR_SYNTAX (the test itself failed: wrong call, driver error,"
        " or timeout); DEPENDENCY (a dependency's DDL failed to apply);"
        " ENVIRONMENT"
        " (the test could not run). A missing object reached at run time that"
        " is an entity of the tree is added and the case re-run"
        " (discovered_dependencies, unresolved_references); on PG and"
        " CANDIDATE runs, one still converting (no verified pg.sql yet) is"
        " reported in pending_dependencies instead (defer to INIT). A"
        " dependency found only by scanning code for calls that fails to apply"
        " is skipped (skipped_best_effort_dependencies), not a failure. A"
        " CANDIDATE"
        " run also returns vs_pg: {fixed, regressed, still_failing,"
        " not_run_on_pg}, its cases compared with their results on the"
        " current pg.sql.",
        {
            "entity_path": _STRING,
            "ddl_type": {
                "type": "string",
                "enum": ["SOURCE", "PG", "CANDIDATE"],
            },
            "test_cases": {
                "type": "array",
                "items": {"type": "integer", "minimum": 0},
                "description": "Case numbers N to force re-run.",
            },
            "prefer_candidates": {
                "type": "boolean",
                "description": (
                    "PG/CANDIDATE only: use dependencies' candidate.sql if"
                    " present."
                ),
            },
        },
        ["entity_path", "ddl_type"],
    ),
    _tool(
        "validate_entities",
        "Workspace operations: validate many entities in one call with compact"
        " output (no DDL text). For each entity, in dependency order: the code"
        " under test is candidate.sql if present, else pg.sql;"
        " pg_syntax_test runs with prefer_candidates, and unit_test too when"
        " the entity has tests/case-N/test_target.py (nothing is saved in"
        " tests/). A failing entity is re-checked on its baseline pg.sql"
        " without candidates and labeled pre_existing when every failure also"
        " occurs there. persist_results (after promotion): test pg.sql without"
        " candidates and save unit test results, no baseline comparison."
        " Returns {passed, failed, pre_existing, entities: [{entity_path,"
        " ddl_type, status: passed|failed|pre_existing, compile: {status,"
        " error?}, tests?: {passed, failed, failures?: [{n, error_stage,"
        " error}], stale_source_cases?}, baseline?, discovered_dependencies?,"
        " unresolved_references?}]}.",
        {
            "entity_paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Entity paths to validate.",
            },
            "persist_results": {
                "type": "boolean",
                "description": (
                    "After promotion: test pg.sql without candidates and save"
                    " unit test results (default false)."
                ),
            },
        },
        ["entity_paths"],
    ),
    _tool(
        "pg_exec",
        "Run SQL files in order, verbatim, for optional tests (see "
        "references/pg_validation.md). Files must be inside the conversion"
        " workspace tree; relative paths resolve against workspace_dir. "
        "Stops at the first error. Without db, runs in a temporary "
        "database, and a missing object that is an entity of the tree is "
        "inserted and the run repeated. With db, runs in your own existing"
        " database (never postgres, public, template0 or template1), and "
        "such entities are only suggested. Returns status (SUCCESS, "
        "SQL_ERROR, ERROR), exit_code, output, and "
        "discovered_dependencies, missing_dependencies and "
        "unresolved_references when they apply.",
        {
            "files": {
                "type": "array",
                "items": {"type": "string"},
                "description": "SQL file paths, run in this order.",
            },
            "db": {
                "type": "string",
                "description": (
                    "Existing database to run in (default: a temporary one)."
                ),
            },
            "entity_path": {
                "type": "string",
                "description": "Entity the test is for (logging).",
            },
        },
        ["files"],
    ),
    _tool(
        "add_discovered_dependency",
        "Record (or with remove, delete) that entity_path depends on "
        "dependency_path, both entity paths such as dbo/Procedures/sp_a. "
        "The only way to change discovered_dependencies.json.",
        {
            "entity_path": _STRING,
            "dependency_path": _STRING,
            "reference": {
                "type": "string",
                "description": (
                    "The object as the error names it (required unless remove)."
                ),
            },
            "reason": {
                "type": "string",
                "description": "How you found it (required unless remove).",
            },
            "remove": {"type": "boolean"},
        },
        ["entity_path", "dependency_path"],
    ),
    _tool(
        "reset_after_restart",
        "When resuming from cache: sends entities that are neither INIT "
        "nor DONE back to INIT and drops their workers, except those "
        "awaiting or acting on the user's approval, and deletes other "
        "candidate.sql files. Returns reset_count, reset_failed_count and "
        "candidates_removed.",
        {
            "reset_failed": {
                "type": "boolean",
                "description": (
                    "Also retry DONE entities with a retriable FAILED_* "
                    "result (default false)."
                ),
            },
        },
    ),
    _tool(
        "log",
        "Append a line to the conversion log.",
        {
            "category": {
                "type": "string",
                "description": (
                    "Session, Entity Work, Entity Logic, Entity Action or "
                    "Workspace Operation."
                ),
            },
            "message": _STRING,
            "entity_path": {
                "type": "string",
                "description": "Entity the line is about, if any.",
            },
        },
        ["category", "message"],
    ),
    _tool(
        "clear_candidates",
        "Workspace operations only: delete every candidate.sql in the "
        "tree. Call it when an operation starts and whenever it ends. "
        "Returns candidates_removed.",
    ),
    _tool(
        "promote_candidate",
        "The only way to update pg.sql: writes candidate.sql to it (adding"
        " the agent marker if missing), sets applyDdlKind to AI (the kind "
        "fixes are committed to DMS with), and deletes candidate.sql. Refused"
        " with validation_required: true unless the current candidate.sql has"
        " passed pg_syntax_test (including plpgsql_check), or"
        " skip_validation_reason is provided for a documented escape-hatch case"
        " (which records the bypass in context.json, entity_summary.md, the"
        " log, and the HTML report). During a conversion the previous pg.sql"
        " is kept until the entity is done, so a fix the user rejects is"
        " reverted. Returns"
        " pg_ddl_path, previous_apply_ddl_kind and marker_added (plus"
        " unvalidated_promotion and validation_bypass_reason when the escape"
        " hatch was used).",
        {
            "entity_path": _STRING,
            "skip_validation_reason": {
                "type": "string",
                "description": (
                    "Workspace operations only: escape hatch for documented"
                    " special cases where pg_syntax_test cannot pass (schema"
                    " entity with routine referencing tables, FK to a table"
                    " outside dependencies, or pre-existing compilation failure"
                    " verified with pg_exec). Never use during standard entity"
                    " conversion or to bypass genuine syntax or plpgsql_check"
                    " errors."
                ),
            },
        },
        ["entity_path"],
    ),
    _tool(
        "save_converted_ddl",
        "Converter only, for an entity DMS has no draft of (no pg.sql): saves"
        " the conversion written to candidate.sql as the entity's pg.sql"
        " without any check (adding the agent marker), records in context.json"
        " the draft name and type (keeping any draftEntityName already in"
        " context.json; the type is the kind its CREATE statement creates),"
        " applyDdlKind AI and convertedFromSource,"
        " rebuilds the name index and deletes candidate.sql. The Entity Worker"
        " then verifies pg.sql like a DMS draft and commits it when the entity"
        " is finished. Returns pg_ddl_path, draft_entity_name,"
        " draft_entity_type and apply_ddl_kind (plus warning when no CREATE"
        " statement of the entity's kind was found, the CREATE name differs"
        " from the existing draftEntityName, or the draftEntityType changed).",
        {"entity_path": _STRING},
        ["entity_path"],
    ),
    _tool(
        "commit_ddl",
        "Commits one or more entities' accepted pg.sql DDLs to DMS via `gcloud"
        " database-migration conversion-workspaces set-draft-entity-ddl`"
        " (--ddl-file, --ddl-kind=ai). Reads project and location from"
        " dms-conversion.yaml (or optional arguments) and"
        " draftEntityName/draftEntityType from each entity's context.json;"
        " never reads pg.sql into agent context and never retries on failure."
        " Returns {status, committed, failed, results: [{entity_path, status,"
        " error?}]} (status is SUCCESS when all committed, PARTIAL when some"
        " failed, FAILED when all failed).",
        {
            "entity_paths": {
                "type": "array",
                "items": _STRING,
                "description": (
                    "Entity paths to commit (e.g. ['dbo/Procedures/sp_a'])."
                ),
            },
            "project": {
                "type": "string",
                "description": (
                    "Optional fallback GCP project ID used only when"
                    " workspace.project_id is unset in dms-conversion.yaml."
                ),
            },
            "location": {
                "type": "string",
                "description": (
                    "Optional fallback GCP region/location used only when"
                    " workspace.location is unset in dms-conversion.yaml."
                ),
            },
        },
        ["entity_paths"],
    ),
]
_TOOLS_BY_NAME = {t["name"]: t for t in TOOLS}


# Debug log: private to the user (0600 in a 0700 directory) instead of a
# world-readable fixed path in /tmp. Only request metadata is logged unless
# DMS_MCP_DEBUG=1 is set, since tool arguments can contain workspace content.
_DEBUG_LOG_DIR = os.path.join(os.path.expanduser("~"), ".cache", "dms-convert")
_DEBUG_LOG_PATH = os.path.join(_DEBUG_LOG_DIR, "mcp_local_server.log")
_VERBOSE_DEBUG = os.environ.get("DMS_MCP_DEBUG") == "1"


def _log(message: str):
  try:
    os.makedirs(_DEBUG_LOG_DIR, mode=0o700, exist_ok=True)
    fd = os.open(_DEBUG_LOG_PATH, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as f:
      f.write(message + "\n")
  except Exception:  # pylint: disable=broad-exception-caught
    pass


# --- Concurrency -------------------------------------------------------------
# Tool calls are handled on a thread pool so that cheap calls (log,
# update_status, pool_action, ...) never wait behind a long-running
# pg_syntax_test of another entity. Tools that read/modify the shared state
# files (state_manager.json, worker_pool.json) are serialized by _STATE_LOCK,
# since those files have no locking of their own (conversion_log.txt appends
# take a file lock). pg_syntax_test does not touch those files from this
# process and runs outside the lock.
_TOOL_POOL_SIZE = 16

_STDOUT_LOCK = threading.Lock()
_STATE_LOCK = threading.RLock()
# How often a long unit_test call records its entity's progress.
_HEARTBEAT_SECONDS = 60
_DISPATCH_LOCK = threading.Lock()
_TOOL_POOL = concurrent.futures.ThreadPoolExecutor(
    max_workers=_TOOL_POOL_SIZE, thread_name_prefix="mcp-tool"
)


_SERVER_INFO = {"name": "local", "version": "1.0.0"}


def _write_response(resp: dict[str, Any]):
  """Writes one JSON-RPC message; the lock keeps concurrent responses whole."""
  with _STDOUT_LOCK:
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()


def _handle_pg_syntax_test(
    wdir: str,
    wid: str,
    entity_path: str,
    ddl_type: str,
    prefer_candidates: bool = False,
) -> dict[str, Any]:
  """Runs pg_syntax_validation.py in a subprocess and returns its result."""
  return _run_marked_script(
      "pg_syntax_validation.py",
      wdir,
      wid,
      "--entity_path",
      entity_path,
      "--ddl_type",
      ddl_type,
      *(["--prefer_candidates"] if prefer_candidates else []),
  )


def _handle_unit_test(
    wdir: str,
    wid: str,
    entity_path: str,
    ddl_type: str,
    test_cases: list[Any] | None,
    prefer_candidates: bool = False,
) -> dict[str, Any]:
  """Runs unit_test_code.py in a subprocess and returns its result."""
  extra = ["--ddl_type", ddl_type]
  if prefer_candidates:
    extra.append("--prefer_candidates")
  if test_cases is not None:
    if not test_cases:
      return {
          "status": "ERROR",
          "message": "test_cases must not be empty",
      }
    if not all(
        isinstance(n, int) and not isinstance(n, bool) and n >= 0
        for n in test_cases
    ):
      return {
          "status": "ERROR",
          "message": "test_cases must be a list of non-negative integers",
      }
    extra += ["--test_cases", ",".join(str(n) for n in test_cases)]
  cm = CacheManager(wdir, wid, create=False)
  stop = threading.Event()

  def heartbeat():
    # No progress is recorded during the call: touch the entity so the stall
    # check (pool_manager._evict_stalled_workers) keeps the waiting worker.
    while not stop.wait(_HEARTBEAT_SECONDS):
      try:
        with _STATE_LOCK:
          state_manager.touch_entity(cm, entity_path)
      except Exception as e:  # pylint: disable=broad-exception-caught
        _log(f"unit_test heartbeat for {entity_path} failed: {e}")

  beat = threading.Thread(target=heartbeat, daemon=True)
  beat.start()
  try:
    return _run_marked_script(
        "unit_test_code.py",
        wdir,
        wid,
        "--entity_path",
        entity_path,
        *extra,
        timeout=unit_test_code.run_timeout_seconds(
            len(test_cases)
            if test_cases
            else unit_test_code.case_count(cm.entity_dir_path(entity_path))
        ),
    )
  finally:
    stop.set()
    beat.join()


def _script_cmd(script: str, wdir: str, wid: str, *args: str) -> list[str]:
  """The argv that runs one of the skill's scripts for a workspace."""
  return [
      sys.executable,
      os.path.join(SKILL_DIR, "scripts", script),
      "--workspace_dir",
      wdir,
      "--workspace_id",
      wid,
      *args,
  ]


def _run_marked_script(
    script: str, wdir: str, wid: str, *args: str, timeout: int = 300
) -> dict[str, Any]:
  """Runs a script and parses the JSON between its trailing result markers."""
  try:
    proc = subprocess.run(
        _script_cmd(script, wdir, wid, *args),
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
  except subprocess.TimeoutExpired as e:
    partial = (
        e.stdout.decode(errors="replace")
        if isinstance(e.stdout, bytes)
        else e.stdout
    )
    msg = (
        f"{(partial or '').strip()}\n{script} timed out after {timeout}s"
    ).strip()
    return {
        "status": "ERROR",
        "overall_status": "FATAL_ENV_ERROR",
        "error": msg,
        "message": msg,
    }
  head, end_sep, _ = proc.stdout.rpartition("\n---END_TEST_RESULTS_JSON---")
  _, start_sep, payload = (
      head.rpartition("---TEST_RESULTS_JSON---\n") if end_sep else ("", "", "")
  )
  if not end_sep or not start_sep:
    error = proc.stdout + (f"\nSTDERR: {proc.stderr}" if proc.stderr else "")
    return {
        "status": "ERROR",
        "overall_status": "FATAL_ENV_ERROR",
        "error": error,
        "message": error,
    }
  try:
    return json.loads(payload)
  except json.JSONDecodeError as e:
    msg = f"Could not parse {script} output: {e}"
    return {
        "status": "ERROR",
        "overall_status": "FATAL_ENV_ERROR",
        "error": msg,
        "message": msg,
    }


_PG_EXEC_TIMEOUT_SECONDS = 180
_PG_EXEC_MAX_OUTPUT = 20000
_PG_EXEC_ERROR_RE = re.compile(r"^ERROR \[SQLSTATE (\S+)\] in (.+?): ", re.M)


def _cap_output(text: str, limit: int = _PG_EXEC_MAX_OUTPUT) -> str:
  """Keeps the head and tail of an over-long output (errors are at the end)."""
  if len(text) <= limit:
    return text
  half = limit // 2
  return (
      f"{text[:half]}\n... ({len(text) - limit} characters not shown) ...\n"
      f"{text[-half:]}"
  )


def _handle_pg_exec(
    cm: CacheManager,
    files,
    db: str | None = None,
    entity_path: str | None = None,
) -> dict[str, Any]:
  """Runs pg_exec.py in a subprocess and returns its result.

  SQL comes only from files (never the command line); pg_exec.py checks that
  they are inside the conversion workspace tree and that `db` is not reserved.

  Args:
    cm: CacheManager for the conversion workspace.
    files: Non-empty sequence of SQL file paths to execute.
    db: Optional target database name.
    entity_path: Optional entity path for dependency discovery and logging.

  Returns:
    Result dictionary containing `status`, `exit_code`, `output`, and optional
    dependency-discovery metadata.
  """

  def error(message: str) -> dict[str, Any]:
    return {"status": "ERROR", "exit_code": 2, "output": message}

  if not files or not all(f.strip() for f in files):
    return error("files must be a non-empty list of SQL file paths.")
  if db is not None and not isinstance(db, str):
    return error("db must be a string.")
  cmd = _script_cmd("pg_exec.py", cm.workspace_dir, cm.workspace_id)
  if db:
    cmd += ["--db", db]
  for path in files:
    cmd += ["--file", os.path.join(cm.workspace_dir, path)]  # abs paths stay

  try:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
        timeout=_PG_EXEC_TIMEOUT_SECONDS,
    )
    code = proc.returncode
    output = (proc.stdout + proc.stderr).strip()
  except subprocess.TimeoutExpired as e:
    code = 2
    partial = (
        e.stdout.decode(errors="replace")
        if isinstance(e.stdout, bytes)
        else e.stdout
    )
    output = (
        f"{(partial or '').strip()}\nERROR: pg_exec timed out after"
        f" {_PG_EXEC_TIMEOUT_SECONDS}s"
    ).strip()
  status = {0: "SUCCESS", 1: "SQL_ERROR"}.get(code, "ERROR")

  # Discovery details (missing dependencies) come as a JSON block at the end.
  discovery = {}
  head, end_sep, tail = output.rpartition("\n---END_DISCOVERY_JSON---")
  if end_sep:
    before, start_sep, raw_json = head.rpartition("---DISCOVERY_JSON---\n")
    if start_sep:
      output = (
          before.rstrip() + (f"\n{tail.lstrip()}" if tail.strip() else "")
      ).strip()
      try:
        discovery = json.loads(raw_json)
      except json.JSONDecodeError as e:
        output = (
            f"{output}\n(Could not parse pg_exec.py discovery details: {e})"
        ).strip()

  summary = (
      f"pg_exec ({len(files)} file(s), db {db or 'temporary'}) -> {status}"
  )
  match = _PG_EXEC_ERROR_RE.search(output)
  if status == "SQL_ERROR" and match:
    summary += f" {match.group(1)} in {os.path.basename(match.group(2))}"
  for d in discovery.get("discovered_dependencies", []):
    summary += f"; discovered {d['entity_path']}"
  try:
    with _STATE_LOCK:
      cm.append_log_entry(
          "Entity Action" if entity_path else "Session",
          summary,
          entity_path=entity_path,
      )
  except Exception:  # pylint: disable=broad-exception-caught
    pass  # Logging must never fail the tool.

  return {
      "status": status,
      "exit_code": code,
      "output": _cap_output(output),
      **discovery,
  }


# --- Dispatch-time baseline pre-screen ----------------------------------------
# Before an entity is handed to the orchestrator for a worker, its pg.sql is
# checked here (the same pg_syntax_test PG an Entity Worker runs first). An
# entity that passes is completed as OK_BASELINE without spawning a worker
# (state_manager.complete_baseline_ok), and the next ready entity is checked.
# Only entities that fail the check are returned for dispatch; their worker
# re-runs the check itself. The check runs when the entity's dependencies are
# DONE, so it uses their final pg.sql. To keep a single tool call short, the
# loop stops after _PRESCREEN_BUDGET_SECONDS and dispatch returns `call_again`.
_PRESCREEN_BUDGET_SECONDS = 45


def _is_entity(res) -> bool:
  return isinstance(res, dict) and bool(res.get("entity_path"))


def _sync_locks(cm: CacheManager) -> None:
  try:
    pool_manager.sync_locks(cm.get_pool_file_path(), cm.get_state_file_path())
  except Exception as e:  # pylint: disable=broad-exception-caught
    _log(f"Failed to sync locks: {e}")


def _claim_next(targs: dict[str, Any]):
  """Claims the next ready entity (state_manager.get_next_entity)."""
  wdir, wid = targs["workspace_dir"], targs["workspace_id"]
  cm = CacheManager(wdir, wid, create=False)
  with _STATE_LOCK:
    _sync_locks(cm)
    return state_manager.get_next_entity(wdir, wid)


def _prescreen_dispatch(
    targs: dict[str, Any],
    candidate,
    started: float,
    prescreened: list[bool] | None = None,
    deferred: set[str] | None = None,
):
  """Runs the pre-screen above from `candidate` (a _claim_next result).

  `deferred` collects the entities deferred to INIT during the whole dispatch
  call (shared across its free slots), so one is never re-checked in a loop.

  Args:
    targs: Tool arguments containing `workspace_dir` and `workspace_id`.
    candidate: Initial `_claim_next` result to inspect.
    started: Unix timestamp when the dispatch call began.
    prescreened: Optional list appended to when a pre-screen check runs.
    deferred: Optional set of entity paths already deferred in this dispatch.

  Returns:
    The first entity that needs a worker, a non-entity _claim_next result, or
    {"status": "continue", "baseline_passed": n} when the time budget ran out.
  """
  wdir, wid = targs["workspace_dir"], targs["workspace_id"]
  passed = 0
  if deferred is None:
    deferred = set()
  if _is_entity(candidate) and state_manager.generate_tests_enabled(wdir):
    # Test generation needs a worker for every entity: no pre-screen.
    return candidate
  while _is_entity(candidate):
    if candidate.get("approval_decision"):
      return candidate  # The worker acts on the decision; nothing to check.
    entity_path = candidate["entity_path"]
    if entity_path in deferred:
      # Claimed again right after its deferral: never re-check it in a loop;
      # its worker defers it again (counted) or proceeds.
      return candidate
    cm = CacheManager(wdir, wid, create=False)
    if not os.path.isfile(
        os.path.join(cm.entity_dir_path(entity_path), "pg.sql")
    ):
      # No DMS draft: the worker's Converter writes pg.sql first; nothing to
      # check yet.
      return candidate
    if cm.get_context(entity_path).get(CONVERTED_FLAG):
      # pg.sql is a conversion of source.sql DMS has not received yet: a
      # worker must verify and commit it even if it compiles.
      return candidate
    if prescreened is not None:
      prescreened.append(True)
    try:
      check = _handle_pg_syntax_test(wdir, wid, entity_path, "PG")
    except Exception as e:  # pylint: disable=broad-except
      _log(f"Baseline pre-screen failed for {entity_path}: {e}")
      return candidate
    if check.get("overall_status") != "SUCCESS":
      pending = check.get("pending_dependencies") or []
      if pending:
        with _STATE_LOCK:
          state_manager.update_status(
              wdir,
              wid,
              entity_path,
              status="INIT",
              log_message=(
                  "Waiting for discovered dependencies: " + ", ".join(pending)
              ),
          )
        deferred.add(entity_path)
        if time.time() - started > _PRESCREEN_BUDGET_SECONDS:
          return {"status": "continue", "baseline_passed": passed}
        candidate = _claim_next(targs)
        continue
      return candidate  # Needs a worker (it re-runs the check itself).
    with _STATE_LOCK:
      state_manager.complete_baseline_ok(wdir, wid, entity_path)
    passed += 1
    if time.time() - started > _PRESCREEN_BUDGET_SECONDS:
      return {"status": "continue", "baseline_passed": passed}
    candidate = _claim_next(targs)
  return candidate


def _active_slot_count(
    wdir: str, wid: str, pool: dict[str, Any], exclude: set[str] | None = None
) -> int:
  """Counts occupied slots across registered workers and unclaimed RUNNING entities."""
  pool_entities = set((pool.get("active_workers") or {}).values())
  running = state_manager.in_progress_entities(wdir, wid)
  occupied = (pool_entities | running) - (exclude or set())
  return max(pool.get("active_count", 0), len(occupied))


def _handle_dispatch(targs: dict[str, Any]) -> dict[str, Any]:
  """The orchestrator's dispatch: retire, evict, then claim for free slots."""
  wdir, wid = targs["workspace_dir"], targs["workspace_id"]
  cm = CacheManager(wdir, wid, create=False)
  with _DISPATCH_LOCK:
    with _STATE_LOCK:
      retire = state_manager.retire_finished_workers(
          wdir, wid, targs.get("exited_workers") or ()
      )
      pool = pool_manager.get_status(
          cm.get_pool_file_path(), cm.get_state_file_path()
      )
      active = _active_slot_count(wdir, wid, pool)
    retire.update(pool.get("finished_workers") or {})
    evict = dict(pool.get("evicted_workers") or {})
    limit = state_manager.max_concurrent_entities(wdir)
    started = time.time()
    entities, outcome, call_again = [], None, False
    prescreened: list[bool] = []
    deferred: set[str] = set()
    while active + len(entities) < limit:
      res = _prescreen_dispatch(
          targs,
          _claim_next(targs),
          started,
          prescreened=prescreened,
          deferred=deferred,
      )
      if _is_entity(res):
        entities.append(res)
        continue
      if isinstance(res, dict) and res.get("status") == "continue":
        call_again = True
      else:
        outcome = res
      break
    if prescreened:
      # Re-check workers that finished while pre-screen ran outside _STATE_LOCK.
      with _STATE_LOCK:
        retire.update(state_manager.retire_finished_workers(wdir, wid))
        pool = pool_manager.get_status(
            cm.get_pool_file_path(), cm.get_state_file_path()
        )
        retire.update(pool.get("finished_workers") or {})
        evict.update(pool.get("evicted_workers") or {})
        claimed_paths = {e["entity_path"] for e in entities}
        active = _active_slot_count(wdir, wid, pool, exclude=claimed_paths)
  out = {
      "status": "running",
      "retire_workers": retire,
      "evict_workers": evict,
      "next_entities": entities,
      "active_count": active,
      "max_concurrent_entities": limit,
      "call_again": call_again,
  }
  if isinstance(outcome, dict) and not entities:
    status = outcome.get("status")
    if status in ("done", "awaiting_approval", "stuck", "ERROR"):
      out["status"] = status
      out.update(
          {k: outcome[k] for k in ("approvals", "message") if k in outcome}
      )
  return out


def _argument_error(tname: str, targs: dict[str, Any]) -> str | None:
  """Checks tool arguments against the tool's schema (clients may not).

  Checks required arguments, `enum` values, scalar types and arrays.

  Args:
    tname: Name of the MCP tool being invoked.
    targs: Argument dictionary supplied by the caller.

  Returns:
    None if the arguments are valid, else the error message.
  """
  tool = _TOOLS_BY_NAME.get(tname)
  if not tool:
    return f"Unknown tool: {tname}"
  schema = tool["inputSchema"]
  missing = [k for k in schema["required"] if targs.get(k) in (None, "")]
  if missing:
    return f"Missing required parameter(s) for tool '{tname}': " + ", ".join(
        missing
    )
  for key, prop in schema["properties"].items():
    value = targs.get(key)
    if value is None:
      continue
    if "enum" in prop and value not in prop["enum"]:
      return f"Invalid {key} {value!r}: use one of " + ", ".join(prop["enum"])
    ptype = prop.get("type")
    if ptype == "boolean" and not isinstance(value, bool):
      return f"{key} must be true or false, not {value!r}"
    if ptype == "string" and not isinstance(value, str):
      return f"{key} must be a string, not {value!r}"
    if ptype == "integer" and (
        not isinstance(value, int) or isinstance(value, bool)
    ):
      return f"{key} must be an integer, not {value!r}"
    if ptype == "object" and not isinstance(value, dict):
      return f"{key} must be an object, not {value!r}"
    if ptype == "array":
      item_type = (prop.get("items") or {}).get("type")
      if not isinstance(value, list):
        suffix = " of strings" if item_type == "string" else ""
        return f"{key} must be a list{suffix}"
      if item_type == "string" and not all(isinstance(v, str) for v in value):
        return f"{key} must be a list of strings"
      if item_type == "integer" and not all(
          isinstance(v, int) and not isinstance(v, bool) for v in value
      ):
        return f"{key} must be a list of integers"
      if item_type == "object" and not all(isinstance(v, dict) for v in value):
        return f"{key} must be a list of objects"
  return None


def _handle_tool_call_unlocked(tname: str, targs: dict[str, Any]):
  """Runs one tool and returns its result (a JSON-serializable value)."""
  if message := _argument_error(tname, targs):
    return {"status": "ERROR", "message": message}
  wdir = targs["workspace_dir"]
  wid = targs["workspace_id"]
  try:
    cm = CacheManager(wdir, wid, create=False)
  except ValueError as e:
    return {"status": "ERROR", "message": str(e)}
  # Only `log` runs before the bootstrap builds the tree (its first call starts
  # the session log); any other tool would act on an empty tree, e.g. after a
  # typo in workspace_id.
  if tname != "log" and not os.path.isdir(cm.meta_dir):
    return {
        "status": "ERROR",
        "message": (
            f"No conversion workspace tree at {cm.cache_dir}: check"
            " workspace_dir and workspace_id, or run the bootstrap first."
        ),
    }
  # Entity paths from agents must stay inside entities/ (no `..`, empty or
  # absolute parts).
  for key in ("entity_path", "dependency_path"):
    if targs.get(key):
      try:
        cm.entity_dir_path(targs[key])
      except ValueError:
        return {"status": "ERROR", "message": f"Invalid {key}: {targs[key]!r}"}

  sfile = cm.get_state_file_path()
  pfile = cm.get_pool_file_path()
  if tname == "update_status":
    _sync_locks(cm)

  if tname == "pool_action":
    if targs["action"] == "get_status":
      return pool_manager.get_status(pfile, sfile)
    workers = targs.get("workers")
    if workers is None:
      return {
          "status": "ERROR",
          "message": (
              "register_active needs workers: [{worker_id, entity_path}, ...]"
          ),
      }
    for w in workers:
      if not (
          isinstance(w, dict)
          and isinstance(w.get("worker_id"), str)
          and w["worker_id"]
          and isinstance(w.get("entity_path"), str)
          and w["entity_path"]
      ):
        return {
            "status": "ERROR",
            "message": "Each worker needs a worker_id and an entity_path",
        }
      try:
        cm.entity_dir_path(w["entity_path"])
      except ValueError:
        return {
            "status": "ERROR",
            "message": f"Invalid entity_path: {w['entity_path']!r}",
        }
    for w in workers:
      pool_manager.register_active(
          pfile, w["worker_id"], w["entity_path"], sfile
      )
      cm.append_log_entry(
          "Session",
          f"Worker {w['worker_id']} spawned",
          entity_path=w["entity_path"],
      )
    return {"status": "SUCCESS", "registered": len(workers)}

  if tname == "pg_syntax_test":
    return _handle_pg_syntax_test(
        wdir,
        wid,
        targs["entity_path"],
        targs["ddl_type"],
        bool(targs.get("prefer_candidates")),
    )

  if tname == "unit_test":
    return _handle_unit_test(
        wdir,
        wid,
        targs["entity_path"],
        targs["ddl_type"],
        targs.get("test_cases"),
        bool(targs.get("prefer_candidates")),
    )

  if tname == "validate_entities":
    paths = targs["entity_paths"]
    if not paths:
      return {"status": "ERROR", "message": "entity_paths must not be empty"}
    extra = []
    for path in paths:
      try:
        entity_dir = cm.entity_dir_path(path)
      except ValueError:
        return {"status": "ERROR", "message": f"Invalid entity_path: {path!r}"}
      if not os.path.isdir(entity_dir):
        return {"status": "ERROR", "message": f"Unknown entity: {path}"}
      extra += ["--entity_path", path]
    if targs.get("persist_results"):
      extra.append("--persist_results")
    return _run_marked_script(
        "validate_entities.py",
        wdir,
        wid,
        *extra,
        timeout=validate_entities.timeout_seconds(cm, paths),
    )

  if tname == "pg_exec":
    return _handle_pg_exec(
        cm, targs["files"], targs.get("db"), targs.get("entity_path")
    )

  if tname == "clear_candidates":
    removed = cm.clear_candidates()
    cm.append_log_entry(
        "Workspace Operation", f"Cleared {removed} candidate.sql file(s)"
    )
    return {"status": "SUCCESS", "candidates_removed": removed}

  if tname == "add_discovered_dependency":
    keys = ("entity_path", "dependency_path", "reference", "reason", "remove")
    return dependency_discovery.add_discovered_dependency(
        cm, *(targs.get(k) for k in keys)
    )

  if tname == "log":
    try:
      cm.append_log_entry(
          category=targs["category"],
          message=targs["message"],
          entity_path=targs.get("entity_path"),
      )
    except Exception:  # pylint: disable=broad-exception-caught
      pass  # Logging must never fail a worker.
    return {"status": "SUCCESS"}

  if tname == "dispatch":
    return _handle_dispatch(targs)

  if tname == "update_status":
    return state_manager.update_status(
        workspace_dir=wdir,
        workspace_id=wid,
        entity_path=targs["entity_path"],
        status=targs["status"],
        result=targs.get("result"),
        # -1 means "not provided": keep the stored value instead of resetting.
        attempts=targs.get("attempts", -1),
        syntax_fixing_attempts=targs.get("syntax_fixing_attempts", -1),
        log_message=targs.get("log_message"),
        failed_baseline=targs.get("failed_baseline"),
        missing_objects=targs.get("missing_objects"),
    )

  if tname == "request_approval":
    return state_manager.request_approval(
        workspace_dir=wdir,
        workspace_id=wid,
        entity_path=targs["entity_path"],
        explanation=targs["explanation"],
        worker_state=targs.get("worker_state"),
    )

  if tname == "record_approval":
    return state_manager.record_approval(
        workspace_dir=wdir,
        workspace_id=wid,
        entity_path=targs["entity_path"],
        approved=targs["approved"],
    )

  if tname == "reset_after_restart":
    return state_manager.reset_after_restart(
        workspace_dir=wdir,
        workspace_id=wid,
        reset_failed=bool(targs.get("reset_failed")),
    )

  if tname == "promote_candidate":
    entity_path = targs["entity_path"]
    if not os.path.isdir(cm.entity_dir_path(entity_path)):
      return {"status": "ERROR", "message": f"Unknown entity: {entity_path}"}
    # During a conversion, keep the DDL DMS applies so the fix can be reverted
    # (user rejection, lost worker) until it is committed.
    backed_up = False
    try:
      backed_up = state_manager.is_being_converted(
          wdir, wid, entity_path
      ) and cm.backup_before_fix(entity_path)
      res = cm.promote_candidate(
          entity_path,
          skip_validation_reason=targs.get("skip_validation_reason"),
      )
    except OSError as e:
      res = {"status": "ERROR", "message": f"Promotion failed: {e}"}
    if res.get("status") != "SUCCESS" and backed_up:
      # Restores anything a failed promotion may already have overwritten.
      try:
        cm.revert_pending_fix(entity_path)
      except OSError as e:
        res["message"] = (
            f"{res.get('message', '')} Restoring pg.sql from"
            f" .cache/pending also failed: {e}"
        ).strip()
    if res.get("status") == "SUCCESS":
      if res.get("unvalidated_promotion"):
        log_msg = (
            "Promoted candidate.sql to pg.sql WITHOUT pg_syntax_test"
            f" validation (reason: {res.get('validation_bypass_reason')});"
            f" applyDdlKind: {res.get('previous_apply_ddl_kind')} ->"
            f" {COMMIT_DDL_KIND}"
        )
      else:
        log_msg = (
            "Promoted candidate.sql to pg.sql; applyDdlKind:"
            f" {res.get('previous_apply_ddl_kind')} -> {COMMIT_DDL_KIND}"
        )
      cm.append_log_entry("Entity Action", log_msg, entity_path=entity_path)
    return res

  if tname == "save_converted_ddl":
    entity_path = targs["entity_path"]
    if not os.path.isdir(cm.entity_dir_path(entity_path)):
      return {"status": "ERROR", "message": f"Unknown entity: {entity_path}"}
    if not state_manager.is_being_converted(wdir, wid, entity_path):
      return {
          "status": "ERROR",
          "message": (
              f"Entity {entity_path} is not being converted: only an Entity"
              " Worker's Converter saves a conversion"
          ),
      }
    try:
      res = cm.save_converted_ddl(entity_path)
    except OSError as e:
      res = {"status": "ERROR", "message": f"Saving the conversion failed: {e}"}
      # Restores the no-draft state if pg.sql was already written.
      try:
        cm.revert_pending_fix(entity_path)
      except OSError as e2:
        res["message"] += f" Restoring the no-draft state also failed: {e2}"
    if res.get("status") == "SUCCESS":
      cm.append_log_entry(
          "Entity Action",
          "Saved the conversion of source.sql as pg.sql (no DMS draft):"
          f" {res.get('draft_entity_type')} {res.get('draft_entity_name')},"
          f" applyDdlKind {COMMIT_DDL_KIND}",
          entity_path=entity_path,
      )
    return res

  if tname == "commit_ddl":
    return commit_ddl.commit_entities(
        wdir,
        wid,
        targs["entity_paths"],
        project=targs.get("project"),
        location=targs.get("location"),
        cm=cm,
    )

  return {"status": "ERROR", "message": f"No handler for tool: {tname}"}


def _process_tool_call(resp: dict[str, Any], tname: str, targs: dict[str, Any]):
  """Runs a tool call on a pool thread and writes its JSON-RPC response."""
  try:
    # State-touching tools are serialized by _STATE_LOCK; database checks
    # (pg_syntax_test, unit_test, validate_entities, pg_exec, the dispatch
    # pre-screen) and DMS commits (commit_ddl) run outside it.
    if tname in (
        "pg_syntax_test",
        "unit_test",
        "validate_entities",
        "pg_exec",
        "dispatch",
        "commit_ddl",
    ):
      res = _handle_tool_call_unlocked(tname, targs)
    else:
      with _STATE_LOCK:
        res = _handle_tool_call_unlocked(tname, targs)
    resp["result"] = {
        "content": [{"type": "text", "text": json.dumps(res)}],
        "isError": False,
    }
  except Exception as e:  # pylint: disable=broad-exception-caught
    _log(f"Exception processing tool call {tname}: {e}")
    resp["result"] = {
        "content": [{"type": "text", "text": f"Tool {tname} failed: {e}"}],
        "isError": True,
    }
  _write_response(resp)


def main():
  _log("** Server start **")

  while True:
    line = sys.stdin.readline()
    if not line:
      _log("End of input. exiting.")
      # Let in-flight tool calls finish and send their responses.
      _TOOL_POOL.shutdown(wait=True)
      break
    line = line.strip()
    if not line:
      continue
    if _VERBOSE_DEBUG:
      _log("In:" + line)
    try:
      req = json.loads(line)
    except Exception:  # pylint: disable=broad-exception-caught
      _log("exception loading json")
      continue

    try:
      req_id = req.get("id")
      method = req.get("method") or ""
      params = req.get("params") or {}
      if not _VERBOSE_DEBUG:
        tool = params.get("name") if method == "tools/call" else None
        suffix = f" tool={tool}" if tool else ""
        _log(f"In: id={req_id} method={method}{suffix}")

      resp = {"jsonrpc": "2.0", "id": req_id}
      if method.startswith("notifications/"):
        continue
      if method == "tools/call":
        # Responds from a pool thread, so slow tools never block the loop.
        _TOOL_POOL.submit(
            _process_tool_call,
            resp,
            params.get("name"),
            params.get("arguments") or {},
        )
        continue
      if method == "initialize":
        resp["result"] = {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": _SERVER_INFO,
        }
      elif method == "server/discover":
        resp["result"] = {
            "resultType": "complete",
            "supportedVersions": ["2024-11-05"],
            "capabilities": {"tools": {}},
            "_meta": {"io.modelcontextprotocol/serverInfo": _SERVER_INFO},
            "ttlMs": 3600000,
            "cacheScope": "public",
        }
      elif method == "tools/list":
        resp["result"] = {"tools": TOOLS}
      else:
        _log("Unknown method, returning error")
        resp["error"] = {"code": -32601, "message": "method not found"}
      _write_response(resp)
    except Exception as e:  # pylint: disable=broad-exception-caught
      _log(f"Exception processing message: {e}")


if __name__ == "__main__":
  main()
