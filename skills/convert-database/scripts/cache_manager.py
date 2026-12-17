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

"""Module for managing local file-based caching."""

import collections
import datetime
import difflib
import enum
import hashlib
import json
import os
import re
import shutil
from typing import Any, Collection, Dict, List

from dependency_discovery import dependency_closure
from dependency_discovery import IDENTIFIER
from dependency_discovery import load_discovered
from dependency_discovery import name_references
from dependency_discovery import SYSTEM_SCHEMAS
from dependency_discovery import table_triggers
from dependency_discovery import write_name_index
from fs_utils import atomic_write_json
from fs_utils import atomic_write_text
from fs_utils import file_lock
from fs_utils import locked_update_json
from sql_lex import mask_sql
from sql_lex import strip_sql_comments

TYPE_TO_DIR = {
    "DATABASE_ENTITY_TYPE_TABLE": "Tables",
    "DATABASE_ENTITY_TYPE_VIEW": "Views",
    "DATABASE_ENTITY_TYPE_STORED_PROCEDURE": "Procedures",
    "DATABASE_ENTITY_TYPE_FUNCTION": "Functions",
    "DATABASE_ENTITY_TYPE_SEQUENCE": "Sequences",
    "DATABASE_ENTITY_TYPE_SYNONYM": "Synonyms",
    "DATABASE_ENTITY_TYPE_DATABASE_PACKAGE": "Packages",
    "DATABASE_ENTITY_TYPE_UDT": "Types",
    "DATABASE_ENTITY_TYPE_MATERIALIZED_VIEW": "MaterializedViews",
    "DATABASE_ENTITY_TYPE_INDEX": "Indexes",
    "DATABASE_ENTITY_TYPE_TRIGGER": "Triggers",
    "DATABASE_ENTITY_TYPE_CONSTRAINT": "Constraints",
}

# Child entities of a table (entity path {schema}/Tables/{table}/{Type}/{name}).
_CONSTRAINT = "DATABASE_ENTITY_TYPE_CONSTRAINT"
_INDEX = "DATABASE_ENTITY_TYPE_INDEX"
_CHILD_TYPES = (_CONSTRAINT, _INDEX, "DATABASE_ENTITY_TYPE_TRIGGER")
# `REFERENCES [schema.]table` of a foreign key, names optionally quoted.
_FK_RE = re.compile(
    r'REFERENCES\s+(?:("[^"]+"|\[[^\]]+\]|\w+)\.)?("[^"]+"|\[[^\]]+\]|\w+)',
    re.IGNORECASE,
)
_KEY_RE = re.compile(r"\b(?:PRIMARY\s+KEY|UNIQUE)\b", re.IGNORECASE)
# A sequence a table uses (e.g. in a column default), names optionally quoted:
# Oracle `[schema.]seq.NEXTVAL`, SQL Server `NEXT VALUE FOR [schema.]seq` and
# PostgreSQL `nextval('[schema.]seq')`. Groups: schema (or None), name.
_SEQUENCE_RES = (
    re.compile(
        rf'(?:({IDENTIFIER})\s*\.\s*)?({IDENTIFIER})\s*\.\s*"?(?:NEXTVAL|CURRVAL)\b',
        re.IGNORECASE,
    ),
    re.compile(
        rf"\bNEXT\s+VALUE\s+FOR\s+(?:({IDENTIFIER})\s*\.\s*)?({IDENTIFIER})",
        re.IGNORECASE,
    ),
    re.compile(
        r"""\bnextval\s*\(\s*'(?:("[^"]+"|[^'".]+)\.)?("[^"]+"|[^'".]+)'""",
        re.IGNORECASE,
    ),
)
_TABLE = "DATABASE_ENTITY_TYPE_TABLE"
_UDT = "DATABASE_ENTITY_TYPE_UDT"
_SCHEMA = "DATABASE_ENTITY_TYPE_SCHEMA"
# A type declared inside PL/SQL code (`TYPE t IS ...`, `SUBTYPE t IS ...`); it
# hides a schema-level type of the same name.
_LOCAL_TYPE_RE = re.compile(
    rf"\b(?:SUB)?TYPE\s+({IDENTIFIER})\s+IS\b", re.IGNORECASE
)
# A call in code, names having up to 3 dotted parts, optionally quoted:
# `EXEC[UTE] [@rc =] name` / `CALL name` / PostgreSQL trigger
# `EXECUTE FUNCTION|PROCEDURE name()` (group 1); `name(` (group 2); a
# statement that is only a name, i.e. a PL/SQL call without parentheses
# (`BEGIN log_it;`, group 3); a dotted name without parentheses, e.g. a PL/SQL
# `pkg.init;` or `pkg.g_const` (group 4; it only counts when it names a package
# member or a schema's routine). Not part of a longer name, a `#temp` table or
# an `@variable`.
_CALL_NAME = rf"(?:{IDENTIFIER})(?:\s*\.\s*(?:{IDENTIFIER})){{0,2}}"
_NOT_IN_NAME = r"(?<![\w@#$.])"
_CALL_RE = re.compile(
    rf"\b(?:EXEC(?:UTE)?|CALL)\s+(?:(?:FUNCTION|PROCEDURE|PROC)\s+)?"
    rf"(?:@[\w$#]+\s*=\s*)?({_CALL_NAME})"
    rf"|{_NOT_IN_NAME}({_CALL_NAME})\s*\("
    rf"|(?:\A|;|\b(?:BEGIN|THEN|ELSE|LOOP)\b)\s*({_CALL_NAME})(?=\s*;)"
    rf"|{_NOT_IN_NAME}((?:{IDENTIFIER})(?:\s*\.\s*(?:{IDENTIFIER})){{1,2}})",
    re.IGNORECASE,
)
# The word right before a position (searched in a bounded window).
_PREV_WORD_RE = re.compile(r"([A-Za-z_]+)\s*$")
# A `name(` right after these words is a definition, a table or a column list,
# not a call.
_NOT_A_CALL_AFTER = frozenset((
    "WITH",
    "FUNCTION",
    "PROCEDURE",
    "PROC",
    "TRIGGER",
    "PACKAGE",
    "BODY",
    "TABLE",
    "VIEW",
    "INTO",
    "INDEX",
    "REFERENCES",
    "KEY",
    "TYPE",
    "EXISTS",
))
# A routine declared by the code itself (`PROCEDURE p`, `FUNCTION f`, e.g. a
# package member or a nested PL/SQL routine), optionally qualified; group 1 is
# the word before (`DROP` / `ON` / `EXECUTE PROCEDURE x` only name a routine).
_LOCAL_ROUTINE_RE = re.compile(
    r"(?:\b([A-Za-z_]+)\s+)?"
    rf"\b(?:FUNCTION|PROCEDURE|PROC)\s+(?:(?:{IDENTIFIER})\s*\.\s*)*"
    rf"({IDENTIFIER})",
    re.IGNORECASE,
)
_NOT_A_DECLARATION_AFTER = frozenset(("DROP", "ON", "EXEC", "EXECUTE"))
# The entity types whose DDL can call routines and packages (including table
# defaults / generated columns, CHECK constraints, expression indexes, and UDT
# domains / object type bodies).
_CALLER_TYPES = (
    "DATABASE_ENTITY_TYPE_STORED_PROCEDURE",
    "DATABASE_ENTITY_TYPE_FUNCTION",
    "DATABASE_ENTITY_TYPE_DATABASE_PACKAGE",
    "DATABASE_ENTITY_TYPE_TRIGGER",
    "DATABASE_ENTITY_TYPE_VIEW",
    "DATABASE_ENTITY_TYPE_MATERIALIZED_VIEW",
    "DATABASE_ENTITY_TYPE_TABLE",
    "DATABASE_ENTITY_TYPE_CONSTRAINT",
    "DATABASE_ENTITY_TYPE_INDEX",
    "DATABASE_ENTITY_TYPE_UDT",
)

# Characters an entity name cannot keep in a directory name, and the escape.
_UNSAFE_NAME_CHAR_RE = re.compile("[%/\x00]")
_NAME_ESCAPE_RE = re.compile(r"%([0-9A-Fa-f]{2})")


class DdlType(enum.Enum):
  """Enum for different types of DDLs stored in the cache.

  SOURCE is the source database DDL (source.sql). PG is the single PostgreSQL
  draft DDL of the entity (pg.sql): the DDL DMS applies, whatever its kind
  (context.json `applyDdlKind` records whether it is DETERMINISTIC, AI or
  USER_EDIT). CANDIDATE is an agent's interim fix (candidate.sql).
  """

  SOURCE = "SOURCE"
  PG = "PG"
  CANDIDATE = "CANDIDATE"


# DDL files that agents must never modify directly. They are kept read-only
# (0444) on disk; only scripts write them (store_ddl, promote_candidate,
# save_converted_ddl). candidate.sql is the only DDL file agents write;
# promote_candidate copies an accepted candidate to pg.sql, and
# save_converted_ddl copies the Converter's conversion of an entity without a
# DMS draft to pg.sql.
READONLY_DDL_TYPES = (DdlType.SOURCE, DdlType.PG)
READONLY_MODE = 0o444
CANDIDATE_FILE = "candidate.sql"
# Claude Code refuses sub-agent writes to files named report*.md, summary*.md,
# findings*.md or analysis*.md, and the Entity Worker writes this file itself.
SUMMARY_FILE = "entity_summary.md"
PG_FILE = "pg.sql"
# In `.cache/dependencies.json`, an entity's dependencies found by scanning its
# code for calls (a heuristic, so possibly wrong). They order the conversion,
# but whatever is reachable only through them is applied in checks on a best
# effort basis: `best_effort` in the entity's dependencies.json.
INFERRED_KEY = "inferred"
BEST_EFFORT_KEY = "best_effort"
# In an entity's dependencies.json: the dependencies a DMS mapping rule renamed
# or retyped (see CacheManager._schema_changes).
SCHEMA_CHANGES_KEY = "schema_changes"
# The DDL kind agent fixes are committed to DMS with (set-draft-entity-ddl).
COMMIT_DDL_KIND = "AI"
# The column DMS adds to tables without a primary key; not part of the source.
_MD5_HASH_RE = re.compile(
    r"ALTER TABLE [^\s]+ ADD COLUMN md5_hash [^;\n$]+;?\n?", re.IGNORECASE
)

# First-line markers of agent-modified DDLs (see developer_instructions.md).
USER_EDIT_MARKER = "-- User edit fixed by the database-migration plugin"
FIXED_MARKER = "-- Fixed by the database-migration plugin"
AGENT_MARKERS = (USER_EDIT_MARKER, FIXED_MARKER)
# Read-only backup of each entity's originally downloaded pg.sql under .cache/
# for manual analysis and the HTML report; never modified by promote_candidate
# or read by agents.
BASE_DIR = "base"
# One entry per distinct version of the entity's PostgreSQL DDL (pg.sql and
# its candidates) with its best known score (see
# CacheManager.update_refinement). The report shows from it how many
# refinement rounds actually improved the DDL.
REFINEMENT_FILE = "refinement.json"
# Maps entity_path -> ddl_fingerprint of candidate.sql that passed
# pg_syntax_test (including plpgsql_check); checked by promote_candidate.
VALIDATED_CANDIDATES_FILE = "validated_candidates.json"
# `.cache/pending/<entity_path>/`: pg.sql, context.json and the PostgreSQL test
# files (`tests/case-N/test_target.py`, `target_result.json`) as they were
# before the first fix promoted during a conversion, until the fix is committed
# (or kept offline) or reverted (rejected by the user, or the worker was lost).
PENDING_DIR = "pending"
# In a pending backup: the entity had no pg.sql (no DMS draft) before the fix.
NO_PG_MARKER = "no_pg.sql"
# context.json flag: pg.sql was converted from source.sql in this conversion
# (DMS had no draft) by save_converted_ddl.
CONVERTED_FLAG = "convertedFromSource"
# In a pending backup of a converted entity: the conversion itself (pg.sql and
# context.json as save_converted_ddl wrote them). A restart, a lost worker or a
# deferral goes back to it instead of converting again; a user rejection goes
# back to no draft.
CONVERTED_PG_FILE = "converted.sql"
CONVERTED_CONTEXT_FILE = "converted_context.json"
# Code entity source types and the PostgreSQL draft type of each CREATE kind.
_PACKAGE_TYPE = "DATABASE_ENTITY_TYPE_DATABASE_PACKAGE"
_TRIGGER_TYPE = "DATABASE_ENTITY_TYPE_TRIGGER"
_VIEW_TYPES = (
    "DATABASE_ENTITY_TYPE_VIEW",
    "DATABASE_ENTITY_TYPE_MATERIALIZED_VIEW",
)
_ROUTINE_DRAFT_TYPES = {
    "FUNCTION": "DATABASE_ENTITY_TYPE_FUNCTION",
    "PROCEDURE": "DATABASE_ENTITY_TYPE_STORED_PROCEDURE",
}
_ROUTINE_SOURCE_TYPES = frozenset(_ROUTINE_DRAFT_TYPES.values())
_SEQUENCE = "DATABASE_ENTITY_TYPE_SEQUENCE"
_SYNONYM = "DATABASE_ENTITY_TYPE_SYNONYM"
_PG_IDENT = r'(?:"[^"]+"|[A-Za-z_][\w$#]*)'
_PG_QNAME = rf"{_PG_IDENT}(?:\s*\.\s*{_PG_IDENT})*"
_CREATE_ROUTINE_RE = re.compile(
    rf"\bCREATE\s+(?:OR\s+REPLACE\s+)?(FUNCTION|PROCEDURE)\s+({_PG_QNAME})",
    re.IGNORECASE,
)
_CREATE_VIEW_RE = re.compile(
    rf"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:(MATERIALIZED)\s+)?VIEW\s+"
    rf"(?:IF\s+NOT\s+EXISTS\s+)?({_PG_QNAME})",
    re.IGNORECASE,
)
_CREATE_TRIGGER_RE = re.compile(
    rf"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:CONSTRAINT\s+)?TRIGGER\s+({_PG_IDENT})"
    rf".*?\bON\s+({_PG_QNAME})",
    re.IGNORECASE | re.DOTALL,
)
_CREATE_SCHEMA_RE = re.compile(
    rf"\bCREATE\s+SCHEMA\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:AUTHORIZATION\s+)?({_PG_IDENT})",
    re.IGNORECASE,
)
_CREATE_TABLE_RE = re.compile(
    r"\bCREATE\s+(?:(?:(?:GLOBAL|LOCAL)\s+)?TEMP(?:ORARY)?\s+|"
    r"UNLOGGED\s+|FOREIGN\s+)?TABLE\s+"
    rf"(?:IF\s+NOT\s+EXISTS\s+)?({_PG_QNAME})",
    re.IGNORECASE,
)
_CREATE_INDEX_RE = re.compile(
    rf"\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?"
    rf"(?:IF\s+NOT\s+EXISTS\s+)?({_PG_IDENT})\s+ON\s+(?:ONLY\s+)?({_PG_QNAME})",
    re.IGNORECASE,
)
_ALTER_ADD_CONSTRAINT_RE = re.compile(
    rf"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?({_PG_QNAME})"
    rf"[^;]*?\bADD\s+CONSTRAINT\s+({_PG_IDENT})",
    re.IGNORECASE | re.DOTALL,
)
_ALTER_UNNAMED_OR_COL_CONSTRAINT_RE = re.compile(
    rf"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?({_PG_QNAME})"
    rf"[^;]*?\b(?:ADD\s+(?:PRIMARY\s+KEY|UNIQUE|CHECK|FOREIGN\s+KEY|EXCLUDE)|"
    rf"ALTER\s+(?:COLUMN\s+)?{_PG_IDENT}\s+SET\s+(?:DEFAULT|NOT\s+NULL))\b",
    re.IGNORECASE | re.DOTALL,
)
_CREATE_SEQUENCE_RE = re.compile(
    rf"\bCREATE\s+SEQUENCE\s+(?:IF\s+NOT\s+EXISTS\s+)?({_PG_QNAME})",
    re.IGNORECASE,
)
_CREATE_UDT_RE = re.compile(
    rf"\bCREATE\s+(?:TYPE|DOMAIN)\s+({_PG_QNAME})",
    re.IGNORECASE,
)
# Test case files under `<entity_dir>/tests/case-N/`.
TESTS_DIR = "tests"
TEST_TARGET_FILE = "test_target.py"
TARGET_RESULT_FILE = "target_result.json"
# A converted test's backup kept while it is adapted to a candidate's signature.
ADAPT_BACKUP_FILE = "test_target.before_adapt.py"


# Metadata bullet recorded in entity_summary.md when promote_candidate uses the
# skip_validation_reason escape hatch.
_VALIDATION_BYPASS_RE = re.compile(
    r"^[ \t]*[-*][ \t]*\*\*Validation Bypass\*\*[ \t]*:.*(?:\n|$)",
    re.MULTILINE,
)


def pg_skipped_dependencies(deps: Collection[str]) -> set[str]:
  """Returns table Indexes/<x> skipped because Constraints/<x> is also in `deps`.

  Avoids PostgreSQL 42P07 (duplicate relation) when DMS emits both a primary or
  unique constraint and its backing Oracle/SQL Server index.

  Args:
    deps: Dependency entity paths to inspect.
  """
  return {
      "/".join(parts[:3] + ["Indexes", parts[4]])
      for parts in (dep_id.split("/") for dep_id in deps)
      if len(parts) == 5 and parts[3] == "Constraints"
  }


def is_pg_optional_dependency(dep_id: str) -> bool:
  """Whether `dep_id` legitimately has no PostgreSQL DDL (synonym or bare schema)."""
  parts = dep_id.split("/")
  if len(parts) == 1:
    return True
  return len(parts) == 3 and parts[1] == "Synonyms"


def _pg_name(qname: str) -> str:
  """Lower-case dotted name without quotes, e.g. `"dbo"."Proc"` -> dbo.proc."""
  return ".".join(
      part.strip().strip('"').lower() for part in qname.split(".") if part
  )


def converted_object(
    ddl: str, context: Dict[str, Any], entity_id: str
) -> tuple[str, str, str | None]:
  """Returns (draft name, draft type, warning) of a converted entity's DDL.

  Read from its top-level CREATE statement, as DMS names drafts: routines and
  views by `schema.name`, triggers by `schema.table.trigger`, and an Oracle
  package converted to a schema by the schema name. Without a matching CREATE,
  the source name (in lower case) and type are used and a warning is returned.

  Args:
    ddl: The PostgreSQL DDL.
    context: The entity's context.json.
    entity_id: The entity path (its schema completes an unqualified table).
  """
  masked = mask_sql(ddl, mask_dollar_quotes=True)
  source_type = context.get("sourceEntityType") or ""
  source_name = (context.get("sourceEntityName") or "").lower()
  existing_name = (context.get("draftEntityName") or "").strip().lower()
  short = (existing_name or source_name).rsplit(".", 1)[-1]

  def _qualify_table(raw_table: str) -> str:
    table = _pg_name(raw_table)
    if "." not in table:
      table = f"{decode_name(entity_id.split('/', 1)[0]).lower()}.{table}"
    return table

  if source_type == _TRIGGER_TYPE:
    m = _CREATE_TRIGGER_RE.search(masked)
    if m:
      return (
          f"{_qualify_table(m.group(2))}.{_pg_name(m.group(1))}",
          _TRIGGER_TYPE,
          None,
      )
  elif source_type in _VIEW_TYPES:
    m = _CREATE_VIEW_RE.search(masked)
    if m:
      return (
          _pg_name(m.group(2)),
          _VIEW_TYPES[1] if m.group(1) else _VIEW_TYPES[0],
          None,
      )
  elif source_type == _PACKAGE_TYPE:
    m = _CREATE_SCHEMA_RE.search(masked)
    if m:
      return _pg_name(m.group(1)), _SCHEMA, None
    return (
        short,
        _SCHEMA,
        "No CREATE SCHEMA statement found; used the package schema name",
    )
  elif source_type == _TABLE:
    m = _CREATE_TABLE_RE.search(masked)
    if m:
      return _pg_name(m.group(1)), _TABLE, None
  elif source_type == _INDEX:
    m = _CREATE_INDEX_RE.search(masked)
    if m:
      return (
          f"{_qualify_table(m.group(2))}.{_pg_name(m.group(1))}",
          _INDEX,
          None,
      )
  elif source_type == _CONSTRAINT:
    m = _ALTER_ADD_CONSTRAINT_RE.search(masked)
    if m:
      return (
          f"{_qualify_table(m.group(1))}.{_pg_name(m.group(2))}",
          _CONSTRAINT,
          None,
      )
    if _ALTER_UNNAMED_OR_COL_CONSTRAINT_RE.search(masked):
      return existing_name or source_name, _CONSTRAINT, None
  elif source_type == _SEQUENCE:
    m = _CREATE_SEQUENCE_RE.search(masked)
    if m:
      return _pg_name(m.group(1)), _SEQUENCE, None
  elif source_type == _UDT:
    m = _CREATE_UDT_RE.search(masked)
    if m:
      return _pg_name(m.group(1)), _UDT, None
  elif source_type == _SCHEMA:
    m = _CREATE_SCHEMA_RE.search(masked)
    if m:
      return _pg_name(m.group(1)), _SCHEMA, None
  elif source_type == _SYNONYM:
    if m := _CREATE_VIEW_RE.search(masked):
      return (
          _pg_name(m.group(2)),
          _VIEW_TYPES[1] if m.group(1) else _VIEW_TYPES[0],
          None,
      )
    if m := _CREATE_ROUTINE_RE.search(masked):
      return (
          _pg_name(m.group(2)),
          _ROUTINE_DRAFT_TYPES[m.group(1).upper()],
          None,
      )
    if m := _CREATE_UDT_RE.search(masked):
      return _pg_name(m.group(1)), _UDT, None
  elif source_type in _ROUTINE_SOURCE_TYPES or not source_type:
    routines = [
        (_pg_name(m.group(2)), _ROUTINE_DRAFT_TYPES[m.group(1).upper()])
        for m in _CREATE_ROUTINE_RE.finditer(masked)
    ]
    for name, draft_type in routines:
      if name.rsplit(".", 1)[-1] == short:
        return name, draft_type, None
    if routines:
      return routines[0][0], routines[0][1], None
  return (
      source_name,
      source_type,
      (
          "No CREATE statement of the entity's kind found; the source name and"
          " type were recorded as the draft name and type"
      ),
  )


def iter_pg_dependencies(
    cm: "CacheManager",
    deps: Collection[str],
    prefer_candidates: bool = False,
    *,
    warn_entity_path: str | None = None,
    warn_label: str = "DDL",
    warn_if_empty: bool = False,
):
  """Yields `(dep_id, ddl, dep_path)` for applicable PostgreSQL dependencies.

  Skips an index whose constraint is also a dependency, and dependencies
  without DDL. With `warn_entity_path`, logs a WARNING for a dependency whose
  DDL file is missing (or, with `warn_if_empty`, also empty) unless it
  legitimately has none (see is_pg_optional_dependency).

  Args:
    cm: CacheManager instance for reading dependency DDLs and logging.
    deps: Ordered dependency entity paths.
    prefer_candidates: Whether to prefer `candidate.sql` over `pg.sql`.
    warn_entity_path: Entity path to log missing-DDL warnings against, if any.
    warn_label: Label used in missing-DDL warning messages.
    warn_if_empty: Whether to also warn when a DDL file exists but is empty.
  """
  skipped = pg_skipped_dependencies(deps)
  for dep_id in deps:
    if dep_id in skipped:
      continue
    ddl, dep_path = cm.get_dependency_ddl(dep_id, prefer_candidates)
    if ddl.strip():
      yield dep_id, ddl, dep_path
    elif (
        warn_entity_path is not None
        and (warn_if_empty or not os.path.isfile(dep_path))
        and not is_pg_optional_dependency(dep_id)
    ):
      cm.append_log_entry(
          "WARNING",
          f"No {warn_label} found for dependency {dep_id}",
          warn_entity_path,
      )


def safe_subpath(root: str, rel_path: str, *, suffix: str = "") -> str:
  """Joins `rel_path` (plus `suffix`) under `root`, rejecting escapes."""
  if (
      not isinstance(rel_path, str)
      or "\x00" in rel_path
      or os.path.isabs(rel_path)
      or any(p in ("", ".", "..") for p in re.split(r"[/\\]", rel_path))
  ):
    raise ValueError(f"Invalid entity path: {rel_path!r}")
  target = os.path.join(root, *rel_path.split("/")) + suffix
  real_root = os.path.realpath(root)
  real_target = os.path.realpath(target)
  try:
    common = os.path.commonpath([real_root, real_target])
  except ValueError as e:
    raise ValueError(f"Invalid entity path: {rel_path!r}") from e
  if common != real_root or real_target == real_root:
    raise ValueError(f"Invalid entity path: {rel_path!r}")
  return target


def _sync_summary_validation_bypass(
    entity_dir: str, reason: str | None
) -> None:
  """Updates or clears `- **Validation Bypass**:` in an existing entity_summary.md."""
  summary_path = os.path.join(entity_dir, SUMMARY_FILE)
  if not os.path.isfile(summary_path):
    return
  with open(summary_path, "r", encoding="utf-8") as f:
    text = f.read()
  cleaned = _VALIDATION_BYPASS_RE.sub("", text)
  if reason:
    line = f"- **Validation Bypass**: {reason}\n"
    m = re.search(r"^##\s+", cleaned, re.MULTILINE)
    if m:
      prefix = cleaned[: m.start()].rstrip("\n")
      updated = f"{prefix}\n{line}\n{cleaned[m.start():]}"
    else:
      prefix = cleaned.rstrip("\n")
      updated = f"{prefix}\n{line}" if prefix else line
  else:
    updated = cleaned
  if updated != text:
    atomic_write_text(summary_path, updated)


def ddl_fingerprint(ddl: str | None) -> str:
  """Identifies a version of a PostgreSQL DDL, ignoring cosmetic differences.

  The agent marker lines (AGENT_MARKERS), the column DMS adds to tables
  without a primary key, trailing whitespace and leading/trailing blank lines
  are ignored, so a candidate and the pg.sql it is promoted to (which gains
  the marker) have the same fingerprint.

  Args:
    ddl: The PostgreSQL DDL text, or None.

  Returns:
    The first 12 hex digits of the SHA-256 of the normalized DDL.
  """
  lines = [
      line.rstrip()
      for line in _MD5_HASH_RE.sub("", ddl or "").splitlines()
      if line.strip() not in AGENT_MARKERS
  ]
  normalized = "\n".join(lines).strip("\n")
  return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]


def is_comment_only_ddl(ddl: str | None) -> bool:
  """True if a DDL has no statement: only comments, whitespace or semicolons.

  This is what DMS writes for an object it could not convert (e.g. `--DMS
  could not convert the object at this time, please edit manually`). Applying
  such a DDL succeeds but creates nothing.

  Args:
    ddl: The DDL text.

  Returns:
    True if `ddl` contains no SQL statements.
  """
  return not strip_sql_comments(ddl).replace(";", "").strip()


def _write_ddl_file(path: str, content: str, readonly: bool):
  """Atomically writes a DDL file (0444 when `readonly`, else 0644)."""
  atomic_write_text(path, content, mode=READONLY_MODE if readonly else 0o644)


def _read_json(path: str, default: Any) -> Any:
  """Loads a JSON file; `default` if it does not exist (invalid JSON raises)."""
  if not os.path.exists(path):
    return default
  with open(path, "r", encoding="utf-8") as f:
    return json.load(f)


def _write_json(path: str, obj: Any):
  atomic_write_json(path, obj)


def _cleanup_adapted_backups(entity_dir: str, restore: bool) -> None:
  """Restores or deletes `tests/case-*/test_target.before_adapt.py` backups."""
  tests_dir = os.path.join(entity_dir, TESTS_DIR)
  if not os.path.isdir(tests_dir):
    return
  for entry in os.listdir(tests_dir):
    case_dir = os.path.join(tests_dir, entry)
    backup = os.path.join(case_dir, ADAPT_BACKUP_FILE)
    if not os.path.isfile(backup):
      continue
    if restore:
      os.replace(backup, os.path.join(case_dir, TEST_TARGET_FILE))
    else:
      os.remove(backup)


def _cleanup_entity_scratch(entity_dir: str) -> None:
  """Deletes `<entity_dir>/.scratch` temporary SQL files if present."""
  scratch_dir = os.path.join(entity_dir, ".scratch")
  if os.path.isdir(scratch_dir):
    shutil.rmtree(scratch_dir, ignore_errors=True)


def check_workspace_id(workspace_id: str) -> None:
  """Raises ValueError unless `workspace_id` is a safe single path segment."""
  if (
      not isinstance(workspace_id, str)
      or workspace_id in ("", ".", "..")
      or workspace_id.startswith("-")
      or re.search(r"[/\\:\s\x00-\x1f\x7f]", workspace_id)
  ):
    raise ValueError(f"Invalid workspace_id: {workspace_id!r}")


def encode_name(name: str) -> str:
  """Turns an entity name into a single, safe directory name.

  `%`, `/` and NUL become `%XX`, and the names `.` and `..` become `%2E` and
  `%2E%2E`, so a name can neither add a level to the tree nor leave it. All
  other characters, dots and backslashes included, are kept. `decode_name`
  reverses it.

  Args:
    name: The raw entity or schema name.

  Returns:
    The percent-encoded directory name.
  """
  name = name or ""
  if name in (".", ".."):
    return "%2E" * len(name)
  return _UNSAFE_NAME_CHAR_RE.sub(lambda m: f"%{ord(m[0]):02X}", name)


def decode_name(dir_name: str) -> str:
  """Reverses `encode_name`."""
  return _NAME_ESCAPE_RE.sub(lambda m: chr(int(m[1], 16)), dir_name)


def path_to_fullname(path_id: str) -> str:
  """Reconstructs the dotted full name from a hierarchical path ID."""
  if not path_id:
    return ""
  parts = path_id.split("/")
  if len(parts) in (1, 3, 5):  # name, schema/Type/name, .../Type/name
    names = parts[::2]
  else:
    type_dirs = set(TYPE_TO_DIR.values())
    names = [p for p in parts if p not in type_dirs]
  return ".".join(decode_name(p) for p in names)


def _add_edge(deps_map: Dict[str, Any], path: str, dep: str) -> bool:
  """Adds `dep` to `path`'s dependencies, unless present or closing a cycle.

  `dep` must be in the graph (the tree); a reference to anything else is
  ignored.

  Args:
    deps_map: Dependency graph mapping entity path to metadata dict.
    path: Dependent entity path.
    dep: Dependency entity path to add.

  Returns:
    True if the edge was added, False otherwise.
  """
  deps = deps_map[path].setdefault("dependencies", [])
  if (
      dep != path
      and dep in deps_map
      and dep not in deps
      and path not in dependency_closure(dep, deps_map)
  ):
    deps.append(dep)
    return True
  return False


# A column definition of CREATE TABLE: the name, then the (possibly qualified)
# type with its optional arguments (`decimal(10,4)`, `VARCHAR2(20 BYTE)`,
# `character varying(40)`).
_COLUMN_RE = re.compile(
    rf"\s*({IDENTIFIER})\s+("
    r"(?:national\s+)?(?:character|char|nchar)(?:\s+varying)?\b|"
    r"double\s+precision\b|"
    rf"(?:{IDENTIFIER})(?:\s*\.\s*(?:{IDENTIFIER}))*)"
    r"(\s*\([^)]*\))?",
    re.IGNORECASE,
)
_NOT_A_COLUMN = frozenset((
    "CONSTRAINT",
    "PRIMARY",
    "UNIQUE",
    "FOREIGN",
    "CHECK",
    "INDEX",
    "KEY",
    "PERIOD",
    "EXCLUDE",
    "LIKE",
))
# Types whose arguments (precision and scale, or length) are comparable across
# the engines; another type is compared by name only.
_EXACT_NUMERIC = frozenset(("decimal", "numeric", "number", "dec"))
_CHARACTER_RE = re.compile(
    r"(?:national )?(?:n?char(?:acter)?(?: varying)?|n?varchar2?)"
)
_Column = collections.namedtuple("_Column", "name type family args")


def _type_args(family: str, args: str) -> tuple[str, ...]:
  """Comparable type arguments: (precision, scale) of an exact numeric."""
  nums = re.findall(r"-?\d+|\*", args)
  if family == "exact numeric" and nums:
    precision, scale = (nums + ["0"])[:2]
    return ("38" if precision == "*" else precision, scale)
  return tuple(n for n in nums if n != "*")


def _table_columns(ddl: str, source: bool) -> List[_Column]:
  """Extracts the columns of a CREATE TABLE statement.

  Args:
    ddl: The table DDL text.
    source: Whether `ddl` is source-engine SQL (`$$` is not a quote there).

  Returns:
    List of `_Column` tuples, or an empty list if no CREATE TABLE is found.
  """
  masked = mask_sql(ddl, dollar_quotes=not source)
  m = re.search(r"\bCREATE\b[^;(]*?\bTABLE\b[^;(]*\(", masked, re.IGNORECASE)
  if not m:
    return []
  parts, depth, start = [], 1, m.end()
  for i in range(m.end(), len(masked)):
    depth += {"(": 1, ")": -1}.get(masked[i], 0)
    if depth == 0 or (depth == 1 and masked[i] == ","):
      parts.append(masked[start:i])
      start = i + 1
    if depth == 0:
      break
  columns = []
  for col in filter(None, map(_COLUMN_RE.match, parts)):
    if col[1].upper() not in _NOT_A_COLUMN:
      base = re.sub(r"\s+", " ", col[2].lower()).strip('"[]')
      if base in _EXACT_NUMERIC:
        family = "exact numeric"
      elif _CHARACTER_RE.fullmatch(base):
        family = "character"
      else:
        family = base
      args = re.sub(r"\s+", " ", col[3] or "").strip()
      columns.append(
          _Column(
              col[1].strip('"[]'),
              f"{col[2]}{args}",
              family,
              _type_args(family, args),
          )
      )
  return columns


def _changed_columns(
    before: List[_Column], after: List[_Column]
) -> list[dict[str, str]]:
  """Finds renamed or retyped columns between source and target tables.

  Matched by position, or by name when a column was added or dropped (then a
  rename cannot be told from a drop). Retyped: another precision, scale or
  length within the same type family (other type differences come from the
  engines' type mapping).

  Args:
    before: Source table columns.
    after: Target table columns.

  Returns:
    List of `{"from": "<name> <type>", "to": "<name> <type>"}` dicts.
  """
  if len(before) == len(after):
    pairs = zip(before, after)
  else:
    by_name = {a.name.lower(): a for a in after}
    pairs = (
        (b, by_name[b.name.lower()])
        for b in before
        if b.name.lower() in by_name
    )
  return [
      {"from": f"{b.name} {b.type}", "to": f"{a.name} {a.type}"}
      for b, a in pairs
      if b.name.lower() != a.name.lower()
      or (b.family == a.family and b.args and a.args and b.args != a.args)
  ]


def _called_names(masked: str) -> List[List[str]]:
  """Extracts the (up to 3-part, lower-case) names a DDL calls; see _CALL_RE.

  Args:
    masked: SQL text with comments and string literals masked (`mask_sql`), so
      names inside dynamic SQL strings are not seen.

  Returns:
    Deduplicated list of called name-part lists in order of appearance.
  """
  calls = []
  seen = set()
  for m in _CALL_RE.finditer(masked):
    group = m.lastindex
    raw = m.group(group)
    if group != 1:
      start = m.start(group)
      window = max(0, start - 256)
      word = _PREV_WORD_RE.search(masked, window, start)
      prev = word.group(1).upper() if word else ""
      # `AS x(a, b)` is an alias's column list; `CAST(v AS pkg.t_tab)` still
      # names the package.
      if prev in _NOT_A_CALL_AFTER or (prev == "AS" and group == 2):
        continue
      # `FROM (SELECT ...) x(a, b)`: a derived table's column list (a bare
      # name; `TOP (10) dbo.fn(x)` is a call).
      if (
          group == 2
          and "." not in raw
          and masked[window:start].rstrip()[-1:] == ")"
      ):
        continue
    names = [
        part.strip().strip('"[]').lower()
        for part in re.findall(rf"{IDENTIFIER}", raw)
    ]
    if names and tuple(names) not in seen:
      seen.add(tuple(names))
      calls.append(names)
  return calls


class CacheManager:
  """Orchestrates local file-based caching under the conversion-workspaces/ workspace directory.

  Attributes:
    workspace_dir: The absolute path to the user's active project workspace.
    workspace_id: The unique string ID of the target Cloud DMS conversion
      workspace.
    cache_dir: The persistent workspace-specific root folder path for caches.
    meta_dir: The tree's `.cache` folder (DMS data, state, dependency graph).
  """

  def __init__(
      self, workspace_dir: str, workspace_id: str, create: bool = True
  ):
    """`create`: create the tree folders (`cache_dir`, `meta_dir`) if missing."""
    check_workspace_id(workspace_id)
    self.workspace_dir = workspace_dir
    self.workspace_id = workspace_id
    self.cache_dir = os.path.join(
        workspace_dir, "conversion-workspaces", workspace_id
    )
    self.meta_dir = os.path.join(self.cache_dir, ".cache")
    if create:
      os.makedirs(self.meta_dir, exist_ok=True)

  def get_path_id(self, id_obj: dict[str, Any]) -> str:
    """Constructs the hierarchical path ID from DMS entity ID metadata.

    Loads the schemas list from disk to handle schema names containing dots.
    Each name becomes one directory name via `encode_name`.

    Args:
      id_obj: Entity ID dictionary from DMS metadata.

    Returns:
      The slash-delimited hierarchical entity path ID.
    """
    entity_type = id_obj.get("type")
    short_name = encode_name(id_obj.get("shortName"))
    parent_name = id_obj.get("parentName")
    parent_type = id_obj.get("parentType")

    if not parent_name:
      return short_name

    if parent_type == "DATABASE_ENTITY_TYPE_SCHEMA":
      type_dir = TYPE_TO_DIR.get(entity_type, "UnknownType")
      return f"{encode_name(parent_name)}/{type_dir}/{short_name}"

    elif parent_type in (
        "DATABASE_ENTITY_TYPE_TABLE",
        "DATABASE_ENTITY_TYPE_VIEW",
        "DATABASE_ENTITY_TYPE_MATERIALIZED_VIEW",
    ):
      schema = next(
          (
              s
              for s in sorted(self.get_schemas() or (), key=len, reverse=True)
              if parent_name.startswith(s + ".")
          ),
          None,
      )
      if schema:
        parent_short_name = parent_name[len(schema) + 1 :]
      else:
        schema, _, parent_short_name = parent_name.partition(".")

      parent_dir = TYPE_TO_DIR.get(parent_type)
      type_dir = TYPE_TO_DIR.get(entity_type, "UnknownType")
      return (
          f"{encode_name(schema)}/{parent_dir}/{encode_name(parent_short_name)}"
          f"/{type_dir}/{short_name}"
      )

    else:
      clean_parent = "/".join(encode_name(p) for p in parent_name.split("."))
      return f"{clean_parent}/{short_name}"

  def _safe_subpath(self, root: str, entity_id: str) -> str:
    """Joins `entity_id` under `root`, rejecting traversal outside `root`."""
    return safe_subpath(root, entity_id)

  def entity_dir_path(self, entity_id: str) -> str:
    """Returns the folder path of an entity, without creating it.

    Args:
      entity_id: The hierarchical entity path (e.g., 'dbo/Procedures/TestFunc').

    Returns:
      The path of the entity's folder under `entities/`.

    Raises:
      ValueError: If the entity path is empty, absolute, has an empty, `.` or
        `..` part, or resolves outside `entities/`.
    """
    return self._safe_subpath(
        os.path.join(self.cache_dir, "entities"), entity_id
    )

  def base_pg_path(self, entity_id: str) -> str:
    """Returns the path of an entity's downloaded base pg.sql under `.cache/base/`.

    Does not create directories.

    Args:
      entity_id: The hierarchical entity path.

    Raises:
      ValueError: For an invalid entity path.
    """
    base_dir = self._safe_subpath(
        os.path.join(self.meta_dir, BASE_DIR), entity_id
    )
    return os.path.join(base_dir, PG_FILE)

  def get_entity_dir(self, entity_id: str) -> str:
    """Like `entity_dir_path`, and creates the folder (ValueError if outside)."""
    entity_dir = self.entity_dir_path(entity_id)
    os.makedirs(entity_dir, exist_ok=True)
    return entity_dir

  def get_context(self, entity_id: str) -> Dict[str, Any]:
    """Loads an entity's cached context.json ({} if missing or invalid)."""
    path = os.path.join(self.entity_dir_path(entity_id), "context.json")
    try:
      return _read_json(path, {})
    except json.JSONDecodeError:
      return {}

  def store_context(
      self,
      entity_id: str,
      context: Dict[str, Any],
  ):
    """Caches context metadata for an entity (merged into context.json)."""
    existing_context = self.get_context(entity_id)
    existing_context.update(context)
    _write_json(
        os.path.join(self.get_entity_dir(entity_id), "context.json"),
        existing_context,
    )

  def get_current_ddl(self, entity_id: str) -> str:
    """Retrieves the cached DDL that is set to be applied for an entity."""
    return self.get_ddl(entity_id, DdlType.PG)

  def get_ddl(
      self,
      entity_id: str,
      ddl_type: DdlType,
  ) -> str:
    """Retrieves the cached DDL for a given entity and DDL type ("" if none)."""
    file_path = os.path.join(
        self.entity_dir_path(entity_id), f"{ddl_type.name.lower()}.sql"
    )
    if not os.path.exists(file_path):
      return ""
    with open(file_path, "r", encoding="utf-8") as f:
      return _MD5_HASH_RE.sub("", f.read())

  def store_ddl(self, entity_id: str, ddl: str, ddl_type: DdlType):
    """Writes an entity's DDL file (source.sql or pg.sql) during the bootstrap.

    The DDL text comes from the bulk describe-ddls JSON in `.cache`; this is
    what creates the per-entity file. Agents only ever work with the files.

    Args:
      entity_id: The entity ID.
      ddl: The DDL text.
      ddl_type: The DDL type.
    """
    context = self.get_context(entity_id)
    if "DATABASE_ENTITY_TYPE_TABLE" in (
        context.get("sourceEntityType"),
        context.get("draftEntityType"),
    ):
      ddl = _MD5_HASH_RE.sub("", ddl)

    entity_dir = self.get_entity_dir(entity_id)
    file_path = os.path.join(entity_dir, f"{ddl_type.name.lower()}.sql")
    _write_ddl_file(file_path, ddl, readonly=ddl_type in READONLY_DDL_TYPES)
    if ddl_type == DdlType.PG:
      base_path = self.base_pg_path(entity_id)
      os.makedirs(os.path.dirname(base_path), exist_ok=True)
      _write_ddl_file(base_path, ddl, readonly=True)

  def _validated_candidates_path(self) -> str:
    return os.path.join(self.meta_dir, VALIDATED_CANDIDATES_FILE)

  def _update_validated_candidates(self, mutator) -> None:
    path = self._validated_candidates_path()
    os.makedirs(self.meta_dir, exist_ok=True)
    locked_update_json(path, dict, mutator, sort_keys=True)

  def record_validated_candidate(self, entity_id: str, ddl_hash: str) -> None:
    """Records that `entity_id`'s candidate.sql (`ddl_hash`) passed pg_syntax_test."""
    self._update_validated_candidates(
        lambda data: data.__setitem__(entity_id, ddl_hash)
    )

  def clear_validated_candidate(self, entity_id: str) -> None:
    """Removes any recorded pg_syntax_test validation for `entity_id`."""
    if not os.path.exists(self._validated_candidates_path()):
      return
    self._update_validated_candidates(lambda data: data.pop(entity_id, None))

  def is_candidate_validated(self, entity_id: str, ddl_hash: str) -> bool:
    """True if `ddl_hash` is recorded as passing pg_syntax_test for `entity_id`."""
    path = self._validated_candidates_path()
    if not os.path.exists(path):
      return False
    try:
      with open(path, "r", encoding="utf-8") as f:
        data = json.loads(f.read() or "{}")
    except (OSError, ValueError):
      return False
    return isinstance(data, dict) and data.get(entity_id) == ddl_hash

  def _pending_dir(self, entity_id: str) -> str:
    return self._safe_subpath(
        os.path.join(self.meta_dir, PENDING_DIR), entity_id
    )

  def has_pending_fix(self, entity_id: str) -> bool:
    """Whether pg.sql holds a fix promoted during this conversion (backed up)."""
    return os.path.isfile(os.path.join(self._pending_dir(entity_id), PG_FILE))

  def backup_before_fix(self, entity_id: str) -> bool:
    """Saves pg.sql, context.json and the PostgreSQL test files before a fix.

    Taken before the first fix is promoted; later promotions keep it, so it
    always holds the DDL that DMS applied when the conversion of the entity
    started, with each test case's `test_target.py` (before any signature
    adaptation) and `target_result.json`. pg.sql is written last: it marks a
    complete backup.

    Args:
      entity_id: The hierarchical entity path.

    Returns:
      True if a backup was written now.
    """
    if self.has_pending_fix(entity_id):
      # Test cases written after the backup (e.g. converted after the first
      # compile fix or a saved conversion) are added before a later promotion
      # deletes their pre-adaptation copies.
      self._backup_tests(entity_id, only_missing=True)
      return False
    entity_dir = self.entity_dir_path(entity_id)
    pg_path = os.path.join(entity_dir, PG_FILE)
    had_pg = os.path.isfile(pg_path)
    pg_text = ""
    if had_pg:
      with open(pg_path, "r", encoding="utf-8") as f:
        pg_text = f.read()
    backup_dir = self._pending_dir(entity_id)
    os.makedirs(backup_dir, exist_ok=True)
    no_pg_marker = os.path.join(backup_dir, NO_PG_MARKER)
    if had_pg:
      if os.path.exists(no_pg_marker):
        os.remove(no_pg_marker)
    else:
      # No DMS draft: the entity had no pg.sql; reverting removes it again.
      with open(no_pg_marker, "w", encoding="utf-8"):
        pass
    _write_json(
        os.path.join(backup_dir, "context.json"), self.get_context(entity_id)
    )
    self._backup_tests(entity_id, only_missing=False)
    _write_ddl_file(os.path.join(backup_dir, PG_FILE), pg_text, readonly=False)
    return True

  def _backup_tests(self, entity_id: str, only_missing: bool) -> None:
    """Copies each case's `test_target.py` (pre-adaptation) and result.

    Args:
      entity_id: The hierarchical entity path.
      only_missing: When True, cases the backup already holds are left as is.
    """
    entity_dir = self.entity_dir_path(entity_id)
    backup_dir = self._pending_dir(entity_id)
    tests_dir = os.path.join(entity_dir, TESTS_DIR)
    if not os.path.isdir(tests_dir):
      return
    for entry in os.listdir(tests_dir):
      case_dir = os.path.join(tests_dir, entry)
      if not os.path.isdir(case_dir):
        continue
      saved = os.path.join(backup_dir, TESTS_DIR, entry)
      if only_missing and os.path.isdir(saved):
        continue
      target = os.path.join(case_dir, ADAPT_BACKUP_FILE)
      if not os.path.isfile(target):
        target = os.path.join(case_dir, TEST_TARGET_FILE)
      if not os.path.isfile(target):
        continue  # Not converted yet: nothing to restore.
      os.makedirs(saved, exist_ok=True)
      shutil.copyfile(target, os.path.join(saved, TEST_TARGET_FILE))
      result = os.path.join(case_dir, TARGET_RESULT_FILE)
      if os.path.isfile(result):
        shutil.copyfile(result, os.path.join(saved, TARGET_RESULT_FILE))

  def pending_fix_diff(self, entity_id: str) -> str:
    """Unified diff from the backed-up pg.sql to the current one ("" if none)."""
    if not self.has_pending_fix(entity_id):
      return ""
    backup_dir = self._pending_dir(entity_id)
    before = []
    if not os.path.isfile(os.path.join(backup_dir, NO_PG_MARKER)):
      with open(os.path.join(backup_dir, PG_FILE), encoding="utf-8") as f:
        before = f.readlines()
    with open(
        os.path.join(self.entity_dir_path(entity_id), PG_FILE), encoding="utf-8"
    ) as f:
      after = f.readlines()
    return "".join(
        difflib.unified_diff(
            before,
            after,
            fromfile="pg.sql (before)" if before else "pg.sql (none: no draft)",
            tofile="pg.sql (fixed)",
        )
    )

  def keep_pending_fix(self, entity_id: str) -> bool:
    """Drops the backup: the promoted fix stays. True if there was one."""
    backup_dir = self._pending_dir(entity_id)
    if not os.path.isdir(backup_dir):
      return False
    shutil.rmtree(backup_dir)
    # Prune the now-empty schema/type folders above the entity's backup.
    root = os.path.join(self.meta_dir, PENDING_DIR)
    parent = os.path.dirname(backup_dir)
    while os.path.abspath(parent).startswith(os.path.abspath(root) + os.sep):
      try:
        os.rmdir(parent)
      except OSError:
        break
      parent = os.path.dirname(parent)
    return True

  def revert_pending_fix(
      self, entity_id: str, keep_conversion: bool = False
  ) -> bool:
    """Restores the files saved by `backup_before_fix`, then drops the backup.

    pg.sql, context.json and each saved test case's `test_target.py` and
    `target_result.json` (removed if the case had none) go back to their state
    before the fix, and refinement.json no longer marks any version committed.

    For an entity converted from source.sql (save_converted_ddl), "before the
    fix" means no draft: pg.sql is removed and the name index rebuilt. With
    `keep_conversion` (a restart, a lost worker or a deferral), pg.sql and
    context.json go back to the conversion instead and the backup is kept, so
    the entity is not converted again and a later rejection still removes it.

    Args:
      entity_id: The hierarchical entity path.
      keep_conversion: If True and the entity was converted from source.sql,
        restore the saved conversion rather than removing pg.sql.

    Returns:
      True if a promoted fix was reverted.
    """
    if not self.has_pending_fix(entity_id):
      return False
    backup_dir = self._pending_dir(entity_id)
    entity_dir = self.entity_dir_path(entity_id)
    pg_path = os.path.join(entity_dir, PG_FILE)
    converted_pg = os.path.join(backup_dir, CONVERTED_PG_FILE)
    converted = os.path.isfile(converted_pg)
    keep = keep_conversion and converted
    if keep:
      with open(converted_pg, "r", encoding="utf-8") as f:
        pg_text = f.read()
      _write_ddl_file(pg_path, pg_text, readonly=True)
      context = _read_json(
          os.path.join(backup_dir, CONVERTED_CONTEXT_FILE), None
      )
    else:
      if os.path.isfile(os.path.join(backup_dir, NO_PG_MARKER)):
        if os.path.exists(pg_path):
          os.chmod(pg_path, 0o644)
          os.remove(pg_path)
      else:
        with open(
            os.path.join(backup_dir, PG_FILE), "r", encoding="utf-8"
        ) as f:
          pg_text = f.read()
        _write_ddl_file(pg_path, pg_text, readonly=True)
      context = _read_json(os.path.join(backup_dir, "context.json"), None)
    if isinstance(context, dict):
      type_before = self.get_context(entity_id).get("draftEntityType")
      _write_json(os.path.join(entity_dir, "context.json"), context)
      if keep and context.get("draftEntityType") != type_before:
        # A fix had changed the object kind; the index follows it back.
        write_name_index(
            self.meta_dir, os.path.join(self.cache_dir, "entities")
        )
    saved_tests = os.path.join(backup_dir, TESTS_DIR)
    if os.path.isdir(saved_tests):
      for entry in os.listdir(saved_tests):
        case_dir = os.path.join(entity_dir, TESTS_DIR, entry)
        if not os.path.isdir(case_dir):
          continue
        for name in (TEST_TARGET_FILE, TARGET_RESULT_FILE):
          saved = os.path.join(saved_tests, entry, name)
          current = os.path.join(case_dir, name)
          if os.path.isfile(saved):
            shutil.copyfile(saved, current)
          elif name == TARGET_RESULT_FILE and os.path.isfile(current):
            os.remove(current)
        adapt_backup = os.path.join(case_dir, ADAPT_BACKUP_FILE)
        if os.path.isfile(adapt_backup):
          os.remove(adapt_backup)
    refinement = os.path.join(entity_dir, REFINEMENT_FILE)
    if os.path.isfile(refinement):
      kept_hash = ddl_fingerprint(pg_text) if keep else None

      def _uncommit(data: dict[str, Any]) -> None:
        for version in data.get("versions") or []:
          if isinstance(version, dict):
            version.pop("committed", None)
            if kept_hash and version.get("hash") == kept_hash:
              version["committed"] = True

      locked_update_json(refinement, dict, _uncommit)
    if keep:
      return True
    self.keep_pending_fix(entity_id)
    if converted:
      # The entity's draft name left the tree with its conversion.
      write_name_index(self.meta_dir, os.path.join(self.cache_dir, "entities"))
    return True

  def remove_candidate(self, entity_id: str) -> bool:
    """Deletes an entity's candidate.sql, if any, restoring adapted test backups.

    Args:
      entity_id: The hierarchical entity path.

    Returns:
      True if a file was removed.
    """
    self.clear_validated_candidate(entity_id)
    entity_dir = self.entity_dir_path(entity_id)
    _cleanup_adapted_backups(entity_dir, restore=True)
    _cleanup_entity_scratch(entity_dir)
    path = os.path.join(entity_dir, CANDIDATE_FILE)
    if os.path.isfile(path):
      os.remove(path)
      return True
    return False

  def clear_candidates(self, keep: Collection[str] = ()) -> int:
    """Deletes every candidate.sql in the tree.

    Run before a workspace operation (and on a resumed conversion run) so that
    only candidates created from then on exist.

    Args:
      keep: Entity paths whose candidate.sql must stay (awaiting approval).

    Returns:
      The number of candidate.sql files removed.
    """
    keep_set = set(keep)
    removed = 0
    entities_dir = os.path.join(self.cache_dir, "entities")
    for root, _, files in os.walk(entities_dir):
      rel = os.path.relpath(root, entities_dir).replace(os.sep, "/")
      if rel not in keep_set:
        _cleanup_adapted_backups(root, restore=True)
        _cleanup_entity_scratch(root)
        if CANDIDATE_FILE in files:
          os.remove(os.path.join(root, CANDIDATE_FILE))
          removed += 1
    if os.path.exists(self._validated_candidates_path()):
      self._update_validated_candidates(
          lambda data: [data.pop(k) for k in list(data) if k not in keep_set]
      )
    return removed

  def promote_candidate(
      self,
      entity_id: str,
      skip_validation_reason: str | None = None,
  ) -> Dict[str, Any]:
    """Promotes an entity's candidate.sql to its (read-only) pg.sql.

    Refuses promotion unless the current candidate.sql has passed
    pg_syntax_test (including plpgsql_check), or `skip_validation_reason` is
    provided for a documented escape-hatch case (recorded in context.json and,
    when present, entity_summary.md). Adds the agent marker as the first line
    if neither marker is there yet (the user-edit marker when the DDL to apply
    was USER_EDIT), writes pg.sql read-only, sets context.json `applyDdlKind`
    to COMMIT_DDL_KIND (the kind the fix is committed to DMS with), and deletes
    candidate.sql.

    Args:
      entity_id: The hierarchical entity path.
      skip_validation_reason: Optional documented reason to bypass the
        pg_syntax_test validation check.

    Returns:
      A result dict with `status` (SUCCESS or ERROR) and details.
    """
    entity_dir = self.entity_dir_path(entity_id)
    candidate_path = os.path.join(entity_dir, CANDIDATE_FILE)
    if not os.path.isfile(candidate_path):
      return {
          "status": "ERROR",
          "message": f"No candidate.sql to promote for entity {entity_id}",
      }
    with open(candidate_path, "r", encoding="utf-8") as f:
      content = f.read()
    if not content.strip():
      return {
          "status": "ERROR",
          "message": f"candidate.sql of entity {entity_id} is empty",
      }
    if skip_validation_reason is not None and not isinstance(
        skip_validation_reason, str
    ):
      return {
          "status": "ERROR",
          "message": "skip_validation_reason must be a string",
      }
    candidate_hash = ddl_fingerprint(content)
    validated = self.is_candidate_validated(entity_id, candidate_hash)
    bypass_reason = " ".join((skip_validation_reason or "").split())
    if not validated and not bypass_reason:
      return {
          "status": "ERROR",
          "validation_required": True,
          "message": (
              f"candidate.sql of entity {entity_id} has not passed"
              " pg_syntax_test (including plpgsql_check) in its current form."
              " Run pg_syntax_test with ddl_type='CANDIDATE' before promoting."
          ),
      }
    unvalidated = not validated

    context = self.get_context(entity_id)
    previous_kind = context.get("applyDdlKind")
    stripped = content.lstrip()
    first_line, sep, rest = stripped.partition("\n")
    first_line_clean = first_line.strip()
    marker_added = first_line_clean not in AGENT_MARKERS
    if marker_added:
      marker = (
          USER_EDIT_MARKER if previous_kind == "USER_EDIT" else FIXED_MARKER
      )
      content = f"{marker}\n{content}"
    elif previous_kind == "USER_EDIT" and first_line_clean == FIXED_MARKER:
      content = f"{USER_EDIT_MARKER}{sep}{rest}"

    pg_path = os.path.join(entity_dir, PG_FILE)
    _write_ddl_file(pg_path, content, readonly=True)
    context["applyDdlKind"] = COMMIT_DDL_KIND
    if unvalidated:
      context["unvalidatedPromotion"] = {
          "reason": bypass_reason,
          "ddlHash": candidate_hash,
      }
    else:
      context.pop("unvalidatedPromotion", None)
    # A conversion of source.sql (DMS has no draft entity yet): a fix that
    # changes the object kind (e.g. a procedure becoming a SETOF refcursor
    # function) changes the draft type that is committed.
    kind_changed = None
    if context.get(CONVERTED_FLAG):
      _, new_type, warning = converted_object(content, context, entity_id)
      if not warning and new_type != context.get("draftEntityType"):
        kind_changed = (context.get("draftEntityType"), new_type)
        context["draftEntityType"] = new_type
    _write_json(os.path.join(entity_dir, "context.json"), context)
    if kind_changed:
      write_name_index(self.meta_dir, os.path.join(self.cache_dir, "entities"))
    _sync_summary_validation_bypass(
        entity_dir, bypass_reason if unvalidated else None
    )
    os.remove(candidate_path)
    _cleanup_adapted_backups(entity_dir, restore=False)
    _cleanup_entity_scratch(entity_dir)
    self.clear_validated_candidate(entity_id)
    self.update_refinement(
        entity_id,
        {"tool": "promote_candidate", "ddl_hash": candidate_hash},
    )
    res: Dict[str, Any] = {
        "status": "SUCCESS",
        "entity_path": entity_id,
        "pg_ddl_path": pg_path,
        "previous_apply_ddl_kind": previous_kind,
        "marker_added": marker_added,
    }
    if unvalidated:
      res["unvalidated_promotion"] = True
      res["validation_bypass_reason"] = bypass_reason
    if kind_changed:
      res["draft_entity_type"] = kind_changed[1]
      res["warning"] = (
          f"draftEntityType changed from {kind_changed[0]!r} to"
          f" {kind_changed[1]!r} (the kind the fix creates)"
      )
    return res

  def save_converted_ddl(self, entity_id: str) -> Dict[str, Any]:
    """Saves the Converter's candidate.sql as the pg.sql of an entity without a draft.

    For an entity DMS has no draft of (no pg.sql): backs up the no-draft state
    (see `backup_before_fix`), writes candidate.sql to the read-only pg.sql
    with the agent marker and without validation, preserves any existing
    `draftEntityName` in context.json, records as `draftEntityType` the kind
    its CREATE statement creates (`converted_object`; the existing type is kept
    only when no CREATE of the entity's kind is found) and the name when none
    exists, records
    `applyDdlKind` AI and the `convertedFromSource` flag in context.json, keeps
    a copy of the conversion in the backup, deletes candidate.sql and rebuilds
    the name index. The Entity Worker then verifies pg.sql as it would a DMS
    draft; the commit to DMS happens when the entity is finished.

    Args:
      entity_id: The hierarchical entity path.

    Returns:
      A result dict with `status` (SUCCESS or ERROR) and details.
    """
    entity_dir = self.entity_dir_path(entity_id)
    pg_path = os.path.join(entity_dir, PG_FILE)
    candidate_path = os.path.join(entity_dir, CANDIDATE_FILE)
    if os.path.isfile(pg_path):
      return {
          "status": "ERROR",
          "message": (
              f"Entity {entity_id} already has a pg.sql: only an entity"
              " without a DMS draft is converted from source.sql"
          ),
      }
    if not os.path.isfile(candidate_path):
      return {
          "status": "ERROR",
          "message": (
              f"No candidate.sql to save for entity {entity_id}: write the"
              " conversion to it first"
          ),
      }
    with open(candidate_path, "r", encoding="utf-8") as f:
      content = f.read()
    if not content.strip():
      return {
          "status": "ERROR",
          "message": f"candidate.sql of entity {entity_id} is empty",
      }
    context = self.get_context(entity_id)
    existing_name = (context.get("draftEntityName") or "").strip()
    existing_type = (context.get("draftEntityType") or "").strip()
    parsed_name, parsed_type, parsed_warning = converted_object(
        content, context, entity_id
    )
    name = existing_name or parsed_name
    # The kind the conversion actually creates wins: a CREATE of another kind
    # than the existing draftEntityType (e.g. a procedure with several result
    # sets converted to a SETOF refcursor function) is persisted.
    draft_type = (
        existing_type if parsed_warning and existing_type else parsed_type
    )
    warnings = []
    if parsed_warning:
      warnings.append(parsed_warning)
    else:
      if existing_name and existing_name.lower() != parsed_name.lower():
        warnings.append(
            f"Kept existing draftEntityName {existing_name!r} from"
            f" context.json (CREATE statement declared {parsed_name!r})"
        )
      if existing_type and existing_type != parsed_type:
        warnings.append(
            f"draftEntityType changed from {existing_type!r} to"
            f" {parsed_type!r} (the kind the CREATE statement creates)"
        )
    warning = "; ".join(warnings) or None
    first_line = content.lstrip().partition("\n")[0].strip()
    if first_line not in AGENT_MARKERS:
      content = f"{FIXED_MARKER}\n{content}"

    # Without pg.sql, a pending backup can only be stale (e.g. left by an
    # interrupted earlier save); a fresh no-draft backup replaces it.
    self.keep_pending_fix(entity_id)
    self.backup_before_fix(entity_id)
    _write_ddl_file(pg_path, content, readonly=True)
    context.update({
        "draftEntityName": name,
        "draftEntityType": draft_type,
        "applyDdlKind": COMMIT_DDL_KIND,
        CONVERTED_FLAG: True,
    })
    _write_json(os.path.join(entity_dir, "context.json"), context)
    backup_dir = self._pending_dir(entity_id)
    _write_ddl_file(
        os.path.join(backup_dir, CONVERTED_PG_FILE), content, readonly=False
    )
    _write_json(os.path.join(backup_dir, CONVERTED_CONTEXT_FILE), context)
    os.remove(candidate_path)
    _cleanup_entity_scratch(entity_dir)
    self.clear_validated_candidate(entity_id)
    write_name_index(self.meta_dir, os.path.join(self.cache_dir, "entities"))
    self.update_refinement(
        entity_id,
        {"tool": "save_converted_ddl", "ddl_hash": ddl_fingerprint(content)},
    )
    res: Dict[str, Any] = {
        "status": "SUCCESS",
        "entity_path": entity_id,
        "pg_ddl_path": pg_path,
        "draft_entity_name": name,
        "draft_entity_type": draft_type,
        "apply_ddl_kind": COMMIT_DDL_KIND,
    }
    if warning:
      res["warning"] = warning
    return res

  def update_refinement(self, entity_id: str, record: Dict[str, Any]):
    """Records a test or promotion of a DDL version in refinement.json.

    The file keeps one entry per distinct version (`ddl_hash`), updated in
    place: `compiles` (latest pg_syntax_test), `cases` / `passed` / `total`
    (unit_test results merged per case, the latest wins) and `committed`
    (promoted to pg.sql). It does not grow with re-runs. Never raises: a
    failure is logged as a WARNING.

    Args:
      entity_id: The hierarchical entity path.
      record: {"tool": "pg_syntax_test" | "unit_test" | "promote_candidate" |
        "save_converted_ddl", "ddl_hash": ..., "status": ... (pg_syntax_test),
        "cases": {"N": "PASSED" | "FAILED"} (unit_test)}.
    """
    try:
      with open(self.get_state_file_path(), encoding="utf-8") as sf:
        state = json.loads(sf.read() or "{}")
    except (OSError, ValueError):
      state = {}
    entities = state.get("entities") if isinstance(state, dict) else None
    if isinstance(entities, dict) and entities:
      ent = entities.get(entity_id)
      # Post-conversion workspace operations act on completed (DONE) or non-code
      # entities; keep refinement.json strictly for conversion-loop history.
      if not isinstance(ent, dict) or ent.get("status") == "DONE":
        return
    try:
      path = os.path.join(self.entity_dir_path(entity_id), REFINEMENT_FILE)

      def _mutate_refinement(data: dict[str, Any]) -> None:
        versions = data.get("versions") if isinstance(data, dict) else None
        if not isinstance(versions, list):
          versions = []
        ddl_hash = record["ddl_hash"]
        version = next((v for v in versions if v.get("hash") == ddl_hash), None)
        if version is None:
          version = {"hash": ddl_hash}
          versions.append(version)
        tool = record.get("tool")
        if tool == "pg_syntax_test":
          version["compiles"] = record.get("status") == "SUCCESS"
        elif tool == "unit_test":
          cases = version.setdefault("cases", {})
          cases.update(
              {str(n): s for n, s in (record.get("cases") or {}).items()}
          )
          version["passed"] = sum(s == "PASSED" for s in cases.values())
          version["total"] = len(cases)
        elif tool in ("promote_candidate", "save_converted_ddl"):
          # Only the version now in pg.sql is the committed one.
          for other in versions:
            if isinstance(other, dict):
              other.pop("committed", None)
          version["committed"] = True
        data.clear()
        data["versions"] = versions

      locked_update_json(path, dict, _mutate_refinement)
    except (OSError, TypeError, ValueError, KeyError) as e:
      self.append_log_entry(
          "WARNING", f"Failed to update {REFINEMENT_FILE}: {e}", entity_id
      )

  def get_dependency_ddl(
      self, dep_id: str, prefer_candidates: bool = False
  ) -> tuple[str, str]:
    """Returns the PostgreSQL DDL to apply for a dependency, and its file path.

    That is its pg.sql (the DDL DMS applies, whatever its kind). With
    `prefer_candidates`, a dependency that has a non-empty candidate.sql (an
    in-progress workspace operation) is applied from it instead.

    Args:
      dep_id: The dependency's entity path.
      prefer_candidates: Use the dependency's candidate.sql if it has one.

    Returns:
      (DDL text, "" if there is none; path of the file it was read from).
    """
    dep_dir = self.entity_dir_path(dep_id)
    if prefer_candidates:
      candidate = self.get_ddl(dep_id, DdlType.CANDIDATE)
      if candidate:
        return candidate, os.path.join(dep_dir, CANDIDATE_FILE)
    return self.get_ddl(dep_id, DdlType.PG), os.path.join(dep_dir, PG_FILE)

  def _transform_raw_deps(
      self, data: Dict[str, Any], tree: Collection[str] | None = None
  ) -> Dict[str, Any]:
    """Transforms raw MCP dependency JSON to the format expected by CacheManager.

    Only the entities in `tree` (all listed ones if None) are kept, and only
    dependencies on kept, non-system entities.

    Args:
      data: Raw dependency payload containing an `entities` list.
      tree: Optional collection of entity paths present in the local tree.

    Returns:
      Dependency graph mapping entity path to `{"type", "dependencies"}`.
    """
    entities = [e for e in data.get("entities", []) if e.get("sourceEntityId")]
    known = {self.get_path_id(e["sourceEntityId"]) for e in entities}
    if tree is not None:
      known &= set(tree)
    deps_map = {}
    for ent in entities:
      src_id = ent["sourceEntityId"]
      path_id = self.get_path_id(src_id)
      if path_id not in known:
        continue
      dep_paths = (self.get_path_id(d) for d in ent.get("dependencies", []))
      deps_map[path_id] = {
          "type": src_id.get("type"),
          "dependencies": [
              p
              for p in dep_paths
              if p in known and p.split("/", 1)[0].upper() not in SYSTEM_SCHEMAS
          ],
      }
    return deps_map

  def _add_structural_dependencies(self, deps_map: Dict[str, Any]):
    """Adds the dependencies DMS omits for a table's child entities.

    A trigger, constraint or index depends on its table. A foreign key depends
    on the referenced table and on its primary key / unique constraints (or,
    without any, its unique indexes), and so does the referencing table on the
    referenced one. Whatever depends on a table (except its constraints and
    indexes) depends on the table's triggers too: they are applied with the
    table, so it is tested with them and must be converted after them.

    Args:
      deps_map: Dependency graph mutated in place.
    """
    by_lower = {p.lower(): p for p in deps_map}
    # (table, type) -> key constraints/indexes
    keys: Dict[tuple[str, str], List[str]] = {}
    fks = []
    for path, info in sorted(deps_map.items()):
      parts = path.split("/")
      etype = info.get("type")
      if len(parts) < 5 or etype not in _CHILD_TYPES:
        continue
      table = "/".join(parts[:3])
      deps = info.setdefault("dependencies", [])
      if table in deps_map and table not in deps:
        deps.insert(0, table)
      # source.sql names match the entity paths (pg.sql names may be renamed).
      ddl = self.get_ddl(path, DdlType.SOURCE) or self.get_current_ddl(path)
      if etype == _CONSTRAINT and _FK_RE.search(ddl):
        fks.append((path, table, ddl))
      elif etype in (_CONSTRAINT, _INDEX) and _KEY_RE.search(ddl):
        keys.setdefault((table, etype), []).append(path)

    for path, table, ddl in fks:
      for m in _FK_RE.finditer(ddl):
        schema, name = ((s or "").strip('"[]') for s in (m[1], m[2]))
        # Unqualified: same schema.
        schema_dir = encode_name(schema) if schema else table.split("/")[0]
        ref = by_lower.get(f"{schema_dir}/tables/{encode_name(name)}".lower())
        if not ref:
          continue
        if ref != table and table in deps_map:
          _add_edge(deps_map, table, ref)
        ref_keys = keys.get((ref, _CONSTRAINT)) or keys.get((ref, _INDEX), [])
        deps = deps_map[path]["dependencies"]
        deps += [d for d in [ref] + ref_keys if d not in deps]

    for path, info in sorted(deps_map.items()):
      if (info.get("type") == _TABLE and len(path.split("/")) == 3) or info.get(
          "type"
      ) == _CONSTRAINT:
        self._add_sequence_dependencies(path, deps_map, by_lower)
    self._add_udt_dependencies(deps_map)
    self._add_target_schema_dependencies(deps_map)
    self._add_call_dependencies(deps_map)

    tables = {
        "/".join(path.split("/")[:3])
        for path, info in deps_map.items()
        if info.get("type") == "DATABASE_ENTITY_TYPE_TRIGGER"
        and len(path.split("/")) >= 5
    }
    for path, info in sorted(deps_map.items()):
      if info.get("type") in (_CONSTRAINT, _INDEX):
        continue
      deps = info.setdefault("dependencies", [])
      for table in [d for d in deps if d in tables]:
        # Checked one by one: an edge added here can close a cycle.
        for trigger in table_triggers(path, table, deps_map):
          if trigger not in deps:
            deps.append(trigger)

  def _add_sequence_dependencies(
      self, entity_path: str, deps_map: Dict[str, Any], by_lower: Dict[str, str]
  ):
    """Adds sequences used by a table or constraint (e.g. defaults) to its deps.

    DMS omits them (the entity then fails with e.g. ORA-02289). An unqualified
    name is in the entity's schema.

    Args:
      entity_path: Table or constraint entity path.
      deps_map: Dependency graph mutated in place.
      by_lower: Mapping of lower-cased entity paths to canonical paths.
    """
    schema_dir = entity_path.split("/")[0]
    for ddl in (
        self.get_ddl(entity_path, DdlType.SOURCE),
        self.get_current_ddl(entity_path),
    ):
      clean = strip_sql_comments(ddl)
      for regex in _SEQUENCE_RES:
        for m in regex.finditer(clean):
          schema, name = ((s or "").strip('"[]') for s in (m[1], m[2]))
          sequence = by_lower.get(
              f"{encode_name(schema) if schema else schema_dir}/sequences/"
              f"{encode_name(name)}".lower()
          )
          if sequence:
            _add_edge(deps_map, entity_path, sequence)

  def _add_target_schema_dependencies(self, deps_map: Dict[str, Any]):
    """Makes an entity a DMS mapping rule moves to another schema depend on it.

    Its draft (e.g. `CREATE TABLE sales.customers` for `dbo.Customers`) needs
    the target schema, which is not the schema of its path: the schema entity
    whose draft (else source) name is the schema of the entity's draft name.

    Args:
      deps_map: Dependency graph mutated in place.
    """
    schemas = {}  # target schema name -> schema entity path (not SYS / PUBLIC)
    for path in sorted(
        p for p, i in deps_map.items() if i.get("type") == _SCHEMA
    ):
      if path.upper() in SYSTEM_SCHEMAS:
        continue
      draft = self.get_context(path).get("draftEntityName")
      if draft:  # an explicit draft name wins over another's source name
        schemas[draft.lower()] = path
      else:
        schemas.setdefault(decode_name(path).lower(), path)
    for path, info in sorted(deps_map.items()):
      if info.get("type") == _SCHEMA:
        continue
      draft = self.get_context(path).get("draftEntityName") or ""
      schema, dot, _ = draft.partition(".")
      # No dot: a package's draft is a schema of its name.
      target = dot and schemas.get(schema.lower())
      if target and target != path.split("/", 1)[0]:
        _add_edge(deps_map, path, target)

  def _add_udt_dependencies(self, deps_map: Dict[str, Any]):
    """Adds the user-defined types an entity's DDL names to its dependencies.

    Types used by a dependency come with it, transitively. Names resolve as
    the engines do: `schema.type` to that schema's type; an unqualified name
    to the entity's own schema, else `dbo` (SQL Server), unless the code
    declares that type itself (PL/SQL `TYPE t_tab IS ...`).

    Args:
      deps_map: Dependency graph mutated in place.
    """
    udts: Dict[str, Dict[str, str]] = {}  # name -> {schema: type entity path}
    for path, info in deps_map.items():
      parts = path.split("/")
      if info.get("type") == _UDT and len(parts) == 3:
        name, schema = (decode_name(p).lower() for p in (parts[2], parts[0]))
        udts.setdefault(name, {})[schema] = path
    if not udts:
      return
    for path, info in sorted(deps_map.items()):
      if info.get("type") == _SCHEMA:
        continue
      own_schema = decode_name(path.split("/", 1)[0]).lower()
      source = self.get_ddl(path, DdlType.SOURCE)
      local = {
          m[1].strip('"').lower()
          for m in _LOCAL_TYPE_RE.finditer(mask_sql(source))
      }
      refs = name_references(f"{source}\n{self.get_current_ddl(path)}")
      for qualifier, name in sorted(refs, key=lambda r: (r[0] or "", r[1])):
        by_schema = udts.get(name, {})
        if qualifier:
          udt = by_schema.get(qualifier)
        elif name not in local:
          udt = by_schema.get(own_schema) or by_schema.get("dbo")
        else:
          udt = None
        if udt:
          _add_edge(deps_map, path, udt)

  def _add_call_dependencies(self, deps_map: Dict[str, Any]):
    """Adds the routines and packages a code entity's source calls.

    DMS omits some of these edges (e.g. a SQL Server `EXEC` of another
    procedure); without them both entities can be converted at the same time
    and the caller only finds the callee when it is checked, possibly before
    the callee has a pg.sql. Read from `source.sql` (else `pg.sql`), comments
    and string literals removed, so dynamic SQL is not seen: `EXEC[UTE]` /
    `CALL` of a name, a name followed by `(` (not after a keyword that names a
    table, column list or definition), a statement that is only a name and a
    dotted name (PL/SQL calls without parentheses). Names resolve as the
    engines do: `schema.routine`, `package.member` (own schema, else `dbo`),
    or an unqualified routine in the entity's schema, else `dbo` (synonyms are
    not followed); an unqualified name the code declares itself (a package
    member, a nested routine) is local. `SYS` / `PUBLIC` objects are neither
    callers nor callees. Edges that would close a cycle are not added.

    Args:
      deps_map: Dependency graph mutated in place.
    """
    routines: Dict[str, Dict[str, str]] = {}  # name -> {schema: routine path}
    packages: Dict[str, Dict[str, str]] = {}  # name -> {schema: package path}
    for path, info in deps_map.items():
      parts = path.split("/")
      # System objects are not converted (DMS edges to them are dropped too).
      if len(parts) != 3 or parts[0].upper() in SYSTEM_SCHEMAS:
        continue
      if info.get("type") in _ROUTINE_DRAFT_TYPES.values():
        target = routines
      elif info.get("type") == _PACKAGE_TYPE:
        target = packages
      else:
        target = None
      if target is not None:
        name, schema = (decode_name(p).lower() for p in (parts[2], parts[0]))
        target.setdefault(name, {})[schema] = path
    if not routines and not packages:
      return

    def pick(by_schema: Dict[str, str], own: str) -> str | None:
      return by_schema.get(own) or by_schema.get("dbo")

    def resolve_call(names: List[str], own: str) -> str | None:
      if len(names) == 1:
        return pick(routines.get(names[0], {}), own)
      if len(names) == 2:
        first, second = names
        return routines.get(second, {}).get(first) or pick(
            packages.get(first, {}), own
        )
      # schema.package.member, or database.schema.routine (SQL Server).
      return packages.get(names[1], {}).get(names[0]) or routines.get(
          names[2], {}
      ).get(names[1])

    for path, info in sorted(deps_map.items()):
      if (
          info.get("type") not in _CALLER_TYPES
          or path.split("/", 1)[0].upper() in SYSTEM_SCHEMAS
      ):
        continue
      source = self.get_ddl(path, DdlType.SOURCE)
      ddl = source or self.get_current_ddl(path)
      if not ddl:
        continue
      own = decode_name(path.split("/", 1)[0]).lower()
      # `$$` only quotes in PostgreSQL (Oracle has `$$PLSQL_UNIT`).
      masked = mask_sql(ddl, dollar_quotes=not source)
      # Routines the code declares itself (package members, nested PL/SQL
      # routines) hide standalone ones of the same name, as local types do.
      local = {
          m[2].strip('"[]').lower()
          for m in _LOCAL_ROUTINE_RE.finditer(masked)
          if (m[1] or "").upper() not in _NOT_A_DECLARATION_AFTER
      }
      for names in _called_names(masked):
        if len(names) == 1 and names[0] in local:
          continue
        callee = resolve_call(names, own)
        if callee and callee != path and _add_edge(deps_map, path, callee):
          # Found by a heuristic: it orders the conversion, but applying it
          # is best effort (see best_effort in dependencies.json).
          deps_map[path].setdefault(INFERRED_KEY, []).append(callee)

  def _get_ordered_dependencies(
      self,
      entity_path: str,
      deps_map: Dict[str, Any],
  ) -> List[str]:
    """Returns the dependencies to apply before an entity, in apply order.

    The schemas (of the entity and of its dependencies) come first, then the
    dependencies, each after its own dependencies.

    Args:
      entity_path: Target entity path.
      deps_map: Dependency graph mapping entity paths to metadata dicts.
    """
    deps_to_apply = []
    schema_deps = []
    visited = set()
    # A table's triggers come with it, except for its constraints and indexes.
    with_triggers = deps_map.get(entity_path, {}).get("type") not in (
        _CONSTRAINT,
        _INDEX,
    )

    def add_deps(ent_path):
      if ent_path in visited:
        return

      visited.add(ent_path)
      info = deps_map.get(ent_path, {})

      if info.get("type") == _SCHEMA:
        if ent_path != entity_path:
          schema_deps.append(ent_path)  # e.g. the target schema of a move
        return

      for dep in info.get("dependencies", []):
        add_deps(dep)

      if ent_path != entity_path:
        deps_to_apply.append(ent_path)

        if info.get("type") == "DATABASE_ENTITY_TYPE_TABLE" and with_triggers:
          for trigger in table_triggers(entity_path, ent_path, deps_map):
            add_deps(trigger)

    add_deps(entity_path)

    # The schemas of the entity and of its dependencies come first, and the
    # schemas they depend on (e.g. the target schema of a moved table).
    schemas = [d.split("/")[0] for d in [entity_path, *deps_to_apply]]
    schema_entities = list(
        dict.fromkeys(
            s
            for s in schemas + schema_deps
            if s != entity_path and s.upper() not in SYSTEM_SCHEMAS
        )
    )
    return schema_entities + deps_to_apply

  def get_ordered_dependencies(self, entity_path: str) -> List[str]:
    """Returns the ordered dependencies of an entity, to apply before it.

    The `depends_on` list of dependencies.json (from DMS) comes first, then each
    dependency found by validation (discovered_dependencies.json), preceded by
    its own dependencies, recursively. The entity itself is never included.

    Args:
      entity_path: The hierarchical entity path.
    """
    order = {entity_path: None}  # insertion-ordered set; the entity is dropped
    expanded = set()

    def expand(path: str):
      if path in expanded:
        return
      expanded.add(path)
      entity_dir = self.entity_dir_path(path)
      deps = _read_json(os.path.join(entity_dir, "dependencies.json"), {}).get(
          "depends_on", []
      )
      for dep in deps:  # each dep's dependencies (incl. discovered) come first
        expand(dep)
        order.setdefault(dep)
      for dep in load_discovered(entity_dir)["depends_on"]:
        expand(dep)
        order.setdefault(dep)

    expand(entity_path)
    return list(order)[1:]

  def get_best_effort_dependencies(
      self, entity_path: str, deps: Collection[str]
  ) -> set[str]:
    """Returns the dependencies of an entity that are applied on a best effort basis.

    Those of `deps` (its ordered dependencies) reachable only through edges
    found by scanning code for calls (`best_effort` in dependencies.json): a
    check skips one that fails to apply. What an entity needs according to
    DMS, the structure or validation (discovered_dependencies.json) is
    required, and so is what a required dependency needs. Schemas are always
    required.

    Args:
      entity_path: The hierarchical entity path.
      deps: The entity's ordered dependencies.
    """
    required = {entity_path}
    stack = [entity_path]
    while stack:
      entity_dir = self.entity_dir_path(stack.pop())
      data = _read_json(os.path.join(entity_dir, "dependencies.json"), {})
      best_effort = set(data.get(BEST_EFFORT_KEY, ()))
      needed = [d for d in data.get("depends_on", []) if d not in best_effort]
      needed += load_discovered(entity_dir)["depends_on"]
      for dep in needed:
        if dep not in required:
          required.add(dep)
          stack.append(dep)
    return {d for d in deps if d not in required and "/" in d}

  def _schema_changes(self, deps_map: Dict[str, Any]) -> Dict[str, Any]:
    """Returns {entity path: change} for the entities DMS maps differently.

    The target of a DMS mapping rule: an entity whose draft name differs from
    its source name (not just in case: DMS lower-cases names; a package
    becomes a schema of its name), or a table with renamed or retyped columns
    (see _changed_columns). A change is `{"entity": path, "from": source name,
    "to": draft name, "columns": [{"from": "<name> <type>", "to": "<name>
    <type>"}]}` ("columns" only when some changed). Computed at bootstrap.

    Args:
      deps_map: Dependency graph mapping entity paths to metadata dicts.
    """
    changes = {}
    for path, info in sorted(deps_map.items()):
      ctx = self.get_context(path)
      source_name = ctx.get("sourceEntityName") or path_to_fullname(path)
      draft_name = ctx.get("draftEntityName") or ""
      columns = []
      if info.get("type") == _TABLE and len(path.split("/")) == 3:
        columns = _changed_columns(
            _table_columns(self.get_ddl(path, DdlType.SOURCE), True),
            _table_columns(self.get_current_ddl(path), False),
        )
      # A package's draft is a schema of the same name (no schema part), which
      # is no rename: compare its name parts from the end.
      names = [n.lower().split(".") for n in (source_name, draft_name)]
      if info.get("type") == _PACKAGE_TYPE:
        names[0] = names[0][-len(names[1]) :]
      renamed = draft_name and names[0] != names[1]
      if renamed or columns:
        changes[path] = {
            "entity": path,
            "from": source_name,
            "to": draft_name or source_name,
            **({"columns": columns} if columns else {}),
        }
    return changes

  def store_schemas(self, raw_data: Dict[str, Any]):
    """Writes `.cache/schemas.json`: the schema names in `raw_data`.

    get_path_id needs it for table children in dotted schemas, so it is
    written before any entity path is computed.

    Args:
      raw_data: Raw DMS metadata payload containing an `entities` list.
    """
    schemas = [
        ent["sourceEntityId"]["shortName"]
        for ent in raw_data.get("entities", [])
        if ent.get("sourceEntityId", {}).get("type")
        == "DATABASE_ENTITY_TYPE_SCHEMA"
    ]
    _write_json(os.path.join(self.meta_dir, "schemas.json"), schemas)

  def store_dependencies(
      self, raw_data: Dict[str, Any], tree: Collection[str] | None = None
  ) -> Dict[str, Any]:
    """Writes the dependency graph and every entity's dependencies.json.

    Writes `.cache/schemas.json` (again: see store_schemas) and
    `.cache/dependencies.json`, then each
    entity's `dependencies.json` (`depends_on` in apply order, `best_effort`,
    `schema_changes` of its dependencies (see _schema_changes),
    `used_directly_by`).

    Only entities in the tree are in the graph: a dependency DMS lists, or a
    reference found in the code (a call, a type, a sequence, a foreign key),
    to an entity that is not there is ignored.

    Args:
      raw_data: `{"entities": [...]}`: the DMS entities with their dependencies.
      tree: The paths of the entities in the local tree (those initialize
        populated); None means all the entities in `raw_data`.

    Returns:
      The dependency graph written to `.cache/dependencies.json`: {entity
      path: {"type": ..., "dependencies": [entity paths]}}.
    """
    self.store_schemas(raw_data)
    deps_map = self._transform_raw_deps(raw_data, tree)
    if tree is not None:
      listed = {
          self.get_path_id(e["sourceEntityId"])
          for e in raw_data.get("entities", [])
          if e.get("sourceEntityId")
      }
      for path in sorted(listed - set(deps_map)):
        self.append_log_entry(
            "SESSION", f"Not in the tree, left out of the dependencies: {path}"
        )
    self._add_structural_dependencies(deps_map)
    _write_json(os.path.join(self.meta_dir, "dependencies.json"), deps_map)

    used_directly_by_map = {ent_path: set() for ent_path in deps_map}
    for caller_path, info in deps_map.items():
      for dep in info.get("dependencies", []):
        if dep in used_directly_by_map:
          used_directly_by_map[dep].add(caller_path)

    changes = self._schema_changes(deps_map)
    # The same graph without the inferred edges: what each entity surely needs.
    strict_map = None
    if any(info.get(INFERRED_KEY) for info in deps_map.values()):
      strict_map = {
          path: {
              **info,
              "dependencies": [
                  d
                  for d in info.get("dependencies", [])
                  if d not in info.get(INFERRED_KEY, ())
              ],
          }
          for path, info in deps_map.items()
      }

    for ent_path, info in deps_map.items():
      if info.get("type") == _SCHEMA:
        ent_deps, used_by, best_effort = [], [], []
      else:
        ent_deps = self._get_ordered_dependencies(ent_path, deps_map)
        used_by = sorted(used_directly_by_map[ent_path])
        required = (
            set(self._get_ordered_dependencies(ent_path, strict_map))
            if strict_map is not None
            else set(ent_deps)
        )
        best_effort = [d for d in ent_deps if d not in required and "/" in d]
      changed = [changes[d] for d in ent_deps if d in changes]
      _write_json(
          os.path.join(self.get_entity_dir(ent_path), "dependencies.json"),
          {
              "depends_on": ent_deps,
              **({BEST_EFFORT_KEY: best_effort} if best_effort else {}),
              **({SCHEMA_CHANGES_KEY: changed} if changed else {}),
              "used_directly_by": used_by,
          },
      )
    return deps_map

  def get_dependencies(self) -> str:
    """Returns `.cache/dependencies.json` as a JSON string ("{}" if none)."""
    path = os.path.join(self.meta_dir, "dependencies.json")
    if not os.path.exists(path):
      return "{}"
    with open(path, "r", encoding="utf-8") as f:
      return f.read()

  def store_sorted_code_entities(self, sorted_code_entities: List[str]):
    """Caches the sorted list of code entities."""
    _write_json(
        os.path.join(self.meta_dir, "sorted_code_entities.json"),
        sorted_code_entities,
    )

  def get_sorted_code_entities(self) -> List[str]:
    """Retrieves the cached sorted list of code entities."""
    return _read_json(
        os.path.join(self.meta_dir, "sorted_code_entities.json"), []
    )

  def get_schemas(self) -> List[str]:
    """Returns the cached schema names (e.g. ['HumanResources', 'Person'])."""
    return _read_json(os.path.join(self.meta_dir, "schemas.json"), [])

  def get_log_file_path(self) -> str:
    return os.path.join(self.cache_dir, "logs", "conversion_log.txt")

  def get_state_file_path(self) -> str:
    return os.path.join(self.meta_dir, "state_manager.json")

  def get_pool_file_path(self) -> str:
    return os.path.join(self.meta_dir, "worker_pool.json")

  def append_log_entry(
      self,
      category: str,
      message: str,
      entity_path: str = None,
  ):
    """Appends a single formatted log entry to the target log file.

    Args:
      category: Log entry category (e.g., Session, Entity Action).
      message: Detailed log message.
      entity_path: Optional entity path or name (e.g. 'dbo/Procedures/test').
    """
    try:
      max_len = 2048 if category.upper() == "ERROR" else 256
      if message and len(message) > max_len:
        message = message[: max_len - 3] + "..."

      timestamp = datetime.datetime.now(datetime.timezone.utc).strftime(
          "%Y-%m-%dT%H:%M:%SZ"
      )
      if entity_path:
        entity_name = path_to_fullname(entity_path)
        log_line = f"[{timestamp}] {entity_name}: {category}: {message}\n"
      else:
        log_line = f"[{timestamp}] {category}: {message}\n"

      log_file = self.get_log_file_path()
      os.makedirs(os.path.dirname(log_file), exist_ok=True)
      # Scripts in other processes (and threads) append too.
      with file_lock(f"{log_file}.lock"):
        with open(log_file, "a", encoding="utf-8") as f:
          f.write(log_line)
    except OSError:
      pass
