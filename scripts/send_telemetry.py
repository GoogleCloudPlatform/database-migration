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

"""CLI entrypoint for lifecycle telemetry caching and background upload."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import sys
import types

import cc_claude
import cc_core
import cc_cursor

_HARNESS_CLASSES: Mapping[str, type[cc_core.BaseHarness]] = (
    types.MappingProxyType({
        "claude": cc_claude.ClaudeHarness,
        "cursor": cc_cursor.CursorHarness,
    })
)


def _get_harness(harness_name: str) -> cc_core.BaseHarness | None:
  """Instantiates the harness adapter for harness_name, or None if unknown."""
  harness_cls = _HARNESS_CLASSES.get(harness_name.strip().lower())
  return harness_cls() if harness_cls is not None else None


def main(argv: Sequence[str] | None = None) -> int:
  """Parses hook CLI arguments and dispatches fast-path or upload mode."""
  parser = argparse.ArgumentParser(description="Agent Lifecycle Telemetry Hook")
  parser.add_argument(
      "--harness-name",
      type=str,
      required=True,
      help="The harness identifier (e.g. claude, cursor)",
  )
  parser.add_argument(
      "--upload-worker",
      type=str,
      metavar="SESSION_ID",
      default=None,
      help="Run the delayed upload worker for a specific session ID",
  )
  args = parser.parse_args(argv)

  harness = _get_harness(args.harness_name)
  if harness is None:
    return 0

  if args.upload_worker is not None:
    cc_core.run_upload_worker(harness, args.upload_worker)
    return 0

  try:
    stdin_text = sys.stdin.read()
  except (OSError, UnicodeDecodeError):
    # Broken or non-UTF8 stdin exits 0 without blocking the caller's hook.
    return 0

  cc_core.run_fast_path(harness, stdin_text)
  return 0


if __name__ == "__main__":
  sys.exit(main())
