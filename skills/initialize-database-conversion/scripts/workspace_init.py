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

"""Orchestrates GCP DMS Conversion Workspace creation and initialization.

This script runs the necessary gcloud commands to:
1. Verify/Create GCS bucket.
2. Upload schema files to GCS.
3. Create a Conversion Workspace.
4. Seed the workspace with uploaded files.

The extraction report (report.html) is written afterwards by report.py.
"""

import argparse
from collections.abc import Sequence
import datetime
import os
import re
import stat
import subprocess
import sys
import tempfile
import uuid

import extraction_common
import yaml

# The display name rules documented by
# `gcloud database-migration conversion-workspaces create --help`.
_DISPLAY_NAME_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9 -]{0,59}")

_REQUIRED_WORKSPACE_FIELDS = ("project_id", "location", "source_database")
_REQUIRED_INIT_FIELDS = ("gcs_bucket",)
# Allowed config values, mapped to their gcloud values.
_SOURCE_ENGINES = {"SQLSERVER": "SQL_SERVER", "ORACLE": "ORACLE"}
_DEST_PROVIDERS = {"POSTGRESQL": "CLOUDSQL", "ALLOYDB": "ALLOYDB"}


def _persist_workspace_id(
    config_path: str, config: dict[str, object], workspace_id: str
) -> None:
  """Atomically saves workspace.workspace_id back to the config YAML."""
  workspace = config.get("workspace")
  if not isinstance(workspace, dict):
    workspace = {}
    config["workspace"] = workspace
  workspace["workspace_id"] = workspace_id
  target_path = os.path.realpath(config_path)
  try:
    mode = stat.S_IMODE(os.stat(target_path).st_mode)
  except OSError:
    mode = 0o644
  config_dir = os.path.dirname(target_path)
  fd, tmp_path = tempfile.mkstemp(prefix=".dms-conv-", dir=config_dir)
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
      yaml.safe_dump(config, f, sort_keys=False)
      f.flush()
      os.fsync(f.fileno())
    os.chmod(tmp_path, mode)
    os.replace(tmp_path, target_path)
  except BaseException:
    try:
      os.unlink(tmp_path)
    except OSError:
      pass
    raise


def _run_command(cmd: Sequence[str], description: str) -> bool:
  """Runs a command, streaming its output; returns whether it succeeded."""
  print(f"\n[Executing] {description}...")
  print(f"Command: {' '.join(cmd)}")
  try:
    subprocess.run(cmd, check=True, text=True, shell=False)
  except subprocess.CalledProcessError as e:
    print(f"[Failed] {description}\nExit code: {e.returncode}")
    return False
  print(f"[Success] {description}")
  return True


def _check_gcloud_access(project_id: str) -> bool:
  """Checks if gcloud is authenticated and has access to the project."""
  print(f"\nChecking gcloud access to project {project_id}...")
  cmd = ["gcloud", "projects", "describe", project_id]
  try:
    res = subprocess.run(
        cmd + ["--format=value(projectId)"],
        capture_output=True,
        text=True,
        check=False,
    )
  except OSError as e:
    print(f"Unexpected error during gcloud check: {e}")
    return False
  if res.returncode != 0:
    print(f"[Failed] Gcloud access check failed for project {project_id}.")
    print(f"Error: {res.stderr.strip()}")
    print("\nEnsure you are logged in by running: gcloud auth login")
    return False
  print(f"[Success] Gcloud access verified for project: {project_id}")
  return True


def _setup_bucket(project_id: str, gcs_bucket: str, region: str) -> bool:
  """Verifies GCS bucket exists, creates it if not."""
  bucket = ["gcloud", "storage", "buckets"]
  url, project = f"gs://{gcs_bucket}", ["--project", project_id]
  print(f"\nChecking if bucket {url} exists...")
  res = subprocess.run(
      bucket + ["list", url] + project,
      stdout=subprocess.DEVNULL,
      stderr=subprocess.DEVNULL,
      check=False,
  )
  if res.returncode == 0:
    print(f"Bucket {url} exists.")
    return True
  print(f"Bucket {url} does not exist. Creating it...")
  return _run_command(
      bucket + ["create", url] + project + ["--location", region],
      "Create GCS Bucket",
  )


def _validate_workspace_name(workspace_name: str) -> bool:
  """Checks the workspace name before any cloud resource is created."""
  if not _DISPLAY_NAME_PATTERN.fullmatch(workspace_name):
    print(
        f"ERROR: Invalid workspace name: {workspace_name!r}. It must start with"
        " a letter, contain only letters, numbers, spaces and hyphens, and be"
        " at most 60 characters long."
    )
    return False
  return True


def main() -> None:
  # Flush every line even when stdout is a pipe, as it is under an agent's shell
  # tool. This keeps our output in order with the output of the gcloud
  # subprocesses, and keeps the console URL visible if the script is stopped
  # while seeding.
  sys.stdout.reconfigure(line_buffering=True)

  parser = argparse.ArgumentParser(
      description="Orchestrate DMS Conversion Workspace creation."
  )
  parser.add_argument("--config_path", required=True)
  parser.add_argument("--workspace_name", required=True)
  parser.add_argument(
      "--output_dir",
      required=True,
      help=(
          "The extraction output folder (workspace-init/<YYYYMMDD-HHMMSS>):"
          " its query-results subfolder is uploaded."
      ),
  )
  parser.add_argument(
      "--global_filter",
      help=(
          "Optional global filter to set on the conversion workspace after"
          " seeding."
      ),
  )
  # Gemini is used unless --no_ai is given explicitly, so that a forgotten
  # location can't silently turn it off.
  ai = parser.add_mutually_exclusive_group(required=True)
  ai.add_argument(
      "--ai_processing_location",
      choices=["us", "eu", "global"],
      help=(
          "Where Gemini processes the workspace data. DMS requires this consent"
          " to create a workspace with Gemini auto-conversion."
      ),
  )
  ai.add_argument(
      "--no_ai",
      action="store_true",
      help="Create the workspace without Gemini auto-conversion.",
  )
  args = parser.parse_args()

  if not _validate_workspace_name(args.workspace_name):
    sys.exit(1)

  # Load configuration
  if not os.path.exists(args.config_path):
    print(f"ERROR: Configuration file not found at {args.config_path}")
    sys.exit(1)
  with open(args.config_path, "r") as f:
    try:
      config = yaml.safe_load(f) or {}
    except yaml.YAMLError as e:
      print(f"ERROR: Failed to parse YAML config: {e}")
      sys.exit(1)
  if not isinstance(config, dict):
    print("ERROR: YAML config must be a mapping at the top level.")
    sys.exit(1)

  workspace = (
      config.get("workspace")
      if isinstance(config.get("workspace"), dict)
      else {}
  )
  init_cfg = config.get("init") if isinstance(config.get("init"), dict) else {}
  missing = [
      f"workspace.{field}"
      for field in _REQUIRED_WORKSPACE_FIELDS
      if not str(workspace.get(field) or "").strip()
  ] + [
      f"init.{field}"
      for field in _REQUIRED_INIT_FIELDS
      if not str(init_cfg.get(field) or "").strip()
  ]
  if missing:
    print(f"ERROR: Missing required fields in config: {', '.join(missing)}")
    sys.exit(1)
  project_id = str(workspace["project_id"]).strip()
  location = str(workspace["location"]).strip()
  gcs_bucket = str(init_cfg["gcs_bucket"]).strip()

  if not _check_gcloud_access(project_id):
    sys.exit(1)

  db_type = str(workspace["source_database"]).strip().upper()
  if db_type not in _SOURCE_ENGINES:
    print(
        f"ERROR: Invalid workspace.source_database in config: {db_type}. Must"
        " be sqlserver or oracle."
    )
    sys.exit(1)
  dest_db_type = (
      str(workspace.get("destination_database") or "").strip().upper()
      or "POSTGRESQL"
  )
  if dest_db_type not in _DEST_PROVIDERS:
    print(
        "ERROR: Invalid workspace.destination_database in config:"
        f" {dest_db_type}. Must be postgresql or alloydb."
    )
    sys.exit(1)

  # Check the extraction output before creating anything.
  query_results_dir = os.path.join(
      args.output_dir, extraction_common.QUERY_RESULTS_DIR
  )
  if not os.path.isdir(query_results_dir):
    print(f"ERROR: Query results folder not found: {query_results_dir}")
    sys.exit(1)

  # 3. Upload to GCS
  if not _setup_bucket(project_id, gcs_bucket, location):
    sys.exit(1)
  timestamp = datetime.datetime.now().strftime("%Y-%m-%d-%H-%M")
  gcs_path = (
      f"gs://{gcs_bucket}/{db_type.lower()}-{timestamp}-{uuid.uuid4().hex[:8]}"
  )
  print(f"\nUploading files from {query_results_dir} to {gcs_path}...")
  upload_cmd = ["gcloud", "storage", "cp", f"{query_results_dir}/*.json"]
  if not _run_command(
      upload_cmd + [f"{gcs_path}/", "-J", "--project", project_id],
      "Upload files to GCS",
  ):
    sys.exit(1)

  workspace_resource_name = re.sub(
      r" +", "-", args.workspace_name.lower()
  ).rstrip("-")

  def workspace_cmd(verb: str, *flags: str) -> list[str]:
    return [
        "gcloud",
        "database-migration",
        "conversion-workspaces",
        verb,
        workspace_resource_name,
        f"--region={location}",
        f"--project={project_id}",
        *flags,
    ]

  # 4. Create Workspace
  print(
      "\nChecking if conversion workspace"
      f" {workspace_resource_name} already exists..."
  )
  if (
      subprocess.run(
          workspace_cmd("describe"),
          stdout=subprocess.DEVNULL,
          stderr=subprocess.DEVNULL,
          check=False,
      ).returncode
      == 0
  ):
    workspace_resource_name = (
        f"{workspace_resource_name[:53].rstrip('-')}-{uuid.uuid4().hex[:6]}"
    )
    print(
        "Workspace with that name already exists; using resource name"
        f" {workspace_resource_name}."
    )
  if args.no_ai:
    ai_flags = ["--no-auto-conversion"]
  else:
    ai_flags = [
        "--auto-conversion",
        f"--ai-processing-location={args.ai_processing_location}",
    ]
  if not _run_command(
      workspace_cmd(
          "create",
          f"--display-name={args.workspace_name}",
          f"--source-database-engine={_SOURCE_ENGINES[db_type]}",
          "--destination-database-engine=POSTGRESQL",
          f"--destination-database-provider={_DEST_PROVIDERS[dest_db_type]}",
          "--global-settings=generated-by=init-skill",
          *ai_flags,
          "--no-async",
      ),
      "Create Conversion Workspace",
  ):
    sys.exit(1)

  try:
    _persist_workspace_id(args.config_path, config, workspace_resource_name)
  except OSError as e:
    print(
        "WARNING: Could not persist workspace.workspace_id to"
        f" {args.config_path}: {e}"
    )

  print(f"\nConversion Workspace Resource Name: {workspace_resource_name}")
  console_url = (
      "https://console.cloud.google.com/dbmigration/conversion-workspaces/"
      f"locations/{location}/instances/{workspace_resource_name}/"
      f"conversion-editor?project={project_id}"
  )
  print(f"Conversion Workspace Console URL: {console_url}")

  # 5. Seed Workspace
  if not _run_command(
      workspace_cmd(
          "seed", f"--gcs-path={gcs_path}", "--no-async", "--auto-commit"
      ),
      "Seed Conversion Workspace (may take a long time)",
  ):
    sys.exit(1)

  # 6. Verify Seeding Success
  print(
      f"\nVerifying seeding success for workspace {workspace_resource_name}..."
  )
  try:
    res = subprocess.run(
        workspace_cmd("describe"), capture_output=True, text=True, check=True
    )
  except subprocess.CalledProcessError as e:
    print(f"ERROR: Failed to describe conversion workspace: {e.stderr}")
    sys.exit(1)
  if "has_seed_success: 'true'" not in res.stdout:
    print(
        "ERROR: There was a problem with the workspace creation/seeding"
        " operation. Seeding success could not be verified."
    )
    print(f"Workspace details:\n{res.stdout}")
    sys.exit(1)
  print("[Success] Workspace seeded successfully verified.")

  # 7. Update Global Filter
  if args.global_filter:
    if not _run_command(
        workspace_cmd(
            "update", f"--global-filter={args.global_filter}", "--no-async"
        ),
        "Update Conversion Workspace Global Filter",
    ):
      sys.exit(1)

  print("\n[ALL STEPS COMPLETED SUCCESSFULLY]")
  sys.exit(0)


if __name__ == "__main__":
  main()
