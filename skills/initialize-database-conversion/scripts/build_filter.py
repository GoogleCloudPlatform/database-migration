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

"""Builds a gcloud DB conversion filter from a list of schemas.

This script takes schema names, one per argument, and constructs the filter
string required by `gcloud database-migration conversion-workspaces convert`,
in the format:
(Schema1 OR Schema1.* OR "My Schema" OR "My Schema.*" ...)

Names are taken literally: a schema called 'All' selects only that schema. A
'*' argument selects every schema: the result is then the filter '*'.

The filter uses AIP-160 syntax. A name is double-quoted if it would otherwise
not be read as a single value (e.g., it contains a space or is a keyword).

Usage:
    python3 build_filter.py Schema1 Schema2
    python3 build_filter.py Schema1 'My Schema'
    python3 build_filter.py '*'
"""

import argparse
import re

_ALL_SCHEMAS = "*"
_BARE_NAME_PATTERN = re.compile(r"[A-Za-z0-9_$#]+")
_KEYWORDS = frozenset({"AND", "OR", "NOT"})
# The filter documentation does not define how to escape these inside a quoted
# value, and the single quote would also end the shell quoting of --filter. A
# '*' would be a wildcard, even inside a quoted value.
_UNSUPPORTED_CHARS = frozenset("'\"\\\n\r*")


def _schema_terms(schema):
  """Returns the filter terms that select a schema and its entities."""
  if not schema.strip():
    raise ValueError("Schema names must not be empty.")
  if _UNSUPPORTED_CHARS.intersection(schema):
    raise ValueError(
        f"Schema name {schema!r} contains a character that cannot be used in a"
        " filter (quote, backslash, line break or '*')."
    )
  if _BARE_NAME_PATTERN.fullmatch(schema) and schema.upper() not in _KEYWORDS:
    return f"{schema} OR {schema}.*"
  return f'"{schema}" OR "{schema}.*"'


def build_filter(schemas):
  """Build the filter string."""
  if _ALL_SCHEMAS in schemas:
    return _ALL_SCHEMAS
  return f"({' OR '.join(_schema_terms(schema) for schema in schemas)})"


def main():
  parser = argparse.ArgumentParser(
      description="Build gcloud filter string for schemas."
  )
  parser.add_argument(
      "schemas", nargs="+", help="Selected schema names, one per argument"
  )
  args = parser.parse_args()

  try:
    filter_str = build_filter(args.schemas)
  except ValueError as e:
    parser.error(str(e))
  print(filter_str)


if __name__ == "__main__":
  main()
