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

"""Bootstraps the local entity tree of a conversion workspace.

With --fetch, gcloud first downloads the workspace's entities with their
dependencies, its open issues and its source and draft DDLs into the tree's
`.cache` folder. The tree is then built from those files: every entity's
folder (context.json, source.sql, pg.sql, dependencies.json), the dependency
graph, the sorted code entities and the name index.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Set
from cache_manager import CacheManager
from cache_manager import check_workspace_id
from cache_manager import DdlType
from cache_manager import is_comment_only_ddl
from cache_manager import path_to_fullname
from cache_manager import pg_skipped_dependencies
from cache_manager import SYSTEM_SCHEMAS
import build_creation_sql  # pylint: disable=g-bad-import-order
from dependency_discovery import write_name_index
from sql_lex import has_conversion_error_marker

# The fetched entities with their dependencies (in `.cache`).
_ENTITIES_FILE = "list_entities_and_dependencies.json"
_ISSUES_FILTER = "--filter=issue.state=OPEN"
# Entity types always converted and verified one by one: routines, packages,
# triggers, and views (their queries call functions and use expressions that
# need conversion too). Non-code entities (tables, constraints, indexes, UDTs,
# sequences, synonyms, schemas) are also queued when their pg.sql contains a
# DMS conversion error marker (`ERROR_TYPE(`, `ERROR_UNIMPLEMENTED(`,
# `ERROR_UNSUPPORTED(`) or is missing / comment-only with a source.sql.
CODE_ENTITY_TYPES = frozenset((
    "DATABASE_ENTITY_TYPE_STORED_PROCEDURE",
    "DATABASE_ENTITY_TYPE_FUNCTION",
    "DATABASE_ENTITY_TYPE_DATABASE_PACKAGE",
    "DATABASE_ENTITY_TYPE_TRIGGER",
    "DATABASE_ENTITY_TYPE_VIEW",
    "DATABASE_ENTITY_TYPE_MATERIALIZED_VIEW",
))


def needs_conversion_from_ddls(
    ent_id: str,
    entity_type: str | None,
    pg_ddl: str | None,
    source_ddl: str | None,
) -> bool:
  """Returns True if an entity should enter the AI conversion loop."""
  if ent_id.split("/", 1)[0].upper() in SYSTEM_SCHEMAS:
    return False
  if entity_type in CODE_ENTITY_TYPES:
    return True
  if has_conversion_error_marker(pg_ddl):
    return True
  if not pg_ddl or is_comment_only_ddl(pg_ddl):
    return bool(source_ddl) and not is_comment_only_ddl(source_ddl)
  return False


def _needs_conversion(
    cm: CacheManager | None, ent_id: str, info: Dict[str, Any]
) -> bool:
  """Returns True if an entity should enter the AI conversion loop."""
  if cm is None:
    return needs_conversion_from_ddls(ent_id, info.get("type"), None, None)
  return needs_conversion_from_ddls(
      ent_id,
      info.get("type"),
      cm.get_ddl(ent_id, DdlType.PG),
      cm.get_ddl(ent_id, DdlType.SOURCE),
  )


def _sort_code_entities(
    deps_map: Dict[str, Dict[str, Any]], cm: CacheManager | None = None
) -> List[str]:
  """Sorts convertible entities so that each comes after its dependencies."""
  skipped_indexes = pg_skipped_dependencies(deps_map)
  code_entities = [
      ent_id
      for ent_id, info in deps_map.items()
      if _needs_conversion(cm, ent_id, info)
      and (
          ent_id not in skipped_indexes
          or (
              cm is not None
              and has_conversion_error_marker(cm.get_ddl(ent_id, DdlType.PG))
          )
      )
  ]
  targets = set(code_entities)
  visited = set()
  sorted_list = []

  def visit(ent_id):
    if ent_id in visited:
      return
    visited.add(ent_id)
    # Traverse ALL dependencies to capture transitive ones through entities
    # outside `targets`; only entities in `targets` are emitted.
    own_schema = ent_id.split("/", 1)[0]
    if own_schema != ent_id and own_schema in targets:
      visit(own_schema)
    for dep in deps_map.get(ent_id, {}).get("dependencies", []):
      visit(dep)
    if ent_id in targets:
      sorted_list.append(ent_id)

  for ent_id in code_entities:
    visit(ent_id)
  return sorted_list


def _load_entities(cm: CacheManager) -> Dict[str, Any]:
  """Loads the fetched entities as `{"entities": [...]}`.

  gcloud writes a list of entities keyed `sourceEntity` / `draftEntity`; they
  become the `sourceEntityId` / `draftEntityId` that CacheManager expects.
  Exits (code 1) if the file is missing or is not valid JSON.

  Args:
    cm: CacheManager for the conversion workspace.

  Returns:
    A dict containing the normalized `entities` list.
  """
  file_path = os.path.join(cm.meta_dir, _ENTITIES_FILE)
  if not os.path.exists(file_path):
    cm.append_log_entry("SESSION", f"Error: File {file_path} not found.")
    sys.exit(1)

  with open(file_path, "r", encoding="utf-8") as f:
    try:
      raw_data = json.load(f)
    except json.JSONDecodeError as e:
      cm.append_log_entry(
          "SESSION", f"Error: File {file_path} is not a valid JSON: {e}"
      )
      sys.exit(1)

  return {
      "entities": [
          {
              **ent,
              **{
                  f"{key}Id": ent[key]
                  for key in ("sourceEntity", "draftEntity")
                  if key in ent
              },
          }
          for ent in raw_data
      ]
  }


def _gcloud_to_file(
    args,
    cm: CacheManager,
    command: str,
    flags: List[str],
    file_name: str,
    action: str,
) -> bool:
  """Runs a conversion-workspaces gcloud command into a `.cache` JSON file.

  `command` (with `flags`) is run for args.workspace_id into `file_name`;
  `action` describes it in the log (e.g. `fetch dependencies`).

  Args:
    args: Parsed CLI arguments containing workspace_id, location, and project.
    cm: CacheManager for the conversion workspace.
    command: Subcommand under `gcloud database-migration conversion-workspaces`.
    flags: Additional CLI flags to pass to gcloud.
    file_name: Output filename inside `cm.meta_dir`.
    action: Human-readable action description for log messages.

  Returns:
    False if the command failed (the failure is logged).
  """
  cmd = [
      "gcloud",
      "database-migration",
      "conversion-workspaces",
      command,
      args.workspace_id,
      *flags,
      f"--region={args.location}",
      f"--project={args.project}",
      "--format=json",
  ]
  cm.append_log_entry(
      "SESSION", f"Running gcloud to {action} for {args.workspace_id}..."
  )
  try:
    with open(os.path.join(cm.meta_dir, file_name), "w") as f:
      subprocess.run(cmd, stdout=f, check=True, shell=False)
  except subprocess.CalledProcessError as e:
    cm.append_log_entry("SESSION", f"ERROR: Failed to {action}: {e}")
    return False
  return True


def _run_gcloud_fetch(args, cm: CacheManager) -> bool:
  """Fetches the entities with dependencies, the open issues and the DDLs.

  Args:
    args: Parsed CLI arguments.
    cm: CacheManager for the conversion workspace.

  Returns:
    False as soon as one gcloud command fails.
  """
  fetches = [
      (
          "fetch-entities",
          ["--tree-type=SOURCE", "--view=FULL_WITH_DEPENDENCIES"],
          _ENTITIES_FILE,
          "fetch dependencies",
      ),
      (
          "fetch-issues",
          [_ISSUES_FILTER],
          "issues.json",
          "fetch workspace issues",
      ),
  ] + [
      (
          "describe-ddls",
          [f"--tree-type={tree.upper()}"],
          f"{tree}_entities_ddls.json",
          f"get {tree} DDLs",
      )
      for tree in ("source", "draft")
  ]
  return all(_gcloud_to_file(args, cm, *fetch) for fetch in fetches)


def _populate_entities_cache(
    cm: CacheManager, data: Dict[str, Any]
) -> Set[str]:
  """Pre-populates the entities/ folder structure with context and DDLs.

  `data` is the entities, as returned by _load_entities. Returns the paths of
  the entities now in the tree (those with a context.json).

  Args:
    cm: CacheManager for the conversion workspace.
    data: Normalized entities dict returned by `_load_entities`.

  Returns:
    Set of entity paths populated in the local entities cache.
  """
  cm.append_log_entry("SESSION", "Populating local entities cache...")
  tree = set()

  # (entity_fullname.lower(), entity_type) -> ddl. Invalid JSON raises.
  def load_ddl_map(file_name):
    path = os.path.join(cm.meta_dir, file_name)
    if not os.path.exists(path):
      return {}
    with open(path, "r", encoding="utf-8") as f:
      raw_data = json.load(f)
    if not isinstance(raw_data, list):
      return {}
    return {
        (e["entity"].lower(), e["entityType"]): e["ddl"]
        for e in raw_data
        if e.get("entity") and e.get("ddl") and e.get("entityType")
    }

  # entity_fullname.lower() -> [issues]. Invalid JSON means no issues.
  def load_issues_map():
    path = os.path.join(cm.meta_dir, "issues.json")
    if not os.path.exists(path):
      return {}
    with open(path, "r", encoding="utf-8") as f:
      try:
        raw_data = json.load(f)
      except json.JSONDecodeError:
        return {}
    issues_map = {}
    if isinstance(raw_data, list):
      for issue in raw_data:
        if issue.get("entityFullName"):
          issues_map.setdefault(issue["entityFullName"].lower(), []).append(
              issue
          )
    return issues_map

  source_ddl_map = load_ddl_map("source_entities_ddls.json")
  draft_ddl_map = load_ddl_map("draft_entities_ddls.json")
  global_issues_map = load_issues_map()

  for ent in data.get("entities", []):
    src_id = ent.get("sourceEntityId")
    if not src_id:
      continue
    src_type = src_id.get("type")
    if not src_type or src_type == "DATABASE_ENTITY_TYPE_EVENT_TRIGGER":
      continue

    try:
      entity_path = cm.get_path_id(src_id)
      draft_id = ent.get("draftEntityId")
      draft_name = (
          path_to_fullname(cm.get_path_id(draft_id)) if draft_id else ""
      )
      draft_type = draft_id.get("type") if draft_id else ""
      draft_ddl = (
          draft_ddl_map.get((draft_name.lower(), draft_type))
          if draft_id
          else None
      )
      if draft_ddl and is_comment_only_ddl(draft_ddl):
        cm.append_log_entry(
            "SESSION",
            f"Skipping comment-only draft DDL for {entity_path}; treating as"
            " no draft",
        )
        draft_ddl = None
      context = {
          "sourceEntityName": path_to_fullname(entity_path),
          "sourceEntityType": src_type,
      }
      if draft_id:
        context["draftEntityName"] = draft_name
        context["draftEntityType"] = draft_type
      if draft_ddl:
        context["applyDdlKind"] = ent.get("draftDdlKind", "DETERMINISTIC")
        # For USER_EDIT, the kind (DETERMINISTIC or AI) the user edit was
        # based on.
        edited_ddl_kind = ent.get("editedDdlKind")
        if edited_ddl_kind and edited_ddl_kind != "DDL_KIND_UNSPECIFIED":
          context["editedDdlKind"] = edited_ddl_kind

      src_fullname = context["sourceEntityName"]
      issues = global_issues_map.get(src_fullname.lower())
      if issues:
        context["issues"] = issues

      # Creates the entity's folder (entities/<path>).
      cm.store_context(entity_path, context)
      tree.add(entity_path)

      src_ddl = source_ddl_map.get((src_fullname.lower(), src_type))
      if src_ddl:
        cm.store_ddl(entity_path, src_ddl, DdlType.SOURCE)

      # The DRAFT DDL (the one selected for apply) becomes pg.sql; its kind
      # (DETERMINISTIC, AI or USER_EDIT) is in context.json `applyDdlKind`.
      if draft_ddl:
        cm.store_ddl(entity_path, draft_ddl, DdlType.PG)

    except Exception as e:  # pylint: disable=broad-exception-caught
      cm.append_log_entry(
          "SESSION", f"Error initializing cache for entity: {e}"
      )
  return tree


def _clean_workspace_tree(workspace_dir: str, workspace_id: str) -> str:
  """Safely deletes `<workspace_dir>/conversion-workspaces/<workspace_id>`."""
  check_workspace_id(workspace_id)
  root = os.path.realpath(os.path.join(workspace_dir, "conversion-workspaces"))
  raw_target = os.path.join(root, workspace_id)
  if os.path.islink(raw_target):
    raise ValueError(f"Refusing to clean symlink workspace path: {raw_target}")
  target = os.path.realpath(raw_target)
  if os.path.commonpath([root, target]) != root or target == root:
    raise ValueError(f"Refusing to clean path outside {root}: {target}")
  if os.path.exists(target):
    for dirpath, _, filenames in os.walk(target):
      if not os.path.islink(dirpath):
        try:
          os.chmod(dirpath, 0o700)
        except OSError:
          pass
      for fname in filenames:
        full_path = os.path.join(dirpath, fname)
        if not os.path.islink(full_path):
          try:
            os.chmod(full_path, 0o600)
          except OSError:
            pass
    shutil.rmtree(target)
  return target


def main():
  parser = argparse.ArgumentParser(
      description=(
          "Build the local entity tree of a conversion workspace from its"
          " DMS data."
      )
  )

  parser.add_argument(
      "--workspace_id", required=True, help="Conversion Workspace ID"
  )
  parser.add_argument(
      "--workspace_dir", required=True, help="CLI Workspace Directory"
  )
  parser.add_argument(
      "--fetch", action="store_true", help="Fetch raw data using gcloud first"
  )
  parser.add_argument(
      "--clean",
      action="store_true",
      help="Delete the workspace's local conversion-workspaces/<id> tree first",
  )
  parser.add_argument("--project", default="", help="GCP Project ID")
  parser.add_argument("--location", default="", help="GCP Location")

  args = parser.parse_args()
  try:
    check_workspace_id(args.workspace_id)
  except ValueError as e:
    parser.error(str(e))

  if args.clean:
    try:
      target = _clean_workspace_tree(args.workspace_dir, args.workspace_id)
    except ValueError as e:
      parser.error(str(e))
    if not args.fetch:
      print(f"CLEANED: {target}", flush=True)
      return

  # Both arguments are required when fetching from GCP.
  if args.fetch and (not args.project or not args.location):
    parser.error("--project and --location are required when using --fetch")

  cm = CacheManager(args.workspace_dir, args.workspace_id)

  cm.append_log_entry("SESSION", f"Initializing {args.workspace_id} data")

  if args.fetch and not _run_gcloud_fetch(args, cm):
    sys.exit(1)

  # Write the ConversionWorkspace.json file for VSCode
  dms_config = {
      "project": args.project,
      "location": args.location,
      "workspace_id": args.workspace_id,
  }
  with open(
      os.path.join(cm.cache_dir, "ConversionWorkspace.json"),
      "w",
      encoding="utf-8",
  ) as f:
    json.dump(dms_config, f, indent=2)

  data = _load_entities(cm)
  # First: the entity paths of table children in dotted schemas need it.
  cm.store_schemas(data)
  tree = _populate_entities_cache(cm, data)
  # Dependencies on entities not in the tree (e.g. event triggers) are dropped.
  sorted_code_entities = _sort_code_entities(
      cm.store_dependencies(data, tree), cm
  )
  cm.store_sorted_code_entities(sorted_code_entities)
  cm.append_log_entry(
      "SESSION", f"TOTAL_SORTED_ENTITIES: {len(sorted_code_entities)}"
  )
  # Also report the count on stdout: the bootstrapper parses it from there.
  print(f"TOTAL_SORTED_ENTITIES: {len(sorted_code_entities)}", flush=True)
  # Name index: locates the entity behind an object an error reports missing.
  indexed = write_name_index(
      cm.meta_dir, os.path.join(cm.cache_dir, "entities")
  )
  cm.append_log_entry("SESSION", f"Name index built: {indexed} names")
  _build_source_creation_sql(args)


def _build_source_creation_sql(args) -> None:
  """Writes source_creation.sql (every entity, for the source database).

  Not a gate: a failure (e.g. no `workspace.source_database` in
  dms-conversion.yaml) is reported and the bootstrap goes on.

  Args:
    args: Parsed CLI arguments containing `workspace_dir` and `workspace_id`.
  """
  try:
    summary = build_creation_sql.build(
        args.workspace_dir, args.workspace_id, "source"
    )
    message = (
        f"Source creation SQL: {summary['entities']} entities,"
        f" {len(summary['skipped'])} skipped -> {summary['path']}"
    )
  except (OSError, ValueError) as e:
    message = f"Source creation SQL not built: {e}"
  print(message, flush=True)


if __name__ == "__main__":
  main()
