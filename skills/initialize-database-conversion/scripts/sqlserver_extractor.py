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

"""Queries a Microsoft SQL Server to extract database metadata.

This script connects to a specified SQL Server database and executes a
predefined set of queries to gather information about schemas, tables, columns,
indexes, etc.
The results of each query are stored in a separate JSON file in the
`query-results` subfolder of the output folder. You will need to upload those
JSON files to a GCS bucket folder in your project and use the 'Seed from GCS'
option when creating a DMS conversion workspace to point to it. The output
folder also gets the list of schemas that can be converted (schemas.txt) and
the number of objects of each type in each schema (stats.json), which
report.py turns into an HTML report (report.html).

Parameters are provided via command-line arguments.

1. Install pymssql: pip install pymssql
2. Run the script:
   python3 sqlserver_extractor.py --host <your_server_address>
   [--port <your_port>] [--user <your_username> [--password <user_password>]]
   --database <your_database> [--output <output_folder_name>]

   Without --output, the output folder is ./workspace-init/<YYYYMMDD-HHMMSS>.

If not using Windows Authentication, the database password should either be
provided using the --password flag or
by setting the (DMS, SQLSERVERPASSWORD) keyring, using:
'python3 -m keyring set DMS SQLSERVERPASSWORD'

To get a description of the various flags, run
'python3 sqlserver_extractor.py --help'
"""

import argparse
import collections
import datetime
import json
import os
import sys
import time
from typing import Any

import extraction_common
import pymssql

_NOT_MS_SHIPPED = "is_ms_shipped != 1"
_NOT_OBJECT_MS_SHIPPED = "OBJECTPROPERTY(object_id, 'IsMSShipped') != 1"


def _query_customize(table: str, query: str = "", where: str = "") -> str:
  """Returns a query of sys.<table>, unless a dbo.dms_<table>_view exists.

  Args:
      table: The base system table name (e.g., 'tables').
      query: The query to run if the custom view doesn't exist. Defaults to
        `SELECT * FROM sys.<table>`, filtered by `where` if given.
      where: The condition of the default query.
  """
  if not query:
    query = f"SELECT * FROM sys.{table}" + (f" WHERE {where}" if where else "")
  return (
      f"IF OBJECT_ID('dbo.dms_{table}_view') IS NOT NULL SELECT * FROM"
      f" dbo.dms_{table}_view ELSE {query}"
  )


def _query_not_ms_shipped(table: str) -> str:
  return _query_customize(table, where=_NOT_MS_SHIPPED)


def _query_not_object_ms_shipped(table: str) -> str:
  return _query_customize(table, where=_NOT_OBJECT_MS_SHIPPED)


QUERIES_INFO = {
    "CHECK_CONSTRAINTS": _query_not_ms_shipped("check_constraints"),
    "ALL_COLUMNS": _query_customize(
        "columns",
        """
        SELECT cols.* from sys.columns as cols LEFT JOIN sys.objects as objs
        ON cols.object_id=objs.object_id where OBJECTPROPERTY(cols.object_id,
        'IsMSShipped') != 1 OR objs.type = 'TT'
        """,
    ),
    "COMPUTED_COLUMNS": _query_customize("computed_columns"),
    "DATABASE_PRINCIPALS": _query_customize("database_principals"),
    "DATABASES": _query_customize("databases"),
    "DEFAULT_CONSTRAINTS": _query_customize("default_constraints"),
    "FOREIGN_KEY_COLUMNS": _query_customize("foreign_key_columns"),
    "FOREIGN_KEYS": _query_customize("foreign_keys"),
    "IDENTITY_COLUMNS": _query_customize(
        "identity_columns",
        """
        SELECT object_id,name,column_id,CAST(seed_value AS NVARCHAR) AS
        seed_value,CAST(increment_value AS NVARCHAR) AS increment_value
        FROM sys.identity_columns
        """,
    ),
    "INDEX_COLUMNS": _query_not_object_ms_shipped("index_columns"),
    "INDEXES": _query_not_object_ms_shipped("indexes"),
    "KEY_CONSTRAINTS": _query_customize("key_constraints"),
    "OBJECTS": _query_customize("objects"),
    "PARTITION_FUNCTIONS": _query_customize("partition_functions"),
    "PARTITION_PARAMETERS": _query_customize("partition_parameters"),
    "PARTITION_RANGE_VALUES": _query_customize(
        "partition_range_values",
        """
        SELECT function_id,boundary_id,parameter_id,CAST(value AS NVARCHAR) AS
        value FROM sys.partition_range_values
        """,
    ),
    "PARTITION_SCHEMES": _query_customize("partition_schemes"),
    "PARTITIONS": _query_not_object_ms_shipped("partitions"),
    "PROCEDURES": _query_not_ms_shipped("procedures"),
    "SCHEMAS": _query_customize("schemas"),
    "SEQUENCES": _query_customize(
        "sequences",
        """
        SELECT name,object_id,schema_id,CAST(start_value AS NVARCHAR) AS
        start_value, CAST(increment AS NVARCHAR) AS increment,
        CAST(minimum_value AS NVARCHAR) AS minimum_value, CAST(maximum_value
        AS NVARCHAR) AS maximum_value, is_cycling,is_cached FROM
        sys.sequences WHERE is_ms_shipped != 1
        """,
    ),
    "SQL_EXPRESSION_DEPENDENCIES": _query_customize(
        "sql_expression_dependencies",
        """
        SELECT * FROM sys.sql_expression_dependencies WHERE
        OBJECTPROPERTY(referencing_id, 'IsMSShipped') != 1
        """,
    ),
    "ALL_SQL_MODULES": _query_not_object_ms_shipped("sql_modules"),
    "SYNONYMS": _query_customize("synonyms"),
    "TABLES": _query_not_ms_shipped("tables"),
    "TRIGGERS": _query_not_ms_shipped("triggers"),
    "TYPES": _query_customize(
        "types",
        """
        SELECT t.*,tt.type_table_object_id FROM sys.types AS t LEFT JOIN
        sys.table_types AS tt ON t.user_type_id = tt.user_type_id
        """,
    ),
    "VERSION": (
        """
        SELECT SERVERPROPERTY('productversion') as 'version',
        SERVERPROPERTY('edition') as 'edition'
        """
    ),
    "VIEWS": _query_not_ms_shipped("views"),
}


class CustomJsonEncoder(extraction_common.JsonEncoder):
  """JSON encoder for pymssql values: datetimes as ISO 8601."""

  def default(self, o: Any) -> Any:
    if isinstance(o, datetime.datetime):
      return o.isoformat()
    return super().default(o)


def _execute_queries(
    server, port, database, output_folder, user=None, password=None
):
  """Connects to the SQL Server, executes the predefined queries, and saves results to JSON files.

  Args:
      server (str): SQL Server host address or name.
      port (int): SQL Server port number.
      database (str): SQL Server database to connect to.
      output_folder (str): Existing, empty local folder to save the query
        results in.
      user (str, optional): SQL Server user for SQL Server Authentication. Omit
        for Windows Authentication.
      password (str, optional): SQL Server password for SQL Server
        Authentication. Omit for Windows Authentication.
  """
  total_size = 0
  start_time = time.time()
  conn = None
  result_file = None  # The query being run; None while connecting.
  auth = f"SQL Server Authentication as user: {user}"
  print(
      f"Connecting to server: {server}:{port}, database: {database} using"
      f" {auth if user else 'Windows Authentication'}"
  )
  try:
    conn = pymssql.connect(
        server=server,
        port=port,
        user=user,
        password=password,
        database=database,
    )
    cursor = conn.cursor(as_dict=True)
    print("Successfully connected to SQL Server.")

    for result_file, query in QUERIES_INFO.items():
      output_path = os.path.join(output_folder, f"{result_file}.json")
      print(f"-------------------\nExecuting query for {result_file}:\n{query}")
      cursor.execute(query)
      file_size = 0
      with open(output_path, "w", encoding="utf-8") as f:
        for row in cursor.fetchall():
          row = {k: v for k, v in row.items() if v is not None}
          line = json.dumps(row, cls=CustomJsonEncoder, ensure_ascii=False)
          f.write(line + "\n")
          file_size += len(line.encode("utf-8")) + 1
      print(f"Results saved to {output_path} ({file_size} bytes)")
      total_size += file_size
  except pymssql.Error as e:
    if result_file:
      print(f"  Error executing query for {result_file}: {e}")
    else:
      print(f"Database connection error: {e}")
    sys.exit(1)
  except (TypeError, OSError) as e:
    print(
        f"An unexpected error occurred for {result_file or 'connection'}: {e}"
    )
    sys.exit(1)
  finally:
    if conn:
      conn.close()
      print("\nConnection closed.")

  extraction_common.write_metadata(output_folder, database, "SQLSERVER")
  print(f"\nTotal time taken: {time.time() - start_time:.2f} seconds")
  print(f"Total size of result files: {total_size} bytes")


_SYSTEM_SCHEMAS = frozenset({"sys", "INFORMATION_SCHEMA", "guest", "cdc"})


def _schema_names(input_dir: str) -> list[str]:
  """Returns the names of the schemas to convert, from SCHEMAS.json.

  Args:
      input_dir: Folder holding the extracted JSON files.
  """
  try:
    schemas = _read_json_lines(input_dir, "SCHEMAS.json")
  except (OSError, json.JSONDecodeError) as e:
    print(f"Error reading SCHEMAS.json: {e}", file=sys.stderr)
    sys.exit(1)
  # Principal IDs from 16384 are the fixed database roles' schemas.
  return [
      s["name"]
      for s in schemas
      if extraction_common.is_supported_name(s.get("name"))
      and s["name"] not in _SYSTEM_SCHEMAS
      and (s.get("principal_id") or 0) < 16384
  ]


# sys.objects type codes counted in the stats, mapped to their stats key.
# Unmapped types fall back to their lowercase type_desc. Table types (TT) are
# skipped here since they are counted from TYPES.json.
_OBJECT_TYPE_KEYS = {
    "U": "table",
    "V": "view",
    "P": "procedure",
    "PC": "clr_procedure",
    "X": "extended_procedure",
    "RF": "replication_filter_procedure",
    "FN": "scalar_function",
    "IF": "inline_table_valued_function",
    "TF": "table_valued_function",
    "FS": "clr_scalar_function",
    "FT": "clr_table_valued_function",
    "AF": "aggregate_function",
    "TR": "trigger",
    "TA": "clr_trigger",
    "PK": "primary_key",
    "UQ": "unique",
    "F": "foreign_key",
    "C": "check",
    "D": "default",
    "EC": "edge_constraint",
    "SO": "sequence",
    "SN": "synonym",
}

# Stats keys whose source code size is also reported, as `<key>_kb`.
_SIZED_KEYS = frozenset({
    "procedure",
    "replication_filter_procedure",
    "scalar_function",
    "inline_table_valued_function",
    "table_valued_function",
    "trigger",
})


def _read_json_lines(input_dir: str, file_name: str) -> list[dict[str, Any]]:
  """Reads one of the extracted JSON-lines files."""
  file_path = os.path.join(input_dir, file_name)
  rows = []
  with open(file_path, "r", encoding="utf-8") as f:
    for line in f:
      if line.strip():
        rows.append(json.loads(line))
  return rows


def _count_objects(
    input_dir: str, schema_names: list[str]
) -> tuple[
    dict[str, collections.Counter[str]], dict[str, collections.Counter[str]]
]:
  """Counts the objects of each type in each schema, and sizes their code.

  Only the schemas in schema_names are counted. Indexes backing primary key /
  unique constraints are not counted as indexes (they are counted as
  constraints). For procedures, functions and triggers, the size of their
  source code (UTF-8 bytes of the module definitions) is summed too.

  Args:
      input_dir: Folder holding the extracted JSON files.
      schema_names: Schemas to count objects for.

  Returns:
      ({schema: {type: count}}, {schema: {type: code size in bytes}}).
  """
  stats = {name: collections.Counter() for name in schema_names}
  sizes = {name: collections.Counter() for name in schema_names}
  try:
    schema_by_id = {}
    for schema in _read_json_lines(input_dir, "SCHEMAS.json"):
      if schema.get("name") in stats:
        schema_by_id[schema.get("schema_id")] = schema["name"]

    object_types = {}  # object_id -> (schema name, type code)
    for obj in _read_json_lines(input_dir, "OBJECTS.json"):
      schema = schema_by_id.get(obj.get("schema_id"))
      if schema is None or obj.get("is_ms_shipped"):
        continue
      obj_type = (obj.get("type") or "").strip()
      object_types[obj.get("object_id")] = (schema, obj_type)
      if obj_type == "TT":
        continue
      key = _OBJECT_TYPE_KEYS.get(obj_type)
      if key is None:
        key = (obj.get("type_desc") or obj_type).strip().lower()
      if key:
        stats[schema][key] += 1

    for index in _read_json_lines(input_dir, "INDEXES.json"):
      # Skip heaps (type 0), hypothetical indexes and constraint indexes.
      if (
          not index.get("type")
          or index.get("is_hypothetical")
          or index.get("is_primary_key")
          or index.get("is_unique_constraint")
      ):
        continue
      schema, parent_type = object_types.get(
          index.get("object_id"), (None, None)
      )
      # Count indexes on tables and indexed views (not on table types).
      if schema is not None and parent_type in ("U", "V"):
        stats[schema]["index"] += 1

    for user_type in _read_json_lines(input_dir, "TYPES.json"):
      schema = schema_by_id.get(user_type.get("schema_id"))
      if schema is None or not user_type.get("is_user_defined"):
        continue
      if user_type.get("is_table_type"):
        stats[schema]["table_type"] += 1
      elif user_type.get("is_assembly_type"):
        stats[schema]["clr_type"] += 1
      else:
        stats[schema]["user_defined_type"] += 1

    for module in _read_json_lines(input_dir, "ALL_SQL_MODULES.json"):
      schema, obj_type = object_types.get(module.get("object_id"), (None, None))
      key = _OBJECT_TYPE_KEYS.get(obj_type)
      if schema is not None and key in _SIZED_KEYS:
        definition = module.get("definition") or ""
        sizes[schema][key] += len(definition.encode("utf-8"))
  except (OSError, json.JSONDecodeError) as e:
    print(f"Error computing schema stats: {e}", file=sys.stderr)
    sys.exit(1)
  return stats, sizes


def main() -> None:
  """Parses the command-line arguments and runs the extraction."""
  parser = argparse.ArgumentParser(
      description="Query Microsoft SQL Server and store results in JSON files."
  )
  parser.add_argument(
      "--host", required=True, help="Host address or name of the SQL Server."
  )
  parser.add_argument(
      "--port",
      default=1433,
      help="Port number of the SQL Server. Default is 1433.",
  )
  parser.add_argument(
      "--user",
      help=(
          "SQL Server user for SQL Server Authentication. Omit for Windows"
          " Authentication."
      ),
  )
  parser.add_argument(
      "--password",
      help=(
          "User password. If not set, will be taken from the (DMS,"
          " SQLSERVERPASSWORD) keyring. Omit for Windows Authentication."
      ),
  )
  parser.add_argument(
      "--database", required=True, help="SQL Server database to connect to."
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

  password = args.password
  if args.user:
    password = extraction_common.get_password(password, "SQLSERVERPASSWORD")
  if (args.user and not password) or (not args.user and password):
    parser.error(
        "Both user and password must be provided for SQL Server Authentication."
        f" {extraction_common.keyring_hint('SQLSERVERPASSWORD')}"
    )

  output_dir, query_results_dir = extraction_common.prepare_output_dir(
      args.output
  )
  _execute_queries(
      args.host,
      args.port,
      args.database,
      query_results_dir,
      args.user,
      password,
  )
  schema_names = _schema_names(query_results_dir)
  stats, sizes = _count_objects(query_results_dir, schema_names)
  extraction_common.write_outputs(
      output_dir,
      schema_names,
      stats,
      sizes,
  )
  sys.exit(0)


if __name__ == "__main__":
  main()
