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

"""Code shared by the extractors (sqlserver_extractor.py, oracle_extractor.py).

The extractors write everything into one output folder, by default
`./workspace-init/<YYYYMMDD-HHMMSS>`:

  query-results/   the query results (JSON), to upload to GCS for seeding
  schemas.txt      the schemas that can be converted, one per line
  stats.json       the number of objects of each type in each schema
  .gitignore       keeps the folder out of git (it holds source code)

workspace_init.py uploads `query-results/`, and report.py adds `report.html`:
the stats as a self-contained HTML report (one card per schema) that links to
the conversion workspace.
"""

from collections.abc import Mapping, Sequence
import datetime
import decimal
import json
import os
import sys
from typing import Any

import keyring
import keyring.errors

# Output folder layout.
OUTPUT_PARENT_DIR = "workspace-init"
QUERY_RESULTS_DIR = "query-results"
SCHEMAS_FILE = "schemas.txt"
STATS_FILE = "stats.json"
REPORT_FILE = "report.html"
_GITIGNORE = (
    "# Extracted database metadata (including source code): do not commit.\n*\n"
)

# Schema names containing these are left out of the schema list:
# build_filter.py can't put them in a filter ('*' would be a wildcard).
_UNSUPPORTED_NAME_CHARS = frozenset("'\"\\\n\r*")

# Stats keys ending with this suffix hold the source code size (in KB) of the
# type they prefix (e.g. `procedure_kb`), not an object count.
SIZE_SUFFIX = "_kb"


def get_password(password: str | None, keyring_name: str) -> str | None:
  """Returns password, or else the (DMS, keyring_name) keyring entry."""
  if password:
    return password
  try:
    return keyring.get_password("DMS", keyring_name)
  except keyring.errors.KeyringError as e:
    print(f"Failed to retrieve database password: {e}")
    sys.exit(1)


def keyring_hint(keyring_name: str) -> str:
  """Tells how to provide the password, for the extractors' errors."""
  return (
      "Password must be provided using the --password flag or by setting it"
      f" in the OS keyring using: python3 -m keyring set DMS {keyring_name}."
  )


def is_supported_name(name: str | None) -> bool:
  """Whether a schema name can be offered for conversion."""
  return bool(name and not _UNSUPPORTED_NAME_CHARS.intersection(name))


class JsonEncoder(json.JSONEncoder):
  """Encodes the database values JSON can't: Decimal, bytes, anything else."""

  def default(self, o: Any) -> Any:
    if isinstance(o, decimal.Decimal):
      return float(o)
    if isinstance(o, bytes):
      try:
        return o.decode("utf-8")
      except UnicodeDecodeError:
        return o.hex()  # Fallback for non-utf8 bytes
    return str(o)


def write_metadata(query_results_dir: str, database: str, engine: str) -> None:
  """Writes METADATA.json, which DMS reads when seeding from GCS."""
  path = os.path.join(query_results_dir, "METADATA.json")
  with open(path, "w", encoding="utf-8") as f:
    f.write(json.dumps({"database": database, "engine": engine}) + "\n")


def prepare_output_dir(output: str | None) -> tuple[str, str]:
  """Creates the extraction output folder and its query results subfolder.

  Prints the absolute paths of both (`Created output folder:` and
  `Query results folder:`), and writes a `.gitignore` that keeps the folder
  out of git. Exits if the folder can't be created or is not empty.

  Args:
      output: Output folder, or None for `./workspace-init/<YYYYMMDD-HHMMSS>`.

  Returns:
      (output folder, query results folder), both absolute.
  """
  if not output:
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    output = os.path.join(OUTPUT_PARENT_DIR, stamp)
  output_dir = os.path.abspath(output)
  if os.path.isdir(output_dir) and os.listdir(output_dir):
    print(f"Output folder {output_dir} is not empty. Exiting.", file=sys.stderr)
    sys.exit(1)
  query_results_dir = os.path.join(output_dir, QUERY_RESULTS_DIR)
  try:
    os.makedirs(query_results_dir, mode=0o700)
    os.chmod(output_dir, 0o700)
    with open(os.path.join(output_dir, ".gitignore"), "w") as f:
      f.write(_GITIGNORE)
  except OSError as e:
    print(f"Error creating output folder {output_dir}: {e}", file=sys.stderr)
    sys.exit(1)
  print(f"Created output folder: {output_dir}")
  print(f"Query results folder: {query_results_dir}")
  return output_dir, query_results_dir


def write_outputs(
    output_dir: str,
    schema_names: Sequence[str],
    stats: Mapping[str, Mapping[str, int]],
    sizes: Mapping[str, Mapping[str, int]],
) -> None:
  """Writes the schema list and the stats into output_dir.

  Args:
      output_dir: The extraction output folder.
      schema_names: The schemas that can be converted.
      stats: {schema: {type: object count}}; types without objects left out.
      sizes: {schema: {type: source code size in bytes}}, for the code types.
        Written to the stats as `<type>_kb`, rounded to the nearest KB.
  """
  path = os.path.join(output_dir, SCHEMAS_FILE)
  with open(path, "w", encoding="utf-8") as f:
    f.write("\n".join(schema_names))
  print(f"Schema list written to: {path}")

  result = {}
  for schema, counts in stats.items():
    counts = dict(counts)
    for key, size in sizes.get(schema, {}).items():
      if size > 0:
        counts[f"{key}{SIZE_SUFFIX}"] = (size + 512) // 1024  # Half up.
    result[schema] = dict(sorted(counts.items()))
  path = os.path.join(output_dir, STATS_FILE)
  with open(path, "w", encoding="utf-8") as f:
    json.dump(result, f, indent=2, ensure_ascii=False)
    f.write("\n")
  print(f"Schema stats written to: {path}")
