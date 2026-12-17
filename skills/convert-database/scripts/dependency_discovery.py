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

"""Discovers dependencies missing from an entity's dependencies.json.

The dependency information DMS provides can be incomplete: SQL Server records
procedures called with EXEC as caller-dependent references, which DMS ignores,
and dynamic SQL is never known in advance. When PostgreSQL reports that an
object does not exist, pg_syntax_validation.py and pg_exec.py call
`retry_with_discovery`; unit_test_code.py does too, for the errors of
failing unit tests on PostgreSQL or on the source engine (SQL Server / Oracle
messages). It:

1. extracts the missing objects from the error (`references_in`);
2. locates them in the entity tree through the name index written during
   initialization (`.cache/name_index.json`, `resolve`), then, for names the
   index does not know, through the CREATE statements of every entity's
   `pg.sql` and `source.sql` (`Locator`: e.g. a routine created inside a
   table's or schema's DDL);
3. adds each entity, preceded by its own ordered dependencies, and runs again;
4. records the confirmed discoveries in both entities'
   `discovered_dependencies.json`. The file mirrors dependencies.json:
   `depends_on` (dependencies discovered for this entity) and
   `used_directly_by` (entities that were found to depend on this one), plus
   `evidence` (why each dependency was added). CacheManager merges it into
   get_ordered_dependencies(); agents read both files for dependents.

Objects still not located are reported as `unresolved_references`: created by
no entity (missing from the migration, or not a database object at all, such
as an unconverted source-engine built-in), or ambiguous. For an ambiguous one,
an agent records the right entity with `add_discovered_dependency` (the MCP
tool of the same name), in the same format.

Names taken from error messages are only used as keys into the index; they
never become file paths, shell arguments or SQL.
"""

import dataclasses
import itertools
import json
import os
import re
from typing import Any, Callable

from fs_utils import atomic_write_json
from fs_utils import locked_update_json
from sql_lex import has_conversion_error_marker
from sql_lex import mask_sql

NAME_INDEX_FILE = "name_index.json"
DISCOVERED_FILE = "discovered_dependencies.json"

# Limits of one discovery run (one pg_syntax_test, pg_exec or unit_test call).
MAX_ROUNDS = 5
MAX_ADDED_ENTITIES = 50
# Maximum times a single entity may be deferred to wait for a discovered
# dependency that has no pg.sql yet (prevents infinite deferral loops).
MAX_DEFERS = 3

# Schemas of system objects: never converted, and nothing depends on them.
SYSTEM_SCHEMAS = frozenset(("SYS", "PUBLIC"))

_ROUTINE_TYPES = (
    "DATABASE_ENTITY_TYPE_FUNCTION",
    "DATABASE_ENTITY_TYPE_STORED_PROCEDURE",
)
_RELATION_TYPES = (
    "DATABASE_ENTITY_TYPE_TABLE",
    "DATABASE_ENTITY_TYPE_VIEW",
    "DATABASE_ENTITY_TYPE_MATERIALIZED_VIEW",
    "DATABASE_ENTITY_TYPE_SEQUENCE",
)
_SYNONYM_TYPES = ("DATABASE_ENTITY_TYPE_SYNONYM",)
# Entity types each kind of "does not exist" error can refer to. `object` is
# for source-engine errors that do not say what kind of object is missing.
KIND_TYPES = {
    "function": _ROUTINE_TYPES[:1],
    "procedure": _ROUTINE_TYPES[1:],
    "relation": _RELATION_TYPES,
    "type": ("DATABASE_ENTITY_TYPE_UDT",),
    # An Oracle package without a DMS draft is indexed as a package; once
    # converted it is a schema of the same name.
    "schema": (
        "DATABASE_ENTITY_TYPE_SCHEMA",
        "DATABASE_ENTITY_TYPE_DATABASE_PACKAGE",
    ),
    "object": (
        _ROUTINE_TYPES
        + _RELATION_TYPES
        + _SYNONYM_TYPES
        + ("DATABASE_ENTITY_TYPE_UDT", "DATABASE_ENTITY_TYPE_DATABASE_PACKAGE")
    ),
}
# Entity types that code never names in a "does not exist" error; they are left
# out of the index (indexes and constraints also share names, e.g. a primary
# key exists as both).
_UNREFERENCED_TYPES = (
    "DATABASE_ENTITY_TYPE_INDEX",
    "DATABASE_ENTITY_TYPE_CONSTRAINT",
    "DATABASE_ENTITY_TYPE_TRIGGER",
)

_QUALIFIED = r'(?:"[^"]+"|[\w$]+)(?:\.(?:"[^"]+"|[\w$]+))?'
# `function dbo.f(integer) does not exist`, `relation "dbo.t" does not exist`,
# `type "dbo.flag" ...`, `schema "sales" ...`. Requiring "does not exist" right
# after the name keeps CONTEXT lines (`PL/pgSQL function dbo.f() line 3`) and
# messages that name no object (`operator does not exist`) from matching.
_MISSING_RE = re.compile(
    rf"\b(?:(function|procedure) ({_QUALIFIED})\(([^()]*)\)"
    r'|(relation|type|schema) "([^"]+)") does not exist',
    re.IGNORECASE,
)
# The routine that raised a runtime error: the first frame of CONTEXT.
_CONTEXT_RE = re.compile(
    rf'(?:PL/pgSQL function ({_QUALIFIED})\(|SQL function "([^"]+)")',
    re.IGNORECASE,
)
# Missing-object errors of the source engines, as the generated tests report
# them (pymssql / oracledb messages): (pattern, kind, error code).
_SOURCE_MISSING = (
    (
        re.compile(r"Could not find stored procedure '([^']+)'"),
        "procedure",
        "2812",
    ),
    (re.compile(r"Invalid object name '([^']+)'"), "relation", "208"),
    (
        re.compile(r'user-defined function or aggregate \\?"([^"\\]+)\\?"'),
        "function",
        "4121",
    ),
    (
        re.compile(r"Cannot find data type ([\w.\[\]]+?)\.?(?:[\s'\"]|$)"),
        "type",
        "2715",
    ),
    (
        # The schema in the message is the throwaway test schema: keep the
        # object name only.
        re.compile(
            r'ORA-00942: table or view (?:"[^"]+"\.)?"([^"]+)" does not exist'
        ),
        "relation",
        "ORA-00942",
    ),
    (
        re.compile(r"ORA-04043: object (\S+) does not exist"),
        "object",
        "ORA-04043",
    ),
    (
        re.compile(r"PLS-00201: identifier '([^']+)' must be declared"),
        "object",
        "PLS-00201",
    ),
)
_NO_MATCH = (
    "{} is already in the test database; the reference does not match it"
    " (argument types, or a missing schema qualifier)"
)


def _clean(name: str) -> str:
  return re.sub(r'["\[\]]', "", name).lower()


@dataclasses.dataclass(frozen=True)
class MissingReference:
  """An object a PostgreSQL or source-engine error reports as missing."""

  kind: str  # a key of KIND_TYPES
  name: str  # lower case, without quotes; may lack the schema
  text: str  # as printed, e.g. `procedure dbo.sp_stam2(refcursor, integer)`
  # PostgreSQL SQLSTATE, or the source engine's error code (e.g. `2812`,
  # `ORA-04043`).
  sqlstate: str | None = None

  @property
  def key(self) -> tuple[str, str]:
    return (self.kind, self.name)


def references_in(text: str) -> list[MissingReference]:
  """Extracts missing objects named in an error text, with each SQLSTATE.

  Understands PostgreSQL errors and the missing-object errors of SQL Server and
  Oracle (for the source-engine unit tests).

  Args:
    text: Error message text from PostgreSQL or a source engine.

  Returns:
    Deduplicated list of `MissingReference` objects in order of appearance.
  """
  refs: dict[tuple[str, str], MissingReference] = {}
  sqlstate = None
  for line in (text or "").splitlines():
    state = re.search(r"SQLSTATE (\w+)", line)
    sqlstate = state.group(1) if state else sqlstate
    for m in _MISSING_RE.finditer(line):
      if m.group(1):
        kind, name = m.group(1).lower(), m.group(2)
        printed = f"{kind} {name}({m.group(3)})"
      else:
        kind, name = m.group(4).lower(), m.group(5)
        printed = f'{kind} "{name}"'
      ref = MissingReference(kind, _clean(name), printed, sqlstate)
      refs.setdefault(ref.key, ref)
    for pattern, kind, code in _SOURCE_MISSING:
      for m in pattern.finditer(line):
        ref = MissingReference(kind, _clean(m.group(1)), m.group(0), code)
        refs.setdefault(ref.key, ref)
  return list(refs.values())


# --- Name index --------------------------------------------------------------


def write_name_index(cache_dir: str, entities_root: str) -> int:
  """Writes `{cache_dir}/name_index.json` mapping entity names to paths.

  Format: `{"names": {name: [[entity_path, draftEntityType], ...]},
  "short_names": {name without schema: [name, ...]}}`, names in lower case.
  Each entity is indexed by its draft (PostgreSQL) name and, if different, by
  its source name, so errors of both engines can be resolved.

  Args:
    cache_dir: Directory where `name_index.json` is written.
    entities_root: Root directory containing entity subdirectories.

  Returns:
    The number of distinct names indexed.
  """
  names: dict[str, list[list[str]]] = {}
  for dirpath, dirnames, filenames in os.walk(entities_root):
    dirnames.sort()
    if "context.json" not in filenames:
      continue
    try:
      with open(os.path.join(dirpath, "context.json"), encoding="utf-8") as f:
        ctx = json.load(f)
    except (OSError, json.JSONDecodeError):
      continue
    draft_type = ctx.get("draftEntityType") or ctx.get("sourceEntityType") or ""
    if draft_type in _UNREFERENCED_TYPES:
      continue
    path = os.path.relpath(dirpath, entities_root).replace(os.sep, "/")
    if path.split("/", 1)[0].upper() in SYSTEM_SCHEMAS:
      continue
    # Each name with its own engine's type: DMS converts an Oracle package to
    # a schema, and the source engine's errors name the package. Once a synonym
    # is converted to a concrete PostgreSQL type, index its source name under
    # `draft_type` so it does not keep matching unrelated kinds.
    source_type = ctx.get("sourceEntityType") or draft_type
    if (
        source_type == "DATABASE_ENTITY_TYPE_SYNONYM"
        and draft_type
        and draft_type != "DATABASE_ENTITY_TYPE_SYNONYM"
    ):
      source_type = draft_type
    for key, etype in (
        ("draftEntityName", draft_type),
        ("sourceEntityName", source_type),
    ):
      name = (ctx.get(key) or "").lower()
      if name and [path, etype] not in names.get(name, []):
        names.setdefault(name, []).append([path, etype])
  short_names: dict[str, list[str]] = {}
  for name in sorted(names):
    short_names.setdefault(name.rsplit(".", 1)[-1], []).append(name)
  index = {"names": dict(sorted(names.items())), "short_names": short_names}
  # Atomic: checks running in parallel read the index while it is rebuilt.
  atomic_write_json(os.path.join(cache_dir, NAME_INDEX_FILE), index)
  return len(names)


def load_index(cache_dir: str) -> dict[str, Any]:
  """Loads .cache/name_index.json; an empty index if it is missing."""
  try:
    with open(os.path.join(cache_dir, NAME_INDEX_FILE), encoding="utf-8") as f:
      return json.load(f)
  except (OSError, json.JSONDecodeError):
    return {}


def _prefer_schema(
    matches: list[str], name: str, near: str | None
) -> list[str]:
  """Narrows ambiguous matches of an unqualified name to one schema.

  The engines look an unqualified name up in the owner's schema first, so
  the candidate in the schema of `near` (the referencing entity's path) is
  meant. Without exactly one such candidate, `matches` is returned as is.

  Args:
    matches: Candidate entity paths matching `name`.
    name: The referenced object name.
    near: Path of the referencing entity, if known.

  Returns:
    A single-element list if disambiguated to `near`'s schema, else `matches`.
  """
  if len(matches) < 2 or "." in name or not near:
    return matches
  schema = near.split("/", 1)[0].lower()
  own = [p for p in matches if p.split("/", 1)[0].lower() == schema]
  return own if len(own) == 1 else matches


def resolve(
    index: dict[str, Any], kind: str, name: str, near: str | None = None
) -> tuple[str | None, str]:
  """Returns (entity_path, "") or (None, reason).

  A name with a schema must match exactly; a name without one must match
  exactly one entity, or exactly one in the schema of `near` (the
  referencing entity, see `_prefer_schema`). The entity type must fit the
  kind; for a routine, the other routine type is accepted if none fits (e.g. a
  procedure DMS converted to a function), so applying it exposes the real
  mismatch.

  Args:
    index: Loaded name index dictionary.
    kind: Object kind key in `KIND_TYPES`.
    name: Lower-case object name to resolve.
    near: Optional path of the referencing entity for schema disambiguation.
  """
  names = index.get("names", {})
  qualified = (
      [name] if "." in name else index.get("short_names", {}).get(name, [])
  )
  candidates = []
  for q in qualified:
    candidates.extend(names.get(q, []))
  tiers = [KIND_TYPES.get(kind, ())]
  if kind in ("function", "procedure"):
    tiers.append(_ROUTINE_TYPES)
  if kind in ("function", "procedure", "relation", "type"):
    tiers.append(_SYNONYM_TYPES)
  for types in tiers:
    matches = _prefer_schema(
        sorted({p for p, t in candidates if t in types}), name, near
    )
    if len(matches) == 1:
      return matches[0], ""
    if matches:
      return None, f"ambiguous: {', '.join(matches)}"
  # Oracle names members of a package (`pkg.proc`): try the package.
  if kind == "object" and "." in name:
    return resolve(index, kind, name.rsplit(".", 1)[0], near)
  return None, NOT_IN_TREE


# --- CREATE statements in the entity DDLs -----------------------------------

NOT_IN_TREE = "not in the entity tree"
NOT_CREATED = "created by no entity of the tree"

# DDL keywords each kind of missing object can be created with.
_ROUTINE_KEYWORDS = ("function", "procedure", "proc")
_DDL_KEYWORDS = {
    "function": ("function",),
    "procedure": ("procedure", "proc"),
    "relation": ("table", "view", "materialized view", "sequence"),
    "type": ("type", "domain"),
    "schema": ("schema", "package"),
}
_DDL_KEYWORDS["object"] = tuple(
    dict.fromkeys(itertools.chain.from_iterable(_DDL_KEYWORDS.values()))
) + ("synonym",)
_DDL_NAME = (
    r'(?:"[^"]+"|\[[^\]]+\]|[\w$#]+)(?:\s*\.\s*(?:"[^"]+"|\[[^\]]+\]|[\w$#]+))?'
)
# A CREATE statement at the start of a line (PostgreSQL, SQL Server, Oracle).
_CREATE_RE = re.compile(
    r"^[ \t]*create\s+(?:or\s+(?:replace|alter)\s+)?"
    r"(?:(?:non)?editionable\s+)?"
    r"(?:(?:global\s+)?temp(?:orary)?\s+|unlogged\s+)?"
    r"(?:(?:no\s+)?force\s+)?"
    r"(?:recursive\s+)?"
    r"(materialized\s+view|function|procedure|proc|table|view|sequence|type"
    r"|domain|schema|package|synonym)"
    r"(?:\s+body)?\s+(?:if\s+not\s+exists\s+)?"
    rf"({_DDL_NAME})",
    re.IGNORECASE | re.MULTILINE,
)


def created_objects(entities_root: str) -> dict[str, list[tuple[str, str]]]:
  """Scans every entity DDL for top-level CREATE statements.

  Scans the CREATE statements of each entity's `pg.sql` and `source.sql`
  (comments removed), so objects created inside another entity's DDL can be
  located. Names are in lower case, without quotes or brackets.

  Args:
    entities_root: Root directory containing entity subdirectories.

  Returns:
    Mapping of `{object name: [(entity_path, DDL keyword), ...]}`.
  """
  created: dict[str, list[tuple[str, str]]] = {}
  for dirpath, dirnames, filenames in os.walk(entities_root):
    dirnames.sort()
    if "context.json" not in filenames:
      continue
    path = os.path.relpath(dirpath, entities_root).replace(os.sep, "/")
    if path.split("/", 1)[0].upper() in SYSTEM_SCHEMAS:
      continue
    has_pg_create = False
    for fname in ("pg.sql", "source.sql"):
      if fname not in filenames:
        continue
      try:
        with open(
            os.path.join(dirpath, fname), encoding="utf-8", errors="replace"
        ) as f:
          # Only PostgreSQL DDL has dollar-quoted bodies to hide.
          is_pg = fname == "pg.sql"
          text = mask_sql(
              f.read(), mask_dollar_quotes=is_pg, dollar_quotes=is_pg
          )
      except OSError:
        continue
      for m in _CREATE_RE.finditer(text):
        keyword = " ".join(m.group(1).lower().split())
        if not is_pg and keyword == "synonym" and has_pg_create:
          continue
        if is_pg:
          has_pg_create = True
        # Collapse only the blanks around the dot: a delimited identifier
        # may contain spaces (`[Order Details]`), like the references do.
        name = re.sub(r"\s*\.\s*", ".", _clean(m.group(2)).strip())
        entry = (path, keyword)
        if entry not in created.setdefault(name, []):
          created[name].append(entry)
  return created


def resolve_created(
    created: dict[str, list[tuple[str, str]]],
    kind: str,
    name: str,
    near: str | None = None,
) -> tuple[str | None, str]:
  """Like `resolve`, over the CREATE statements of `created_objects`."""
  short = name.rsplit(".", 1)[-1]
  if "." in name:
    # An object created without a schema matches a qualified reference.
    candidates = created.get(name) or created.get(short, [])
  else:
    candidates = []
    for n, cs in created.items():
      if n.rsplit(".", 1)[-1] == short:
        candidates.extend(cs)
  tiers = [_DDL_KEYWORDS.get(kind, ())]
  if kind in ("function", "procedure"):
    tiers.append(_ROUTINE_KEYWORDS)
  if kind in ("function", "procedure", "relation", "type"):
    tiers.append(("synonym",))
  for keywords in tiers:
    matches = _prefer_schema(
        sorted({p for p, k in candidates if k in keywords}), name, near
    )
    if len(matches) == 1:
      return matches[0], ""
    if matches:
      return None, f"ambiguous: {', '.join(matches)}"
  # Oracle names members of a package (`pkg.proc`): try the package.
  if kind == "object" and "." in name:
    return resolve_created(created, kind, name.rsplit(".", 1)[0], near)
  return None, NOT_CREATED


class Locator:
  """Locates missing objects: the name index first, then the entity DDLs."""

  def __init__(self, cm: Any):
    self.index = load_index(cm.meta_dir)
    self._root = os.path.join(cm.cache_dir, "entities")
    self._created: dict[str, list[tuple[str, str]]] | None = None

  def __call__(
      self, kind: str, name: str, near: str | None = None
  ) -> tuple[str | None, str]:
    """Returns (entity_path, "") or (None, reason).

    Args:
      kind: Object kind key in `KIND_TYPES`.
      name: Lower-case object name to locate.
      near: Optional path of the referencing entity (see `_prefer_schema`).
    """
    path, reason = resolve(self.index, kind, name, near)
    if path or reason != NOT_IN_TREE:
      return path, reason
    if self._created is None:
      self._created = created_objects(self._root)
    return resolve_created(self._created, kind, name, near)


# An identifier, optionally quoted (regex source).
IDENTIFIER = r'"[^"]+"|\[[^\]]+\]|[A-Za-z_][\w$#]*'
# An identifier with an optional qualifier before it.
_NAME_REF_RE = re.compile(rf"(?:({IDENTIFIER})\s*\.\s*)?({IDENTIFIER})")


def name_references(sql: str) -> set[tuple[str | None, str]]:
  """Extracts lower-case `(qualifier or None, name)` pairs referenced in SQL.

  Comments and string literals are removed; quotes and brackets are stripped.
  `a.b.c` gives `("a", "b")` and `(None, "c")`.

  Args:
    sql: Raw SQL text to scan.

  Returns:
    Set of `(qualifier_or_none, identifier)` pairs in lower case.
  """
  return {
      (
          m[1].strip('"[]').lower() if m[1] else None,
          m[2].strip('"[]').lower(),
      )
      for m in _NAME_REF_RE.finditer(mask_sql(sql))
  }


def dependency_closure(entity_path: str, deps_map: dict[str, Any]) -> set[str]:
  """Every entity `entity_path` depends on in `deps_map`, directly or not."""
  seen, stack = set(), [entity_path]
  while stack:
    for dep in deps_map.get(stack.pop(), {}).get("dependencies", []):
      if dep not in seen:
        seen.add(dep)
        stack.append(dep)
  seen.discard(entity_path)
  return seen


def table_triggers(
    entity_path: str, table: str, deps_map: dict[str, Any]
) -> list[str]:
  """Finds the triggers of `table` that `entity_path` must depend on.

  A table's triggers are applied with it, so whatever depends on the table
  depends on them too. Left out: the entity itself and triggers that depend on
  the entity (no cycle).

  Args:
    entity_path: Dependent entity path.
    table: Table entity path whose triggers are inspected.
    deps_map: Dependency graph mapping entity paths to metadata dicts.

  Returns:
    Sorted list of trigger entity paths for `table`.
  """
  return [
      path
      for path in sorted(deps_map)
      if path.startswith(f"{table}/Triggers/")
      and path != entity_path
      and entity_path not in dependency_closure(path, deps_map)
  ]


def _set_edge_with_triggers(
    cm: Any, caller: str, callee: str, evidence: dict[str, Any]
) -> None:
  """`_set_edge`, plus edges to the callee's triggers when it is a table."""
  _set_edge(cm, caller, callee, evidence)
  deps_map = json.loads(cm.get_dependencies() or "{}")
  if deps_map.get(callee, {}).get("type") != "DATABASE_ENTITY_TYPE_TABLE":
    return
  for trigger in table_triggers(caller, callee, deps_map):
    _set_edge(
        cm, caller, trigger, {**evidence, "reference": f"trigger of {callee}"}
    )


def dependency_chain(cm: Any, entity_path: str, present: set[str]) -> list[str]:
  """The entity's ordered dependencies, then the entity, minus `present`."""
  chain = cm.get_ordered_dependencies(entity_path) + [entity_path]
  return [p for p in dict.fromkeys(chain) if p not in present]


def entity_of_file(cm: Any, path: str) -> str | None:
  """The entity whose DDL (pg.sql or candidate.sql) the file is, if any."""
  root = os.path.realpath(os.path.join(cm.cache_dir, "entities"))
  real = os.path.realpath(path)
  if os.path.basename(real) not in ("pg.sql", "candidate.sql"):
    return None
  if os.path.commonpath([real, root]) != root:
    return None
  return os.path.relpath(os.path.dirname(real), root).replace(os.sep, "/")


# --- Retry driver ------------------------------------------------------------

# Step of a failure that happened outside the items (environment, setup).
OUTSIDE = "<outside>"


@dataclasses.dataclass
class StepFailure:
  """A failed run, as reported to retry_with_discovery()."""

  step: str | None  # key of the failed item; None = after the last item
  text: str  # error text: message, DETAIL, HINT, CONTEXT (no source code)
  referenced_by: str | None = None  # entity whose DDL failed, if any
  found_by: str = ""
  payload: Any = None  # the caller's own failure object


def context_routine(text: str) -> str | None:
  """The routine named in a PostgreSQL `CONTEXT:` line of `text`, if any."""
  m = _CONTEXT_RE.search(text)
  return _clean(m.group(1) or m.group(2)) if m else None


def _context_owner(
    index: dict[str, list[tuple[str, str]]], text: str, near: str | None
) -> str | None:
  """Resolves the routine named in a PostgreSQL `CONTEXT:` line, if any."""
  name = context_routine(text)
  return resolve(index, "function", name, near)[0] if name else None


def _has_pg_file(cm: Any, entity_path: str) -> bool:
  """Whether `entity_path` has a non-empty pg.sql file (verified or not)."""
  try:
    pg_path = os.path.join(cm.entity_dir_path(entity_path), "pg.sql")
    return os.path.isfile(pg_path) and os.path.getsize(pg_path) > 0
  except (OSError, ValueError):
    return False


def _has_pg_ddl(cm: Any, entity_path: str) -> bool:
  """Checks whether `entity_path` has a non-empty, verified `pg.sql` to apply.

  A conversion of source.sql (context.json `convertedFromSource`) does not
  count: it has not been verified yet. The function does not look at the
  entity's status: callers skip DONE entities first (see
  pending_code_dependencies).

  Args:
    cm: CacheManager instance.
    entity_path: The hierarchical entity path.

  Returns:
    True if `entity_path` has a non-empty, verified `pg.sql`.
  """
  try:
    entity_dir = cm.entity_dir_path(entity_path)
    pg_path = os.path.join(entity_dir, "pg.sql")
    if not (os.path.isfile(pg_path) and os.path.getsize(pg_path) > 0):
      return False
    with open(pg_path, encoding="utf-8") as f:
      if has_conversion_error_marker(f.read()):
        return False
  except (OSError, ValueError):
    return False
  try:
    with open(os.path.join(entity_dir, "context.json"), encoding="utf-8") as f:
      return not json.load(f).get("convertedFromSource")
  except (OSError, ValueError):
    return True


def _reachable_with_discovered(
    cm: Any,
    start: str,
    target: str,
    deps_map: dict[str, Any],
    entities: dict[str, Any] | None = None,
) -> bool:
  """Whether `target` is reachable from `start` via static + discovered deps."""
  seen, stack = set(), [start]
  while stack:
    cur = stack.pop()
    if cur in seen:
      continue
    seen.add(cur)
    nxt = list(deps_map.get(cur, {}).get("dependencies", []))
    own_schema = cur.split("/", 1)[0]
    if (
        own_schema != cur
        and (entities is None or own_schema in entities)
        and own_schema not in nxt
    ):
      nxt.append(own_schema)
    try:
      nxt.extend(load_discovered(cm.entity_dir_path(cur)).get("depends_on", []))
    except ValueError:
      pass
    for dep in nxt:
      if dep == target:
        return True
      if dep not in seen:
        stack.append(dep)
  return False


def pending_code_dependencies(
    cm: Any,
    entity_paths: list[str] | set[str],
    exclude: str | None = None,
) -> dict[str, str]:
  """Returns `{dep_path: status}` for code deps not DONE and lacking pg.sql.

  Used to detect the concurrency race where an undiscovered dependency (e.g. a
  SQL Server procedure called via EXEC) has no `pg.sql` yet because its own
  Entity Worker has not finished converting it. A dependency whose pg.sql is
  an unverified conversion of source.sql (DMS had no draft) counts as lacking
  one. Skips `exclude`, skips
  dependencies that would form a mutual cycle with `exclude`, and returns `{}`
  when `exclude` has already reached `MAX_DEFERS` or when no state file exists.

  Args:
    cm: CacheManager instance.
    entity_paths: Candidate dependency entity paths to inspect.
    exclude: Optional entity path to skip and check for mutual cycles against.
  """
  state_path = os.path.join(cm.meta_dir, "state_manager.json")
  if not os.path.isfile(state_path):
    return {}
  try:
    with open(state_path, encoding="utf-8") as f:
      entities = json.load(f).get("entities") or {}
  except (OSError, json.JSONDecodeError):
    return {}
  if exclude and entities.get(exclude, {}).get("defer_count", 0) >= MAX_DEFERS:
    return {}
  deps_map = None
  pending: dict[str, str] = {}
  for path in entity_paths:
    if not path or path == exclude:
      continue
    ent_state = entities.get(path)
    if not ent_state or ent_state.get("status", "INIT") == "DONE":
      continue
    if _has_pg_ddl(cm, path):
      continue
    # A cycle only matters when `exclude` itself waits for `path`: an
    # unfinished code entity. A non-code or DONE entity never waits.
    if (
        exclude
        and exclude in entities
        and entities[exclude].get("status", "INIT") != "DONE"
    ):
      if deps_map is None:
        try:
          deps_map = json.loads(cm.get_dependencies() or "{}")
        except (OSError, json.JSONDecodeError, AttributeError):
          deps_map = {}
      if _reachable_with_discovered(cm, path, exclude, deps_map, entities):
        continue
    pending[path] = ent_state.get("status", "INIT")
  return pending


def retry_with_discovery(
    cm: Any,
    items: list[Any],
    attempt: Callable[[list[Any]], StepFailure | None],
    present: set[str],
    key: Callable[[Any], str] = lambda item: item,
    make_items: Callable[[list[str]], list[Any]] = lambda paths: paths,
    log: Callable[[str], None] = lambda message: None,
    check_pending_pg: bool = False,
    defer_owner: str | None = None,
    best_effort: set[str] | None = None,
    skipped: set[str] | None = None,
    resolved: set[str] | None = None,
) -> tuple[StepFailure | None, dict[str, Any]]:
  """Runs `attempt(items)` again until it passes or nothing more can be added.

  After a failure naming missing objects that are entities of the tree,
  `make_items(entity_paths)` turns their dependency chains into items, which
  are inserted before the failed item, and `attempt` runs again, up to
  `MAX_ROUNDS` runs. A discovery is confirmed if the last run got past the
  step where it was found, or failed there with a different error; confirmed
  discoveries with a referencing entity are recorded.

  Args:
    cm: CacheManager instance.
    items: Ordered items a run applies (dependency entity paths, SQL files,
      etc.).
    attempt: Callable that runs `items` and returns a `StepFailure` or None.
    present: Set of entity paths already provided by `items`.
    key: Extracts the step key for an item in `items`.
    make_items: Converts newly discovered entity paths into items to insert.
    log: Callback for progress log messages.
    check_pending_pg: If True, report located code dependencies lacking a
      verified `pg.sql` in `pending_dependencies` instead of adding them.
    defer_owner: Entity path used for deferral limits and cycle checks; falls
      back to the CONTEXT routine or the entity whose DDL failed.
    best_effort: Items a run may skip if they fail to apply; a missing object in
      a skipped item promotes it and its dependencies to required.
    skipped: Set populated by `attempt` with best-effort items skipped on each
      run (cleared before each attempt).
    resolved: Optional set collecting confidently resolved missing-object entity
      paths across all rounds, even when they could not be added.

  Returns:
    A tuple `(failure, discovery_fields)` containing the last `StepFailure` (or
    None on success) and a dict of non-empty discovery metadata fields.
  """
  best_effort = best_effort if best_effort is not None else set()
  skipped = skipped if skipped is not None else set()
  locate = Locator(cm)
  index = locate.index
  present = set(present)
  found: list[dict[str, Any]] = []  # discoveries, with their step in "_at"
  unresolved: list[dict[str, Any]] = []
  pending_deps: set[str] = set()
  # The entity a pending dependency would make wait: the entity under test,
  # else the routine named in CONTEXT, else the entity whose DDL failed.
  pending_owner: str | None = defer_owner
  rounds = 1
  while True:
    skipped.clear()
    failure = attempt(items)
    refs = references_in(failure.text) if failure else []
    if not refs:
      break
    routine = _context_owner(index, failure.text, failure.referenced_by)
    near = routine or failure.referenced_by
    pending_owner = defer_owner or near
    unresolved, to_insert = [], []
    best_effort_size = len(best_effort)
    for ref in refs:
      path, reason = locate(ref.kind, ref.name, near)
      # A best-effort item the run skipped (it failed to apply) is not present.
      was_skipped = bool(path) and path in skipped
      # `present` entities with a pg.sql were applied by this run: a reference
      # to them is a mismatch, never a dependency to wait for.
      applied = (
          bool(path)
          and path in present
          and not was_skipped
          and _has_pg_file(cm, path)
      )
      if (
          path
          and resolved is not None
          and not applied
          and (
              "." in ref.name
              or ref.kind == "schema"
              or path.split("/")[0].lower()
              == (near or "").split("/")[0].lower()
          )
      ):
        resolved.add(path)
      if path and check_pending_pg and not applied:
        chain_all = dependency_chain(cm, path, set())
        pending_map = pending_code_dependencies(
            cm, chain_all, exclude=pending_owner
        )
        if pending_map:
          # Same owner as a non-pending discovery: the routine named in
          # CONTEXT, else the entity whose DDL failed.
          if near and path != near:
            _set_edge_with_triggers(
                cm,
                near,
                path,
                _compact({
                    "reference": ref.text,
                    "sqlstate": ref.sqlstate,
                    "found_by": failure.found_by,
                }),
            )
          pending_deps.update(pending_map)
          pending_desc = ", ".join(
              f"{p} ({st})" for p, st in sorted(pending_map.items())
          )
          log(
              f"Discovered pending dependency {pending_desc} ({ref.text});"
              " deferring until it finishes"
          )
          unresolved.append({
              "reference": ref.text,
              "sqlstate": ref.sqlstate,
              "reason": (
                  f"dependency has no pg.sql yet ({pending_desc}); defer until"
                  " it finishes"
              ),
          })
          continue
      if applied:
        path, reason = None, _NO_MATCH.format(path)
      elif (
          path
          and not was_skipped
          and (
              path in present
              or (check_pending_pg and not _has_pg_file(cm, path))
          )
      ):
        # Not pending (e.g. DONE without pg.sql, a cycle, or the deferral
        # limit) and nothing to apply: adding it would change nothing.
        path, reason = None, f"{path} has no pg.sql to apply"
      elif path and rounds >= MAX_ROUNDS:
        path, reason = None, "the discovery round limit was reached"
      elif path and len(found) >= MAX_ADDED_ENTITIES:
        path, reason = None, "the discovery entity limit was reached"
      if not path:
        unresolved.append(
            {"reference": ref.text, "sqlstate": ref.sqlstate, "reason": reason}
        )
        continue
      chain = dependency_chain(cm, path, present)
      to_insert += chain
      present.update(chain)
      # What it needs is required, even an item of the run that was best
      # effort (e.g. `path` itself, skipped: then `chain` is empty).
      best_effort.difference_update(dependency_chain(cm, path, set()))
      found.append({
          "entity_path": path,
          "reference": ref.text,
          "sqlstate": ref.sqlstate,
          "referenced_by": routine or failure.referenced_by,
          "found_by": failure.found_by,
          "_ref": ref.key,
          "_at": failure.step,
      })
      log(
          f"Discovered missing dependency {path} ({ref.text}, SQLSTATE"
          f" {ref.sqlstate}); retrying"
      )
    new_items = make_items(to_insert)
    if not new_items and len(best_effort) == best_effort_size:
      break
    keys = [key(i) for i in items]
    pos = keys.index(failure.step) if failure.step in keys else len(items)
    items = items[:pos] + new_items + items[pos:]
    rounds += 1

  keys = [key(i) for i in items]

  def position(step):  # None = after the last item (e.g. the code under test)
    if step is None:
      return len(keys)
    return keys.index(step) if step in keys else None

  failed_pos = position(failure.step) if failure else None
  final = {r.key for r in references_in(failure.text)} if failure else set()
  for d in found:
    pos = position(d.pop("_at"))
    d["confirmed"] = failure is None or (
        failed_pos is not None
        and pos is not None
        and (failed_pos > pos or (failed_pos == pos and d["_ref"] not in final))
    )
    d.pop("_ref")
    d["saved"] = bool(d["confirmed"] and d["referenced_by"])
    if d["saved"]:
      _set_edge_with_triggers(
          cm,
          d["referenced_by"],
          d["entity_path"],
          {k: d[k] for k in ("reference", "sqlstate", "found_by")},
      )
  if found and not failure:
    log(
        f"Passed after adding {len(found)} discovered dependenc"
        + ("y." if len(found) == 1 else "ies.")
    )
  if failure and pending_deps:
    # Kept across rounds (their references stay unresolved), but one that
    # finished converting meanwhile is no longer a reason to wait.
    pending_deps = set(
        pending_code_dependencies(
            cm,
            sorted(pending_deps),
            exclude=pending_owner,
        )
    )
  fields: dict[str, Any] = {
      "discovered_dependencies": [_compact(d) for d in found],
      "discovery_rounds": rounds if found else None,
      "pending_dependencies": sorted(pending_deps) if failure else [],
      "unresolved_references": (
          [_compact(u) for u in unresolved] if failure else []
      ),
      "skipped_best_effort_dependencies": sorted(skipped),
  }
  return failure, {k: v for k, v in fields.items() if v}


def _compact(d: dict[str, Any]) -> dict[str, Any]:
  return {k: v for k, v in d.items() if v is not None}


def suggest_missing(
    cm: Any, text: str, present: set[str], near: str | None = None
) -> dict[str, Any]:
  """Suggests, without retrying, the entities providing the missing objects.

  For each object named in `text`: its entity and the pg.sql files to apply
  (with its dependencies), or the reason it cannot be located.

  Args:
    cm: CacheManager instance.
    text: Error text naming missing objects.
    present: Set of entity paths already applied.
    near: Optional path of the referencing entity (see `_prefer_schema`).

  Returns:
    Dict with non-empty `missing_dependencies` and/or `unresolved_references`.
  """
  locate = Locator(cm)
  near = _context_owner(locate.index, text, near) or near
  missing, unresolved = [], []
  for ref in references_in(text):
    path, reason = locate(ref.kind, ref.name, near)
    if not path or path in present:
      unresolved.append(
          {"reference": ref.text, "reason": reason or _NO_MATCH.format(path)}
      )
      continue
    files = [
        os.path.relpath(
            os.path.join(cm.entity_dir_path(p), "pg.sql"), cm.workspace_dir
        )
        for p in dependency_chain(cm, path, present)
    ]
    missing.append({"reference": ref.text, "entity_path": path, "files": files})
  fields = {
      "missing_dependencies": missing,
      "unresolved_references": unresolved,
  }
  return {k: v for k, v in fields.items() if v}


# --- discovered_dependencies.json --------------------------------------------


def _parse_discovered(text: str) -> dict[str, Any]:
  data = {"depends_on": [], "used_directly_by": [], "evidence": {}}
  try:
    loaded = json.loads(text) if text.strip() else {}
  except json.JSONDecodeError:
    loaded = {}
  if isinstance(loaded, dict):
    for k, default in data.items():
      if isinstance(loaded.get(k), type(default)):
        data[k] = loaded[k]
  return data


def load_discovered(entity_dir: str) -> dict[str, Any]:
  """Reads an entity's discovered_dependencies.json (empty if missing)."""
  try:
    with open(os.path.join(entity_dir, DISCOVERED_FILE), encoding="utf-8") as f:
      return _parse_discovered(f.read())
  except OSError:
    return _parse_discovered("")


def _update_discovered(cm: Any, entity_path: str, mutate) -> None:
  """Read-modify-writes an entity's discovered_dependencies.json atomically."""
  path = os.path.join(cm.get_entity_dir(entity_path), DISCOVERED_FILE)
  if not os.path.exists(path):  # don't create a file for a no-op change
    probe = _parse_discovered("")
    mutate(probe)
    if probe == _parse_discovered(""):
      return

  def _apply(raw_dict: dict[str, Any]) -> None:
    normalized = _parse_discovered(json.dumps(raw_dict))
    mutate(normalized)
    raw_dict.clear()
    raw_dict.update(normalized)

  locked_update_json(path, dict, _apply, skip_if_unchanged=True)


def _set_edge(
    cm: Any, caller: str, callee: str, evidence: dict[str, Any] | None
) -> None:
  """Records that `caller` depends on `callee` (evidence None: deletes it).

  Both sides are written: `depends_on` + `evidence` of the caller,
  `used_directly_by` of the callee.

  Args:
    cm: CacheManager instance.
    caller: Dependent entity path.
    callee: Dependency entity path.
    evidence: Evidence dict to record, or None to remove the edge.
  """

  add = evidence is not None

  def toggle(items: list[str], item: str):
    if add and item not in items:
      items.append(item)
    elif not add and item in items:
      items.remove(item)

  def caller_side(data):
    toggle(data["depends_on"], callee)
    data["evidence"].pop(callee, None)
    if add:
      data["evidence"][callee] = _compact(evidence)

  _update_discovered(cm, caller, caller_side)
  _update_discovered(
      cm, callee, lambda data: toggle(data["used_directly_by"], caller)
  )


def add_discovered_dependency(
    cm: Any,
    entity_path: str | None,
    dependency_path: str | None,
    reference: str | None = None,
    reason: str | None = None,
    remove: bool | None = False,
) -> dict[str, Any]:
  """Records (or with `remove`, deletes) a dependency an agent found itself.

  For ambiguous missing objects the scripts could not locate
  (`unresolved_references`), or calls they cannot see (e.g. new dynamic SQL):
  `entity_path` depends on `dependency_path`. Same format and lock as automatic
  discoveries, with evidence `found_by: "agent"` and the agent's `reason`.

  Args:
    cm: CacheManager instance.
    entity_path: Dependent entity path.
    dependency_path: Dependency entity path.
    reference: Text of the missing reference (required when adding).
    reason: Explanation of why the dependency exists (required when adding).
    remove: If True, remove the discovered dependency edge instead of adding.

  Returns:
    Result dict with `status` (`SUCCESS` or `ERROR`) and `action` or `message`.
  """
  resolved = []
  for path in (entity_path, dependency_path):
    try:
      entity_dir = cm.entity_dir_path(path)
    except ValueError:
      entity_dir = None
    if not entity_dir or not os.path.isfile(
        os.path.join(entity_dir, "context.json")
    ):
      return {
          "status": "ERROR",
          "message": f"{path!r} is not an entity of the tree",
      }
    resolved.append(os.path.realpath(entity_dir))
  if resolved[0] == resolved[1]:
    return {"status": "ERROR", "message": "an entity cannot depend on itself"}
  if remove:
    _set_edge(cm, entity_path, dependency_path, None)
  elif not reference or not reason:
    return {"status": "ERROR", "message": "reference and reason are required"}
  else:
    _set_edge_with_triggers(
        cm,
        entity_path,
        dependency_path,
        {"reference": reference, "found_by": "agent", "reason": reason},
    )
  action = "removed" if remove else "added"
  cm.append_log_entry(
      "Entity Action",
      f"Agent {action} discovered dependency {dependency_path}"
      + ("" if remove else f" ({reason})"),
      entity_path=entity_path,
  )
  return {"status": "SUCCESS", "action": action}
