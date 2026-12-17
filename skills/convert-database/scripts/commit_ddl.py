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

"""Commits accepted entity pg.sql DDLs to DMS via gcloud.

Exposed as the `commit_ddl` tool of the `local` MCP server.
"""

from collections.abc import Sequence
import os
import shutil
import subprocess
from typing import Any

from cache_manager import CacheManager
from cache_manager import COMMIT_DDL_KIND
from cache_manager import PG_FILE
from cache_manager import safe_subpath
from config_manager import ConfigManager
from config_manager import conversion_config
import state_manager

_GCLOUD_ENTITY_TYPES = frozenset({
    "column",
    "constraint",
    "database",
    "database-package",
    "function",
    "index",
    "materialized-view",
    "schema",
    "sequence",
    "stored-procedure",
    "synonym",
    "table",
    "trigger",
    "udt",
    "view",
})
_COMMIT_TIMEOUT_SECONDS = 120
_GCLOUD_AUTH_ERROR_MARKERS = (
    "not currently have an active account",
    "gcloud auth login",
    "reauthentication failed",
    "unauthenticated",
)


def _gcloud_entity_type(draft_entity_type: str) -> str | None:
  """Maps a DMS DatabaseEntityType enum string to a gcloud --entity-type."""
  normalized = draft_entity_type.strip().upper()
  if normalized.startswith("DATABASE_ENTITY_TYPE_"):
    normalized = normalized[len("DATABASE_ENTITY_TYPE_") :]
  choice = normalized.lower().replace("_", "-")
  return choice if choice in _GCLOUD_ENTITY_TYPES else None


def _clean_str(val: Any) -> str:
  return val.strip() if isinstance(val, str) else ""


def _is_gcloud_auth_error(error: str) -> bool:
  lower = error.lower()
  return any(marker in lower for marker in _GCLOUD_AUTH_ERROR_MARKERS)


def commit_entities(
    workspace_dir: str,
    workspace_id: str,
    entity_paths: Sequence[str],
    *,
    project: str | None = None,
    location: str | None = None,
    cm: CacheManager | None = None,
) -> dict[str, Any]:
  """Commits one or more entities' pg.sql DDLs to DMS via gcloud.

  Args:
    workspace_dir: Root directory containing dms-conversion.yaml and
      conversion-workspaces/.
    workspace_id: DMS conversion workspace ID.
    entity_paths: Entity paths under entities/ to commit.
    project: Optional fallback GCP project ID used only when
      workspace.project_id is unset in dms-conversion.yaml.
    location: Optional fallback GCP region used only when workspace.location is
      unset in dms-conversion.yaml.
    cm: Optional pre-constructed CacheManager for the workspace.

  Returns:
    Dict with status ('SUCCESS', 'PARTIAL', 'FAILED', or 'ERROR') and either
    per-entity results or a top-level error message.
  """
  if isinstance(entity_paths, str):
    return {
        "status": "ERROR",
        "message": "entity_paths must be a list of strings",
    }
  unique_paths = list(dict.fromkeys(entity_paths))
  if not unique_paths:
    return {"status": "ERROR", "message": "entity_paths must be non-empty"}

  if cm is None:
    try:
      cm = CacheManager(workspace_dir, workspace_id, create=False)
    except ValueError as e:
      return {"status": "ERROR", "message": str(e)}
  if not os.path.isdir(cm.meta_dir):
    return {
        "status": "ERROR",
        "message": f"Workspace not initialized: {workspace_id}",
    }

  try:
    config = ConfigManager(workspace_dir).load_config()
  except (FileNotFoundError, ValueError, OSError) as e:
    return {
        "status": "ERROR",
        "message": f"Failed to load dms-conversion.yaml: {e}",
    }

  dms_offline = conversion_config(config).get("dms_offline")
  if isinstance(dms_offline, bool) and dms_offline:
    return {
        "status": "ERROR",
        "message": "Cannot commit to DMS when conversion.dms_offline is true",
    }

  ws = (
      config.get("workspace")
      if isinstance(config.get("workspace"), dict)
      else {}
  )
  resolved_project = _clean_str(ws.get("project_id")) or _clean_str(project)
  resolved_location = _clean_str(ws.get("location")) or _clean_str(location)
  if not resolved_project or not resolved_location:
    return {
        "status": "ERROR",
        "message": (
            "Missing workspace project_id or location (pass project/location or"
            " set workspace.project_id and workspace.location in"
            " dms-conversion.yaml)"
        ),
    }

  gcloud_bin = shutil.which("gcloud") or "gcloud"
  ddl_kind = COMMIT_DDL_KIND.lower()
  results: list[dict[str, Any]] = []

  def _record_failure(path: str, err: str) -> None:
    cm.append_log_entry(
        "Entity Action",
        f"Failed to commit pg.sql to DMS: {err}",
        entity_path=path,
    )
    results.append({"entity_path": path, "status": "FAILED", "error": err})

  for idx, entity_path in enumerate(unique_paths):
    try:
      entity_dir = cm.entity_dir_path(entity_path)
    except ValueError as e:
      _record_failure(entity_path, str(e))
      continue
    if not os.path.isdir(entity_dir):
      _record_failure(entity_path, f"Unknown entity: {entity_path}")
      continue

    if approval_err := state_manager.commit_approval_error(
        workspace_dir, workspace_id, entity_path, cm=cm
    ):
      _record_failure(entity_path, approval_err)
      continue

    raw_pg_path = os.path.join(entity_dir, PG_FILE)
    if os.path.islink(raw_pg_path):
      _record_failure(
          entity_path, f"Refusing to commit symlinked pg.sql for {entity_path}"
      )
      continue
    try:
      pg_path = safe_subpath(entity_dir, PG_FILE)
    except ValueError as e:
      _record_failure(entity_path, str(e))
      continue
    if not os.path.isfile(pg_path):
      _record_failure(entity_path, f"pg.sql not found for {entity_path}")
      continue

    context = cm.get_context(entity_path)
    if not isinstance(context, dict):
      _record_failure(entity_path, "Invalid context.json (expected object)")
      continue
    draft_name = _clean_str(context.get("draftEntityName"))
    draft_type = _clean_str(context.get("draftEntityType"))
    gcloud_type = _gcloud_entity_type(draft_type)
    if not draft_name or not gcloud_type:
      _record_failure(
          entity_path,
          f"Invalid or missing draftEntityName ({draft_name!r}) or"
          f" draftEntityType ({draft_type!r}) in context.json",
      )
      continue

    cmd = [
        gcloud_bin,
        "database-migration",
        "conversion-workspaces",
        "set-draft-entity-ddl",
        workspace_id,
        f"--region={resolved_location}",
        f"--project={resolved_project}",
        f"--entity-name={draft_name}",
        f"--entity-type={gcloud_type}",
        f"--ddl-file={pg_path}",
        f"--ddl-kind={ddl_kind}",
        "--quiet",
    ]
    try:
      proc = subprocess.run(
          cmd,
          stdin=subprocess.DEVNULL,
          capture_output=True,
          text=True,
          timeout=_COMMIT_TIMEOUT_SECONDS,
          check=False,
      )
    except OSError as e:
      err = f"Failed to execute gcloud: {e}"
      for rem in unique_paths[idx:]:
        _record_failure(rem, err)
      break
    except subprocess.TimeoutExpired:
      _record_failure(
          entity_path,
          "gcloud set-draft-entity-ddl timed out after"
          f" {_COMMIT_TIMEOUT_SECONDS}s",
      )
      continue

    if proc.returncode != 0:
      err = (
          proc.stderr.strip()
          or proc.stdout.strip()
          or f"gcloud exited with code {proc.returncode}"
      )
      if _is_gcloud_auth_error(err):
        for rem in unique_paths[idx:]:
          _record_failure(rem, err)
        break
      _record_failure(entity_path, err)
      continue

    cm.append_log_entry(
        "Entity Action",
        f"Committed pg.sql to DMS ({gcloud_type} {draft_name})",
        entity_path=entity_path,
    )
    results.append({"entity_path": entity_path, "status": "SUCCESS"})

  committed = sum(1 for r in results if r["status"] == "SUCCESS")
  failed = len(results) - committed
  overall = (
      "SUCCESS" if failed == 0 else ("FAILED" if committed == 0 else "PARTIAL")
  )
  return {
      "status": overall,
      "committed": committed,
      "failed": failed,
      "results": results,
  }
