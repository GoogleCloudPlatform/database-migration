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

"""Verifies connectivity to the local database containers.

PostgreSQL is always checked, from the host. With `--source sqlserver|oracle`,
the source-database container is checked too, from a throwaway test runner
container on the internal test network (the same path the generated tests
use), so the host needs no source-database driver. When `db_container.py start`
attaches postgres-dev to the test network (db_container.pg_test_runner_enabled:
`conversion.generate_tests`, `conversion.always_generate_tests_for_changes` or
`--with_test_runner`), PostgreSQL is also checked from a test runner container
(result `postgres_test_runner`). Every check logs in as the non-admin
validation login that `db_container.py start` provisions, and fails if that
login has admin rights or lacks the privileges the skill relies on.

Prints one JSON object with a result per check; exits 1 if any check fails.
"""

import argparse
import json
import sys
from typing import Any

from config_manager import ConfigManager
from config_manager import normalize_postgres_version
import db_container
from pg_executor import PGExecutor

SOURCE_CHECK_TIMEOUT_SECONDS = 120


def _ok(message: str) -> dict[str, str]:
  return {"status": "SUCCESS", "message": message}


def _failed(message: str) -> dict[str, str]:
  return {"status": "FAILED", "message": message}


def check_postgres(workspace_dir: str) -> dict[str, str]:
  """Checks the non-superuser validation role that pg_syntax_test uses.

  `db_container.py start --db postgres` provisions the role and the template1
  extensions.

  Args:
    workspace_dir: Path to the project workspace directory.

  Returns:
    A status dict with `status` ('SUCCESS' or 'FAILED') and `message`.
  """
  pg_exec = PGExecutor(workspace_dir)
  db_name = pg_exec.pg_config.get("maintenance_db", "postgres")
  res = pg_exec.execute_sql(
      db_name,
      "SELECT rolsuper FROM pg_roles WHERE rolname = current_user;",
  ).strip()
  if res.startswith("ERROR"):
    return _failed(res)
  if res != "False":
    return _failed(
        f"Validation role '{pg_exec.user}' must not be a superuser"
        f" (rolsuper={res})."
    )
  configured_ver = normalize_postgres_version(pg_exec.pg_config.get("version"))
  if configured_ver != "latest":
    ver_res = pg_exec.execute_sql(db_name, "SHOW server_version_num;").strip()
    if ver_res.startswith("ERROR"):
      return _failed(ver_res)
    try:
      actual_major = int(ver_res) // 10000
    except ValueError:
      return _failed(f"Unexpected PostgreSQL server_version_num: {ver_res!r}")
    if actual_major != int(configured_ver):
      return _failed(
          f"Running PostgreSQL major version {actual_major} does not match"
          f" configured test_containers.postgres.version {configured_ver}; run"
          " db_container.py start --db postgres."
      )
  extensions = sorted(db_container.POSTGRES_TEMPLATE_EXTENSIONS)
  res = pg_exec.execute_sql(
      "template1",
      "SELECT string_agg(extname, ',' ORDER BY extname) FROM pg_extension"
      f" WHERE extname IN ({', '.join(repr(e) for e in extensions)});",
  ).strip()
  if res.startswith("ERROR"):
    return _failed(res)
  if res != ",".join(extensions):
    return _failed(
        f"template1 is missing required extensions (found: '{res}'); run"
        " db_container.py start --db postgres."
    )
  return _ok(
      "Connected successfully to PostgreSQL as non-superuser role"
      f" '{pg_exec.user}'."
  )


def check_source(
    cm: ConfigManager, config: dict[str, Any], key: str
) -> dict[str, str]:
  """Checks the validation login of database `key` from the test runner.

  `key` is a source database, or `postgres` (as the generated target tests
  reach it).

  Args:
    cm: ConfigManager for the workspace.
    config: Loaded workspace configuration dict.
    key: Database key to check (source engine name or 'postgres').

  Returns:
    A status dict with `status` ('SUCCESS' or 'FAILED') and `message`.
  """
  connection = db_container.test_runner_connection(
      config, key, cm.require_db_password()
  )
  result = db_container.run_test_runner(
      cm,
      config,
      {"mode": "check", "engine": key, "connection": connection},
      SOURCE_CHECK_TIMEOUT_SECONDS,
  )
  if result.get("status") == "OK":
    return _ok(
        f"Connected successfully to {key} from the test runner as non-admin"
        f" login '{connection['user']}'."
    )
  return _failed(
      result.get("message") or f"{key} check failed in the test runner."
  )


def main():
  parser = argparse.ArgumentParser(
      description="Verify connectivity to the local database containers."
  )
  parser.add_argument(
      "--workspace_dir", default=".", help="Project workspace directory."
  )
  parser.add_argument(
      "--source",
      choices=list(db_container.SOURCE_TEST_DBS),
      help="Also check this source-database container (from the test runner).",
  )
  parser.add_argument(
      "--with_test_runner",
      action="store_true",
      help=(
          "Also check PostgreSQL from the dms-test-runner container even when"
          " conversion.generate_tests is false."
      ),
  )
  args = parser.parse_args()
  cm = ConfigManager(args.workspace_dir)
  try:
    config = cm.load_config()
  except Exception as e:  # pylint: disable=broad-exception-caught
    # No check can run without the configuration (e.g. dms-conversion.yaml is
    # missing): every requested check fails with that error.
    requested = (
        "postgres",
        "postgres_test_runner" if args.with_test_runner else None,
        args.source,
    )
    failed = {k: _failed(str(e)) for k in requested if k}
    print(json.dumps(failed, indent=2))
    sys.exit(1)

  checks = {"postgres": lambda: check_postgres(args.workspace_dir)}
  # The runner check is meaningful only when postgres-dev joins its network.
  if db_container.pg_test_runner_enabled(config, args.with_test_runner):
    checks["postgres_test_runner"] = lambda: check_source(
        cm, config, "postgres"
    )
  if args.source:
    checks[args.source] = lambda: check_source(cm, config, args.source)

  results = {}
  for name, check in checks.items():
    try:
      results[name] = check()
    except ModuleNotFoundError as e:
      # Keep the exact text: the top-level agent fixes prerequisites from it.
      results[name] = _failed(f"ModuleNotFoundError: {e}")
    except Exception as e:  # pylint: disable=broad-exception-caught
      results[name] = _failed(str(e))

  print(json.dumps(results, indent=2))
  if any(r["status"] != "SUCCESS" for r in results.values()):
    sys.exit(1)


if __name__ == "__main__":
  main()
