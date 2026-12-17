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

"""Queries an Oracle Server to extract database metadata.

This script connects to a specified Oracle database and executes a
predefined set of queries to gather information about schemas, tables, columns,
indexes, stored procedures etc.
The results of each query are stored in a separate JSON file in the
`query-results` subfolder of the output folder. You will need to upload those
JSON files to a GCS bucket folder in your project and use the 'Seed from GCS'
option when creating a DMS conversion workspace to point to it. The output
folder also gets the list of schemas that can be converted (schemas.txt) and
the number of objects of each type in each schema (stats.json), which
report.py turns into an HTML report (report.html).

Parameters are provided via command-line arguments.

1. Install oracledb: pip install oracledb
2. Run the script:
   python3 oracle_extractor.py --host <your_server_address>
   [--port <your_port>] --user <your_username> [--password <user_password>]
   --service-name <service_name> [--output <output_folder_name>]

   Without --output, the output folder is ./workspace-init/<YYYYMMDD-HHMMSS>.

The database password should either be provided using the --password flag or
by setting the (DMS, ORACLEPASSWORD) keyring, using:
'python3 -m keyring set DMS ORACLEPASSWORD'

To get a description of the various flags, run
'python3 oracle_extractor.py --help'
"""

import argparse
import collections
from collections.abc import Set as AbstractSet
import dataclasses
import json
import os
import re
import sys
import time
from typing import Any

import extraction_common
import oracledb

INTERNAL_USERS = frozenset("""
    SYS WKSYS OWBSYS CSMIG SPATIAL_CSW_ADMIN_USR ORDSYS DEMO OLAPSYS APEX_040000
    APEX_PUBLIC_USER DSSYS MDDATA SI_INFORMTN_SCHEMA DIP
    AURORA$ORB$UNAUTHENTICATED MGMT_VIEW AWR_STAGE OUTLN XDB DMSYS ORACLE_OCM
    DBSNMP XS$NULL TRACESVR FLOWS_30000 CTXSYS LBACSYS SYSMAN ORDPLUGINS EXFSYS
    WMSYS WKPROXY FLOWS_FILES WK_TEST MDSYS TSMSYS ANONYMOUS PERFSTAT
    SPATIAL_WFS_ADMIN_USR AUDSYS RDSADMIN SYSTEM GSMADMIN_INTERNAL DBSFWUSER
    APPQOSSYS
""".split())
INTERNAL_USERS_LIST = ", ".join(f"'{user}'" for user in INTERNAL_USERS)


def _exclude_internal_users(column_name: str) -> str:
  return (
      f"{column_name} NOT IN ({INTERNAL_USERS_LIST}) AND {column_name} NOT LIKE"
      f" 'FLOWS_%' AND {column_name} NOT LIKE 'APEX_%'"
  )


@dataclasses.dataclass(frozen=True)
class QueryInfo:
  """Metadata and column configuration for an Oracle extraction query.

  Attributes:
    query: Template SQL query string, containing `<OWNER>` placeholder.
    owner_column: Schema/owner column identifier in the query results.
    not_null_column: Column name that must be NOT NULL, if any.
    excluded_columns: Column names (matched case-insensitively) omitted from
      extracted rows before writing JSON.
  """

  query: str
  owner_column: str
  not_null_column: str = ""
  excluded_columns: frozenset[str] = frozenset()


def _all(
    view: str,
    owner: str = "OWNER",
    not_null: str = "",
    excluded_columns: frozenset[str] = frozenset(),
) -> QueryInfo:
  """The QueryInfo of `SELECT MAIN.* FROM <OWNER>_<view> MAIN`."""
  return QueryInfo(
      f"SELECT MAIN.* FROM <OWNER>_{view} MAIN",
      f"MAIN.{owner}",
      f"MAIN.{not_null}" if not_null else "",
      excluded_columns,
  )


# Column names that may contain actual table data.
_EXCLUDED_COLUMNS = frozenset({"LOW_VALUE", "HIGH_VALUE"})

ORACLE_QUERIES: dict[str, QueryInfo] = {
    "ORACLE_ALL_USERS": QueryInfo(query="", owner_column=""),
    "ORACLE_ALL_SYNONYMS": QueryInfo(
        query=(
            "SELECT MAIN.*, O.OBJECT_TYPE FROM <OWNER>_SYNONYMS MAIN JOIN"
            " <OWNER>_OBJECTS O ON MAIN.TABLE_OWNER = O.OWNER AND"
            " MAIN.TABLE_NAME = O.OBJECT_NAME WHERE O.SECONDARY = 'N' AND"
            " O.OBJECT_TYPE NOT LIKE '%PARTITION'"
        ),
        owner_column="MAIN.TABLE_OWNER",
    ),
    "ORACLE_ALL_TABLES": QueryInfo(
        query=(
            "SELECT MAIN.* FROM <OWNER>_TABLES MAIN WHERE MAIN.SECONDARY = 'N'"
        ),
        owner_column="MAIN.OWNER",
    ),
    "ORACLE_ALL_SEQUENCES": _all("SEQUENCES", owner="SEQUENCE_OWNER"),
    "ORACLE_ALL_VIEWS": _all("VIEWS"),
    "ORACLE_ALL_CONSTRAINTS": QueryInfo(
        query=(
            "SELECT MAIN.* FROM <OWNER>_CONSTRAINTS MAIN WHERE EXISTS (SELECT 1"
            " FROM <OWNER>_TABLES T WHERE T.OWNER = MAIN.OWNER AND T.TABLE_NAME"
            " = MAIN.TABLE_NAME AND T.SECONDARY = 'N')"
        ),
        owner_column="MAIN.OWNER",
    ),
    "ORACLE_ALL_TRIGGERS": QueryInfo(
        query=(
            "SELECT MAIN.* FROM <OWNER>_TRIGGERS MAIN WHERE NOT EXISTS (SELECT"
            " 1 FROM <OWNER>_OBJECTS O WHERE O.OWNER = MAIN.OWNER AND"
            " O.OBJECT_NAME = MAIN.TRIGGER_NAME AND O.OBJECT_TYPE = 'TRIGGER'"
            " AND O.SECONDARY = 'Y')"
        ),
        owner_column="MAIN.OWNER",
    ),
    "ORACLE_ALL_INDEXES": QueryInfo(
        query=(
            "SELECT MAIN.* FROM <OWNER>_INDEXES MAIN WHERE EXISTS (SELECT 1"
            " FROM <OWNER>_TABLES T WHERE T.OWNER = MAIN.TABLE_OWNER AND"
            " T.TABLE_NAME = MAIN.TABLE_NAME AND T.SECONDARY = 'N')"
        ),
        owner_column="MAIN.OWNER",
    ),
    "ORACLE_ALL_SOURCE": _all("SOURCE"),
    "ORACLE_ALL_TAB_COMMENTS": _all("TAB_COMMENTS", not_null="COMMENTS"),
    "ORACLE_ALL_COL_COMMENTS": _all("COL_COMMENTS", not_null="COMMENTS"),
    "ORACLE_ALL_MVIEWS": QueryInfo(
        query=(
            "SELECT MAIN.* FROM <OWNER>_MVIEWS MAIN WHERE EXISTS (SELECT 1 FROM"
            " <OWNER>_OBJECTS O WHERE O.OWNER = MAIN.OWNER AND O.OBJECT_NAME ="
            " MAIN.MVIEW_NAME AND O.OBJECT_TYPE = 'MATERIALIZED VIEW' AND"
            " O.SECONDARY = 'N')"
        ),
        owner_column="MAIN.OWNER",
    ),
    "ORACLE_ALL_CONS_COLUMNS": _all("CONS_COLUMNS"),
    "ORACLE_ALL_IND_COLUMNS": _all("IND_COLUMNS", owner="INDEX_OWNER"),
    "ORACLE_ALL_PART_TABLES": _all("PART_TABLES"),
    "ORACLE_ALL_PART_KEY_COLUMNS": _all("PART_KEY_COLUMNS"),
    "ORACLE_ALL_SUBPART_KEY_COLUMNS": _all("SUBPART_KEY_COLUMNS"),
    "ORACLE_ALL_TAB_PARTITIONS": QueryInfo(
        query=(
            "SELECT MAIN.TABLE_OWNER, MAIN.TABLE_NAME, MAIN.PARTITION_NAME, "
            "MAIN.PARTITION_POSITION, MAIN.HIGH_VALUE, MAIN.SUBPARTITION_COUNT "
            "FROM <OWNER>_TAB_PARTITIONS MAIN"
        ),
        owner_column="MAIN.TABLE_OWNER",
    ),
    "ORACLE_ALL_PART_INDEXES": QueryInfo(
        query=(
            "SELECT MAIN.OWNER, MAIN.INDEX_NAME, MAIN.TABLE_NAME,"
            " MAIN.PARTITIONING_TYPE, MAIN.SUBPARTITIONING_TYPE,"
            " MAIN.PARTITION_COUNT, MAIN.PARTITIONING_KEY_COUNT,"
            " MAIN.SUBPARTITIONING_KEY_COUNT, MAIN.LOCALITY, MAIN.INTERVAL FROM"
            " <OWNER>_PART_INDEXES MAIN"
        ),
        owner_column="MAIN.OWNER",
    ),
    "ORACLE_ALL_TAB_SUBPARTITIONS": QueryInfo(
        query=(
            "SELECT MAIN.TABLE_OWNER, MAIN.TABLE_NAME, MAIN.PARTITION_NAME,"
            " MAIN.SUBPARTITION_NAME, MAIN.SUBPARTITION_POSITION,"
            " MAIN.HIGH_VALUE FROM <OWNER>_TAB_SUBPARTITIONS MAIN"
        ),
        owner_column="MAIN.TABLE_OWNER",
    ),
    "ORACLE_ALL_TAB_COLS": _all(
        "TAB_COLS",
        excluded_columns=_EXCLUDED_COLUMNS,
    ),
    "ORACLE_ALL_IND_EXPRESSIONS": _all("IND_EXPRESSIONS", owner="INDEX_OWNER"),
    "ORACLE_ALL_DEPENDENCIES": _all("DEPENDENCIES"),
}


def _get_version_query() -> str:
  """Returns the query to get the Oracle version."""
  return (
      "SELECT PRODUCT, VERSION FROM PRODUCT_COMPONENT_VERSION WHERE PRODUCT"
      " LIKE '%Oracle%Database%'"
  )


def _get_query(query_type: str, oracle_version: int, use_dba: bool) -> str:
  """Constructs the SQL query based on the query type, Oracle version, and whether to use DBA tables.

  Args:
      query_type: The key from ORACLE_QUERIES.
      oracle_version: The major Oracle version.
      use_dba: True to use DBA_ views, False to use ALL_ views.

  Returns:
      The constructed SQL query string.
  """
  owner = "DBA" if use_dba else "ALL"
  if query_type == "ORACLE_ALL_USERS":
    if oracle_version < 12:
      return (
          f"SELECT * FROM {owner}_USERS WHERE"
          f" {_exclude_internal_users('USERNAME')}"
      )
    else:
      return f"SELECT * FROM {owner}_USERS WHERE ORACLE_MAINTAINED = 'N'"

  if query_type not in ORACLE_QUERIES:
    raise ValueError(
        f"Oracle query {query_type} for version {oracle_version} not defined"
    )

  query_info = ORACLE_QUERIES[query_type]
  expression = query_info.query.replace("<OWNER>", owner)

  if not query_info.owner_column:
    return expression

  join_clause = ""
  where_clauses = []

  if oracle_version < 12:
    where_clauses.append(_exclude_internal_users(query_info.owner_column))
  else:
    join_clause = (
        f" JOIN {owner}_USERS U ON {query_info.owner_column} = U.USERNAME"
    )
    where_clauses.append("U.ORACLE_MAINTAINED = 'N'")

  if query_info.not_null_column:
    where_clauses.append(f"{query_info.not_null_column} IS NOT NULL")

  existing_where = " WHERE " in expression
  if join_clause and existing_where:
    expression = expression.replace(" WHERE ", join_clause + " WHERE ", 1)
  elif join_clause:
    expression += join_clause

  if not existing_where:
    expression += " WHERE "
  else:
    expression += " AND "
  expression += " AND ".join(where_clauses)

  return expression


def _execute_query(
    cursor: oracledb.Cursor,
    query: str,
    excluded_columns: AbstractSet[str] = frozenset(),
) -> list[dict[str, Any]]:
  """Executes a single query and returns the results.

  Args:
      cursor: The Oracle database cursor.
      query: The SQL query to execute.
      excluded_columns: Column names (matched case-insensitively) omitted from
        each returned row.

  Returns:
      A list of dictionaries, where each dictionary represents a row.

  Raises:
      TypeError: If excluded_columns is not a set.
  """
  if not isinstance(excluded_columns, AbstractSet):
    raise TypeError(
        "excluded_columns must be a set of column names, got"
        f" {type(excluded_columns).__name__}."
    )
  excluded = frozenset(name.upper() for name in excluded_columns)
  print(f"--------------------\nExecuting query: {query}")
  cursor.execute(query)
  if not cursor.description:
    return []
  kept_columns = [
      (i, col[0])
      for i, col in enumerate(cursor.description)
      if col[0].upper() not in excluded
  ]
  results = []
  for row in cursor:
    row_dict = {}
    for i, col_name in kept_columns:
      value = row[i]
      if value is not None:
        # Convert LOBs to strings
        if isinstance(value, oracledb.LOB):
          value = value.read()
        row_dict[col_name] = value
    results.append(row_dict)
  return results


def _get_oracle_version(cursor: oracledb.Cursor) -> int:
  """Retrieves the major Oracle version.

  Args:
      cursor: The Oracle database cursor.

  Returns:
      The major version number.

  Raises:
      RuntimeError: If the Oracle version cannot be determined.
  """
  query = _get_version_query()
  print(f"Executing query: {query}")
  cursor.execute(query)
  row = cursor.fetchone()
  if row:
    version_str = row[1]  # VERSION column
    major_version = int(version_str.split(".")[0])
    print(f"*** Detected Oracle version: {major_version} ({version_str})")
    return major_version
  raise RuntimeError("Could not determine Oracle version")


def _check_dba_access(cursor: oracledb.Cursor) -> bool:
  """Checks if the user has access to DBA_USERS.

  Args:
      cursor: The Oracle database cursor.

  Returns:
      True if DBA_USERS is accessible, False otherwise.
  """
  try:
    cursor.execute("SELECT 1 FROM DBA_USERS WHERE ROWNUM = 1")
    print("*** DBA access confirmed.")
    return True
  except oracledb.DatabaseError as e:
    print(f"*** No DBA access: {e}")
    return False


def _schema_names(input_dir: str) -> list[str]:
  """Returns the names of the schemas to convert, from ORACLE_ALL_USERS.json.

  The query already left out the users maintained by Oracle.

  Args:
      input_dir: Folder holding the extracted JSON files.
  """
  try:
    users = _read_json_array(input_dir, "ORACLE_ALL_USERS.json")
  except (OSError, json.JSONDecodeError) as e:
    print(f"Error reading ORACLE_ALL_USERS.json: {e}", file=sys.stderr)
    sys.exit(1)
  return [
      u["USERNAME"]
      for u in users
      if extraction_common.is_supported_name(u.get("USERNAME"))
  ]


# Constraint types counted in the stats, mapped to their stats key.
_CONSTRAINT_TYPE_KEYS = {
    "P": "primary_key",
    "R": "foreign_key",
    "U": "unique",
    "C": "check",
}

# Matches the search condition of a NOT NULL constraint, e.g. `"COL" IS NOT
# NULL`. Oracle stores those as check constraints; they are not counted.
_NOT_NULL_CONDITION = re.compile(r'^\s*"[^"]+"\s+IS\s+NOT\s+NULL\s*$', re.I)

# Stats keys whose source code size is also reported, as `<key>_kb`.
_SIZED_KEYS = frozenset(
    {"package", "package_body", "procedure", "function", "trigger"}
)


def _read_json_array(input_dir: str, file_name: str) -> list[dict[str, Any]]:
  """Reads one of the extracted JSON files (a JSON array of rows)."""
  with open(os.path.join(input_dir, file_name), "r", encoding="utf-8") as f:
    return json.load(f)


def _count_objects(
    input_dir: str, schema_names: list[str]
) -> tuple[
    dict[str, collections.Counter[str]], dict[str, collections.Counter[str]]
]:
  """Counts the objects of each type in each schema, and sizes their code.

  Only the schemas in schema_names are counted. Not counted: recycle bin
  objects (BIN$...), materialized view container tables, IOT overflow/mapping
  tables, NOT NULL constraints, LOB indexes and indexes backing primary key /
  unique constraints (they are counted as constraints). For packages, package
  bodies, procedures, functions and triggers, the size of their source code
  (UTF-8 bytes of the ALL_SOURCE lines) is summed too.

  Args:
      input_dir: Folder holding the extracted JSON files.
      schema_names: Schemas to count objects for.

  Returns:
      ({schema: {type: count}}, {schema: {type: code size in bytes}}).
  """
  stats = {name: collections.Counter() for name in schema_names}
  sizes = {name: collections.Counter() for name in schema_names}

  def count(owner, name, key):
    if owner in stats and not (name or "").startswith("BIN$"):
      stats[owner][key] += 1

  try:
    mviews = set()
    for mview in _read_json_array(input_dir, "ORACLE_ALL_MVIEWS.json"):
      mviews.add((mview.get("OWNER"), mview.get("MVIEW_NAME")))
      count(mview.get("OWNER"), mview.get("MVIEW_NAME"), "materialized_view")

    for table in _read_json_array(input_dir, "ORACLE_ALL_TABLES.json"):
      owner, name = table.get("OWNER"), table.get("TABLE_NAME")
      if (owner, name) in mviews or table.get("IOT_TYPE") in (
          "IOT_OVERFLOW",
          "IOT_MAPPING",
      ):
        continue
      count(owner, name, "table")

    for view in _read_json_array(input_dir, "ORACLE_ALL_VIEWS.json"):
      count(view.get("OWNER"), view.get("VIEW_NAME"), "view")

    for seq in _read_json_array(input_dir, "ORACLE_ALL_SEQUENCES.json"):
      count(seq.get("SEQUENCE_OWNER"), seq.get("SEQUENCE_NAME"), "sequence")

    # A synonym may appear more than once (one row per object of its target
    # name, e.g. PACKAGE and PACKAGE BODY), so count distinct synonyms.
    synonyms = {
        (syn.get("OWNER"), syn.get("SYNONYM_NAME"))
        for syn in _read_json_array(input_dir, "ORACLE_ALL_SYNONYMS.json")
    }
    for owner, name in synonyms:
      count(owner, name, "synonym")

    constraint_indexes = set()
    for cons in _read_json_array(input_dir, "ORACLE_ALL_CONSTRAINTS.json"):
      cons_type = cons.get("CONSTRAINT_TYPE")
      if cons_type in ("P", "U") and cons.get("INDEX_NAME"):
        constraint_indexes.add(
            (cons.get("INDEX_OWNER") or cons.get("OWNER"), cons["INDEX_NAME"])
        )
      key = _CONSTRAINT_TYPE_KEYS.get(cons_type)
      if key is None:
        continue
      condition = cons.get("SEARCH_CONDITION_VC") or cons.get(
          "SEARCH_CONDITION"
      )
      if cons_type == "C" and _NOT_NULL_CONDITION.match(str(condition or "")):
        continue
      count(cons.get("OWNER"), cons.get("CONSTRAINT_NAME"), key)

    for index in _read_json_array(input_dir, "ORACLE_ALL_INDEXES.json"):
      owner, name = index.get("OWNER"), index.get("INDEX_NAME")
      if (
          index.get("INDEX_TYPE") == "LOB"
          or (owner, name) in constraint_indexes
      ):
        continue
      count(owner, name, "index")

    for trigger in _read_json_array(input_dir, "ORACLE_ALL_TRIGGERS.json"):
      count(trigger.get("OWNER"), trigger.get("TRIGGER_NAME"), "trigger")

    # ALL_SOURCE has one row per source line: count distinct objects and sum
    # their line sizes. Triggers are counted from ORACLE_ALL_TRIGGERS, but
    # their size comes from here.
    source_sizes = collections.Counter()
    for src in _read_json_array(input_dir, "ORACLE_ALL_SOURCE.json"):
      text = src.get("TEXT") or ""
      source_sizes[(src.get("OWNER"), src.get("NAME"), src.get("TYPE"))] += len(
          str(text).encode("utf-8")
      )
    for (owner, name, src_type), size in source_sizes.items():
      if not src_type or owner not in stats or (name or "").startswith("BIN$"):
        continue
      key = src_type.lower().replace(" ", "_")
      if src_type != "TRIGGER":
        count(owner, name, key)
      if key in _SIZED_KEYS:
        sizes[owner][key] += size
  except (OSError, json.JSONDecodeError) as e:
    print(f"Error computing schema stats: {e}", file=sys.stderr)
    sys.exit(1)
  return stats, sizes


def main() -> None:
  """Parses the command-line arguments and runs the extraction."""
  parser = argparse.ArgumentParser(
      description="Extract data from Oracle server."
  )
  parser.add_argument(
      "--host", required=True, help="Host address or name of the Oracle server"
  )
  parser.add_argument(
      "--user", required=True, help="Oracle user for authentication"
  )
  parser.add_argument(
      "--password",
      help=(
          "User password. If not set, will be taken from the (DMS,"
          " ORACLEPASSWORD) keyring."
      ),
  )
  parser.add_argument(
      "--service-name",
      default="ORCL",
      help="Oracle service name (default: ORCL)",
  )
  parser.add_argument(
      "--port", default="1521", help="Oracle listener port (default: 1521)"
  )
  parser.add_argument(
      "--output",
      help=(
          "Local output folder (must not exist or be empty). Default:"
          " ./workspace-init/<YYYYMMDD-HHMMSS>. The query results go to its"
          " query-results subfolder; the schema list (schemas.txt), stats"
          " (stats.json) are written next to it."
      ),
  )
  args = parser.parse_args()

  password = extraction_common.get_password(args.password, "ORACLEPASSWORD")
  if not password:
    parser.error(extraction_common.keyring_hint("ORACLEPASSWORD"))

  # run_dir: the output folder; output_dir: its query results subfolder.
  run_dir, output_dir = extraction_common.prepare_output_dir(args.output)
  try:
    start_time = time.time()
    total_size = 0
    dsn = oracledb.makedsn(args.host, args.port, service_name=args.service_name)
    with (
        oracledb.connect(user=args.user, password=password, dsn=dsn) as conn,
        conn.cursor() as cursor,
    ):
      oracle_version = _get_oracle_version(cursor)
      use_dba = _check_dba_access(cursor)

      for query_key, query_info in ORACLE_QUERIES.items():
        query = _get_query(query_key, oracle_version, use_dba)
        results = _execute_query(cursor, query, query_info.excluded_columns)

        file_path = os.path.join(output_dir, f"{query_key}.json")
        with open(file_path, "w") as f:
          if results:
            json.dump(results, f, indent=2, cls=extraction_common.JsonEncoder)
            file_size = os.path.getsize(file_path)
            total_size += file_size
            print(
                f"Saved {len(results)} rows to {file_path} ({file_size} bytes)"
            )
          else:
            f.write("[]")
            print(f"Query for {query_key} returned no results.")

    extraction_common.write_metadata(output_dir, args.service_name, "ORACLE")
    print(f"Extraction complete in {time.time() - start_time:.2f} seconds.")
    print(f"Total size of JSON files: {total_size} bytes.")
    schema_names = _schema_names(output_dir)
    stats, sizes = _count_objects(output_dir, schema_names)
    extraction_common.write_outputs(
        run_dir,
        schema_names,
        stats,
        sizes,
    )
    sys.exit(0)

  except RuntimeError as e:
    print(f"An error occurred: {e}", file=sys.stderr)
    sys.exit(1)


if __name__ == "__main__":
  main()
