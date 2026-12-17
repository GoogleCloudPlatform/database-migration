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

"""Runs generated Python unit tests of a database entity (source or PostgreSQL).

Generated tests (`{entity_dir}/tests/case-N/test_source.py` or `test_target.py`,
PEP 249 `run_test(self, conn)`) are untrusted code, so they never run on the
host: this script builds one JSON job and executes it inside a throwaway
`dms-test-runner` container (`db_container.run_test_runner`) attached only to
the engine's internal test network (`dms-tests-source` or `dms-tests-pg`). For
every case, the container creates an isolated temporary database, applies the
ordered dependency DDLs and the code under test, runs the test in a child
process, and drops the database.

`ddl_type` selects the target:
  - SOURCE: runs `test_source.py` against `source.sql` on the source engine
    (`sqlserver` or `oracle`), saving `tests/case-N/source_result.json` with
    the `test_hash` of `test_source.py`. Also returns `convert_target` (and
    `convert_target_reason` when false) indicating whether a small entity can
    convert and run its PostgreSQL tests in the same session.
  - PG: runs `test_target.py` against `pg.sql` on PostgreSQL, saving
    `tests/case-N/target_result.json` (unless `--prefer_candidates` is set).
  - CANDIDATE: runs `test_target.py` against `candidate.sql` on PostgreSQL
    without overwriting `target_result.json` on disk.
PG and CANDIDATE run the cases whose `source_result.json` is `PASSED` (and
whose `test_source.py` still matches its recorded `test_hash`; changed cases
are reported in `stale_source_cases`), plus destination-only cases with no
source test. Once a case has `test_target.py`, a SOURCE re-run keeps its earlier
passed `test_hash`, so editing `test_source.py` after conversion leaves the case
stale.
The first PostgreSQL result of a case (PG or CANDIDATE) is also saved as
`tests/case-N/target_baseline.json` with the `test_hash` of the test file it
ran; it is replaced only when the test file has changed since (a repaired
test). The report compares it with the current result (defects the tests
caught and fixed).
PG and CANDIDATE runs are recorded in the entity's refinement.json. A CANDIDATE
run also returns `vs_pg`: its cases compared with the results recorded for the
current pg.sql (`fixed`, `regressed`, `still_failing`, `not_run_on_pg`), which
decides whether a candidate that does not pass every test still improves on
pg.sql.

Exposed as the `unit_test` tool of the `local` MCP server.
Missing dependencies (objects reached only at run time, e.g. procedures called
with EXEC or dynamic SQL) are discovered from the failing cases' errors, added,
and the cases re-run (dependency_discovery.py); the result then also has
`discovered_dependencies` and `unresolved_references`.
Prints `{passed, failed, cases: [...]}` between `---TEST_RESULTS_JSON---` and
`---END_TEST_RESULTS_JSON---`. Exit code: 0 all passed, 1 some failed, 2 none
ran (environment problem or no eligible tests).
"""

import argparse
import functools
import hashlib
import json
import math
import os
import random
import re
import string
import sys
from typing import Any, Callable, Collection
from cache_manager import CacheManager
from cache_manager import ddl_fingerprint
from cache_manager import DdlType
from cache_manager import decode_name
from cache_manager import is_comment_only_ddl
from cache_manager import iter_pg_dependencies
from cache_manager import REFINEMENT_FILE
from config_manager import ConfigManager
import db_container
import dependency_discovery as dd
from fs_utils import atomic_write_json
from sql_lex import find_conversion_error_markers

TESTS_DIR = "tests"
TEST_PLAN_FILE = "test_plan.json"
SOURCE_TEST_FILE = "test_source.py"
SOURCE_RESULT_FILE = "source_result.json"
TARGET_TEST_FILE = "test_target.py"
TARGET_RESULT_FILE = "target_result.json"
TARGET_BASELINE_FILE = "target_baseline.json"
CONVERT_TARGET_MAX_CASES = 8
CONVERT_TARGET_MAX_CUT_BYTES = 24 * 1024
CONVERT_TARGET_MAX_BUNDLE_BYTES = 32 * 1024
# Dependency types whose DDLs the inline target conversion never reads, and
# those whose source.sql it reads but not their pg.sql.
_BUNDLE_IGNORED_TYPES = ("Indexes",)
_BUNDLE_SOURCE_ONLY_TYPES = ("Constraints",)
CASE_TIMEOUT_SECONDS = 120
PARALLEL_CASES = 4
RUNNER_OVERHEAD_SECONDS = 120
CLEANUP_TIMEOUT_SECONDS = 120
_CASE_DIR_RE = re.compile(r"^case-(\d+)$")
# Error of a case whose dependency failed to apply (test_harness.py).
_DEPENDENCY_FAILURE_RE = re.compile(r"Failed to apply dependency (\S+): ")
# Letters of a call's id; test_harness.py names its Oracle temporary users
# T<call_id>_<n>, short enough for code that stores the user in a short column.
CALL_ID_LENGTH = 4
_SQLSERVER_BUILTIN_SCHEMAS = ("dbo", "sys", "guest", "cdc")

EXIT_ALL_PASSED = 0
EXIT_SOME_FAILED = 1
EXIT_NOT_RUN = 2


def _read_text(path: str) -> str:
  """Reads a UTF-8 file; raises ValueError naming the file otherwise."""
  try:
    with open(path, encoding="utf-8") as f:
      return f.read()
  except UnicodeDecodeError as e:
    raise ValueError(f"{path} is not valid UTF-8: {e}") from e


def _skip_source_dependency(dep_id: str, source_db: str) -> bool:
  """Whether a dependency DDL is skipped on the source database."""
  if "/" in dep_id:
    return False
  if source_db == "oracle":
    return True  # The temporary user replaces the source schema (user).
  return dep_id.lower() in _SQLSERVER_BUILTIN_SCHEMAS


def _read_json(path: str) -> Any:
  """Returns the parsed JSON file, or None if it is missing or unreadable."""
  try:
    with open(path, encoding="utf-8") as f:
      return json.load(f)
  except (OSError, ValueError):
    return None


def _case_dir(entity_dir: str, n: int) -> str:
  return os.path.join(entity_dir, TESTS_DIR, f"case-{n}")


def _source_case_state(case_dir: str) -> str:
  """Returns 'ELIGIBLE', 'NOT_PASSED', or 'STALE' for a target test case.

  Source-derived cases run only when source_result.json has status PASSED and
  `test_source.py` still has its recorded `test_hash`; a converted case whose
  `test_source.py` changed is stale even if its latest source run failed.
  Destination-only cases (created directly for PostgreSQL in a workspace
  operation, with neither test_source.py nor source_result.json) are always
  eligible.

  Args:
    case_dir: Path to the `tests/case-N` directory.

  Returns:
    One of `'ELIGIBLE'`, `'NOT_PASSED'`, or `'STALE'`.
  """
  source_path = os.path.join(case_dir, SOURCE_TEST_FILE)
  result_path = os.path.join(case_dir, SOURCE_RESULT_FILE)
  if not os.path.isfile(source_path) and not os.path.isfile(result_path):
    return "ELIGIBLE"
  result = _read_json(result_path)
  if not isinstance(result, dict):
    return "NOT_PASSED"
  recorded_hash = _recorded_hash(result)
  try:
    matches = recorded_hash == test_fingerprint(_read_text(source_path))
  except (OSError, ValueError):
    matches = False
  if result.get("status") == "PASSED":
    return "ELIGIBLE" if matches else "STALE"
  converted = os.path.isfile(os.path.join(case_dir, TARGET_TEST_FILE))
  return (
      "STALE" if converted and recorded_hash and not matches else "NOT_PASSED"
  )


def _recorded_hash(result: Any) -> str | None:
  recorded_hash = result.get("test_hash") if isinstance(result, dict) else None
  return recorded_hash if isinstance(recorded_hash, str) else None


def _frozen_source_hash(case_dir: str) -> str | None:
  """Returns the `test_hash` a converted case is frozen to, if any.

  Once `test_target.py` exists, every SOURCE run keeps the recorded hash (even
  after a failed run), so the case stays tied to the version it was converted
  from.

  Args:
    case_dir: Path to the `tests/case-N` directory.

  Returns:
    The frozen `test_hash` string, or None if not frozen.
  """
  if not os.path.isfile(os.path.join(case_dir, TARGET_TEST_FILE)):
    return None
  return _recorded_hash(_read_json(os.path.join(case_dir, SOURCE_RESULT_FILE)))


def run_timeout_seconds(num_cases: int) -> int:
  """How long a run of `num_cases` cases may take, with a margin.

  Every discovery round's runner call at its limit (see _run_with_discovery),
  then a cleanup: a caller that waits this long never cuts a run short.

  Args:
    num_cases: Number of test cases to execute.

  Returns:
    Upper-bound timeout in seconds.
  """
  call = (
      CASE_TIMEOUT_SECONDS * math.ceil(max(num_cases, 1) / PARALLEL_CASES)
      + RUNNER_OVERHEAD_SECONDS
  )
  return dd.MAX_ROUNDS * call + CLEANUP_TIMEOUT_SECONDS + 60


def case_count(entity_dir: str) -> int:
  """The number of test cases (`tests/case-N`) of an entity, of either side."""
  tests_dir = os.path.join(entity_dir, TESTS_DIR)
  if not os.path.isdir(tests_dir):
    return 0
  return sum(bool(_CASE_DIR_RE.match(name)) for name in os.listdir(tests_dir))


def _iter_case_dirs(entity_dir: str, test_file: str) -> list[tuple[int, str]]:
  """Returns sorted `(case_number, case_dir)` pairs having `test_file`."""
  tests_dir = os.path.join(entity_dir, TESTS_DIR)
  if not os.path.isdir(tests_dir):
    return []
  found = []
  for name in os.listdir(tests_dir):
    m = _CASE_DIR_RE.match(name)
    if not m:
      continue
    case_dir = os.path.join(tests_dir, name)
    if os.path.isfile(os.path.join(case_dir, test_file)):
      found.append((int(m.group(1)), case_dir))
  return sorted(found)


def partition_target_cases(entity_dir: str) -> tuple[list[int], list[int]]:
  """Returns `(eligible, stale_source_cases)` in one pass over `tests/`."""
  eligible: list[int] = []
  stale: list[int] = []
  for n, case_dir in _iter_case_dirs(entity_dir, TARGET_TEST_FILE):
    state = _source_case_state(case_dir)
    if state == "ELIGIBLE":
      eligible.append(n)
    elif state == "STALE":
      stale.append(n)
  return eligible, stale


def find_eligible_cases(entity_dir: str, is_source: bool) -> list[int]:
  """Returns eligible case numbers N for source or PostgreSQL unit tests."""
  if is_source:
    return [n for n, _ in _iter_case_dirs(entity_dir, SOURCE_TEST_FILE)]
  eligible, _ = partition_target_cases(entity_dir)
  return eligible


def _file_size(path: str) -> int:
  try:
    return os.path.getsize(path) if os.path.isfile(path) else 0
  except OSError:
    return 0


def _pg_ddl_error(sql: str, cut_name: str, cut_path: str) -> str | None:
  """Returns an error message if a PostgreSQL CUT DDL cannot be tested."""
  if not sql.strip():
    return f"{cut_name} is empty: {cut_path}"
  if is_comment_only_ddl(sql):
    return (
        f"{cut_name} contains only comments (nothing was converted; convert"
        f" the entity from source.sql): {cut_path}"
    )
  markers = find_conversion_error_markers(sql)
  if markers:
    return f"{cut_name} contains {', '.join(markers)} blocks: {cut_path}"
  return None


def _has_follow_up_cases(entity_dir: str) -> bool:
  plan = _read_json(os.path.join(entity_dir, TEST_PLAN_FILE))
  if not isinstance(plan, dict):
    return False
  descs = plan.get("test_case_descriptions")
  if not isinstance(descs, list):
    return False
  return any(
      isinstance(item, dict)
      and isinstance(item.get("follow_up"), bool)
      and item.get("follow_up")
      for item in descs
  )


def _evaluate_convert_target(
    cm: CacheManager, entity_path: str
) -> tuple[bool, str | None]:
  """Decides whether a SOURCE run should continue to PostgreSQL tests inline.

  Evaluated from the workspace files on disk after `source_result.json` has
  been written, so a partial repair re-run gives the same answer as a full run
  (a run that saves nothing sees the earlier results).

  Args:
    cm: CacheManager for the conversion workspace.
    entity_path: Hierarchical path of the entity.

  Returns:
    `(True, None)` if the entity qualifies for inline target conversion, else
    `(False, reason)`, where `reason` names the limit or condition that
    disqualified it.
  """
  entity_dir = cm.entity_dir_path(entity_path)
  pg_path = os.path.join(entity_dir, "pg.sql")
  if not os.path.isfile(pg_path):
    return False, "no_pg"
  try:
    pg_sql = cm.get_ddl(entity_path, DdlType.PG)
  except (OSError, ValueError):
    return False, "no_pg"
  if _pg_ddl_error(pg_sql, "pg.sql", pg_path):
    return False, "no_pg"

  source_cases = _iter_case_dirs(entity_dir, SOURCE_TEST_FILE)
  if not any(_source_case_state(d) == "ELIGIBLE" for _, d in source_cases):
    return False, "no_passed_cases"

  if _has_follow_up_cases(entity_dir):
    return False, "follow_up_cases"

  if len(source_cases) > CONVERT_TARGET_MAX_CASES:
    return False, "case_count"

  cut_bytes = _file_size(os.path.join(entity_dir, "source.sql")) + _file_size(
      pg_path
  )
  if cut_bytes > CONVERT_TARGET_MAX_CUT_BYTES:
    return False, "cut_bytes"

  try:
    deps = cm.get_ordered_dependencies(entity_path)
  except (OSError, ValueError):
    return False, "bundle_bytes"

  bundle_bytes = cut_bytes
  for dep_id in deps:
    parts = dep_id.split("/")
    if len(parts) <= 1 or parts[-2] in _BUNDLE_IGNORED_TYPES:
      continue
    dep_dir = cm.entity_dir_path(dep_id)
    bundle_bytes += _file_size(os.path.join(dep_dir, "source.sql"))
    if parts[-2] not in _BUNDLE_SOURCE_ONLY_TYPES:
      bundle_bytes += _file_size(os.path.join(dep_dir, "pg.sql"))
  if bundle_bytes > CONVERT_TARGET_MAX_BUNDLE_BYTES:
    return False, "bundle_bytes"

  return True, None


def _failed_case(n: int, stage: str, message: str) -> dict[str, Any]:
  return {
      "n": n,
      "status": "FAILED",
      "duration_ms": 0,
      "error_stage": stage,
      "error_message": message,
      "traceback": None,
  }


def test_fingerprint(text: str) -> str:
  """First 12 hex digits of the SHA-256 of a test file's content."""
  return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _baseline_outdated(path: str, test_hash: str) -> bool:
  """Whether target_baseline.json must be (re)written for this test version.

  True if it is missing or unreadable, or failed with DRIVER_OR_SYNTAX for
  another version of the test file (`test_hash`): that test was broken and has
  been repaired. A baseline that passed or failed on the DDL is kept when the
  test is later adapted, so the defect it caught stays visible.

  Args:
    path: Path to `target_baseline.json`.
    test_hash: Fingerprint of the current test file.

  Returns:
    True if the baseline should be rewritten, False otherwise.
  """
  baseline = _read_json(path)
  if not isinstance(baseline, dict):
    return True
  return (
      baseline.get("test_hash") != test_hash
      and baseline.get("status") == "FAILED"
      and baseline.get("error_stage") == "DRIVER_OR_SYNTAX"
  )


def compare_with_pg(
    cm: CacheManager, entity_path: str, candidate_cases: dict[str, str]
) -> dict[str, list[int]]:
  """Compares a candidate's case results with those of the current pg.sql.

  The results of pg.sql are the ones refinement.json recorded for the version
  with the fingerprint of the current pg.sql (so results of an earlier pg.sql
  never count).

  Args:
    cm: The workspace's CacheManager.
    entity_path: The hierarchical entity path.
    candidate_cases: {"N": "PASSED" | "FAILED"} of the candidate run (without
      environment failures).

  Returns:
    Sorted case numbers: `fixed` (failed on pg.sql, pass on the candidate),
    `regressed` (passed on pg.sql, fail on the candidate), `still_failing`
    (fail on both) and `not_run_on_pg` (no result on the current pg.sql, so
    neither a fix nor a regression can be claimed for them).
  """
  entity_dir = cm.entity_dir_path(entity_path)
  pg_cases: dict[str, str] = {}
  if os.path.isfile(os.path.join(entity_dir, "pg.sql")):
    pg_hash = ddl_fingerprint(cm.get_ddl(entity_path, DdlType.PG))
    data = _read_json(os.path.join(entity_dir, REFINEMENT_FILE))
    versions = data.get("versions") if isinstance(data, dict) else None
    for version in versions if isinstance(versions, list) else []:
      if isinstance(version, dict) and version.get("hash") == pg_hash:
        pg_cases = version.get("cases") or {}
  comparison: dict[str, list[int]] = {
      "fixed": [],
      "regressed": [],
      "still_failing": [],
      "not_run_on_pg": [],
  }
  for n, status in candidate_cases.items():
    before = pg_cases.get(n)
    if before is None:
      key = "not_run_on_pg"
    elif status == "PASSED":
      key = "fixed" if before == "FAILED" else None
    else:
      key = "still_failing" if before == "FAILED" else "regressed"
    if key:
      comparison[key].append(int(n))
  return {key: sorted(cases) for key, cases in comparison.items()}


def _source_job_inputs(
    cm: CacheManager, entity_path: str, source_db: str, deps: list[str]
) -> tuple[list[dict[str, str]], str]:
  """Returns (dependencies, code under test) of a source-engine job."""
  cut_path = os.path.join(cm.entity_dir_path(entity_path), "source.sql")
  if not os.path.isfile(cut_path):
    raise FileNotFoundError(f"source.sql is missing: {cut_path}")
  dependencies = []
  for dep_id in deps:
    if _skip_source_dependency(dep_id, source_db):
      continue
    dep_file = os.path.join(cm.entity_dir_path(dep_id), "source.sql")
    if not os.path.isfile(dep_file):
      cm.append_log_entry(
          "WARNING", f"No DDL found for dependency {dep_id}", entity_path
      )
      continue
    dependencies.append({"path": dep_id, "sql": _read_text(dep_file)})
  return dependencies, _read_text(cut_path)


def _pg_job_inputs(
    cm: CacheManager,
    entity_path: str,
    ddl_type: DdlType,
    prefer_candidates: bool,
    deps: list[str],
) -> tuple[list[dict[str, str]], str]:
  """Returns (dependencies, code under test) of a PostgreSQL job."""
  cut_name = f"{ddl_type.name.lower()}.sql"
  cut_path = os.path.join(cm.entity_dir_path(entity_path), cut_name)
  if not os.path.isfile(cut_path):
    raise FileNotFoundError(f"{cut_name} is missing: {cut_path}")

  dependencies = [
      {"path": dep_id, "sql": sql}
      for dep_id, sql, _ in iter_pg_dependencies(
          cm,
          deps,
          prefer_candidates,
          warn_entity_path=entity_path,
          warn_label="PG DDL",
      )
  ]

  cut_sql = cm.get_ddl(entity_path, ddl_type)
  if err := _pg_ddl_error(cut_sql, cut_name, cut_path):
    raise FileNotFoundError(err)
  return dependencies, cut_sql


def _build_job(
    cm: CacheManager,
    config: dict[str, Any],
    entity_path: str,
    ddl_type: DdlType,
    prefer_candidates: bool,
    engine: str,
    call_id: str,
    password: str,
    best_effort: Collection[str],
    deps: list[str],
    cases: list[int],
) -> dict[str, Any]:
  """Builds the runner job for source-engine or PostgreSQL unit tests.

  A dependency in `best_effort` is marked `optional`: the harness skips it if
  it fails to apply.

  Args:
    cm: CacheManager for the conversion workspace.
    config: Loaded workspace configuration dict.
    entity_path: Hierarchical path of the entity under test.
    ddl_type: Which DDL file to test (`SOURCE`, `PG`, or `CANDIDATE`).
    prefer_candidates: Whether to apply candidate DDLs for dependencies.
    engine: Target engine name (`sqlserver`, `oracle`, or `postgres`).
    call_id: Unique lowercase identifier for temporary databases in this call.
    password: Local database container password.
    best_effort: Collection of best-effort dependency paths marked optional.
    deps: Ordered list of dependency entity paths.
    cases: List of test case numbers to include in the job.

  Returns:
    The JSON-serializable test runner job dict.
  """
  is_source = ddl_type == DdlType.SOURCE
  if is_source:
    dependencies, cut = _source_job_inputs(cm, entity_path, engine, deps)
  else:
    dependencies, cut = _pg_job_inputs(
        cm, entity_path, ddl_type, prefer_candidates, deps
    )
  for dep in dependencies:
    if dep["path"] in best_effort:
      dep["optional"] = True
  entity_dir = cm.get_entity_dir(entity_path)
  test_file = SOURCE_TEST_FILE if is_source else TARGET_TEST_FILE
  job = {
      "mode": "run",
      "engine": engine,
      "call_id": call_id,
      "connection": db_container.test_runner_connection(
          config, engine, password
      ),
      "run": {
          "dependencies": dependencies,
          "cut": cut,
          "cases": [
              {
                  "n": n,
                  "test_source": _read_text(
                      os.path.join(_case_dir(entity_dir, n), test_file)
                  ),
              }
              for n in cases
          ],
          # The source schema that the harness maps to the temporary schema.
          "oracle_schema": (
              decode_name(entity_path.split("/")[0])
              if engine == "oracle"
              else None
          ),
          "case_timeout": CASE_TIMEOUT_SECONDS,
          "parallel": PARALLEL_CASES,
      },
  }
  if is_source:
    job["schema_privileges"] = list(db_container.ORACLE_SCHEMA_PRIVILEGES)
  return job


def _cleanup(cm, config_manager, config, job, entity_path) -> None:
  """Drops temporary databases left by a runner that did not finish."""
  result = db_container.run_test_runner(
      config_manager,
      config,
      {**job, "mode": "cleanup", "run": None},
      CLEANUP_TIMEOUT_SECONDS,
  )
  if result.get("dropped"):
    cm.append_log_entry(
        "INFO",
        f"Dropped leftover temporary databases: {', '.join(result['dropped'])}",
        entity_path,
    )
  if result.get("status") != "OK":
    cm.append_log_entry(
        "WARNING",
        "Cleanup of temporary databases failed:"
        f" {result.get('message') or result.get('errors')}",
        entity_path,
    )


# Diagnostic suffixes appended by test_harness; excluded from discovery text so
# dependency compile errors (also those of skipped best-effort dependencies)
# and DDL snippets are not parsed as missing refs.
_DEP_ERRORS_MARKER = "\nDependencies compiled with errors"
_OFFENDING_SQL_MARKER = "\nOffending SQL:\n"


def _dependency_step(case: dict[str, Any]) -> str | None:
  """The dependency a failed case could not apply, if that is how it failed."""
  m = _DEPENDENCY_FAILURE_RE.match(case.get("error_message") or "")
  return m.group(1) if m and case.get("error_stage") == "DEPENDENCY" else None


def _discovery_text(
    case: dict[str, Any], oracle_schema: str | None, call_id: str
) -> str:
  """A failed case's error text, with Oracle's temporary schema mapped back.

  Only this call's users (`T<call_id>_<n>`) are mapped, never a real name.

  Args:
    case: Failed test case result dict.
    oracle_schema: Source Oracle schema name, or None for non-Oracle engines.
    call_id: Unique identifier of the test runner call.

  Returns:
    Combined error message and traceback text with temporary Oracle user names
    mapped back to `oracle_schema`.
  """
  err = case.get("error_message") or ""
  for marker in (_DEP_ERRORS_MARKER, _OFFENDING_SQL_MARKER):
    err = err.split(marker, 1)[0]
  text = f"{err}\n{case.get('traceback') or ''}"
  if oracle_schema:
    temp_user = re.compile(rf"\bT{re.escape(call_id)}_\d+\b", re.IGNORECASE)
    text = temp_user.sub(oracle_schema, text)
  return text


def _run_with_discovery(
    cm: CacheManager,
    config_manager: ConfigManager,
    config: dict[str, Any],
    entity_path: str,
    build: Callable[[list[str], list[int]], dict[str, Any]],
    deps: list[str],
    to_run: list[int],
    results: dict[int, dict[str, Any]],
    best_effort: set[str],
    check_pending_pg: bool = False,
) -> tuple[dict[str, Any], str | None]:
  """Runs the cases, adding dependencies that failing cases report missing.

  Code reached only at run time (EXEC, dynamic SQL) can need entities that
  dependencies.json lacks: dependency_discovery.retry_with_discovery adds them
  and re-runs the cases that failed on them. `best_effort`: the dependencies
  the harness may skip (shared with `build`).

  Args:
    cm: CacheManager for the conversion workspace.
    config_manager: ConfigManager for the workspace.
    config: Loaded workspace configuration dict.
    entity_path: Hierarchical path of the entity under test.
    build: Callable `(deps, cases) -> job` constructing a runner job dict.
    deps: Initial ordered dependency entity paths.
    to_run: List of test case numbers to run.
    results: Mutable dict populated with `{case_n: case_result}` entries.
    best_effort: Set of best-effort dependency paths the harness may skip.
    check_pending_pg: Whether to check for pending PostgreSQL dependencies.

  Returns:
    Tuple `(discovery_fields, runner_error)` where `runner_error` is None on
    normal completion or an error string if the test runner failed.
  """
  pending = list(to_run)
  runner_error = None
  skipped: set[str] = set()

  def attempt(items: list[str]) -> dd.StepFailure | None:
    nonlocal pending, runner_error
    job = build(items, pending)
    timeout = (
        CASE_TIMEOUT_SECONDS * math.ceil(len(pending) / PARALLEL_CASES)
        + RUNNER_OVERHEAD_SECONDS
    )
    # run_test_runner takes the ConfigManager (it may save the container
    # engine it detects), not the CacheManager.
    outcome = db_container.run_test_runner(config_manager, config, job, timeout)
    if outcome.get("status") != "OK":
      runner_error = outcome.get("message") or "Test runner failed"
      cm.append_log_entry(
          "ERROR", f"Test runner failed: {runner_error}", entity_path
      )
      _cleanup(cm, config_manager, config, job, entity_path)
      return None
    failing = []
    for case in outcome.get("cases", []):
      results[case["n"]] = case
      skipped.update(case.get("skipped_dependencies") or ())
      if case.get("drop_error"):
        cm.append_log_entry(
            "WARNING",
            f"Failed to drop temporary database {case.get('database')}:"
            f" {case['drop_error']}",
            entity_path,
        )
      if case.get("status") == "FAILED" and case.get("error_stage") not in (
          "ASSERTION",
          "ENVIRONMENT",
      ):
        text = _discovery_text(
            case, job["run"]["oracle_schema"], job["call_id"]
        )
        if dd.references_in(text):
          failing.append((case, text))
    # Only the cases that failed on a missing object run again.
    pending = [case["n"] for case, _ in failing]
    if not failing:
      return None

    step, text = _dependency_step(failing[0][0]), failing[0][1]
    if not step:
      # Failures of the code under test (in the same routine) share one step:
      # give discovery the missing objects of them all, so one it cannot
      # resolve does not hide the others.
      owner = dd.context_routine(text)
      text = "\n".join(
          t
          for c, t in failing
          if not _dependency_step(c) and dd.context_routine(t) == owner
      )
    return dd.StepFailure(
        step=step,
        text=text,
        referenced_by=step or entity_path,
        found_by="unit_test",
    )

  _, discovery = dd.retry_with_discovery(
      cm,
      list(deps),
      attempt,
      present=set(deps) | {entity_path},
      log=lambda message: cm.append_log_entry("INFO", message, entity_path),
      # PostgreSQL runs: a callee reached only at run time (dynamic SQL) that
      # is still converting is reported in pending_dependencies (defer).
      check_pending_pg=check_pending_pg,
      defer_owner=entity_path,
      best_effort=best_effort,
      skipped=skipped,
  )
  return discovery, runner_error


def run_unit_tests(
    *,
    entity_path: str,
    ddl_type: DdlType,
    cm: CacheManager,
    test_cases: list[int] | None = None,
    prefer_candidates: bool = False,
    no_save: bool = False,
) -> int:
  """Runs an entity's Python unit tests, prints JSON, and returns exit code.

  With `prefer_candidates` (workspace operation candidate preview) or `no_save`
  (a read-only check, e.g. a baseline comparison), nothing is written to tests/
  or refinement.json.

  Args:
    entity_path: Hierarchical path of the entity under test.
    ddl_type: Which DDL file to test (`SOURCE`, `PG`, or `CANDIDATE`).
    cm: CacheManager for the conversion workspace.
    test_cases: Optional subset of test case numbers to run.
    prefer_candidates: Whether to apply candidate DDLs for dependencies.
    no_save: If True, do not persist results to `tests/` or `refinement.json`.

  Returns:
    Process exit status code (`EXIT_ALL_PASSED`, `EXIT_SOME_FAILED`, or
    `EXIT_NOT_RUN`).
  """
  config_manager = ConfigManager(cm.workspace_dir)
  config = config_manager.load_config()
  is_source = ddl_type == DdlType.SOURCE
  source_db = (
      str((config.get("workspace") or {}).get("source_database") or "sqlserver")
      .strip()
      .lower()
  )
  engine_label = source_db if is_source else "postgres"
  test_file = SOURCE_TEST_FILE if is_source else TARGET_TEST_FILE
  result_file = SOURCE_RESULT_FILE if is_source else TARGET_RESULT_FILE
  persist = not prefer_candidates and not no_save
  save_results = ddl_type in (DdlType.SOURCE, DdlType.PG) and persist
  # Keep 'PG' in conversion_log.txt reserved for pg_syntax_test compilation
  # runs.
  log_kind = "SOURCE" if is_source else f"TARGET_{ddl_type.name}"

  entity_dir = cm.get_entity_dir(entity_path)
  cut_path = os.path.join(entity_dir, f"{ddl_type.name.lower()}.sql")
  # The PostgreSQL DDL version under test, for refinement.json.
  cut_ddl = (
      None
      if is_source or not os.path.isfile(cut_path)
      else cm.get_ddl(entity_path, ddl_type)
  )
  stale_source_cases: list[int] = []
  if test_cases is not None:
    cases = sorted(set(test_cases))
  elif is_source:
    cases = find_eligible_cases(entity_dir, True)
  else:
    cases, stale_source_cases = partition_target_cases(entity_dir)

  label = ", ".join(str(n) for n in cases) or "none"
  cm.append_log_entry(
      "INFO",
      f"Starting test execution with DDL type: {log_kind} (test cases:"
      f" {label}; {engine_label}, test runner container)",
      entity_path=entity_path,
  )

  results: dict[int, dict[str, Any]] = {}
  # Test file fingerprint of each case that runs.
  test_hashes: dict[int, str] = {}
  for n in cases:
    case_dir = _case_dir(entity_dir, n)
    test_path = os.path.join(case_dir, test_file)
    if not os.path.isfile(test_path):
      results[n] = _failed_case(
          n,
          "ENVIRONMENT",
          f"Test file not found: {TESTS_DIR}/case-{n}/{test_file}",
      )
    elif not is_source and _source_case_state(case_dir) == "STALE":
      stale_source_cases.append(n)
      results[n] = _failed_case(
          n,
          "ENVIRONMENT",
          f"Source test {TESTS_DIR}/case-{n}/{SOURCE_TEST_FILE} no longer"
          " matches the version that passed; the case is excluded because its"
          " converted test is frozen to that version.",
      )
    else:
      try:
        test_hashes[n] = test_fingerprint(_read_text(test_path))
      except (OSError, ValueError):
        pass  # The run reports the unreadable file.
  stale_set = set(stale_source_cases)
  to_run = [n for n in cases if n not in results]
  discovery: dict[str, Any] = {}

  if to_run:
    call_id = "".join(
        random.choice(string.ascii_lowercase) for _ in range(CALL_ID_LENGTH)
    )
    try:
      password = config_manager.require_db_password()
      if is_source and source_db not in db_container.SOURCE_TEST_DBS:
        raise ValueError(
            f"Unsupported workspace.source_database: {source_db!r}"
        )
      deps = cm.get_ordered_dependencies(entity_path)
      best_effort = cm.get_best_effort_dependencies(entity_path, deps)
      build = functools.partial(
          _build_job,
          cm,
          config,
          entity_path,
          ddl_type,
          prefer_candidates,
          engine_label,
          call_id,
          password,
          best_effort,
      )
      job = build(deps, to_run)  # Validates the code under test up front.
    except FileNotFoundError as e:
      job, stage, message = None, "CODE_UNDER_TEST", str(e)
    except (ValueError, OSError) as e:
      job, stage, message = None, "ENVIRONMENT", str(e)

    if job is None:
      for n in to_run:
        results[n] = _failed_case(n, stage, message)
    else:
      discovery, runner_error = _run_with_discovery(
          cm,
          config_manager,
          config,
          entity_path,
          build,
          deps,
          to_run,
          results,
          best_effort,
          check_pending_pg=ddl_type != DdlType.SOURCE,
      )
      for n in to_run:
        results.setdefault(
            n,
            _failed_case(
                n,
                "ENVIRONMENT",
                runner_error or "No result from the test runner",
            ),
        )

  def write_json(what: str, n: int, path: str, record: dict[str, Any]) -> None:
    try:
      atomic_write_json(path, record)
    except OSError as e:
      cm.append_log_entry(
          "ERROR", f"Failed to write {what} for case-{n}: {e}", entity_path
      )

  summary = []
  kind_tag = "Source" if is_source else f"Target ({ddl_type.name})"
  for n in cases:
    case = results[n]
    entry = {
        "n": n,
        "status": case["status"],
        "error_stage": case.get("error_stage"),
        "error_message": case.get("error_message"),
        "duration_ms": case.get("duration_ms"),
    }
    if not is_source and case["status"] != "PASSED" and case.get("traceback"):
      entry["traceback"] = case["traceback"][-2000:]
    summary.append(entry)

    record = {
        key: case.get(key)
        for key in (
            "status",
            "duration_ms",
            "error_stage",
            "error_message",
            "traceback",
        )
    }
    case_dir = _case_dir(entity_dir, n)
    # A converted case stays frozen to the test_source.py it passed with, even
    # when that file can no longer be read.
    frozen_hash = _frozen_source_hash(case_dir) if is_source else None
    if is_source and (frozen_hash or n in test_hashes):
      record["test_hash"] = frozen_hash or test_hashes[n]
      changed = n in test_hashes and test_hashes[n] != frozen_hash
      if save_results and frozen_hash and changed:
        cm.append_log_entry(
            "WARNING",
            f"case-{n}: {SOURCE_TEST_FILE} changed after {TARGET_TEST_FILE} was"
            " written; the case stays stale for PostgreSQL runs",
            entity_path,
        )
    if (
        save_results
        and n not in stale_set
        and os.path.isfile(os.path.join(case_dir, test_file))
    ):
      write_json("result", n, os.path.join(case_dir, result_file), record)
    # The first PostgreSQL run of a case is its baseline. It is replaced only
    # when the test file changed since (a repaired test: its earlier failure
    # was the test's, not the DDL's).
    baseline_path = os.path.join(case_dir, TARGET_BASELINE_FILE)
    if (
        not is_source
        and persist
        and n in test_hashes
        and case.get("error_stage") != "ENVIRONMENT"
        and _baseline_outdated(baseline_path, test_hashes[n])
    ):
      record.update(ddl_type=ddl_type.name, test_hash=test_hashes[n])
      write_json("baseline", n, baseline_path, record)
    if case["status"] == "PASSED":
      outcome = "PASSED."
    else:
      first_line = "".join((case.get("error_message") or "").splitlines()[:1])
      outcome = f"FAILED [{case.get('error_stage')}]: {first_line}"
    cm.append_log_entry(
        "INFO",
        f"Result: {kind_tag} test case 'case-{n}' {outcome}",
        entity_path,
    )

  passed = sum(1 for c in summary if c["status"] == "PASSED")
  failed = len(summary) - passed
  output: dict[str, Any] = {
      "passed": passed,
      "failed": failed,
      "cases": summary,
      **discovery,
  }
  if stale_set:
    output["stale_source_cases"] = sorted(stale_set)
    cm.append_log_entry(
        "WARNING",
        f"Skipped stale source case(s) {output['stale_source_cases']}:"
        " test_source.py does not match the version that passed",
        entity_path,
    )
  if is_source:
    convert_target, convert_reason = _evaluate_convert_target(cm, entity_path)
    output["convert_target"] = convert_target
    if convert_reason:
      output["convert_target_reason"] = convert_reason
  if not cases:
    output["error"] = (
        f"No eligible tests found in {TESTS_DIR}/case-N/{test_file}"
    )
  history_cases = {
      str(c["n"]): c["status"]
      for c in summary
      if not (c["status"] == "FAILED" and c["error_stage"] == "ENVIRONMENT")
  }
  if not is_source and persist and cut_ddl is not None and history_cases:
    cm.update_refinement(
        entity_path,
        {
            "tool": "unit_test",
            "ddl_hash": ddl_fingerprint(cut_ddl),
            "cases": history_cases,
        },
    )
  if ddl_type == DdlType.CANDIDATE and persist and history_cases:
    output["vs_pg"] = compare_with_pg(cm, entity_path, history_cases)
  print("---TEST_RESULTS_JSON---")
  print(json.dumps(output, indent=2))
  print("---END_TEST_RESULTS_JSON---")
  cm.append_log_entry(
      "INFO",
      f"Finished test execution with DDL type: {log_kind} (test cases:"
      f" {label}) with status: {passed} passed, {failed} failed",
      entity_path=entity_path,
  )
  if not cases or all(c["error_stage"] == "ENVIRONMENT" for c in summary):
    return EXIT_NOT_RUN
  return EXIT_ALL_PASSED if failed == 0 else EXIT_SOME_FAILED


def main():
  """Main CLI entrypoint for running an entity's Python unit tests."""
  parser = argparse.ArgumentParser(
      description="Run generated Python unit tests (source or PostgreSQL)."
  )
  parser.add_argument("--workspace_dir", required=True)
  parser.add_argument("--workspace_id", required=True)
  parser.add_argument("--entity_path", required=True)
  parser.add_argument(
      "--ddl_type",
      required=True,
      choices=[t.name for t in DdlType],
      help="SOURCE (source.sql), PG (pg.sql) or CANDIDATE (candidate.sql).",
  )
  parser.add_argument(
      "--test_cases",
      help=(
          "Comma-separated test case numbers N (tests/case-N) to force re-run."
      ),
  )
  parser.add_argument(
      "--prefer_candidates",
      action="store_true",
      help=(
          "PG/CANDIDATE only: apply dependencies from candidate.sql if present."
      ),
  )
  parser.add_argument(
      "--no_save",
      action="store_true",
      help="Read-only check: write nothing to tests/ or refinement.json.",
  )
  args = parser.parse_args()
  test_cases = None
  if args.test_cases:
    try:
      test_cases = [int(n) for n in args.test_cases.split(",") if n.strip()]
    except ValueError:
      parser.error("--test_cases must be comma-separated integers")
  sys.exit(
      run_unit_tests(
          entity_path=args.entity_path,
          ddl_type=DdlType[args.ddl_type],
          cm=CacheManager(args.workspace_dir, args.workspace_id),
          test_cases=test_cases,
          prefer_candidates=args.prefer_candidates,
          no_save=args.no_save,
      )
  )


if __name__ == "__main__":
  main()
