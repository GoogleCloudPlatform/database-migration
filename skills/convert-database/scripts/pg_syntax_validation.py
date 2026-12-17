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

"""Dedicated PostgreSQL syntax test for a database entity.

In an isolated temporary database it applies the entity's dependencies in
order, applies the code under test (the entity's pg.sql or candidate.sql),
fails on conversion error markers (`ERROR_TYPE(`, `ERROR_UNIMPLEMENTED(`,
`ERROR_UNSUPPORTED(`), and runs plpgsql_check on every PL/pgSQL routine the code
created or changed. It also fails when the code under test creates nothing: a
DDL with only comments (the placeholder DMS writes for an object it could not
convert), or an entity DDL that defines no matching PostgreSQL object. With
--prefer_candidates, dependencies
that have a candidate.sql (an in-progress workspace operation) are applied from
it instead of their pg.sql. Exposed as the `pg_syntax_test` tool of the
`local` MCP server.

While the entity is in the conversion loop (in state_manager.json, not DONE), a
dependency that ended broken (state_manager.BROKEN_DEPENDENCY_RESULTS) fails the
test with DEPENDENCY_ERROR (`failed_stage` DEPENDENCY_STATE, the dependencies in
`failed_dependencies`): it was not converted correctly, so the entity cannot be
verified against it even when its pg.sql applies (PostgreSQL does not check a
routine's body when creating it). The check covers the whole dependency
closure and, after discovery, the entities the errors named (and what they
need); not the dependencies found only by scanning code that no error named,
nor runs with --prefer_candidates (workspace operations).

Dependencies missing from dependencies.json are added on the way: see
dependency_discovery.py (the result then also has `discovered_dependencies`,
`discovery_rounds` and `unresolved_references`).

Prints the result as JSON between `---TEST_RESULTS_JSON---` and
`---END_TEST_RESULTS_JSON---`: `overall_status`, plus on failure `error` and
the available failure details (`failed_stage`, `failed_artifact_path`,
`error_origin`, `failed_sql_snippet`, `plpgsql_check_errors`). The exit code is
the status code below.

Every run is recorded in the entity's refinement.json (see
CacheManager.update_refinement).
"""

import argparse
from collections.abc import Collection, Mapping, Sequence
import json
import os
import re
import sys
from typing import Any
from cache_manager import CacheManager
from cache_manager import converted_object
from cache_manager import ddl_fingerprint
from cache_manager import DdlType
from cache_manager import is_comment_only_ddl
from cache_manager import iter_pg_dependencies
from cache_manager import TYPE_TO_DIR
import dependency_discovery as dd
from pg_executor import PGExecutor
from pg_executor import random_db_name
from plpgsql_check import find_body_start_line
from plpgsql_check import format_snippet_window
from plpgsql_check import PlpgsqlChecker
from sql_lex import find_conversion_error_markers
from sql_lex import first_conversion_error_line
from sql_lex import mask_sql
from state_manager import BROKEN_DEPENDENCY_RESULTS

# Status codes (also the process exit code)
STATUS_SUCCESS = 0
STATUS_CONVERSION_ERROR = 1
STATUS_FATAL_ENV_ERROR = 2
STATUS_DEPENDENCY_ERROR = 3
STATUS_SYNTAX_ERROR = 4
STATUS_EXECUTION_ERROR = 5

STATUS_NAMES = {
    STATUS_SUCCESS: "SUCCESS",
    STATUS_CONVERSION_ERROR: "CONVERSION_ERROR",
    STATUS_FATAL_ENV_ERROR: "FATAL_ENV_ERROR",
    STATUS_DEPENDENCY_ERROR: "DEPENDENCY_ERROR",
    STATUS_SYNTAX_ERROR: "SYNTAX_ERROR",
    STATUS_EXECUTION_ERROR: "EXECUTION_ERROR",
}

# The object kind the code under test of each entity type must create, and the
# query listing existing objects of that kind (identity and row version, so a
# CREATE OR REPLACE of an existing object also counts).
_ROUTINE = "function or procedure"
_TRIGGER = "trigger"
_VIEW = "view"
_MATERIALIZED_VIEW = "materialized view"
_TABLE = "table"
_INDEX = "index"
_CONSTRAINT = "constraint"
_SEQUENCE = "sequence"
_UDT = "type or domain"
_SCHEMA = "schema"
_REQUIRED_OBJECT = {
    "DATABASE_ENTITY_TYPE_FUNCTION": _ROUTINE,
    "DATABASE_ENTITY_TYPE_STORED_PROCEDURE": _ROUTINE,
    "DATABASE_ENTITY_TYPE_TRIGGER": _TRIGGER,
    "DATABASE_ENTITY_TYPE_VIEW": _VIEW,
    "DATABASE_ENTITY_TYPE_MATERIALIZED_VIEW": _MATERIALIZED_VIEW,
    "DATABASE_ENTITY_TYPE_TABLE": _TABLE,
    "DATABASE_ENTITY_TYPE_INDEX": _INDEX,
    "DATABASE_ENTITY_TYPE_CONSTRAINT": _CONSTRAINT,
    "DATABASE_ENTITY_TYPE_SEQUENCE": _SEQUENCE,
    "DATABASE_ENTITY_TYPE_UDT": _UDT,
    "DATABASE_ENTITY_TYPE_SCHEMA": _SCHEMA,
}
_SET_NOT_NULL_RE = re.compile(r"\bSET\s+NOT\s+NULL\b", re.IGNORECASE)
_ADD_OR_DEFAULT_RE = re.compile(
    r"\b(?:ADD\s+(?:CONSTRAINT|PRIMARY\s+KEY|UNIQUE|CHECK|FOREIGN\s+KEY|EXCLUDE)|SET\s+DEFAULT)\b",
    re.IGNORECASE,
)
_CREATE_SCHEMA_IF_NOT_EXISTS_RE = re.compile(
    r"\bCREATE\s+SCHEMA\s+IF\s+NOT\s+EXISTS\b", re.IGNORECASE
)
_OBJECT_QUERY = {
    _ROUTINE: (
        "SELECT p.oid::text || ':' || p.xmin::text FROM pg_proc p"
        " JOIN pg_namespace n ON n.oid = p.pronamespace"
        " WHERE n.nspname NOT IN ('pg_catalog', 'information_schema');"
    ),
    _TRIGGER: (
        "SELECT t.oid::text || ':' || t.xmin::text FROM pg_trigger t"
        " WHERE NOT t.tgisinternal;"
    ),
    _TABLE: (
        "SELECT c.oid::text || ':' || c.xmin::text FROM pg_class c"
        " JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE c.relkind IN ('r', 'p', 'f')"
        " AND n.nspname NOT IN ('pg_catalog', 'information_schema');"
    ),
    _INDEX: (
        "SELECT c.oid::text || ':' || c.xmin::text FROM pg_class c"
        " JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE c.relkind IN ('i', 'I')"
        " AND n.nspname NOT IN ('pg_catalog', 'information_schema');"
    ),
    _CONSTRAINT: (
        "SELECT 'c:' || c.oid::text || ':' || c.xmin::text FROM pg_constraint c"
        " UNION ALL"
        " SELECT 'd:' || d.oid::text || ':' || d.xmin::text FROM pg_attrdef d"
        " UNION ALL"
        " SELECT 'n:' || a.attrelid::text || ':' || a.attnum::text"
        " FROM pg_attribute a WHERE a.attnotnull AND a.attnum > 0;"
    ),
    _SEQUENCE: (
        "SELECT c.oid::text || ':' || c.xmin::text FROM pg_class c"
        " JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE c.relkind = 'S'"
        " AND n.nspname NOT IN ('pg_catalog', 'information_schema');"
    ),
    _UDT: (
        "SELECT t.oid::text || ':' || t.xmin::text FROM pg_type t"
        " JOIN pg_namespace n ON n.oid = t.typnamespace"
        " WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')"
        " AND n.nspname NOT LIKE 'pg_%'"
        " AND t.typelem = 0"
        " AND (t.typtype <> 'c' OR EXISTS ("
        "SELECT 1 FROM pg_class c"
        " WHERE c.oid = t.typrelid AND c.relkind = 'c'));"
    ),
    _SCHEMA: (
        "SELECT n.oid::text || ':' || n.xmin::text FROM pg_namespace n"
        " WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')"
        " AND n.nspname NOT LIKE 'pg_%';"
    ),
    **{
        kind: (
            "SELECT c.oid::text || ':' || c.xmin::text FROM pg_class c"
            f" WHERE c.relkind = '{relkind}';"
        )
        for kind, relkind in ((_VIEW, "v"), (_MATERIALIZED_VIEW, "m"))
    },
}
_DIR_TO_TYPE = {d: t for t, d in TYPE_TO_DIR.items()}


def _required_object(
    cm: CacheManager, entity_path: str, cut_ddl: str | None = None
) -> str | None:
  """Returns the object kind the entity's DDL must create, if checked."""
  context = cm.get_context(entity_path)
  source_type = context.get("sourceEntityType")
  if source_type == "DATABASE_ENTITY_TYPE_DATABASE_PACKAGE":
    return None
  if source_type == "DATABASE_ENTITY_TYPE_SYNONYM":
    if cut_ddl:
      _, etype, warning = converted_object(cut_ddl, context, entity_path)
      if not warning and etype in _REQUIRED_OBJECT:
        return _REQUIRED_OBJECT[etype]
    return _REQUIRED_OBJECT.get(context.get("draftEntityType") or "") or _VIEW
  etype = context.get("draftEntityType") or source_type
  if not etype:
    parts = entity_path.strip("/").split("/")
    etype = _DIR_TO_TYPE.get(parts[-2]) if len(parts) >= 2 else None
  return _REQUIRED_OBJECT.get(etype or "")


def _object_snapshot(executor: PGExecutor, dbname: str, kind: str) -> set[str]:
  """Returns the identities of the existing objects of a kind."""
  res = executor.execute_sql(dbname, _OBJECT_QUERY[kind])
  if res.startswith("ERROR"):
    raise RuntimeError(f"Failed to list existing objects ({kind}): {res}")
  return {line.strip() for line in res.splitlines() if line.strip()}


class _FailureError(Exception):
  """A failed test: status code, error text and failure details."""

  def __init__(
      self, status: int, error: str, snippet: str | None = None, **details
  ):
    super().__init__(error)
    if snippet:
      error += f"\nOffending SQL:\n{snippet}"
      details["failed_sql_snippet"] = snippet
    self.status = status
    self.error = error
    self.details = details


def _extract_sql_snippet(sql: str | None, error_msg: str) -> str | None:
  """Extracts a numbered SQL snippet around the offending line from an error message."""
  if not sql or not error_msg:
    return None
  lines = sql.splitlines()

  if any(
      m in error_msg
      for m in ("ERROR_UNIMPLEMENTED", "ERROR_UNSUPPORTED", "ERROR_TYPE")
  ):
    line_no = first_conversion_error_line(sql)
    if line_no:
      return format_snippet_window(lines, line_no)

  for pattern in (r"File Line (\d+)", r"\bLINE (\d+)\b"):
    m = re.search(pattern, error_msg)
    if m:
      return format_snippet_window(lines, int(m.group(1)))

  m = re.search(
      r"(?:near line (\d+)|PL/pgSQL function [^\n]+? line (\d+) at)", error_msg
  )
  if m:
    body_line = int(m.group(1) or m.group(2))
    return format_snippet_window(
        lines, find_body_start_line(sql) + body_line - 1
    )

  m = re.search(r"\bLine (\d+)\b", error_msg, re.IGNORECASE)
  if m:
    return format_snippet_window(lines, int(m.group(1)))
  return None


def _run_checks(
    cm: CacheManager,
    entity_path: str,
    ddl_type: DdlType,
    prefer_candidates: bool,
    deps: list[str],
    best_effort: Collection[str],
    skipped: set[str],
) -> None:
  """Runs the syntax test; raises _FailureError if it does not pass.

  A dependency in `best_effort` that fails to apply is skipped (and added to
  `skipped`) instead of failing the test.

  Args:
    cm: CacheManager for the conversion workspace.
    entity_path: Path of the entity under test.
    ddl_type: Which DDL file to test (`DdlType.PG` or `DdlType.CANDIDATE`).
    prefer_candidates: Whether to apply candidate DDLs for dependencies.
    deps: Ordered list of dependency entity paths.
    best_effort: Collection of best-effort dependency paths that may be skipped
      on failure.
    skipped: Set updated in place with skipped best-effort dependency paths.

  Raises:
    _FailureError: If setup, dependency application, compilation, or
      plpgsql_check fails.
  """
  entity_dir = cm.entity_dir_path(entity_path)
  cut_path = os.path.join(entity_dir, f"{ddl_type.name.lower()}.sql")
  cut_ddl = cm.get_ddl(entity_path, ddl_type)
  if not cut_ddl:
    message = (
        f"No DDL found for entity under test: {entity_path}. Expected path:"
        f" {cut_path}. Dir exists: {os.path.exists(entity_dir)}. File exists:"
        f" {os.path.exists(cut_path)}"
    )
    cm.append_log_entry("ERROR", message, entity_path)
    raise _FailureError(
        STATUS_CONVERSION_ERROR, message, failed_artifact_path=cut_path
    )
  cut_details = {
      "failed_stage": "CUT_COMPILATION",
      "failed_artifact_path": cut_path,
      "error_origin": "CODE_UNDER_TEST",
  }
  if is_comment_only_ddl(cut_ddl):
    message = (
        f"Code under test contains only comments ({cut_path}): nothing was"
        " converted (DMS writes such a placeholder for an object it could not"
        " convert), so it creates no object. Convert the entity from"
        f" source.sql. Content: {cut_ddl.strip()[:200]}"
    )
    cm.append_log_entry("ERROR", message, entity_path)
    raise _FailureError(STATUS_SYNTAX_ERROR, message, **cut_details)
  required = _required_object(cm, entity_path, cut_ddl)
  if required == _CONSTRAINT:
    masked_cut = mask_sql(cut_ddl)
    # `SET NOT NULL` on an already-NOT NULL column (e.g. Oracle SYS_C*) is a
    # valid no-op in pg_attribute, so skip the catalog-diff assertion.
    if _SET_NOT_NULL_RE.search(masked_cut) and not _ADD_OR_DEFAULT_RE.search(
        masked_cut
    ):
      required = None
  elif required == _SCHEMA:
    # `CREATE SCHEMA IF NOT EXISTS` on an already-existing schema (e.g.
    # `public`) produces no pg_namespace diff.
    if _CREATE_SCHEMA_IF_NOT_EXISTS_RE.search(mask_sql(cut_ddl)):
      required = None

  try:
    executor = PGExecutor(cm.workspace_dir)
  except Exception as e:  # pylint: disable=broad-exception-caught
    raise _FailureError(
        STATUS_FATAL_ENV_ERROR,
        f"Database setup failed: {e}",
        failed_stage="ENVIRONMENT",
    ) from e

  dbname = random_db_name()
  cm.append_log_entry(
      "INFO",
      f"Running test case Compilation Check on DB: {dbname}",
      entity_path=entity_path,
  )
  try:
    executor.create_temp_db(dbname)
    checker = PlpgsqlChecker(executor, dbname, cm, entity_path)

    # Apply all dependencies in order (schemas, UDTs, tables, views, routines)
    for dep_id, ddl, dep_path in iter_pg_dependencies(
        cm,
        deps,
        prefer_candidates,
        warn_entity_path=entity_path,
        warn_if_empty=True,
    ):
      res = executor.execute_sql(dbname, ddl)
      if res.startswith("ERROR"):
        if dep_id in best_effort:  # found by scanning code: maybe not needed
          cm.append_log_entry(
              "WARNING",
              f"Skipped best-effort dependency {dep_id}: {res.splitlines()[0]}",
              entity_path,
          )
          skipped.add(dep_id)
          continue
        cm.append_log_entry(
            "ERROR", f"Failed to apply dependency {dep_id}: {res}", entity_path
        )
        raise _FailureError(
            STATUS_DEPENDENCY_ERROR,
            f"Failed to apply dependency {dep_id} ({dep_path}): {res}",
            _extract_sql_snippet(ddl, res),
            failed_stage="DEPENDENCY_APPLICATION",
            failed_artifact_path=dep_path,
        )

    markers = find_conversion_error_markers(cut_ddl)
    if markers:
      marker_list = ", ".join(markers)
      cm.append_log_entry(
          "ERROR",
          f"DDL contains conversion error markers ({marker_list}).",
          entity_path,
      )
      raise _FailureError(
          STATUS_SYNTAX_ERROR,
          f"DDL contains {marker_list} blocks ({cut_path})",
          _extract_sql_snippet(cut_ddl, marker_list),
          **cut_details,
      )

    checker.snapshot()
    before = _object_snapshot(executor, dbname, required) if required else None
    res = executor.execute_sql(dbname, cut_ddl)
    if res.startswith("ERROR"):
      cm.append_log_entry(
          "ERROR", f"Failed to apply code under test: {res}", entity_path
      )
      raise _FailureError(
          STATUS_SYNTAX_ERROR,
          f"Failed to apply code under test ({cut_path}): {res}",
          _extract_sql_snippet(cut_ddl, res),
          **cut_details,
      )

    if required and not (_object_snapshot(executor, dbname, required) - before):
      message = (
          f"Code under test creates no {required} ({cut_path}): it applies"
          f" without errors but defines no {required}, so the entity is not"
          " converted. Convert the entity from source.sql."
      )
      cm.append_log_entry("ERROR", message, entity_path)
      raise _FailureError(STATUS_SYNTAX_ERROR, message, **cut_details)

    plcheck = checker.verify(cut_ddl, cut_path)
    if plcheck:
      raise _FailureError(
          STATUS_SYNTAX_ERROR,
          plcheck["error"],
          plcheck["snippet"],
          plpgsql_check_errors=plcheck["errors"],
          **cut_details,
      )
    cm.append_log_entry("INFO", "Compilation PASSED.", entity_path)

  except _FailureError:
    raise
  except ConnectionError as e:
    cm.append_log_entry("ERROR", f"Fatal database connection error: {e}")
    raise _FailureError(
        STATUS_FATAL_ENV_ERROR,
        f"Database connection failed: {e}",
        failed_stage="ENVIRONMENT",
    ) from e
  except Exception as e:  # pylint: disable=broad-exception-caught
    cm.append_log_entry(
        "ERROR", f"Runtime exception during compilation check: {e}"
    )
    raise _FailureError(
        STATUS_EXECUTION_ERROR,
        f"Runtime exception: {e}",
        failed_stage="ENVIRONMENT",
    ) from e
  finally:
    try:
      executor.drop_temp_db(dbname)
    except Exception as e:  # pylint: disable=broad-exception-caught
      cm.append_log_entry("WARNING", f"Failed to drop temp DB {dbname}: {e}")


def _check_dependency_states(
    cm: CacheManager,
    entity_path: str,
    deps: Sequence[str],
    best_effort: Collection[str],
    fields: Mapping[str, Any] | None = None,
) -> None:
  """Raises _FailureError(STATUS_DEPENDENCY_ERROR) if a dependency ended broken.

  Only while the entity is in the conversion loop (in state_manager.json and
  not DONE). `best_effort` dependencies are not checked; `fields` (the
  discovery fields) are added to the failure details.

  Args:
    cm: CacheManager for the conversion workspace.
    entity_path: Path of the entity under test.
    deps: Sequence of dependency entity paths to check.
    best_effort: Collection of best-effort dependency paths to ignore.
    fields: Optional discovery fields to merge into failure details.

  Raises:
    _FailureError: If any non-best-effort dependency ended blocked or failed.
  """
  try:
    with open(cm.get_state_file_path(), encoding="utf-8") as f:
      data = json.load(f)
  except (OSError, ValueError):
    return
  entities = data.get("entities") if isinstance(data, dict) else None
  if not isinstance(entities, dict):
    return

  def state(path: str) -> dict[str, Any]:
    value = entities.get(path)
    return value if isinstance(value, dict) else {}

  if entity_path not in entities or state(entity_path).get("status") == "DONE":
    return  # Not in the conversion loop (e.g. a workspace operation).
  failed = {
      dep: state(dep)["result"]
      for dep in deps
      if dep not in best_effort
      and state(dep).get("status") == "DONE"
      and state(dep).get("result") in BROKEN_DEPENDENCY_RESULTS
  }
  if failed:
    listed = ", ".join(f"{d} ({r})" for d, r in failed.items())
    message = (
        f"Dependencies ended blocked or failed: {listed}. {entity_path} cannot"
        " be verified against them; fix or retry them first."
    )
    cm.append_log_entry("ERROR", message, entity_path)
    raise _FailureError(
        STATUS_DEPENDENCY_ERROR,
        message,
        failed_stage="DEPENDENCY_STATE",
        failed_dependencies=list(failed),
        **(fields or {}),
    )


def _run_with_discovery(
    cm: CacheManager,
    entity_path: str,
    ddl_type: DdlType,
    prefer_candidates,
) -> dict[str, Any]:
  """Runs _run_checks, adding missing dependencies (dependency_discovery.py).

  Args:
    cm: CacheManager for the conversion workspace.
    entity_path: Path of the entity under test.
    ddl_type: Which DDL file to test (`DdlType.PG` or `DdlType.CANDIDATE`).
    prefer_candidates: Whether to apply candidate DDLs for dependencies.

  Returns:
    Discovery fields dict produced by dependency discovery.

  Raises:
    _FailureError: The last failure with discovery fields added.
  """

  deps = cm.get_ordered_dependencies(entity_path)
  best_effort = cm.get_best_effort_dependencies(entity_path, deps)
  if not prefer_candidates:
    _check_dependency_states(cm, entity_path, deps, best_effort)
  skipped: set[str] = set()

  def attempt(items):
    try:
      _run_checks(
          cm,
          entity_path,
          ddl_type,
          prefer_candidates,
          items,
          best_effort,
          skipped,
      )
      return None
    except _FailureError as f:
      stage = f.details.get("failed_stage")
      dep = stage == "DEPENDENCY_APPLICATION" and dd.entity_of_file(
          cm, f.details.get("failed_artifact_path", "")
      )
      return dd.StepFailure(
          step=dep or (None if stage == "CUT_COMPILATION" else dd.OUTSIDE),
          text=f.error.split("\nOffending SQL:")[0],
          referenced_by=dep or entity_path,
          found_by="pg_syntax_test",
          payload=f,
      )

  resolved: set[str] = set()
  failure, fields = dd.retry_with_discovery(
      cm,
      deps,
      attempt,
      set(deps) | {entity_path},
      log=lambda msg: cm.append_log_entry("INFO", msg, entity_path),
      check_pending_pg=True,
      defer_owner=entity_path,
      best_effort=best_effort,
      skipped=skipped,
      resolved=resolved,
  )
  # A broken dependency is final: it wins over a compilation failure or
  # pending dependencies. Checked again when discovery added dependencies or
  # the errors named entities of the tree (`resolved`): these, and what they
  # need, are required even when they could not be added or saved (pending, no
  # pg.sql, failed to apply, best effort so far).
  if (
      not prefer_candidates
      and (resolved or fields.get("discovered_dependencies"))
      and (
          failure is None
          or failure.payload.status in (
              STATUS_SYNTAX_ERROR,
              STATUS_DEPENDENCY_ERROR,
          )
      )
  ):
    deps_now = cm.get_ordered_dependencies(entity_path)
    required = set(resolved)
    for path in resolved:
      chain = cm.get_ordered_dependencies(path)
      required.update(set(chain) - cm.get_best_effort_dependencies(path, chain))
    _check_dependency_states(
        cm,
        entity_path,
        list(dict.fromkeys((*deps_now, *sorted(required)))),
        cm.get_best_effort_dependencies(entity_path, deps_now) - required,
        {k: v for k, v in fields.items() if k != "pending_dependencies"},
    )
  if failure:
    # Only a compilation failure can be caused by an unfinished dependency;
    # an environment or execution error must not defer the entity.
    if failure.payload.status in (STATUS_SYNTAX_ERROR, STATUS_DEPENDENCY_ERROR):
      extra_pending = dd.pending_code_dependencies(
          cm, [d for d in deps if d not in best_effort], exclude=entity_path
      )
      if extra_pending:
        merged = sorted(
            set(fields.get("pending_dependencies") or ()) | set(extra_pending)
        )
        fields["pending_dependencies"] = merged
    failure.payload.details.update(fields)
    raise failure.payload
  return fields


def run_entity_compilation_check(
    *,
    entity_path: str,
    ddl_type: DdlType,
    cm: CacheManager,
    prefer_candidates: bool = False,
) -> int:
  """Runs the syntax test for an entity, prints the JSON result, returns the status."""
  cm.append_log_entry(
      "INFO",
      f"Starting test execution with DDL type: {ddl_type.name} (compilation"
      f" only{', dependencies from candidates' if prefer_candidates else ''})",
      entity_path=entity_path,
  )
  cut_path = os.path.join(
      cm.entity_dir_path(entity_path), f"{ddl_type.name.lower()}.sql"
  )
  cut_ddl = cm.get_ddl(entity_path, ddl_type)
  is_candidate = ddl_type == DdlType.CANDIDATE
  status = STATUS_SUCCESS
  try:
    output = _run_with_discovery(cm, entity_path, ddl_type, prefer_candidates)
  except _FailureError as f:
    status = f.status
    output = {"error": f.error, **{k: v for k, v in f.details.items() if v}}
  output = {"overall_status": STATUS_NAMES[status], **output}
  if is_candidate and status == STATUS_SUCCESS:
    if os.path.isfile(cut_path):
      cm.record_validated_candidate(entity_path, ddl_fingerprint(cut_ddl))
  elif is_candidate:
    cm.clear_validated_candidate(entity_path)
  # A failed dependency means nothing was compiled: no refinement record.
  if (
      not prefer_candidates
      and os.path.isfile(cut_path)
      and not output.get("failed_dependencies")
  ):
    cm.update_refinement(
        entity_path,
        {
            "tool": "pg_syntax_test",
            "ddl_hash": ddl_fingerprint(cut_ddl),
            "status": STATUS_NAMES[status],
        },
    )

  print("---TEST_RESULTS_JSON---")
  print(json.dumps(output, indent=2))
  print("---END_TEST_RESULTS_JSON---")
  cm.append_log_entry(
      "INFO",
      f"Finished test execution with DDL type: {ddl_type.name} (compilation"
      f" only) with status: {STATUS_NAMES[status]}",
      entity_path=entity_path,
  )
  return status


def main():
  """Main CLI entrypoint for invoking isolated entity compilation checks."""
  parser = argparse.ArgumentParser(
      description="Run a PostgreSQL syntax test for a database entity."
  )
  parser.add_argument("--workspace_dir", required=True)
  parser.add_argument("--workspace_id", required=True)
  parser.add_argument("--entity_path", required=True)
  parser.add_argument(
      "--ddl_type",
      required=True,
      choices=[DdlType.PG.name, DdlType.CANDIDATE.name],
  )
  parser.add_argument(
      "--prefer_candidates",
      action="store_true",
      help="Apply dependencies from their candidate.sql when they have one.",
  )
  args = parser.parse_args()
  sys.exit(
      run_entity_compilation_check(
          entity_path=args.entity_path,
          ddl_type=DdlType[args.ddl_type],
          cm=CacheManager(args.workspace_dir, args.workspace_id),
          prefer_candidates=args.prefer_candidates,
      )
  )


if __name__ == "__main__":
  main()
