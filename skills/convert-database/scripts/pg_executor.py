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

"""Module for executing SQL commands against PostgreSQL using psycopg."""

import random
import re
import string
from config_manager import ConfigManager
import psycopg

DEFAULT_VALIDATOR_USER = "dms_validator"
# The local container is always published on loopback, with the image's
# superuser; only the host port is configurable
# (`test_containers.postgres.port`).
HOST = "127.0.0.1"
ADMIN_USER = "postgres"
DEFAULT_PORT = 5433
_SAFE_DB_NAME_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]{0,62}")


def _validate_db_name(dbname: str) -> None:
  """Validates `dbname` is a safe unquoted PostgreSQL identifier."""
  if not isinstance(dbname, str) or not _SAFE_DB_NAME_RE.fullmatch(dbname):
    raise ValueError(f"Invalid PostgreSQL database name: {dbname!r}")


def random_db_name(prefix: str = "tmp_") -> str:
  """A temporary database name: `prefix` + 10 random lower-case letters."""
  return prefix + "".join(
      random.choice(string.ascii_lowercase) for _ in range(10)
  )


class PGExecutor:
  """Runs SQL against PostgreSQL and manages isolated temporary databases.

  All connections use the non-superuser validation role
  (`test_containers.postgres.validator_user`, default `dms_validator`,
  provisioned by
  `db_container.py start --db postgres`), so DDLs under validation cannot use
  superuser-only features such as `COPY ... TO PROGRAM`. Only the collation
  self-healing path of create_temp_db uses the superuser (`postgres`).
  """

  def __init__(self, workspace_dir: str):
    """Loads the postgres config; raises ValueError if the password is unset."""
    config_manager = ConfigManager(workspace_dir)
    self.pg_config = config_manager.load_config()["test_containers"]["postgres"]
    self.password = config_manager.require_db_password()
    self.admin_user = ADMIN_USER
    self.validator_user = (
        self.pg_config.get("validator_user") or DEFAULT_VALIDATOR_USER
    )
    self.user = self.validator_user

  def connect(self, dbname: str, user: str | None = None) -> psycopg.Connection:
    """Opens an autocommit connection as `user` (default: `self.user`)."""
    try:
      return psycopg.connect(
          host=HOST,
          port=str(self.pg_config.get("port") or DEFAULT_PORT),
          user=user or self.user,
          password=self.password,
          dbname=dbname,
          autocommit=True,
          connect_timeout=10,
          options="-c statement_timeout=15000",
      )
    except psycopg.OperationalError as e:
      raise ConnectionError(f"Database connection failed: {e}") from e

  def _exec_postgres(self, sql: str, user: str | None = None) -> None:
    with self.connect("postgres", user=user) as conn:
      with conn.cursor() as cursor:
        cursor.execute(sql)

  def create_temp_db(self, dbname: str):
    """Creates a temporary database; raises RuntimeError on failure.

    On a template collation version mismatch (e.g. after a glibc update) it
    refreshes the collation version of `postgres` and `template1` as the
    superuser, then retries once.

    Args:
      dbname: Name of the temporary database to create.

    Raises:
      ConnectionError: If connecting to PostgreSQL fails.
      RuntimeError: If creating the temporary database fails.
      ValueError: If `dbname` is not a safe PostgreSQL identifier.
    """
    _validate_db_name(dbname)
    try:
      self._exec_postgres(f"CREATE DATABASE {dbname};")
    except Exception as e:
      if isinstance(e, ConnectionError):
        raise e
      if "collation version mismatch" in str(e):
        print(
            "WARNING: PostgreSQL collation version mismatch detected."
            " Attempting environment superuser auto-repair..."
        )
        try:
          self._exec_postgres(
              "ALTER DATABASE postgres REFRESH COLLATION VERSION; "
              "ALTER DATABASE template1 REFRESH COLLATION VERSION;",
              user=self.admin_user,
          )
          print(
              "Environment auto-repair successful. Retrying isolated database"
              " creation..."
          )
          self._exec_postgres(f"CREATE DATABASE {dbname};")
          return
        except Exception as fix_err:  # pylint: disable=broad-exception-caught
          if isinstance(fix_err, ConnectionError):
            raise fix_err
          print(
              "ERROR: Environment auto-repair failed (likely due to"
              f" insufficient superuser role privileges): {fix_err}"
          )
      raise RuntimeError(
          f"Failed to create isolated temporary database {dbname}: {e}"
      ) from e

  def drop_temp_db(self, dbname: str):
    """Drops a temporary database; raises RuntimeError on failure.

    Args:
      dbname: Name of the temporary database to drop.

    Raises:
      ConnectionError: If connecting to PostgreSQL fails.
      RuntimeError: If dropping the temporary database fails.
      ValueError: If `dbname` is not a safe PostgreSQL identifier.
    """
    _validate_db_name(dbname)
    try:
      self._exec_postgres(f"DROP DATABASE IF EXISTS {dbname};")
    except Exception as e:
      if isinstance(e, ConnectionError):
        raise e
      raise RuntimeError(
          f"Failed to drop isolated temporary database {dbname}: {e}"
      ) from e

  def execute_sql(self, dbname: str, sql: str) -> str:
    """Runs SQL in `dbname`; returns its rows, or the error as text.

    Rows are `|`-joined (NULL as ''), one per line; '' if there are none. An
    error returns a string starting with 'ERROR' (`ERROR [SQLSTATE x]:` or
    `ERROR:`) followed by the message, DETAIL, HINT, CONTEXT and the line of
    the error position, for the callers to parse. Only ConnectionError raises.

    Args:
      dbname: Target database name.
      sql: SQL statement(s) to execute.

    Returns:
      The formatted query result rows, empty string if no rows, or an error
      string starting with 'ERROR'.

    Raises:
      ConnectionError: If connecting to PostgreSQL fails.
    """
    try:
      with self.connect(dbname) as conn:
        with conn.cursor() as cursor:
          cursor.execute(sql)
          if not cursor.description:
            return ""
          return "\n".join(
              "|".join("" if val is None else str(val) for val in row)
              for row in cursor.fetchall()
          )
    except Exception as e:  # pylint: disable=broad-exception-caught
      if isinstance(e, ConnectionError):
        raise e
      err_str = str(e).strip()
      diag = getattr(e, "diag", None)
      sqlstate = getattr(e, "sqlstate", None) or getattr(diag, "sqlstate", None)
      extra_parts = []
      if diag is not None:
        for name, value in (
            ("DETAIL", diag.message_detail),
            ("HINT", diag.message_hint),
            ("CONTEXT", diag.context),
        ):
          if value and f"{name}:" not in err_str:
            extra_parts.append(f"{name}: {value}")
        if (
            diag.statement_position
            and "LINE " not in err_str
            and diag.statement_position.isdigit()
        ):
          pos = int(diag.statement_position)
          line_no = sql[: max(0, pos - 1)].count("\n") + 1
          extra_parts.append(f"LINE {line_no} (char {pos})")
      prefix = f"ERROR [SQLSTATE {sqlstate}]:" if sqlstate else "ERROR:"
      if extra_parts:
        err_str = f"{err_str}\n" + "\n".join(extra_parts)
      return f"{prefix} {err_str}"
