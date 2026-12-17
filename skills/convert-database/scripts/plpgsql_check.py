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

"""Helper module for running PostgreSQL plpgsql_check static analysis on DDLs."""

import json
from typing import Any

from sql_lex import find_plpgsql_body_line


def format_snippet_window(
    lines: list[str], target_line: int, context_lines: int = 3
) -> str:
  """Formats a numbered window of SQL lines around a 1-based target line."""
  target_line = min(max(1, target_line), len(lines))
  start = max(1, target_line - context_lines)
  end = min(len(lines), target_line + context_lines)
  return "\n".join(
      f"{'>' if idx == target_line else ' '} {idx:4d} | {lines[idx - 1]}"
      for idx in range(start, end + 1)
  )


def find_body_start_line(sql: str, proname: str | None = None) -> int:
  """Finds the 1-based line of the opening dollar quote of a routine body."""
  return find_plpgsql_body_line(sql, proname)


def _is_no_plan_error(err: dict[str, Any]) -> bool:
  """True for plpgsql_check's follow-up 'there are no plan for query' errors."""
  return err.get("sqlstate") == "XX000" and str(
      err.get("message", "")
  ).startswith("there are no plan for query:")


# Routines are found by a pg_proc (oid, xmin) snapshot and checked by oid,
# not by name: a trigger function can only be checked with its table and
# transition tables (joining pg_trigger grouped by (tgfoid, tgrelid) supplies
# tgrelid, tgoldtable and tgnewtable, even when per-event triggers share one
# function); a package or overloaded routines create several routines of one
# name (a name lookup fails with `function ... is not unique`); and only
# `lanname = 'plpgsql'` routines are checked, so LANGUAGE sql functions, views
# and tables are skipped.
class PlpgsqlChecker:
  """Runs plpgsql_check on the PL/pgSQL routines a DDL creates or changes."""

  def __init__(self, executor: Any, dbname: str, cm: Any, entity_path: str):
    self.executor = executor
    self.dbname = dbname
    self.cm = cm
    self.entity_path = entity_path
    self._before_snapshot: set[tuple[str, str]] = set()

    res = executor.execute_sql(
        dbname, "CREATE EXTENSION IF NOT EXISTS plpgsql_check;"
    )
    self.enabled = not res.startswith("ERROR")
    if not self.enabled:
      cm.append_log_entry(
          "WARNING",
          f"Failed to enable plpgsql_check extension: {res}",
          entity_path,
      )

  def _proc_snapshot(self) -> set[tuple[str, str]]:
    """Returns the (oid, xmin) pairs of all PL/pgSQL routines in the database."""
    res = self.executor.execute_sql(
        self.dbname,
        "SELECT p.oid::text, p.xmin::text FROM pg_proc p"
        " JOIN pg_language l ON p.prolang = l.oid WHERE l.lanname = 'plpgsql';",
    )
    if not res or res.startswith("ERROR"):
      return set()
    pairs = (line.strip().split("|") for line in res.splitlines())
    return {(p[0], p[1]) for p in pairs if len(p) == 2 and p[0].isdigit()}

  def snapshot(self) -> None:
    """Captures the current PL/pgSQL routines before applying a DDL."""
    if self.enabled:
      self._before_snapshot = self._proc_snapshot()

  def _changed_routine_errors(self) -> list[dict[str, Any]] | str:
    """Returns plpgsql_check errors of the routines changed since snapshot().

    Returns an error string if plpgsql_check itself could not be run.
    """
    changed_oids = sorted(
        {oid for oid, _ in self._proc_snapshot() - self._before_snapshot},
        key=int,
    )
    if not changed_oids:
      return []
    res = self.executor.execute_sql(
        self.dbname,
        f"""
    SELECT COALESCE(
      json_agg(
        json_build_object(
          'function', p.oid::regprocedure::text,
          'proname', p.proname,
          'lineno', chk.lineno,
          'statement', chk.statement,
          'sqlstate', chk.sqlstate,
          'level', chk.level,
          'message', chk.message,
          'detail', chk.detail,
          'hint', chk.hint,
          'position', chk.position,
          'query', chk.query,
          'context', chk.context
        )
      )::text,
      '[]'
    )
    FROM pg_proc p
    LEFT JOIN (
      SELECT
        tgfoid,
        tgrelid,
        MAX(tgoldtable::text)::name AS tgoldtable,
        MAX(tgnewtable::text)::name AS tgnewtable
      FROM pg_trigger
      WHERE NOT tgisinternal
      GROUP BY tgfoid, tgrelid
    ) t ON t.tgfoid = p.oid
    CROSS JOIN LATERAL plpgsql_check_function_tb(
      p.oid,
      COALESCE(t.tgrelid, 0),
      oldtable := t.tgoldtable,
      newtable := t.tgnewtable,
      fatal_errors := false,
      without_warnings := true,
      pragmas := ARRAY(
        SELECT plpgsql_make_pragma(p.oid, COALESCE(t.tgrelid, 0), fatal_errors := false)
      )
    ) chk
    WHERE p.oid IN ({", ".join(changed_oids)})
      AND (p.prorettype != 'trigger'::regtype OR t.tgrelid IS NOT NULL)
      AND p.prorettype != 'event_trigger'::regtype
      AND chk.level = 'error';
    """,
    )
    if not res:
      return []
    if res.startswith("ERROR"):
      return f"plpgsql_check execution failed: {res}"
    try:
      errors = json.loads(res.strip())
    except json.JSONDecodeError:
      return []
    # Drop "no plan for query" follow-ups for lines that already have a real
    # error.
    primary = {
        (e.get("function"), e.get("lineno"))
        for e in errors
        if not _is_no_plan_error(e)
    }
    return [
        e
        for e in errors
        if not (
            _is_no_plan_error(e)
            and (e.get("function"), e.get("lineno")) in primary
        )
    ]

  def verify(self, ddl_sql: str, artifact_path: str) -> dict[str, Any] | None:
    """Checks the routines changed since snapshot().

    Args:
      ddl_sql: The DDL SQL text of the entity under test.
      artifact_path: Path to the DDL artifact being verified.

    Returns:
      None if all changed routines pass, otherwise a dict with `error` (the
      message without offending SQL lines), `snippet` (those lines, or None),
      and `errors` (one structured entry per error).
    """
    if not self.enabled:
      return None
    errors = self._changed_routine_errors()
    if not errors:
      return None
    if isinstance(errors, str):
      err_msg, snippets, entries = errors, [], []
    else:
      err_msg, snippets, entries = self._format_errors(ddl_sql, errors)
    snippet = "\n---\n".join(snippets) or None

    self.cm.append_log_entry(
        "ERROR",
        f"plpgsql_check failed on code under test:\n{err_msg}",
        self.entity_path,
    )
    error = (
        f"plpgsql_check failed on code under test ({artifact_path}):\n{err_msg}"
    )
    return {"error": error, "snippet": snippet, "errors": entries}

  MAX_REPORTED_ERRORS = 15

  @classmethod
  def _format_errors(
      cls, ddl_sql: str, errors: list[dict[str, Any]]
  ) -> tuple[str, list[str], list[dict[str, Any]]]:
    """Returns (error text, distinct SQL snippets, structured error entries)."""
    lines = ddl_sql.splitlines() if ddl_sql else []
    blocks, snippets, entries = [], [], []
    omitted = max(0, len(errors) - cls.MAX_REPORTED_ERRORS)
    for idx, err in enumerate(errors[: cls.MAX_REPORTED_ERRORS], start=1):
      func_sig = err.get("function") or "unknown"
      lineno = err.get("lineno")
      statement = err.get("statement")
      sqlstate = err.get("sqlstate") or "00000"
      message = err.get("message") or "Unknown plpgsql_check error"
      detail, hint = err.get("detail"), err.get("hint")
      context, query = err.get("context"), err.get("query")
      position = err.get("position")

      file_line = None
      if isinstance(lineno, int) and lines:
        body_start = find_body_start_line(ddl_sql, err.get("proname"))
        file_line = min(max(1, body_start + lineno - 1), len(lines))
        snippet = format_snippet_window(lines, file_line)
        if snippet not in snippets:
          snippets.append(snippet)

      loc_parts = []
      if lineno is not None:
        loc_parts.append(f"PL/pgSQL line {lineno}")
      if file_line is not None:
        loc_parts.append(f"File Line {file_line}")
      if statement:
        loc_parts.append(f"statement: {statement}")
      loc = f" ({', '.join(loc_parts)})" if loc_parts else ""

      block = [
          f"Error {idx} [SQLSTATE {sqlstate}] in {func_sig}{loc}: {message}"
      ]
      for name, value in (
          ("DETAIL", detail),
          ("HINT", hint),
          ("CONTEXT", context),
      ):
        if value:
          block.append(f"  {name}: {value}")
      if query:
        pos = f" (char {position})" if position else ""
        block.append(f"  QUERY{pos}: {query}")
      blocks.append("\n".join(block))

      optional = {
          "plpgsql_line": lineno,
          "file_line": file_line,
          "statement": statement,
          "detail": detail,
          "hint": hint,
          "context": context,
          "query": query,
          "position": position,
      }
      entries.append({
          "function": func_sig,
          "sqlstate": sqlstate,
          "message": message,
          **{k: v for k, v in optional.items() if v not in (None, "")},
      })
    if omitted:
      blocks.append(f"... ({omitted} more plpgsql_check error(s) omitted)")
    return "\n".join(blocks), snippets, entries
