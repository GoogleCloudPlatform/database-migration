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

"""Script to generate a migration progress dashboard from loop manager state."""

import datetime
from typing import Any, Dict

# Result categories mapping (when status is DONE)
SUCCESS_RESULTS = frozenset({"SUCCESS_REFINED", "OK_BASELINE"})
FAILED_RESULTS = frozenset({
    "FAILED_MAX_ATTEMPTS",
    "FAILED_STAGNATION",
    "FAILED_DEVELOPER_ERROR",
    "FAILED_WORKER_LOST",
    "FAILED_ENV_ERROR",
    "FAILED_COMMIT",
    "FAILED_USER_REJECTED",
    "IMPROVED_WITH_ISSUES",
})
BLOCKED_RESULTS = frozenset({
    "FAILED_BROKEN_DEPENDENCIES",
    "BLOCKED_MISSING_OBJECTS",
})


def generate_dashboard(
    state: Dict[str, Any], output_file: str, workspace_id: str
):
  """Generates a markdown dashboard summarizing migration progress."""
  entities = state.get("entities", {})
  total = len(entities)
  # Category -> [(ent_id, shown status, attempts)]; order drives the output.
  details = {"Success": [], "Failed": [], "Blocked": [], "In Progress": []}

  for ent_id, info in entities.items():
    status = info.get("status", "INIT")
    result = info.get("result")
    attempts = info.get("attempts", 0)
    if status != "DONE":
      details["In Progress"].append((ent_id, status, attempts))
    elif result in SUCCESS_RESULTS:
      details["Success"].append((ent_id, result, attempts))
    elif result in FAILED_RESULTS:
      details["Failed"].append((ent_id, result, attempts))
    elif result in BLOCKED_RESULTS:
      details["Blocked"].append((ent_id, result, attempts))
    else:
      details["Failed"].append((ent_id, f"DONE_{result}", attempts))

  timestamp = datetime.datetime.now(datetime.timezone.utc).strftime(
      "%Y-%m-%d %H:%M:%S UTC"
  )

  def pct(val):
    return f"{(val / total * 100):.1f}%" if total > 0 else "0.0%"

  markdown = [
      "# Migration Progress Dashboard",
      f"**Workspace ID:** {workspace_id}  ",
      f"**Last Updated:** {timestamp}\n",
      "## Summary",
      "| Metric | Count | Percentage |",
      "| :--- | :---: | :---: |",
      f"| **Total Entities** | **{total}** | 100% |",
  ]
  for label, category in (
      ("Converted (Success)", "Success"),
      ("Failed", "Failed"),
      ("Blocked", "Blocked"),
      ("In Progress / Pending", "In Progress"),
  ):
    count = len(details[category])
    markdown.append(f"| {label} | {count} | {pct(count)} |")
  markdown += ["", "## Detailed Status"]

  for category, list_entries in details.items():
    if list_entries:
      markdown.append(f"### {category} ({len(list_entries)})")
      markdown.append("| Entity ID | Status | Attempts |")
      markdown.append("| :--- | :--- | :---: |")
      for ent_id, status, attempts in sorted(list_entries):
        markdown.append(f"| {ent_id} | `{status}` | {attempts} |")
      markdown.append("")

  with open(output_file, "w", encoding="utf-8") as f:
    f.write("\n".join(markdown))
