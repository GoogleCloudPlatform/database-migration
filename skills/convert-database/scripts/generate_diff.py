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

"""Script to generate unified diffs between two files, ignoring whitespace."""

import argparse
import difflib
import os
import re
import sys


def _normalize_sql_line(text: str) -> str:
  """Normalizes SQL whitespace without merging adjacent identifier tokens."""
  collapsed = re.sub(r"\s+", " ", text.strip())
  return re.sub(r"(?<![\w$#])\s+|\s+(?![\w$#])", "", collapsed)


class NormalizedLine(str):
  """A string wrapper that normalizes whitespace for equality and hashing."""

  def __new__(cls, text):
    obj = super().__new__(cls, text)
    obj.normalized = _normalize_sql_line(text)
    return obj

  def __eq__(self, other):
    if not isinstance(other, str):
      return False
    other_norm = getattr(other, "normalized", None)
    if other_norm is None:
      other_norm = _normalize_sql_line(other)
    return self.normalized == other_norm

  def __hash__(self):
    return hash(self.normalized)


def main():
  parser = argparse.ArgumentParser(
      description="Generate unified diff ignoring whitespace."
  )
  parser.add_argument(
      "--current", required=True, help="Path to the current (baseline) file"
  )
  parser.add_argument(
      "--candidate", required=True, help="Path to the candidate (new) file"
  )

  args = parser.parse_args()

  for label, path in (("Current", args.current), ("Candidate", args.candidate)):
    if not os.path.exists(path):
      print(f"ERROR: {label} file not found: {path}", file=sys.stderr)
      sys.exit(1)

  def read(path):
    with open(path, "r", encoding="utf-8") as f:
      return [NormalizedLine(line) for line in f]

  sys.stdout.writelines(
      difflib.unified_diff(
          read(args.current),
          read(args.candidate),
          fromfile=os.path.basename(args.current),
          tofile=os.path.basename(args.candidate),
      )
  )


if __name__ == "__main__":
  main()
