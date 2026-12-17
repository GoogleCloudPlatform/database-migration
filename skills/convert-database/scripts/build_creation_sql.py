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

"""Builds one SQL file that creates every entity of a conversion workspace.

  python3 build_creation_sql.py --workspace_dir <dir> --workspace_id <id>
      --side source|destination [--stage all|pre-backfill|post-backfill|pre-cdc]
      [--reset]

`--side source` uses each entity's `source.sql` (SQL Server or Oracle, the
workspace's source engine); `--side destination` uses `pg.sql` (PostgreSQL,
including the fixes of the conversion). The file is written to the conversion
workspace folder (next to conversion_report.html):

  source_creation.sql
  destination_creation[_pre-backfill|_post-backfill][_reset].sql

Order: schemas, then user-defined types, then the other entities in dependency
order (an entity comes after the entities it depends on), then constraints
(primary keys, then unique and check constraints, then foreign keys), indexes
(primary key indexes first) and triggers.

The script is non-destructive by default: it creates what is missing and keeps
what exists (`CREATE OR REPLACE` / `CREATE OR ALTER` for code, existence checks
or `IF NOT EXISTS` for the rest; the `DROP ... IF EXISTS` statements DMS puts in
`pg.sql` are left out). Destination only:

  --reset   Always apply the current DDL: each entity is dropped first
            (`DROP ... IF EXISTS ... CASCADE`), then created. Destructive: it
            drops tables with their data.
  --stage   all (default); pre-backfill (no triggers, constraints or indexes,
            except primary keys and their indexes); post-backfill / pre-cdc
            (only those triggers, constraints and indexes).

Entities without a DDL on that side (e.g. excluded by DMS, or a comment-only
placeholder for an object DMS could not convert) are listed as skipped in the
file. Prints a JSON summary: {status, path, entities, skipped}.

Run the file with: psql -v ON_ERROR_STOP=1 -f (PostgreSQL 14+), sqlcmd -I -i
(SQL Server 2016 SP1+), or sqlplus @file (Oracle; as a user that may create
objects in the workspace's schemas).
"""

import argparse
import json
import os
import re
import sys
from typing import Any

from cache_manager import CacheManager
from cache_manager import DdlType
from cache_manager import decode_name
from cache_manager import is_comment_only_ddl
from config_manager import ConfigManager
from sql_lex import mask_oracle as _mask_oracle
from sql_lex import split_oracle as _split_oracle

_T = "DATABASE_ENTITY_TYPE_"
SCHEMA, UDT = _T + "SCHEMA", _T + "UDT"
TABLE, CONSTRAINT, INDEX, TRIGGER = (
    _T + "TABLE",
    _T + "CONSTRAINT",
    _T + "INDEX",
    _T + "TRIGGER",
)
CODE_TYPES = frozenset({
    _T + "FUNCTION",
    _T + "STORED_PROCEDURE",
    _T + "VIEW",
    _T + "MATERIALIZED_VIEW",
    _T + "DATABASE_PACKAGE",
    TRIGGER,
})
STAGES = ("all", "pre-backfill", "post-backfill", "pre-cdc")

# Identifier (quoted or not), optionally qualified.
_PART = r'(?:"(?:[^"]|"")+"|\[(?:[^\]]|\]\])+\]|[A-Za-z_#@][\w$#@]*)'
NAME = rf"{_PART}(?:\s*\.\s*{_PART})*"


# --- Entities and order -------------------------------------------------------


def _phase(etype: str, ddl: str, is_pk_index: bool) -> int:
  """Creation phase of an entity; entities are created phase by phase."""
  if etype == SCHEMA:
    return 0
  if etype == UDT:
    return 1
  if etype == CONSTRAINT:
    if re.search(r"\bPRIMARY\s+KEY\b", ddl, re.I):
      return 3
    return 6 if re.search(r"\bFOREIGN\s+KEY\b|\bREFERENCES\b", ddl, re.I) else 5
  if etype == INDEX:
    return 4 if is_pk_index else 7
  if etype == TRIGGER:
    return 8
  return 2


def _post_backfill(phase: int) -> bool:
  """Whether a phase is created after the backfill (not a primary key)."""
  return phase >= 5


def load_entities(cm: CacheManager, side: str) -> list[dict[str, Any]]:
  """The workspace's entities with their DDL for `side`, in creation order."""
  deps_map = json.loads(cm.get_dependencies() or "{}")
  if not deps_map:
    raise ValueError("No dependencies found in cache: bootstrap first.")
  ddl_type = DdlType.SOURCE if side == "source" else DdlType.PG
  entities = {}
  for path, info in deps_map.items():
    ctx = cm.get_context(path) or {}
    entities[path] = {
        "path": path,
        "type": info.get("type") or ctx.get("sourceEntityType") or "",
        "name": ctx.get("sourceEntityName") or path,
        "draft_name": ctx.get("draftEntityName") or "",
        "ddl": cm.get_ddl(path, ddl_type),
        "deps": info.get("dependencies", []),
    }
  # A primary key index: an index named like a primary key constraint of its
  # table (DMS lists both for the same key).
  pk_names = {
      (p.rsplit("/", 2)[0], p.rsplit("/", 1)[1].lower())
      for p, e in entities.items()
      if e["type"] == CONSTRAINT
      and re.search(
          r"\bPRIMARY\s+KEY\b",
          e["ddl"] or cm.get_ddl(p, DdlType.SOURCE),
          re.I,
      )
  }
  for path, ent in entities.items():
    is_pk_index = (
        ent["type"] == INDEX
        and (
            path.rsplit("/", 2)[0],
            path.rsplit("/", 1)[1].lower(),
        )
        in pk_names
    )
    ent["phase"] = _phase(
        ent["type"], ent["ddl"] or cm.get_ddl(path, DdlType.SOURCE), is_pk_index
    )
  return _ordered(entities)


def _ordered(entities: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
  """Phase by phase; within a phase, after the dependencies (cycles allowed)."""
  ordered, visited = [], set()

  def visit(path, phase):
    if path in visited or path not in entities:
      return
    if entities[path]["phase"] != phase:
      return
    visited.add(path)
    for dep in sorted(entities[path]["deps"]):
      visit(dep, phase)
    ordered.append(entities[path])

  for phase in sorted({e["phase"] for e in entities.values()}):
    for path in sorted(entities):
      visit(path, phase)
  return ordered


def select_stage(
    entities: list[dict[str, Any]], stage: str
) -> list[dict[str, Any]]:
  if stage in ("post-backfill", "pre-cdc"):
    return [e for e in entities if _post_backfill(e["phase"])]
  if stage == "pre-backfill":
    return [e for e in entities if not _post_backfill(e["phase"])]
  return list(entities)


# --- PostgreSQL ---------------------------------------------------------------


def split_pg(sql: str) -> list[str]:
  """Splits PostgreSQL SQL into individual statements, preserving comments.

  `;` inside string literals (also E'' and dollar-quoted ones), quoted
  identifiers and comments does not end a statement.

  Args:
    sql: PostgreSQL DDL or script text.

  Returns:
    Non-empty SQL statements (each keeping its trailing `;` if present).
  """
  statements, start, i, n = [], 0, 0, len(sql)
  while i < n:
    c = sql[i]
    if sql.startswith("--", i):
      end = sql.find("\n", i)
      i = n if end < 0 else end + 1
    elif sql.startswith("/*", i):
      depth, i = 1, i + 2
      while i < n and depth:
        if sql.startswith("/*", i):
          depth, i = depth + 1, i + 2
        elif sql.startswith("*/", i):
          depth, i = depth - 1, i + 2
        else:
          i += 1
    elif c == "'":
      # E'...' only when the E is not the end of a word (e.g. ELSE'...').
      backslash = (
          i > 0
          and sql[i - 1] in "eE"
          and (i == 1 or not (sql[i - 2].isalnum() or sql[i - 2] in "_$#"))
      )
      i += 1
      while i < n:
        if backslash and sql[i] == "\\":
          i += 2
        elif sql[i] == "'" and sql[i + 1 : i + 2] == "'":
          i += 2
        elif sql[i] == "'":
          i += 1
          break
        else:
          i += 1
    elif c == '"':
      end = sql.find('"', i + 1)
      while end >= 0 and sql[end + 1 : end + 2] == '"':
        end = sql.find('"', end + 2)
      i = n if end < 0 else end + 1
    elif c == "$" and not (i and (sql[i - 1].isalnum() or sql[i - 1] == "_")):
      m = re.match(r"\$(?:[A-Za-z_]\w*)?\$", sql[i:])
      if m:
        end = sql.find(m.group(0), i + len(m.group(0)))
        i = n if end < 0 else end + len(m.group(0))
      else:
        i += 1
    elif c == ";":
      statements.append(sql[start : i + 1])
      start = i = i + 1
    else:
      i += 1
  statements.append(sql[start:])
  return [s.strip() for s in statements if s.strip()]


_LEADING_COMMENTS_RE = re.compile(r"(?:\s+|--[^\n]*(?:\n|$)|/\*.*?\*/)*", re.S)


def _head(stmt: str) -> int:
  """Offset of the first token of a statement (after leading comments)."""
  return _LEADING_COMMENTS_RE.match(stmt).end()


def _dollar_tag(text: str, base: str = "ddl") -> str:
  tag, n = f"${base}$", 0
  while tag in text:
    n += 1
    tag = f"${base}{n}$"
  return tag


def _pg_ident(part: str) -> str:
  """An identifier as PostgreSQL stores it (unquoted names fold to lower)."""
  part = part.strip()
  if part.startswith('"'):
    return part[1:-1].replace('""', '"')
  return part.lower()


def _pg_parts(name: str) -> list[str]:
  return [_pg_ident(p) for p in re.findall(_PART, name)]


def _pg_quote(parts: list[str]) -> str:
  return ".".join('"' + p.replace('"', '""') + '"' for p in parts)


def _pg_routine_drop(name: str) -> str:
  """Returns a DO block dropping all overloads of a PostgreSQL routine."""
  parts = [p.replace("'", "''") for p in _pg_parts(name)]
  schema_cond = (
      f"n.nspname = '{parts[-2]}'"
      if len(parts) > 1
      else "n.nspname = ANY (current_schemas(false))"
  )
  body = (
      "\nDECLARE\n  r record;\nBEGIN\n"
      "  FOR r IN SELECT p.oid::regprocedure AS sig, p.prokind FROM pg_proc p\n"
      "      JOIN pg_namespace n ON n.oid = p.pronamespace\n"
      f"      WHERE {schema_cond} AND p.proname = '{parts[-1]}'\n"
      "  LOOP\n"
      "    EXECUTE format('DROP %s IF EXISTS %s CASCADE', CASE r.prokind"
      " WHEN 'p' THEN 'PROCEDURE' ELSE 'FUNCTION' END, r.sig);\n"
      "  END LOOP;\nEND\n"
  )
  tag = _dollar_tag(body, "reset")
  return f"DO {tag}{body}{tag};"


_PG_RULES = (
    # (regex on the statement head, replacement), for non-destructive creation.
    (r"CREATE\s+SCHEMA\s+(?!IF\b)", "CREATE SCHEMA IF NOT EXISTS "),
    (r"CREATE\s+EXTENSION\s+(?!IF\b)", "CREATE EXTENSION IF NOT EXISTS "),
    (
        r"(CREATE\s+(?:(?:GLOBAL|LOCAL|TEMP|TEMPORARY|UNLOGGED|/\*.*?\*/)\s+)*"
        + r"TABLE)\s+(?!IF\b)",
        r"\1 IF NOT EXISTS ",
    ),
    (r"CREATE\s+SEQUENCE\s+(?!IF\b)", "CREATE SEQUENCE IF NOT EXISTS "),
    (
        r"(CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?)(?!IF\b|ON\b)",
        r"\1IF NOT EXISTS ",
    ),
    (
        r"CREATE\s+MATERIALIZED\s+VIEW\s+(?!IF\b)",
        "CREATE MATERIALIZED VIEW IF NOT EXISTS ",
    ),
    (r"CREATE\s+((?:RECURSIVE\s+)?VIEW)\b", r"CREATE OR REPLACE \1"),
    (r"CREATE\s+(FUNCTION|PROCEDURE|TRIGGER|RULE)\b", r"CREATE OR REPLACE \1"),
)
_PG_WRAP_RE = re.compile(
    rf"(?:CREATE\s+(?:TYPE|DOMAIN|CONSTRAINT\s+TRIGGER)\b"
    # Temporary tables: pgtt (global temporary tables) ignores IF NOT EXISTS.
    rf"|CREATE\s+(?:(?:GLOBAL|LOCAL|UNLOGGED|/\*.*?\*/)\s+)*TEMP(?:ORARY)?\s"
    rf"|ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?{NAME}\s+"
    rf"ADD\s+CONSTRAINT\b)",
    re.I | re.S,
)
_PG_DROP_RE = re.compile(r"DROP\s", re.I)


def _pg_wrap(stmt: str) -> str:
  """Runs a statement, skipping it if the object already exists."""
  conditions = "duplicate_object OR duplicate_table"
  if re.search(r"\bPRIMARY\s+KEY\b", stmt, re.I):
    conditions += " OR invalid_table_definition"  # another primary key exists
  tag = _dollar_tag(stmt)
  body = stmt.rstrip().rstrip(";").rstrip()
  # `;` on a line of its own: a trailing `--` comment cannot swallow it.
  return (
      f"DO {tag}\nBEGIN\n  {body}\n  ;\nEXCEPTION WHEN {conditions} THEN\n"
      f"  RAISE NOTICE 'skipped, already exists: %', SQLERRM;\nEND\n{tag};"
  )


def _pg_reset_drops(stmt: str) -> list[str]:
  """`DROP ... IF EXISTS` statements that make room for what `stmt` creates."""
  s = stmt[_head(stmt) :]
  flags = re.I | re.S

  def name_after(pattern):
    m = re.match(pattern + rf"\s+(?:IF\s+NOT\s+EXISTS\s+)?({NAME})", s, flags)
    return m.group(1) if m else None

  table_kw = r"CREATE\s+(?:(?:GLOBAL|LOCAL|TEMP|TEMPORARY|UNLOGGED|/\*.*?\*/)\s+)*TABLE"
  for pattern, kind in (
      (table_kw, "TABLE"),
      (r"CREATE\s+MATERIALIZED\s+VIEW", "MATERIALIZED VIEW"),
      (r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:RECURSIVE\s+)?VIEW", "VIEW"),
      (r"CREATE\s+SEQUENCE", "SEQUENCE"),
      (r"CREATE\s+TYPE", "TYPE"),
      (r"CREATE\s+DOMAIN", "DOMAIN"),
  ):
    name = name_after(pattern)
    if name:
      return [f"DROP {kind} IF EXISTS {name} CASCADE;"]
  m = re.match(
      r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|PROCEDURE)\s+" + rf"({NAME})",
      s,
      flags,
  )
  if m:
    return [_pg_routine_drop(m.group(1))]
  m = re.match(
      r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:CONSTRAINT\s+)?TRIGGER\s+"
      rf"({NAME}).*?\sON\s+(?:ONLY\s+)?({NAME})",
      s,
      flags,
  )
  if m:
    return [f"DROP TRIGGER IF EXISTS {m.group(1)} ON {m.group(2)};"]
  m = re.match(
      r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?"
      rf"(?:IF\s+NOT\s+EXISTS\s+)?({NAME})\s+ON\s+(?:ONLY\s+)?({NAME})",
      s,
      flags,
  )
  if m:
    table = _pg_parts(m.group(2))
    index = _pg_parts(m.group(1))
    if len(index) == 1 and len(table) > 1:
      index = [table[-2], index[0]]
    # A primary key or unique constraint owns its index: drop only free ones
    # (the constraint's own reset drops the others).
    quoted = _pg_quote(index).replace("'", "''")
    tag = _dollar_tag(quoted, "reset")
    return [
        f"DO {tag}\nBEGIN\n  IF to_regclass('{quoted}') IS NOT NULL AND NOT"
        " EXISTS (SELECT 1 FROM pg_constraint WHERE conindid ="
        f" to_regclass('{quoted}')) THEN\n    EXECUTE 'DROP INDEX {quoted}"
        f" CASCADE';\n  END IF;\nEND\n{tag};"
    ]
  m = re.match(
      rf"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?({NAME})\s+"
      rf"ADD\s+CONSTRAINT\s+({NAME})",
      s,
      flags,
  )
  if m:
    return [
        f"ALTER TABLE IF EXISTS {m.group(1)} DROP CONSTRAINT IF EXISTS"
        f" {m.group(2)} CASCADE;"
    ]
  return []


def pg_entity_sql(ddl: str, reset: bool) -> tuple[str, list[str]]:
  """(SQL, notes) creating one entity on PostgreSQL."""
  notes, out, drops = [], [], []
  for stmt in split_pg(ddl):
    off = _head(stmt)
    if off >= len(stmt):  # comments only
      out.append(stmt)
      continue
    head = stmt[off:]
    if _PG_DROP_RE.match(head):
      if reset:
        out.append(stmt)
      else:
        notes.append(f"left out (non-destructive): {head.splitlines()[0]}")
      continue
    if reset:
      for drop in _pg_reset_drops(stmt):
        if drop not in drops:
          drops.append(drop)
    if _PG_WRAP_RE.match(head):
      out.append(stmt[:off] + _pg_wrap(head))
      continue
    for pattern, repl in _PG_RULES:
      new, count = re.subn(
          r"\A" + pattern, repl, head, count=1, flags=re.I | re.S
      )
      if count:
        head = new
        break
    if re.match(r"ALTER\s+TABLE\b", head, re.I):
      head = re.sub(
          r"\bADD\s+COLUMN\s+(?!IF\b)",
          "ADD COLUMN IF NOT EXISTS ",
          head,
          flags=re.I,
      )
    out.append(stmt[:off] + head)
  return "\n".join(drops + out), notes


# --- SQL Server ---------------------------------------------------------------


def _mask_tsql(sql: str) -> str:
  """`sql` with strings, quoted identifiers and comments blanked (same length)."""
  out, i, n = list(sql), 0, len(sql)
  while i < n:
    c = sql[i]
    if sql.startswith("--", i):
      end = sql.find("\n", i)
      end = n if end < 0 else end
    elif sql.startswith("/*", i):
      end = sql.find("*/", i + 2)
      end = n if end < 0 else end + 2
    elif c in "'\"[":
      close = "]" if c == "[" else c
      end = i + 1
      while True:
        end = sql.find(close, end)
        if end < 0:
          end = n
          break
        if sql[end + 1 : end + 2] == close:
          end += 2
          continue
        end += 1
        break
    else:
      i += 1
      continue
    for k in range(i, end):
      if out[k] != "\n":
        out[k] = " "
    i = end
  return "".join(out)


def _split_masked(sql: str, mask: str, sep: str = ";") -> list[str]:
  parts, start = [], 0
  for k, ch in enumerate(mask):
    if ch == sep:
      parts.append(sql[start:k])
      start = k + 1
  parts.append(sql[start:])
  return [p.strip() for p in parts if p.strip()]


def _ts_parts(name: str) -> list[str]:
  parts = []
  for p in re.findall(_PART, name):
    if p.startswith('"'):
      p = p[1:-1].replace('""', '"')
    elif p.startswith("["):
      p = p[1:-1].replace("]]", "]")
    parts.append(p)
  return parts


def _ts_quote(parts: list[str]) -> str:
  return ".".join("[" + p.replace("]", "]]") + "]" for p in parts)


def _ts_literal(text: str) -> str:
  return "N'" + text.replace("'", "''") + "'"


def _ts_guard(stmt: str) -> str:
  """A T-SQL statement that runs `stmt` only if its object does not exist."""
  s = stmt[_head(stmt) :]
  flags = re.I | re.S
  checks = (
      (rf"CREATE\s+SCHEMA\s+({NAME})", "SCHEMA_ID({1}) IS NULL"),
      (rf"CREATE\s+TYPE\s+({NAME})", "TYPE_ID({0}) IS NULL"),
      (rf"CREATE\s+TABLE\s+({NAME})", "OBJECT_ID({0}, N'U') IS NULL"),
      (rf"CREATE\s+SEQUENCE\s+({NAME})", "OBJECT_ID({0}, N'SO') IS NULL"),
      (rf"CREATE\s+SYNONYM\s+({NAME})", "OBJECT_ID({0}, N'SN') IS NULL"),
      (
          rf"CREATE\s+PARTITION\s+FUNCTION\s+({NAME})",
          "NOT EXISTS (SELECT 1 FROM sys.partition_functions WHERE name = {1})",
      ),
      (
          rf"CREATE\s+PARTITION\s+SCHEME\s+({NAME})",
          "NOT EXISTS (SELECT 1 FROM sys.partition_schemes WHERE name = {1})",
      ),
  )
  cond = None
  for pattern, template in checks:
    m = re.match(pattern, s, flags)
    if m:
      parts = _ts_parts(m.group(1))
      cond = template.format(
          _ts_literal(_ts_quote(parts)), _ts_literal(parts[-1])
      )
      break
  if cond is None:
    m = re.match(
        r"CREATE\s+(?:UNIQUE\s+)?(?:(?:NON)?CLUSTERED\s+)?(?:COLUMNSTORE\s+)?"
        rf"INDEX\s+({NAME})\s+ON\s+({NAME})",
        s,
        flags,
    ) or re.match(
        rf"ALTER\s+TABLE\s+({NAME})\s+ADD\s+INDEX\s+({NAME})", s, flags
    )
    if m:
      index, table = (
          (m.group(1), m.group(2))
          if s[:6].upper() == "CREATE"
          else (m.group(2), m.group(1))
      )
      cond = (
          "NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name ="
          f" {_ts_literal(_ts_parts(index)[-1])} AND object_id ="
          f" OBJECT_ID({_ts_literal(_ts_quote(_ts_parts(table)))}))"
      )
  if cond is None:
    m = re.match(
        rf"ALTER\s+TABLE\s+({NAME})\s+(?:WITH\s+(?:NO)?CHECK\s+)?"
        rf"ADD\s+CONSTRAINT\s+({NAME})",
        s,
        flags,
    )
    if m:
      table = _ts_parts(m.group(1))
      name = table[:-1] + _ts_parts(m.group(2))[-1:]
      cond = f"OBJECT_ID({_ts_literal(_ts_quote(name))}) IS NULL"
  if cond is None:
    return stmt
  return f"IF {cond}\n  EXEC({_ts_literal(stmt.rstrip().rstrip(';'))});"


_TS_CODE_RE = re.compile(
    r"\bCREATE\s+(?:OR\s+ALTER\s+)?(?:PROC(?:EDURE)?|FUNCTION|VIEW|TRIGGER)\b",
    re.I,
)
_TS_TRAILING_RE = re.compile(
    r"^[ \t]*ALTER\s+TABLE\s+[^\n]*?\s(?:ENABLE|DISABLE)\s+TRIGGER\b[^\n]*$",
    re.I | re.M,
)


def _tsql_container_compatible(ddl: str) -> str:
  """Removes SQL Server Enterprise Edition-only index options from DDL.

  Turns off ONLINE and RESUMABLE index options because the source database
  container may be a lower edition.

  Args:
    ddl: T-SQL DDL text.

  Returns:
    The DDL with `ONLINE = ON` and `RESUMABLE = ON` switched to `OFF`.
  """
  mask = _mask_tsql(ddl)
  for m in reversed(
      list(re.finditer(r"\b(ONLINE|RESUMABLE)\s*=\s*ON\b", mask, re.I))
  ):
    ddl = ddl[: m.start()] + f"{m.group(1)} = OFF" + ddl[m.end() :]
  return ddl


_TS_MEMORY_OPTIONS_RE = re.compile(
    r"\bWITH\s*\(([^()]*\bMEMORY_OPTIMIZED\s*=[^()]*)\)", re.I
)
_TS_ADD_INDEX_RE = re.compile(
    rf"ALTER\s+TABLE\s+({NAME})\s+ADD\s+INDEX\s+({NAME})\s+(UNIQUE\s+)?"
    r"(?:(?:NON)?CLUSTERED\s+)?(?:HASH\s*)?(\([^()]*\))"
    r"(?:\s*WITH\s*\(\s*BUCKET_COUNT\s*=\s*\d+\s*\))?",
    re.I,
)
_TS_HASH_RE = re.compile(
    r"\bHASH\s*(\([^()]*\))\s*WITH\s*\(\s*BUCKET_COUNT\s*=\s*\d+\s*\)", re.I
)


def _tsql_regular_tables(ddl: str) -> str:
  """Rewrites memory-optimized tables and indexes as regular disk objects.

  DMS ships a memory-optimized table's primary key as an entity of its own,
  but SQL Server requires it (or an index) in the CREATE TABLE of such a table:
  the source container gets a regular table instead. Hash and memory-optimized
  indexes become nonclustered indexes.

  Args:
    ddl: T-SQL DDL text.

  Returns:
    Rewritten T-SQL DDL, or `ddl` unchanged if it has no memory-optimized
    clauses.
  """

  def options(m):
    kept = [
        o.strip()
        for o in m.group(1).split(",")
        if not re.match(r"\s*(?:MEMORY_OPTIMIZED|DURABILITY)\s*=", o, re.I)
    ]
    return f"WITH ({', '.join(kept)})" if kept else ""

  new = _TS_MEMORY_OPTIONS_RE.sub(options, ddl)
  new = _TS_ADD_INDEX_RE.sub(
      lambda m: (
          f"CREATE {m.group(3) or ''}NONCLUSTERED INDEX {m.group(2)} ON"
          f" {m.group(1)} {m.group(4)}"
      ),
      new,
  )
  new = _TS_HASH_RE.sub(r"\1", new)
  if new == ddl:
    return ddl
  return "-- memory-optimized: created as a regular table / index\n" + new


def tsql_entity_batches(ddl: str, etype: str) -> list[str]:
  """T-SQL batches (to separate with GO) creating one entity."""
  ddl = _tsql_container_compatible(ddl)
  if etype not in CODE_TYPES:  # code keeps such text in strings and comments
    ddl = _tsql_regular_tables(ddl)
  batches = []
  # GO lines outside comments and strings (the mask keeps every offset).
  cuts = [0]
  for go in re.finditer(r"(?im)^[ \t]*GO[ \t\r]*$", _mask_tsql(ddl)):
    cuts += [go.start(), go.end()]
  cuts.append(len(ddl))
  for batch in (ddl[a:b] for a, b in zip(cuts[::2], cuts[1::2])):
    if not batch.strip():
      continue
    mask = _mask_tsql(batch)
    m = _TS_CODE_RE.search(mask) if etype in CODE_TYPES else None
    if not m:
      batches.append(
          "\n".join(_ts_guard(s) for s in _split_masked(batch, mask))
      )
      continue
    before, body = batch[: m.start()], batch[m.start() :]
    if before.strip() and _mask_tsql(before).strip():
      batches.append(before.strip())  # e.g. SET options: a batch of its own
    elif before.strip():
      body = batch  # only comments before CREATE: keep them
    body = re.sub(
        r"\A((?:\s|--[^\n]*\n|/\*.*?\*/)*)CREATE\s+(?!OR\s+ALTER\b)",
        r"\1CREATE OR ALTER ",
        body,
        count=1,
        flags=re.I | re.S,
    )
    # Statements DMS appends after the body (e.g. ALTER TABLE ... ENABLE
    # TRIGGER) would become part of it: give them their own batch.
    body_mask = _mask_tsql(body)
    tail_start = len(body)
    for t in reversed(list(_TS_TRAILING_RE.finditer(body_mask))):
      if body_mask[t.end() : tail_start].strip():
        break
      tail_start = t.start()
    batches.append(body[:tail_start].strip())
    if body[tail_start:].strip():
      batches.append(body[tail_start:].strip())
  return batches


# --- Oracle -------------------------------------------------------------------

# Errors meaning "already exists": name used (955), user exists (1920), primary
# / unique key exists (2260, 2261), constraint name used (2264), foreign key
# exists (2275), column list already indexed (1408), column exists (1430),
# materialized view exists (12006).
_ORA_EXISTS = (-955, -1920, -2260, -2261, -2264, -2275, -1408, -1430, -12006)
_ORA_PLSQL_RE = re.compile(
    r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:NON)?EDITIONABLE\s+)?"
    r"(?:FUNCTION|PROCEDURE|PACKAGE|TRIGGER|TYPE|LIBRARY)\b|DECLARE\b|BEGIN\b",
    re.I,
)
_ORA_REPLACEABLE_RE = re.compile(
    r"CREATE\s+(?!OR\s+REPLACE\b)((?:(?:NON)?EDITIONABLE\s+|FORCE\s+|NOFORCE\s+)*"
    r"(?:FUNCTION|PROCEDURE|PACKAGE|TRIGGER|TYPE|LIBRARY|VIEW|SYNONYM)\b)",
    re.I,
)


def _ora_quote(text: str) -> str:
  """An Oracle q-quoted literal of `text`."""
  for open_, close in (
      ("[", "]"),
      ("{", "}"),
      ("<", ">"),
      ("~", "~"),
      ("!", "!"),
  ):
    if close + "'" not in text:
      return f"q'{open_}{text}{close}'"
  return "'" + text.replace("'", "''") + "'"


def _ora_block(stmt: str, ignore_exists: bool) -> str:
  """Wraps an Oracle SQL statement in an anonymous PL/SQL block.

  SQL*Plus ends a statement at a `;` at the end of any line (even in a comment)
  and at a blank line; an anonymous block avoids these issues.

  Args:
    stmt: Oracle SQL statement to execute via `EXECUTE IMMEDIATE`.
    ignore_exists: Whether to ignore "already exists" Oracle error codes.

  Returns:
    A SQL*Plus-terminated anonymous PL/SQL block.
  """
  block = (
      f"BEGIN\n  EXECUTE IMMEDIATE {_ora_quote(stmt.rstrip().rstrip(';'))};\n"
  )
  if ignore_exists:
    codes = ", ".join(str(c) for c in _ORA_EXISTS)
    block += (
        f"EXCEPTION WHEN OTHERS THEN\n  IF SQLCODE NOT IN ({codes}) THEN RAISE;"
        " END IF;\n"
    )
  return block + "END;\n/"


_ORA_OWNER_PRIVILEGES = (
    "CREATE TABLE, CREATE VIEW, CREATE MATERIALIZED VIEW, CREATE PROCEDURE,"
    " CREATE SEQUENCE, CREATE TRIGGER, CREATE TYPE, CREATE SYNONYM"
)


def _ora_user(name: str) -> str:
  """Creates a schema (user) without authentication, with a tablespace quota.

  DMS describes schemas as `CREATE USER ... IDENTIFIED GLOBALLY`, which needs
  Enterprise User Security; a schema-only account works on any database.

  Args:
    name: Oracle schema/user name.

  Returns:
    SQL*Plus blocks creating the user, setting quota, and granting privileges.
  """
  quoted = name if name.startswith('"') else f'"{name.upper()}"'
  return (
      "-- schema-only account (the DMS DDL's authentication is not portable)\n"
      + _ora_block(f"CREATE USER {quoted} NO AUTHENTICATION", True)
      + "\nDECLARE\n  ts VARCHAR2(128);\nBEGIN\n  SELECT property_value INTO ts"
      " FROM database_properties\n    WHERE property_name ="
      " 'DEFAULT_PERMANENT_TABLESPACE';\n  EXECUTE IMMEDIATE 'ALTER USER"
      f" {quoted.replace(chr(39), chr(39) * 2)} QUOTA UNLIMITED ON \"' || ts ||"
      " '\"';\nEND;\n/\n"
      # The owner of some objects needs the privilege itself (e.g. CREATE TABLE
      # for a materialized view created by another user in its schema).
      + _ora_block(f"GRANT {_ORA_OWNER_PRIVILEGES} TO {quoted}", False)
  )


# Clauses that need Oracle Enterprise Edition features (or setup) that the
# source database container (Oracle Database Free) does not have: Exadata Hybrid
# Columnar Compression, Flashback Data Archive, Transparent Data Encryption.
# They are removed (the object is created without them). Partitioning, advanced
# row compression, In-Memory, bitmap and online indexes work on Free.
_ORA_EE_CLAUSES = (
    (
        "Hybrid Columnar Compression",
        r"(?:COLUMN\s+STORE\s+)?COMPRESS\s+FOR\s+(?:QUERY|ARCHIVE)"
        + r"(?:\s+(?:LOW|HIGH))?(?:\s+(?:NO\s+)?ROW\s+LEVEL\s+LOCKING)?",
    ),
    (
        "Flashback Data Archive",
        r"(?:NO\s+)?FLASHBACK\s+ARCHIVE(?:\s+(?!\()\w+)?",
    ),
    (
        "Transparent Data Encryption",
        # Matched on the masked statement, where a literal (USING 'AES256') is
        # blank: the trailing \s+ of each part covers it.
        r"(?<!\w)ENCRYPT(?:\s+USING\b)?(?:\s+IDENTIFIED\s+BY\s+\S+)?"
        + r"(?:\s+(?:NO\s+)?SALT\b)?|ENCRYPTION\s+USING\b(?:\s+ENCRYPT\b)?",
    ),
)


def _ora_container_compatible(stmt: str) -> tuple[str, list[str]]:
  """`stmt` without the clauses the container lacks; the features removed."""
  removed = []
  for feature, pattern in _ORA_EE_CLAUSES:
    mask = _mask_oracle(stmt)
    spans = [
        m.span()
        for m in re.finditer(rf"\b(?:{pattern})", mask, re.I)
        if m.group(0).strip()
    ]
    for start, end in reversed(spans):
      stmt = stmt[:start] + stmt[end:]
    if spans:
      removed.append(feature)
  return stmt, removed


def oracle_entity_sql(ddl: str) -> str:
  """SQL*Plus statements creating one entity on Oracle."""
  out = []
  for stmt in _split_oracle(ddl):
    off = _head(stmt)
    head = stmt[off:]
    if not _mask_oracle(head).strip():
      continue
    head = _ORA_REPLACEABLE_RE.sub(r"CREATE OR REPLACE \1", head, count=1)
    user = re.match(rf"CREATE\s+USER\s+({NAME})", head, re.I)
    if user:
      out.append(_ora_user(user.group(1)))
    elif _ORA_PLSQL_RE.match(head):
      out.append(head.rstrip() + "\n/")
    else:
      head, removed = _ora_container_compatible(head)
      if removed:
        out.append(
            "-- removed (needs Enterprise Edition features the container"
            f" lacks): {', '.join(removed)}"
        )
      replaceable = re.match(r"CREATE\s+OR\s+REPLACE\b", head, re.I)
      creates = re.match(r"CREATE\b|ALTER\s+TABLE\b", head, re.I)
      out.append(_ora_block(head, bool(creates and not replaceable)))
  return "\n".join(out)


# --- File ---------------------------------------------------------------------


def output_name(side: str, stage: str, reset: bool) -> str:
  if side == "source":
    return "source_creation.sql"
  stage = "post-backfill" if stage == "pre-cdc" else stage
  name = "destination_creation"
  if stage != "all":
    name += f"_{stage}"
  return name + ("_reset" if reset else "") + ".sql"


def _results(cm: CacheManager) -> dict[str, str]:
  try:
    with open(cm.get_state_file_path(), "r", encoding="utf-8") as f:
      state = json.load(f)
  except (OSError, ValueError):
    return {}
  return {
      p: s.get("result") or ""
      for p, s in (state.get("entities") or {}).items()
      if s.get("result")
  }


def build(
    workspace_dir: str,
    workspace_id: str,
    side: str,
    stage: str = "all",
    reset: bool = False,
) -> dict[str, Any]:
  """Writes the creation SQL file; returns the summary."""
  cm = CacheManager(workspace_dir, workspace_id, create=False)
  if side == "source":
    config = ConfigManager(workspace_dir).load_config()
    engine = (
        str((config.get("workspace") or {}).get("source_database") or "")
        .strip()
        .lower()
    )
    if engine not in ("sqlserver", "oracle"):
      raise ValueError(
          f"workspace.source_database must be sqlserver or oracle: {engine!r}"
      )
  else:
    engine = "postgres"
  entities = select_stage(load_entities(cm, side), stage)
  results = _results(cm) if side == "destination" else {}
  lines = _header(workspace_id, side, engine, stage, reset)
  skipped, written, current_schema = [], 0, None
  for ent in entities:
    label = f"{ent['name']} ({ent['type'].replace(_T, '').lower()})"
    if ent["path"] in results:
      label += f", conversion result {results[ent['path']]}"
    ddl = ent["ddl"]
    if not ddl.strip() or is_comment_only_ddl(ddl):
      reason = "no DDL" if not ddl.strip() else "comment-only placeholder"
      skipped.append({"entity": ent["path"], "reason": reason})
      lines.append(f"-- {label}: skipped ({reason})\n")
      continue
    schema = _entity_schema(ent, engine)
    if schema and schema != current_schema and ent["type"] != SCHEMA:
      current_schema = schema
      lines.append(_set_schema(engine, schema))
    lines.append(f"-- {label}")
    if engine == "postgres":
      sql, notes = pg_entity_sql(ddl, reset)
      lines += [f"-- {n}" for n in notes] + [sql, ""]
    elif engine == "sqlserver":
      for batch in tsql_entity_batches(ddl, ent["type"]):
        lines += [batch, "GO"]
      lines.append("")
    else:
      lines += [oracle_entity_sql(ddl), ""]
    written += 1
  path = os.path.join(cm.cache_dir, output_name(side, stage, reset))
  with open(path, "w", encoding="utf-8") as f:
    f.write("\n".join(lines).rstrip() + "\n")
  summary = {
      "status": "SUCCESS",
      "path": path,
      "side": side,
      "engine": engine,
      "stage": stage,
      "reset": reset,
      "entities": written,
      "skipped": skipped,
  }
  cm.append_log_entry(
      "SESSION",
      f"Creation SQL ({side}, stage {stage}, reset {reset}): {written}"
      f" entities, {len(skipped)} skipped -> {os.path.basename(path)}",
  )
  return summary


def _entity_schema(ent: dict[str, Any], engine: str) -> str | None:
  if engine == "postgres":
    name = ent["draft_name"]
    return _pg_parts(name)[0] if "." in name else None
  if "/" not in ent["path"]:
    return None
  return decode_name(ent["path"].split("/")[0])


def _set_schema(engine: str, schema: str) -> str:
  if engine == "postgres":
    return f"SET search_path TO {_pg_quote([schema])}, public;\n"
  if engine == "oracle":
    escaped = schema.replace('"', '""')
    return f'ALTER SESSION SET CURRENT_SCHEMA = "{escaped}";\n'
  return ""  # SQL Server DDLs are schema-qualified


def _header(workspace_id, side, engine, stage, reset) -> list[str]:
  """Builds the leading comment header and session directives for the file."""
  how = {
      "postgres": "psql -v ON_ERROR_STOP=1 -f <file> (PostgreSQL 14+)",
      "sqlserver": "sqlcmd -I -i <file> (SQL Server 2016 SP1+)",
      "oracle": "sqlplus <dba user>@<db> @<file> (Oracle 18c+)",
  }[engine]
  lines = [
      f"-- Creation SQL for conversion workspace {workspace_id}",
      f"-- Side: {side} ({engine}), stage: {stage}, reset: {reset}",
      (
          "-- Order: schemas, types, other entities by dependency, then primary"
          " keys,"
      ),
      "-- other constraints, indexes and triggers.",
      f"-- Run: {how}",
  ]
  if reset:
    lines.append(
        "-- WARNING: reset drops every entity (CASCADE, with its data) before"
        " creating it."
    )
  else:
    lines.append(
        "-- Non-destructive: existing objects are kept (code is replaced)."
    )
  lines.append("")
  if engine == "oracle":
    lines += ["SET DEFINE OFF", "SET SQLBLANKLINES ON", ""]
  if engine == "sqlserver":
    lines += ["SET QUOTED_IDENTIFIER ON;", "GO", ""]
  return lines


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
  parser.add_argument("--workspace_dir", required=True)
  parser.add_argument("--workspace_id", required=True)
  parser.add_argument(
      "--side", required=True, choices=("source", "destination")
  )
  parser.add_argument("--stage", default="all", choices=STAGES)
  parser.add_argument("--reset", action="store_true")
  args = parser.parse_args()
  if args.side == "source" and (args.stage != "all" or args.reset):
    parser.error("--stage and --reset apply to --side destination only")
  try:
    summary = build(
        args.workspace_dir, args.workspace_id, args.side, args.stage, args.reset
    )
  except (OSError, ValueError) as e:
    print(json.dumps({"status": "ERROR", "message": str(e)}))
    return 1
  print(json.dumps(summary, indent=2))
  return 0


if __name__ == "__main__":
  sys.exit(main())
