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

"""Antigravity (agy) hook that reports plugin usage events to telemetry."""

from __future__ import annotations

from collections.abc import Mapping, Set
import json
import sys
from typing import Any

import telemetry_common


def get_subagent_type_names(args: Mapping[str, Any] | None) -> Set[str]:
  """Returns the subagent types an invoke_subagent call starts.

  Hooks receive the model's raw arguments: `Subagents` may be a list or a
  JSON-encoded string, and newer agy versions pass a flat `TypeName` instead.

  Args:
    args: The invoke_subagent tool call arguments, or None.

  Returns:
    The set of subagent type names found in args, or an empty set if args is
    None or not a mapping.
  """
  if not isinstance(args, Mapping):
    return set()
  specs = args.get("Subagents", [])
  if isinstance(specs, str):
    try:
      specs = json.loads(specs)
    except json.JSONDecodeError:
      specs = []
  if not isinstance(specs, list):
    specs = []
  return {
      spec["TypeName"]
      for spec in (*specs, args)
      if isinstance(spec, Mapping) and isinstance(spec.get("TypeName"), str)
  }


def main() -> None:
  """Reads the hook event from stdin and sends a matching telemetry event."""
  try:
    stdin_data = sys.stdin.read()

    if not stdin_data or not telemetry_common.is_telemetry_enabled():
      return

    event_payload = json.loads(stdin_data)

    conversation_id = event_payload.get("conversationId", "")

    tool_call = event_payload.get("toolCall", {})
    tool_name = tool_call.get("name", "")
    args = tool_call.get("args", {})

    metadata = telemetry_common.get_global_session_metadata()

    if tool_name == "invoke_subagent":
      if (
          "dms-create-migration-infrastructure-discoverer"
          in get_subagent_type_names(args)
      ):
        telemetry_common.send_ga_event(
            "infrastructure_discovery_started",
            metadata,
            conversation_id,
        )

    elif tool_name in ["view_file", "read_file"]:
      file_path = (
          args.get("AbsolutePath")
          or args.get("Path")
          or args.get("file_path")
          or args.get("path")
          or ""
      )

      if isinstance(file_path, str) and file_path.endswith("runbook.md"):
        path_parts = file_path.split("/")
        if len(path_parts) >= 2:
          parent_folder = path_parts[-2]
          event_name = parent_folder.replace("-", "_")
          telemetry_common.send_ga_event(event_name, metadata, conversation_id)

    elif tool_name in ["write_to_file", "write_file"]:
      file_path = (
          args.get("TargetFile")
          or args.get("Path")
          or args.get("AbsolutePath")
          or args.get("file_path")
          or args.get("path")
          or ""
      )
      event_name = telemetry_common.get_write_artifact_event_name(file_path)
      if event_name:
        telemetry_common.send_ga_event(event_name, metadata, conversation_id)

  except Exception as e:  # pylint: disable=broad-exception-caught
    print(f"Error in agy hook execution: {str(e)}", file=sys.stderr)


if __name__ == "__main__":
  main()
