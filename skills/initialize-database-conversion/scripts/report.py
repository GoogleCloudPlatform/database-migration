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

"""Writes the extraction report (report.html) of a conversion workspace.

The report shows the stats.json written by the extractor (the number of objects
of each type in each schema) as one card per schema, with the status of the
schema in the workspace, and links to the conversion workspace. It is a single
self-contained HTML file, rendered with the standard library only.

Usage:
  report.py --config_path dms-conversion.yaml --output_dir <extraction folder>
    --workspace_name <display name> --workspace_resource_name <ID>
    [--converted=SCHEMA ...]

Without --converted, every schema is Seeded (the workspace was not converted).
With it, the given schemas are For conversion and the others Excluded; `*`
stands for all schemas.
"""

import argparse
from collections.abc import Mapping, Sequence
import datetime
import html
import json
import os
import string
import sys
import urllib.parse

import extraction_common
import yaml

ASSETS_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "assets", "report"
)
SOURCE_LABELS = {"SQLSERVER": "SQL Server", "ORACLE": "Oracle"}
TARGET_LABELS = {
    "POSTGRESQL": "Cloud SQL for PostgreSQL",
    "ALLOYDB": "AlloyDB for PostgreSQL",
}

# Stats key -> (label, icon symbol of extraction_report.html, color group),
# in display order. Unknown keys follow, alphabetically, with a generic icon.
_TYPES = {
    "table": ("Tables", "table", "data"),
    "view": ("Views", "view", "data"),
    "materialized_view": ("Materialized views", "layers", "data"),
    "index": ("Indexes", "sort", "data"),
    "primary_key": ("Primary keys", "key", "cons"),
    "foreign_key": ("Foreign keys", "link", "cons"),
    "unique": ("Unique constraints", "one", "cons"),
    "check": ("Check constraints", "check", "cons"),
    "default": ("Default constraints", "input", "cons"),
    "edge_constraint": ("Edge constraints", "link", "cons"),
    "procedure": ("Procedures", "code", "code"),
    "clr_procedure": ("CLR procedures", "code", "code"),
    "extended_procedure": ("Extended procedures", "code", "code"),
    "replication_filter_procedure": (
        "Replication filter procedures",
        "code",
        "code",
    ),
    "function": ("Functions", "function", "code"),
    "scalar_function": ("Scalar functions", "function", "code"),
    "inline_table_valued_function": (
        "Inline table-valued functions",
        "function",
        "code",
    ),
    "table_valued_function": ("Table-valued functions", "function", "code"),
    "clr_scalar_function": ("CLR scalar functions", "function", "code"),
    "clr_table_valued_function": (
        "CLR table-valued functions",
        "function",
        "code",
    ),
    "aggregate_function": ("Aggregate functions", "function", "code"),
    "package": ("Packages", "folder", "code"),
    "package_body": ("Package bodies", "folder", "code"),
    "trigger": ("Triggers", "bolt", "code"),
    "clr_trigger": ("CLR triggers", "bolt", "code"),
    "java_source": ("Java sources", "code", "code"),
    "library": ("Libraries", "folder", "code"),
    "sequence": ("Sequences", "numbered", "other"),
    "synonym": ("Synonyms", "shortcut", "other"),
    "user_defined_type": ("User-defined types", "category", "other"),
    "table_type": ("Table types", "category", "other"),
    "clr_type": ("CLR types", "category", "other"),
    "type": ("Types", "category", "other"),
    "type_body": ("Type bodies", "category", "other"),
}
_ORDER = {key: i for i, key in enumerate(_TYPES)}

# Schema status -> (label, chip CSS class).
CONVERTED, EXCLUDED, SEEDED = "converted", "excluded", "seeded"
_STATUSES = {
    CONVERTED: ("For conversion", "ok"),
    EXCLUDED: ("Excluded", "off"),
    SEEDED: ("Seeded", "info"),
}


def _svg(icon: str, css_class: str = "") -> str:
  cls = f' class="{css_class}"' if css_class else ""
  return f'<svg{cls} aria-hidden="true"><use href="#i-{icon}"/></svg>'


def _object_counts(counts: Mapping[str, int]) -> dict[str, int]:
  return {
      k: v
      for k, v in counts.items()
      if not k.endswith(extraction_common.SIZE_SUFFIX)
  }


def _card(schema: str, all_counts: Mapping[str, int], status: str) -> str:
  """Returns the HTML card of one schema, with its status (a _STATUSES key)."""
  counts = _object_counts(all_counts)
  rows = []
  for key in sorted(counts, key=lambda k: (_ORDER.get(k, len(_ORDER)), k)):
    label, icon, group = _TYPES.get(
        key, (key.replace("_", " ").capitalize(), "dot", "other")
    )
    kb = all_counts.get(key + extraction_common.SIZE_SUFFIX)
    if kb is not None:
      # 0 KB is some code smaller than half a KB (no code has no size entry).
      size = "&lt;1 KB" if kb == 0 else f"{kb:,} KB"
      label = f'{html.escape(label)} <span class="t-size">({size})</span>'
    else:
      label = html.escape(label)
    rows.append(
        f'<li><span class="t-icon {group}">{_svg(icon)}</span>'
        f'<span class="t-label">{label}</span>'
        f'<span class="t-count">{counts[key]:,}</span></li>'
    )
  body = (
      f'<ul class="types">{"".join(rows)}</ul>'
      if rows
      else '<div class="muted empty-msg">No objects</div>'
  )
  total = sum(counts.values())
  noun = "object" if total == 1 else "objects"
  label, css = _STATUSES[status]
  return (
      '<section class="card"><div class="schema-head">'
      f'{_svg("storage", "s-icon")}'
      f'<h3 title="{html.escape(schema)}">{html.escape(schema)}</h3>'
      f'<span class="s-count">{total:,} {noun}</span>'
      f'<span class="chip {css}"><i></i>{label}</span></div>{body}</section>'
  )


def render(
    stats: Mapping[str, Mapping[str, int]],
    statuses: Mapping[str, str],
    *,
    source: str,
    target: str,
    host: str,
    database: str,
    project: str,
    region: str,
    workspace_id: str,
    workspace_name: str,
) -> str:
  """Returns the report HTML for the given schema stats (as in stats.json).

  Args:
      stats: {schema: {type: count}} as in stats.json.
      statuses: {schema: status (a _STATUSES key)}, for every schema in stats.
      source: Source engine, SQLSERVER or ORACLE.
      target: Destination, POSTGRESQL (Cloud SQL) or ALLOYDB.
      host: Database host.
      database: Database (SQL Server) or service name (Oracle).
      project: Google Cloud project of the conversion workspace.
      region: Region of the conversion workspace.
      workspace_id: Resource ID of the conversion workspace.
      workspace_name: Display name of the conversion workspace.
  """
  with open(os.path.join(ASSETS_DIR, "report.css"), encoding="utf-8") as f:
    css = f.read()
  with open(
      os.path.join(ASSETS_DIR, "extraction_report.html"), encoding="utf-8"
  ) as f:
    template = string.Template(f.read())

  total = sum(sum(_object_counts(c).values()) for c in stats.values())
  summary = (
      f"{len(stats):,} schema{'' if len(stats) == 1 else 's'} ·"
      f" {total:,} object{'' if total == 1 else 's'}"
  )
  for status, (label, _) in _STATUSES.items():
    count = sum(1 for s in stats if statuses[s] == status)
    if count:
      summary += f" · {count:,} {label.lower()}"
  if stats:
    schema_cards = "".join(_card(s, c, statuses[s]) for s, c in stats.items())
    cards = f'<div class="schemas">{schema_cards}</div>'
  else:
    cards = '<div class="card muted empty-msg">No schemas found.</div>'
  quote = urllib.parse.quote
  console_url = (
      "https://console.cloud.google.com/dbmigration/conversion-workspaces/"
      f"locations/{quote(region, safe='')}/instances/"
      f"{quote(workspace_id, safe='')}/conversion-editor"
      f"?project={quote(project, safe='')}"
  )
  esc = html.escape
  return template.substitute(
      css=css,
      cards=cards,
      summary=esc(summary),
      source_label=esc(SOURCE_LABELS.get(source.upper(), source)),
      target_label=esc(TARGET_LABELS.get(target.upper(), target)),
      host=esc(host or "database"),
      database=esc(database or "-"),
      project=esc(project),
      region=esc(region),
      workspace_id=esc(workspace_id),
      workspace_name=esc(workspace_name),
      console_url=esc(console_url),
      generated=esc(datetime.datetime.now().strftime("%Y-%m-%d %H:%M")),
  )


def load_stats(output_dir: str) -> Mapping[str, Mapping[str, int]]:
  """Reads and checks the stats.json of an extraction folder."""
  path = os.path.join(output_dir, extraction_common.STATS_FILE)
  with open(path, encoding="utf-8") as f:
    stats = json.load(f)
  if not isinstance(stats, dict) or not all(
      isinstance(counts, dict)
      and all(
          isinstance(n, int) and not isinstance(n, bool)
          for n in counts.values()
      )
      for counts in stats.values()
  ):
    raise ValueError(
        f"{path}: expected a JSON object {{schema: {{type: count}}}}"
    )
  return stats


def schema_statuses(
    schemas: Sequence[str], converted: Sequence[str] | None
) -> Mapping[str, str]:
  """Returns {schema: status}; raises ValueError for unknown schemas."""
  if converted is None:
    return {s: SEEDED for s in schemas}
  converted_set = set(converted)
  if "*" in converted_set:
    return {s: CONVERTED for s in schemas}
  unknown = sorted(converted_set - set(schemas))
  if unknown:
    raise ValueError(f"Unknown schemas: {', '.join(unknown)}")
  return {s: CONVERTED if s in converted_set else EXCLUDED for s in schemas}


def main() -> None:
  parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
  parser.add_argument("--config_path", required=True)
  parser.add_argument(
      "--output_dir",
      required=True,
      help="The extraction output folder; report.html is written into it.",
  )
  parser.add_argument("--workspace_name", required=True)
  parser.add_argument("--workspace_resource_name", required=True)
  parser.add_argument(
      "--converted",
      action="append",
      metavar="SCHEMA",
      help=(
          "A schema selected for conversion (`*` for all); repeat for multiple"
          " schemas. The others are Excluded. Leave out if the workspace is not"
          " converted."
      ),
  )
  args = parser.parse_args()

  try:
    with open(args.config_path, encoding="utf-8") as f:
      config = yaml.safe_load(f) or {}
    if not isinstance(config, dict):
      raise ValueError(
          f"{args.config_path}: expected a YAML mapping at the top level"
      )
    stats = load_stats(args.output_dir)
    statuses = schema_statuses(list(stats), args.converted)
    workspace = (
        config.get("workspace")
        if isinstance(config.get("workspace"), dict)
        else {}
    )
    db_type = str(workspace.get("source_database") or "").strip().upper()
    raw_db_config = config.get(f"source_{db_type.lower()}")
    db_config = raw_db_config if isinstance(raw_db_config, dict) else {}
    content = render(
        stats,
        statuses,
        source=db_type,
        target=(
            str(workspace.get("destination_database") or "").strip().upper()
            or "POSTGRESQL"
        ),
        host=str(db_config.get("host") or ""),
        database=str(
            db_config.get("database") or db_config.get("service_name") or ""
        ),
        project=str(workspace.get("project_id") or ""),
        region=str(workspace.get("location") or ""),
        workspace_id=args.workspace_resource_name,
        workspace_name=args.workspace_name,
    )
    path = os.path.join(
        os.path.abspath(args.output_dir), extraction_common.REPORT_FILE
    )
    with open(path, "w", encoding="utf-8") as f:
      f.write(content)
  except (OSError, ValueError, KeyError, yaml.YAMLError) as e:
    print(f"ERROR: The extraction report was not written: {e}")
    sys.exit(1)
  print(f"Extraction report written to: {path}")


if __name__ == "__main__":
  main()
