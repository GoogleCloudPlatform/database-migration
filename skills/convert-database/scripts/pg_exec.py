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

r"""A minimal psql alternative for the local validation PostgreSQL container.

Usage:
  python3 pg_exec.py --workspace_dir DIR --workspace_id ID [--db NAME]
                     --file PATH [--file PATH ...]

The files run one after the other, in the order given, over the same connection
(e.g. all dependency DDLs, then the code under test, then a test script). SQL is
accepted only from files, never from the command line, so SQL text never shows
up in process listings and has no size limit. Every file must be inside the
conversion workspace tree,
`{workspace_dir}/conversion-workspaces/{workspace_id}/`.

Database:
  - Without --db, an isolated temporary database (`tmp_exec_*`) is created for
    the run and dropped afterwards, whether the run passed or failed.
  - With --db, the files run in that existing database, which the caller owns.
    It must not be `postgres`, `public`, `template0` or `template1`.

Each file is sent to the server verbatim, as one query string (it may hold
several statements). Unlike psql:
  - Nothing is interpreted on the client side: no backslash meta-commands
    (`\!`, `\i`, ...), no variable interpolation. File content is untrusted
    data and can never run a command on the host.
  - The password is read from `db_temp_password.txt` next to
  dms-conversion.yaml;
    it is never taken from the command line, the environment, or printed.
  - It always connects as the non-superuser validation role
    (`test_containers.postgres.validator_user`, default `dms_validator`).

Each statement runs in autocommit mode, with a 15s statement timeout. Execution
stops at the first error (like psql's ON_ERROR_STOP). The output shows every
result set, server notices, and errors with SQLSTATE, DETAIL, HINT, CONTEXT and
the offending line of the file.

Missing dependencies (see dependency_discovery.py): if a file stops because an
object that is an entity of the tree does not exist, the entity's pg.sql (with
its own dependencies) is inserted before that file, labeled `[discovered]`, and
the run is repeated in a new temporary database; only the last run's output is
shown. With --db, the entities are only suggested. The details are printed as
JSON between `---DISCOVERY_JSON---` and `---END_DISCOVERY_JSON---`.

Exit codes: 0 = success, 1 = SQL error, 2 = usage / connection / setup error.
"""

import argparse
import contextlib
import io
import json
import os
import re
import sys

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
# pylint: disable=g-import-not-at-top
try:
  import psycopg
except ImportError:
  print("ERROR: the psycopg package is not installed.", file=sys.stderr)
  sys.exit(2)
from cache_manager import CacheManager
from cache_manager import check_workspace_id
import dependency_discovery as dd
from pg_executor import PGExecutor
from pg_executor import random_db_name

# pylint: enable=g-import-not-at-top

MAX_ROWS = 200
MAX_CELL = 300
# Databases a caller may never run SQL in.
RESERVED_DBS = ("postgres", "public", "template0", "template1")


class _UsageError(Exception):
  """A request that cannot run (bad arguments, files or environment)."""


def _cell(val) -> str:
  text = "NULL" if val is None else str(val)
  return text if len(text) <= MAX_CELL else text[: MAX_CELL - 3] + "..."


def _print_result(cursor) -> None:
  """Prints the current result set, or the command status."""
  if cursor.description is None:
    if cursor.statusmessage:
      print(cursor.statusmessage)
    return
  cols = [d.name for d in cursor.description]
  rows = cursor.fetchall()
  print(" | ".join(cols))
  for row in rows[:MAX_ROWS]:
    print(" | ".join(_cell(v) for v in row))
  if len(rows) > MAX_ROWS:
    print(f"... ({len(rows) - MAX_ROWS} more rows not shown)")
  print(f"({len(rows)} row{'s' if len(rows) != 1 else ''})")


def _line_window(sql: str, line_no: int, context: int = 2) -> str:
  lines = sql.splitlines()
  start = max(1, line_no - context)
  end = min(len(lines), line_no + context)
  return "\n".join(
      f"{'>' if i == line_no else ' '}{i:5d} | {lines[i - 1]}"
      for i in range(start, end + 1)
  )


def _print_error(err: Exception, sql: str, label: str) -> None:
  """Prints a server error with its diagnostics and the offending line."""
  diag = getattr(err, "diag", None)
  sqlstate = getattr(err, "sqlstate", None) or getattr(diag, "sqlstate", None)
  message = (getattr(diag, "message_primary", None) or str(err)).strip()
  print(f"ERROR [SQLSTATE {sqlstate}] in {label}: {message}")
  if diag is None:
    return
  for name, value in (
      ("DETAIL", diag.message_detail),
      ("HINT", diag.message_hint),
      ("CONTEXT", diag.context),
      ("QUERY", diag.internal_query),
  ):
    if value:
      print(f"{name}: {value}")
  pos = diag.statement_position
  if pos and str(pos).isdigit():
    line_no = sql[: max(0, int(pos) - 1)].count("\n") + 1
    print(f"LINE {line_no} of {label}:")
    print(_line_window(sql, line_no))


def _load_files(paths: list[str], root: str) -> list[tuple[str, str]]:
  """Reads every file up front; each must be inside `root` (symlinks resolved)."""
  loaded = []
  for path in paths:
    real = os.path.realpath(path)
    if os.path.commonpath([real, root]) != root:
      raise _UsageError(
          f"{path} is outside the conversion workspace tree ({root})"
      )
    try:
      with open(real, "r", encoding="utf-8") as f:
        loaded.append((path, f.read()))
    except (OSError, UnicodeDecodeError) as e:
      raise _UsageError(f"cannot read {path}: {e}") from e
  return loaded


def _run(executor: PGExecutor, dbname: str, files) -> int:
  """Runs the files in order in `dbname`; returns 0, or 1 on the first SQL error."""
  try:
    conn = executor.connect(dbname)
  except Exception as e:  # pylint: disable=broad-exception-caught
    raise _UsageError(str(e)) from e
  conn.add_notice_handler(lambda d: print(f"{d.severity}: {d.message_primary}"))
  with conn:
    for index, (label, sql) in enumerate(files, 1):
      if not sql.strip():
        continue
      print(f"-- [{index}] {label}")
      try:
        with conn.cursor() as cursor:
          cursor.execute(sql)
          while True:
            _print_result(cursor)
            if not cursor.nextset():
              break
      except psycopg.Error as e:
        _print_error(e, sql, label)
        return 1
  return 0


def _run_in_temp_db(executor: PGExecutor, files) -> int:
  """Runs the files in a new temporary database, dropped afterwards."""
  dbname = random_db_name("tmp_exec_")
  try:
    executor.create_temp_db(dbname)
  except Exception as e:  # pylint: disable=broad-exception-caught
    raise _UsageError(str(e)) from e
  try:
    return _run(executor, dbname, files)
  finally:
    try:
      executor.drop_temp_db(dbname)
    except Exception as e:  # pylint: disable=broad-exception-caught
      print(f"WARNING: could not drop temporary database {dbname}: {e}")


# --- Missing dependencies (dependency_discovery.py) -------------------------
_ERROR_RE = re.compile(r"^ERROR \[SQLSTATE \S+\] in (.+?): ", re.M)
_DISCOVERED = "[discovered] "


def _capture(func, *args) -> str:
  """Runs func(*args) and returns what it printed."""
  buf = io.StringIO()
  with contextlib.redirect_stdout(buf):
    func(*args)
  return buf.getvalue()


def _entities(cm: CacheManager, files) -> set[str]:
  """The entities whose DDL files are among the files."""
  paths = (label.removeprefix(_DISCOVERED) for label, _ in files)
  return {e for e in (dd.entity_of_file(cm, p) for p in paths) if e}


def _failure(output: str, cm: CacheManager) -> dd.StepFailure | None:
  """The failing file and error text (not source lines) _run printed, if any."""
  m = _ERROR_RE.search(output)
  if not m:
    return None
  text = re.split(r"\n(?:QUERY: |LINE \d+ of )", output[m.start() :])[0]
  label = m.group(1)
  return dd.StepFailure(
      step=label,
      text=text,
      referenced_by=dd.entity_of_file(cm, label.removeprefix(_DISCOVERED)),
      found_by="pg_exec",
  )


def main() -> int:
  parser = argparse.ArgumentParser(
      description=(
          "Run SQL files verbatim against the local validation PostgreSQL"
          " container (a minimal psql alternative)."
      )
  )
  parser.add_argument(
      "--workspace_dir",
      default=".",
      help="Directory of dms-conversion.yaml and db_temp_password.txt.",
  )
  parser.add_argument(
      "--workspace_id",
      required=True,
      help="Conversion workspace ID; files must be inside its tree.",
  )
  parser.add_argument(
      "--db",
      help=(
          "Existing database to run in (owned by the caller). Default: an"
          " isolated temporary database, dropped after the run. Must not be"
          f" one of: {', '.join(RESERVED_DBS)}."
      ),
  )
  parser.add_argument(
      "--file",
      action="append",
      required=True,
      help=(
          "SQL file to run, verbatim. Repeatable; files run in the given order."
      ),
  )
  args = parser.parse_args()

  try:
    if args.db is not None and (
        not args.db.strip() or args.db.strip().lower() in RESERVED_DBS
    ):
      raise _UsageError(f"--db must not be one of: {', '.join(RESERVED_DBS)}")
    workspace_dir = os.path.abspath(args.workspace_dir)
    try:
      check_workspace_id(args.workspace_id)
    except ValueError as e:
      raise _UsageError(str(e)) from e
    root = os.path.realpath(
        os.path.join(workspace_dir, "conversion-workspaces", args.workspace_id)
    )
    if not os.path.isdir(root):
      raise _UsageError(f"conversion workspace tree not found: {root}")
    files = _load_files(args.file, root)
    try:
      executor = PGExecutor(workspace_dir)
    except Exception as e:  # pylint: disable=broad-exception-caught
      raise _UsageError(f"setup failed: {e}") from e
    cm = CacheManager(workspace_dir, args.workspace_id)

    if args.db is not None:
      output = _capture(_run, executor, args.db.strip(), files)
      failure = _failure(output, cm)
      if failure:
        fields = dd.suggest_missing(
            cm, failure.text, _entities(cm, files), failure.referenced_by
        )
      else:
        fields = {}
    else:
      output = ""

      def attempt(items):
        nonlocal output
        output = _capture(_run_in_temp_db, executor, items)
        return _failure(output, cm)

      failure, fields = dd.retry_with_discovery(
          cm,
          files,
          attempt,
          _entities(cm, files),
          key=lambda item: item[0],
          make_items=lambda paths: [
              (
                  _DISCOVERED + os.path.join(cm.entity_dir_path(p), "pg.sql"),
                  cm.get_current_ddl(p),
              )
              for p in paths
          ],
          check_pending_pg=True,
      )
    print(output, end="")
    if fields:
      print(f"---DISCOVERY_JSON---\n{json.dumps(fields, indent=2)}")
      print("---END_DISCOVERY_JSON---")
    return 1 if failure else 0
  except _UsageError as e:
    print(f"ERROR: {e}")
    return 2
  except Exception as e:  # pylint: disable=broad-exception-caught
    print(f"ERROR: unexpected {type(e).__name__}: {e}")
    return 2


if __name__ == "__main__":
  sys.exit(main())
