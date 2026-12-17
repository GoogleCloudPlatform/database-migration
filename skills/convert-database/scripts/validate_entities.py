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

"""Validates a set of entities for a workspace operation, with compact output.

Workspace operations change some entities (candidate.sql) and must re-test
every entity that depends on them. This script runs those checks in one call
and returns one short record per entity, so the agent that coordinates the
operation never loads DDLs, test files or long tool outputs.

For each entity (reported in dependency order; up to MAX_PARALLEL at a time):
  - the code under test is `candidate.sql` if the entity has one (a changed
    entity), else `pg.sql`;
  - `pg_syntax_validation.py` runs on it with `--prefer_candidates`
    (dependencies are applied from their candidate.sql when they have one);
  - `unit_test_code.py` runs the same way when the entity has eligible
    PostgreSQL unit tests (tests/case-N/test_target.py). With
    --prefer_candidates it saves nothing in tests/.
  - When a check fails, the same check runs on the entity's baseline `pg.sql`
    without `--prefer_candidates` (unit tests with `--no_save`), and the entity
    is labeled `pre_existing` when every failure also occurs there.

With `--persist_results` (after the accepted candidates were promoted), the
checks run on `pg.sql` without `--prefer_candidates`, so unit test results are
saved to target_result.json; no baseline comparison is made.

Prints `{passed, failed, pre_existing, entities: [...]}` between
`---TEST_RESULTS_JSON---` and `---END_TEST_RESULTS_JSON---`. Exit code: 0 if
every entity passed, 1 otherwise.
"""

import argparse
import concurrent.futures
import json
import math
import os
import re
import subprocess
import sys
from typing import Any

from cache_manager import CacheManager
from cache_manager import CANDIDATE_FILE
import unit_test_code

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
MAX_PARALLEL = 4
COMPILE_TIMEOUT_SECONDS = 300  # pg_syntax_validation.py
MAX_ERROR_CHARS = 400
MAX_FAILURE_CHARS = 240
# Line numbers shift between versions of a DDL: ignore them when comparing.
_LINE_NUMBER_RE = re.compile(r"\b(line|File Line|LINE)\s+\d+", re.IGNORECASE)
# Candidate checks read candidate.sql while baseline checks read pg.sql.
_DDL_FILE_RE = re.compile(
    r"(?:^|(?<=[/\\(\s]))(?:candidate|pg)\.sql(?=[):,\s]|$)"
)


def _short(text: str | None, limit: int) -> str:
  text = (text or "").strip()
  return text if len(text) <= limit else text[: limit - 3] + "..."


def _run(
    script: str, args: list[str], timeout: int = COMPILE_TIMEOUT_SECONDS
) -> dict[str, Any]:
  """Runs a test script and returns the JSON between its result markers."""
  try:
    proc = subprocess.run(
        [sys.executable, os.path.join(SCRIPTS_DIR, script), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
  except subprocess.TimeoutExpired:
    return {
        "overall_status": "FATAL_ENV_ERROR",
        "status": "ERROR",
        "error": f"{script} timed out after {timeout}s",
    }
  head, end_sep, _ = proc.stdout.rpartition("\n---END_TEST_RESULTS_JSON---")
  _, sep, body = (
      head.rpartition("---TEST_RESULTS_JSON---\n") if end_sep else ("", "", "")
  )
  if not sep or not end_sep:
    return {
        "overall_status": "FATAL_ENV_ERROR",
        "status": "ERROR",
        "error": _short(proc.stdout + proc.stderr, MAX_ERROR_CHARS),
    }
  try:
    return json.loads(body)
  except json.JSONDecodeError as e:
    return {
        "overall_status": "FATAL_ENV_ERROR",
        "status": "ERROR",
        "error": str(e),
    }


def _normalize_error_line(line: str) -> str:
  line = _DDL_FILE_RE.sub("DDL.sql", line)
  return _LINE_NUMBER_RE.sub(r"\1 N", line).strip()


def _error_signature(error: str | None) -> str:
  """Normalized diagnostic signature of a pg_syntax_test error.

  Normalizes line numbers and `candidate.sql` vs `pg.sql` filenames. For
  header-only first lines (such as `plpgsql_check failed ...:`), includes the
  non-indented diagnostic lines that follow so distinct errors do not collide.

  Args:
    error: Raw error text from pg_syntax_test, or None.

  Returns:
    Normalized diagnostic signature string.
  """
  base_error = (error or "").split("\nOffending SQL:\n", 1)[0]
  lines = base_error.strip().splitlines()
  if not lines:
    return ""
  first = _normalize_error_line(lines[0])
  if first.endswith(":") and len(lines) > 1:
    details = [
        _normalize_error_line(line)
        for line in lines[1:]
        if line.strip() and not line[0].isspace()
    ]
    if not details:
      details = [
          _normalize_error_line(line) for line in lines[1:] if line.strip()
      ][:1]
    return "\n".join([first, *details])
  return first


def _compile_summary(res: dict[str, Any]) -> dict[str, Any]:
  out = {"status": res.get("overall_status")}
  if res.get("overall_status") != "SUCCESS":
    out["error"] = _short(res.get("error"), MAX_ERROR_CHARS)
  return out


def _tests_summary(res: dict[str, Any]) -> dict[str, Any]:
  """Builds a compact summary dict from a unit_test result payload."""
  out = {"passed": res.get("passed", 0), "failed": res.get("failed", 0)}
  failures = [
      {
          "n": c.get("n"),
          "error_stage": c.get("error_stage"),
          "error": _short(
              "".join((c.get("error_message") or "").splitlines()[:1]),
              MAX_FAILURE_CHARS,
          ),
      }
      for c in res.get("cases", [])
      if c.get("status") != "PASSED"
  ]
  if failures:
    out["failures"] = failures
  if res.get("error"):
    out["error"] = _short(res["error"], MAX_ERROR_CHARS)
  if res.get("stale_source_cases"):
    out["stale_source_cases"] = res["stale_source_cases"]
  return out


def _discovery(*results: dict[str, Any]) -> dict[str, Any]:
  """Collects unique discovered dependencies and unresolved references."""
  out = {}
  for key, field in (
      ("discovered_dependencies", "entity_path"),
      ("unresolved_references", "reference"),
  ):
    values = {}
    for res in results:
      for item in res.get(key) or []:
        if v := item.get(field):
          values[v] = None
    if values:
      out[key] = list(values)
  return out


def _failing_cases(res: dict[str, Any]) -> set[tuple[Any, Any, str]]:
  """(case, error stage, error signature) of each failing case.

  The signature tells a case that fails differently on the candidates from one
  that fails the same way on the baseline; each run's temporary database name
  (`tmp_<call_id>_<n>`, see test_harness.py) is left out of it.

  Args:
    res: Unit test result payload dict.

  Returns:
    Set of `(case_number, error_stage, error_signature)` tuples for failing
    cases.
  """
  return {
      (
          c.get("n"),
          c.get("error_stage"),
          re.sub(
              rf"\btmp_[a-z]{{{unit_test_code.CALL_ID_LENGTH}}}_{c.get('n')}\b",
              "tmp_DB",
              _error_signature(c.get("error_message")),
          ),
      )
      for c in res.get("cases", [])
      if c.get("status") != "PASSED"
  }


def validate_entity(
    cm: CacheManager, entity_path: str, persist_results: bool
) -> dict[str, Any]:
  """Runs the checks of one entity and returns its compact record."""
  entity_dir = cm.entity_dir_path(entity_path)
  has_candidate = os.path.isfile(os.path.join(entity_dir, CANDIDATE_FILE))
  ddl_type = "CANDIDATE" if has_candidate and not persist_results else "PG"
  base_args = [
      "--workspace_dir",
      cm.workspace_dir,
      "--workspace_id",
      cm.workspace_id,
      "--entity_path",
      entity_path,
  ]
  flags = [] if persist_results else ["--prefer_candidates"]
  check_args = base_args + ["--ddl_type", ddl_type] + flags

  record: dict[str, Any] = {"entity_path": entity_path, "ddl_type": ddl_type}
  if persist_results and has_candidate:
    record["note"] = "candidate.sql still present; pg.sql was tested"
  compile_res = _run("pg_syntax_validation.py", check_args)
  record["compile"] = _compile_summary(compile_res)
  compiles = compile_res.get("overall_status") == "SUCCESS"

  eligible, stale = unit_test_code.partition_target_cases(entity_dir)
  has_tests = bool(eligible)
  tests_timeout = unit_test_code.run_timeout_seconds(len(eligible))
  tests_res: dict[str, Any] = {}
  if has_tests:
    tests_res = _run("unit_test_code.py", check_args, tests_timeout)
    record["tests"] = _tests_summary(tests_res)
  elif stale:
    # Every source-derived case is stale: nothing to run, but report them.
    record["tests"] = {"passed": 0, "failed": 0, "stale_source_cases": stale}
  tests_ok = not has_tests or (
      tests_res.get("failed", 1) == 0 and not tests_res.get("error")
  )
  record.update(_discovery(compile_res, tests_res))

  if compiles and tests_ok:
    record["status"] = "passed"
    return record
  record["status"] = "failed"
  # An environment error or timeout says nothing about the DDL: never compare
  # it with a baseline (that would fail the same way and pass as pre-existing).
  if (
      compile_res.get("failed_stage") == "ENVIRONMENT"
      or compile_res.get("overall_status") == "FATAL_ENV_ERROR"  # _run
      or tests_res.get("overall_status") == "FATAL_ENV_ERROR"  # _run
      or any(
          stage == "ENVIRONMENT" for _, stage, _ in _failing_cases(tests_res)
      )
  ):
    record["environment_error"] = True
  if persist_results or record.get("environment_error"):
    return record

  # Baseline: the same failing checks on pg.sql, without candidates.
  baseline: dict[str, Any] = {}
  pre_existing = True
  if not compiles:
    base_compile = _run(
        "pg_syntax_validation.py", base_args + ["--ddl_type", "PG"]
    )
    baseline["compile"] = _compile_summary(base_compile)
    pre_existing = base_compile.get("overall_status") != "SUCCESS" and (
        _error_signature(base_compile.get("error"))
        == _error_signature(compile_res.get("error"))
    )
  if has_tests and not tests_ok:
    base_tests = _run(
        "unit_test_code.py",
        base_args + ["--ddl_type", "PG", "--no_save"],
        tests_timeout,
    )
    baseline["tests"] = _tests_summary(base_tests)
    current = _failing_cases(tests_res)
    pre_existing = (
        pre_existing and bool(current) and current <= _failing_cases(base_tests)
    )
  record["baseline"] = baseline
  if pre_existing:
    record["status"] = "pre_existing"
  return record


def dependency_order(cm: CacheManager, entity_paths: list[str]) -> list[str]:
  """Sorts the entities so each comes after the given entities it needs."""
  given = list(dict.fromkeys(entity_paths))
  needs = {
      e: set(cm.get_ordered_dependencies(e)) & set(given) - {e} for e in given
  }
  ordered: list[str] = []
  remaining = list(given)
  while remaining:
    ready = [e for e in remaining if needs[e] <= set(ordered)]
    if not ready:  # a cycle: keep the input order for the rest
      ready = remaining[:1]
    for e in ready:
      ordered.append(e)
      remaining.remove(e)
  return ordered


def timeout_seconds(cm: CacheManager, entity_paths: list[str]) -> int:
  """The longest a run over `entity_paths` can take.

  Each entity runs its checks at most twice (on the candidates, then on the
  baseline), MAX_PARALLEL entities at a time.

  Args:
    cm: CacheManager for the conversion workspace.
    entity_paths: List of entity paths to validate.

  Returns:
    Upper-bound timeout in seconds.
  """
  per_entity = max(
      2
      * (
          COMPILE_TIMEOUT_SECONDS
          + unit_test_code.run_timeout_seconds(
              len(
                  unit_test_code.partition_target_cases(cm.entity_dir_path(e))[
                      0
                  ]
              )
          )
      )
      for e in entity_paths
  )
  return math.ceil(len(entity_paths) / MAX_PARALLEL) * per_entity + 60


def validate_entities(
    cm: CacheManager, entity_paths: list[str], persist_results: bool = False
) -> dict[str, Any]:
  """Validates `entity_paths` in dependency order and returns summary counts."""
  ordered = dependency_order(cm, entity_paths)
  with concurrent.futures.ThreadPoolExecutor(MAX_PARALLEL) as pool:
    records = list(
        pool.map(lambda e: validate_entity(cm, e, persist_results), ordered)
    )
  counts = {
      s: sum(r["status"] == s for r in records)
      for s in ("passed", "failed", "pre_existing")
  }
  return {**counts, "entities": records}


def main() -> int:
  parser = argparse.ArgumentParser(
      description="Validate entities of a workspace operation (compact)."
  )
  parser.add_argument("--workspace_dir", required=True)
  parser.add_argument("--workspace_id", required=True)
  parser.add_argument(
      "--entity_path", action="append", required=True, dest="entity_paths"
  )
  parser.add_argument(
      "--persist_results",
      action="store_true",
      help="Test pg.sql without candidates and save unit test results.",
  )
  args = parser.parse_args()
  cm = CacheManager(args.workspace_dir, args.workspace_id)
  result = validate_entities(cm, args.entity_paths, args.persist_results)
  cm.append_log_entry(
      "Workspace Operation",
      f"validate_entities ({len(result['entities'])} entities"
      f"{', persist_results' if args.persist_results else ''}):"
      f" {result['passed']} passed, {result['failed']} failed,"
      f" {result['pre_existing']} pre-existing",
  )
  print("---TEST_RESULTS_JSON---")
  print(json.dumps(result, indent=2))
  print("---END_TEST_RESULTS_JSON---")
  return 0 if result["passed"] == len(result["entities"]) else 1


if __name__ == "__main__":
  sys.exit(main())
