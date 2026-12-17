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

"""Test harness that runs inside the dms-test-runner container.

Not run on the host. The host test runner scripts send this file's source in
the JSON job on stdin, with the source of scripts/sql_lex.py, which the
container's bootstrap registers as the `sql_lex` module before it executes
this file and calls `main(job)`.

Job keys:
  mode: "run" (default), "cleanup" or "check".
  engine: "sqlserver", "oracle" or "postgres".
  connection: {host, port, user, password, service_name (Oracle)} of the
    non-admin validation login (`dms_validator`).
  call_id: Lower-case letters; every temporary database of the call is named
    `tmp_<call_id>_<n>` (Oracle: the shorter user name `T<call_id>_<n>`).
  schema_privileges: Oracle only; privileges granted to each temporary user.
  run: dependencies ([{path, sql, optional?}], in apply order; an optional
    one that fails to apply, or on Oracle compiles with errors, is skipped and
    listed in the case's skipped_dependencies), cut (the code under
    test), cases ([{n, test_source}]), oracle_schema (source schema mapped to
    the temporary schema), case_timeout (seconds), parallel (cases at a time).

For every case, in parallel: create a temporary database and isolated per-case
user/role with a fresh random password (Oracle: a per-case user/schema), apply
the dependencies and the code under test as that per-case user, run the test in
a child process (`python3 -I`) that gets only that user's connection parameters,
then drop the database and user. The child loads the module from the given text,
takes the class
named `TestCase` (or the first class deriving from unittest.TestCase or having
`run_test`) and calls `run_test(conn)`.

A test exception is classified (classify_error) as ASSERTION, CODE_UNDER_TEST
(PostgreSQL: the error's CONTEXT names a routine the code under test created
or replaced, i.e. that code raised it at run time) or DRIVER_OR_SYNTAX.

Prints one JSON object between `---RUNNER_RESULT---` and
`---END_RUNNER_RESULT---`; nothing else is written to stdout.
"""

import concurrent.futures
import json
import re
import secrets
import string
import subprocess
import sys
import time

from sql_lex import split_oracle

QUERY_TIMEOUT_SECONDS = 15
CONNECT_TIMEOUT_SECONDS = 15
MAX_TRACEBACK_CHARS = 8000
MAX_MESSAGE_CHARS = 4000
MAX_SNIPPET_CHARS = 500
DROP_ATTEMPTS = 10
_GO_SEPARATOR_RE = re.compile(
    r"^[ \t]*GO(?:[ \t]+--[^\r\n]*)?[ \t]*\r?$", re.MULTILINE | re.IGNORECASE
)
_LINE_NUM_RE = re.compile(r"\bLine\s+(\d+)\b", re.IGNORECASE)
_OFFENDING_SQL_MARKER = "\nOffending SQL:\n"
_RESULT_START = "---RUNNER_RESULT---"
_RESULT_END = "---END_RUNNER_RESULT---"
_CHILD_RESULT = "---CHILD_RESULT---"


def _trim(text, limit):
  text = text or ""
  if len(text) <= limit:
    return text
  half = limit // 2
  return (
      f"{text[:half]}\n...[{len(text) - limit} chars"
      f" trimmed]...\n{text[-half:]}"
  )


# Source of map_schema and map_python_schema, shared with the child process
# (this file is executed from a string, so inspect.getsource is not available).
_MAP_SCHEMA_SOURCE = r'''
def map_schema(text, source_schema, target_schema):
  """Rewrites references to source_schema to target_schema (Oracle).

  Regex based: qualified names, quoted or not, and
  CREATE/DROP USER. It also rewrites inside literals and comments.
  """
  if not source_schema:
    return text
  src = re.escape(source_schema.upper())
  text = re.sub(rf'"{src}"\.', f'"{target_schema}".', text, flags=re.I)
  # Oracle names may contain $ and #: they are part of the name, not a boundary.
  text = re.sub(rf"(?<![\w$#]){src}\.", f"{target_schema}.", text, flags=re.I)
  text = re.sub(rf'\bUSER\s+"{src}"', f'USER "{target_schema}"', text, flags=re.I)
  return re.sub(
      rf"\bUSER\s+{src}(?![\w$#])", f"USER {target_schema}", text, flags=re.I
  )


def map_python_schema(source, source_schema, target_schema):
  """map_schema on the string literals (the SQL) of Python `source` only.

  Code stays as it is, e.g. a variable named like the schema, also in
  f-string fields (whole f-strings before Python 3.12). Source that does not
  tokenize is returned unchanged (its compilation reports the error).
  """
  import io, tokenize
  if not source_schema:
    return source
  starts = [0]
  for line in io.StringIO(source).readlines():
    starts.append(starts[-1] + len(line))
  pos = lambda rc: starts[rc[0] - 1] + rc[1]
  # f-/t-strings tokenize into parts on Python 3.12+ (one STRING before).
  kind = lambda k: {getattr(tokenize, f"{p}STRING_{k}", -1) for p in "FT"}
  opens, closes = kind("START"), kind("END")
  # Literal spans: strings, and the text of an f-string between its {fields}.
  # Stack of [literal start, field brace level] per open f-string.
  spans, stack = [], []
  try:
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
      if tok.type in opens:
        stack.append([pos(tok.end), 0])
      elif tok.type in closes:
        spans.append((stack.pop()[0], pos(tok.start)))
      elif stack and tok.type == tokenize.OP and tok.string == "{":
        if not stack[-1][1]:
          spans.append((stack[-1][0], pos(tok.start)))
        stack[-1][1] += 1
      elif stack and tok.type == tokenize.OP and tok.string == "}":
        stack[-1][1] -= 1
        if not stack[-1][1]:
          stack[-1][0] = pos(tok.end)
      elif tok.type == tokenize.STRING:
        spans.append((pos(tok.start), pos(tok.end)))
  except Exception:  # pylint: disable=broad-except
    return source
  for a, b in sorted(spans, reverse=True):
    mapped = map_schema(source[a:b], source_schema, target_schema)
    source = source[:a] + mapped + source[b:]
  return source
'''
exec(_MAP_SCHEMA_SOURCE)  # pylint: disable=exec-used  # defines map_*schema

# Source of classify_error, shared with the child process (see map_schema).
_CLASSIFY_SOURCE = r'''
_CONTEXT_ROUTINE_RES = (
    # PL/pgSQL function dbo.fn_x(integer) line 5 at RAISE
    re.compile(r"PL/pgSQL function ([^\s(]+)\(", re.I),
    # SQL function "fn_x" statement 1 (not the end of "PL/pgSQL function")
    re.compile(r'(?<![\w/])SQL function "([^"]+)"', re.I),
)
# An Oracle call-stack frame naming a stored unit: ORA-06512: at "OWNER.NAME",
# line N. (The anonymous-block frame `ORA-06512: at line 1` has no name.)
_ORACLE_STACK_RE = re.compile(r'ORA-06512:\s+at\s+"([^"]+)"', re.I)


def context_routines(context):
  """Routine names in a CONTEXT, lower case, as written (name or schema.name)."""
  names = []
  for regex in _CONTEXT_ROUTINE_RES:
    for m in regex.finditer(context or ""):
      names.append(m.group(1).replace('"', "").lower())
  return names


def _message_routines(message):
  """Stored units named in the ORA-06512 frames of an Oracle error message."""
  names = []
  for m in _ORACLE_STACK_RE.finditer(message or ""):
    clean = m.group(1).lower()
    names.append(clean)
    if "." in clean:
      names.append(clean.rsplit(".", 1)[-1])
  return names


def classify_error(exc, cut_routines, cut_procedures=(), autocommit=True):
  """Returns (error_stage, context) for an exception a test raised.

  ASSERTION for an AssertionError. CODE_UNDER_TEST when a database error in the
  exception chain names a routine of the code under test (a PostgreSQL
  CONTEXT, or an Oracle ORA-06512 stack frame) — unless a CUT procedure raised
  PostgreSQL SQLSTATE 2D000 (invalid_transaction_termination) at its own
  COMMIT/ROLLBACK because the test called it inside a transaction block (a
  test invocation issue: DRIVER_OR_SYNTAX). Otherwise DRIVER_OR_SYNTAX: the
  test itself failed (wrong call, driver error). SQL Server errors are never
  attributed: the driver's message does not name the failing routine.

  `autocommit` is the connection's autocommit mode when the failing statement
  ran. `context` is the first PostgreSQL CONTEXT found in the chain, or None.
  """
  if isinstance(exc, AssertionError):
    return "ASSERTION", None
  names = {n.lower() for n in cut_routines or ()}
  procs = {n.lower() for n in cut_procedures or ()}
  first, seen, queue = None, set(), [exc]
  while queue:
    e = queue.pop(0)
    if e is None or id(e) in seen:
      continue
    seen.add(id(e))
    diag = getattr(e, "diag", None)
    context = getattr(diag, "context", None)
    if context:
      first = first or context
      routines = context_routines(context)
      if any(n in names for n in routines):
        sqlstate = getattr(e, "sqlstate", None) or getattr(
            diag, "sqlstate", None
        )
        msg_lower = (str(e) or "").lower()
        if (
            not autocommit
            and sqlstate == "2D000"
            and routines[0] in procs
            and "subtransaction" not in msg_lower
        ):
          return "DRIVER_OR_SYNTAX", context
        return "CODE_UNDER_TEST", context
    elif names:
      msg_routines = _message_routines(str(e))
      if any(n in names for n in msg_routines):
        return "CODE_UNDER_TEST", None
    queue += [e.__cause__, e.__context__]
  return "DRIVER_OR_SYNTAX", first
'''
exec(_CLASSIFY_SOURCE)  # pylint: disable=exec-used  # defines classify_error


class SetupError(Exception):
  """A failure before the test ran; `stage` is the result error_stage."""

  def __init__(self, stage, message):
    super().__init__(message)
    self.stage = stage


def _sql_snippet(sql, offset=None, line=None):
  """Formats a compact numbered SQL window around `offset` or 1-based `line`."""
  lines = (sql or "").splitlines()
  if not lines:
    return ""
  ln = None
  if isinstance(offset, int) and 0 <= offset <= len(sql):
    ln = sql.count("\n", 0, offset) + 1
  elif isinstance(line, int) and 1 <= line <= len(lines):
    ln = line
  if ln is not None:
    start, end = max(1, ln - 2), min(len(lines), ln + 2)
    body = "\n".join(
        f"{'>' if i == ln else ' '} {i:4d} | {lines[i - 1]}"
        for i in range(start, end + 1)
    )
  else:
    shown = [f"  {i:4d} | {text}" for i, text in enumerate(lines[:10], 1)]
    if len(lines) > 10:
      shown.append("  ...")
    body = "\n".join(shown)
  return _trim(body, MAX_SNIPPET_CHARS)


def _apply_error(err, sql, offset=None, line=None):
  """Wraps a DDL apply exception with a compact Offending SQL snippet."""
  snippet = _sql_snippet(sql, offset=offset, line=line)
  if not snippet:
    return err
  return RuntimeError(f"{err}{_OFFENDING_SQL_MARKER}{snippet}")


# --- Engines -----------------------------------------------------------------


def _split_tsql_batches(sql):
  """Splits T-SQL on GO lines outside comments, string literals, and []/""."""
  out = list(sql)
  i, n = 0, len(sql)
  while i < n:
    c, nxt = sql[i], sql[i + 1 : i + 2]
    if c == "-" and nxt == "-":
      end = sql.find("\n", i)
      end = n if end < 0 else end
    elif c == "/" and nxt == "*":
      end = sql.find("*/", i + 2)
      end = n if end < 0 else end + 2
    elif c in "'\"":
      end = i + 1
      while True:
        end = sql.find(c, end)
        if end < 0:
          end = n
          break
        if sql[end + 1 : end + 2] == c:
          end += 2
          continue
        end += 1
        break
    elif c == "[":
      end = i + 1
      while end < n:
        if sql[end] == "]":
          if sql[end + 1 : end + 2] == "]":
            end += 2
            continue
          end += 1
          break
        end += 1
      else:
        end = n
    else:
      i += 1
      continue
    for k in range(i, min(end, n)):
      if out[k] != "\n":
        out[k] = " "
    i = end
  masked = "".join(out)
  batches, pos = [], 0
  for m in _GO_SEPARATOR_RE.finditer(masked):
    chunk = sql[pos : m.start()].strip()
    if chunk:
      batches.append(chunk)
    pos = m.end()
  tail = sql[pos:].strip()
  if tail:
    batches.append(tail)
  return batches


def _random_password():
  """Generates a 24-character alphanumeric password meeting complexity rules."""
  alphabet = string.ascii_letters + string.digits
  # Leading letter for Oracle; upper + lower + digit for SQL Server policy.
  return (
      secrets.choice(string.ascii_uppercase)
      + secrets.choice(string.ascii_lowercase)
      + secrets.choice(string.digits)
      + "".join(secrets.choice(alphabet) for _ in range(21))
  )


class SqlServer:
  """Temporary partial-containment databases on SQL Server with per-case users."""

  def __init__(self, conn):
    self.c = conn
    self.passwords = {}
    import pymssql  # pylint: disable=g-import-not-at-top

    self.pymssql = pymssql

  def connect(self, database, user=None, password=None):
    return self.pymssql.connect(
        server=self.c["host"],
        port=str(self.c["port"]),
        user=user or self.c["user"],
        password=password or self.c["password"],
        database=database,
        autocommit=True,
        login_timeout=CONNECT_TIMEOUT_SECONDS,
        timeout=QUERY_TIMEOUT_SECONDS,
    )

  def create(self, db):
    """Creates a temporary SQL Server database and per-case contained user."""
    password = _random_password()
    with self.connect("master") as conn:
      conn.cursor().execute(f"CREATE DATABASE [{db}] CONTAINMENT = PARTIAL")
    with self.connect(db) as conn:
      cursor = conn.cursor()
      cursor.execute(f"CREATE USER [{db}] WITH PASSWORD = N'{password}'")
      cursor.execute(f"ALTER ROLE db_owner ADD MEMBER [{db}]")
    self.passwords[db] = password
    return {**self.c, "user": db, "password": password, "database": db}

  def apply(self, db, sql, schema=None):
    """Applies T-SQL batches to a temporary SQL Server database."""
    del schema  # SQL Server keeps the source schema names.
    user = db if db in self.passwords else None
    password = self.passwords.get(db)
    with self.connect(db, user=user, password=password) as conn:
      cursor = conn.cursor()
      for batch in _split_tsql_batches(sql):
        try:
          cursor.execute(batch)
          while cursor.nextset():
            pass
        except Exception as e:
          m = _LINE_NUM_RE.search(str(e))
          line = int(m.group(1)) if m else None
          raise _apply_error(e, batch, line=line) from e

  def drop(self, db):
    self.passwords.pop(db, None)
    with self.connect("master") as conn:
      cursor = conn.cursor()
      cursor.execute("SELECT 1 FROM sys.databases WHERE name = %s", (db,))
      if not cursor.fetchall():
        return
      cursor.execute(
          f"ALTER DATABASE [{db}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE"
      )
      cursor.execute(f"DROP DATABASE [{db}]")

  def leftovers(self, prefix):
    with self.connect("master") as conn:
      cursor = conn.cursor()
      cursor.execute(
          "SELECT name FROM sys.databases WHERE name LIKE %s",
          (prefix.replace("_", "[_]") + "%",),
      )
      return [row[0] for row in cursor.fetchall()]

  def check(self):
    """Verifies the SQL Server validation login has the required permissions."""
    with self.connect("master") as conn:
      cursor = conn.cursor()
      cursor.execute(
          "SELECT IS_SRVROLEMEMBER('sysadmin'),"
          " HAS_PERMS_BY_NAME(NULL, NULL, 'CREATE ANY DATABASE'),"
          " (SELECT CAST(value_in_use AS INT) FROM sys.configurations"
          " WHERE name = 'contained database authentication')"
      )
      is_sysadmin, can_create, contained_auth = cursor.fetchone()
    if is_sysadmin:
      return f"Validation login '{self.c['user']}' must not be a sysadmin."
    if not can_create:
      return (
          f"Validation login '{self.c['user']}' lacks CREATE ANY DATABASE; run"
          " db_container.py start --db sqlserver."
      )
    if contained_auth != 1:
      return (
          "SQL Server 'contained database authentication' is disabled; run"
          " db_container.py start --db sqlserver."
      )
    return None


class Oracle:
  """Temporary users (schemas) on Oracle, each with its own password."""

  REQUIRED_PRIVILEGES = (
      "CREATE SESSION",
      "CREATE TABLE",
      "CREATE PROCEDURE",
      "CREATE USER",
      "DROP USER",
  )

  def __init__(self, conn, privileges=()):
    self.c = conn
    self.privileges = privileges
    self.dsn = f"{conn['host']}:{conn['port']}/{conn['service_name']}"
    self.passwords = {}
    import oracledb  # pylint: disable=g-import-not-at-top

    self.oracledb = oracledb

  def connect(self, user=None, password=None):
    conn = self.oracledb.connect(
        user=user or self.c["user"],
        password=password or self.c["password"],
        dsn=self.dsn,
        tcp_connect_timeout=CONNECT_TIMEOUT_SECONDS,
    )
    conn.call_timeout = QUERY_TIMEOUT_SECONDS * 1000
    return conn

  def create(self, db):
    """Creates a temporary Oracle user (schema) and returns connection info."""
    user = db.upper()
    password = _random_password()
    with self.connect() as conn:
      cursor = conn.cursor()
      cursor.execute(
          f'CREATE USER {user} IDENTIFIED BY "{password}"'
          " DEFAULT TABLESPACE users QUOTA UNLIMITED ON users"
      )
      if self.privileges:
        cursor.execute(f"GRANT {', '.join(self.privileges)} TO {user}")
    self.passwords[user] = password
    return {**self.c, "user": user, "password": password}

  def apply(self, db, sql, schema=None):
    """Applies Oracle DDL/SQL statements to a temporary schema."""
    user = db.upper()
    raw_stmts = split_oracle(sql)
    mapped_stmts = split_oracle(
        map_schema(sql, schema, user)  # pylint: disable=undefined-variable
    )
    with self.connect(user, self.passwords[user]) as conn:
      cursor = conn.cursor()
      for idx, stmt in enumerate(mapped_stmts):
        try:
          cursor.execute(stmt)
        except Exception as e:
          raw = raw_stmts[idx] if idx < len(raw_stmts) else stmt
          err_obj = e.args[0] if e.args else None
          offset = getattr(err_obj, "offset", None)
          line = (
              stmt.count("\n", 0, offset) + 1
              if isinstance(offset, int) and 0 < offset <= len(stmt)
              else None
          )
          raise _apply_error(e, raw, line=line) from e
      conn.commit()

  def compile_errors(self, db):
    """Returns USER_ERRORS of a temporary schema.

    Oracle creates PL/SQL that does not compile without raising (the driver
    only warns), so a test later fails with an uninformative PLS-00905.

    Args:
      db: Temporary schema name.

    Returns:
      List of `"<TYPE> <NAME> line L, column C: ..."` error strings.
    """
    user = db.upper()
    with self.connect(user, self.passwords[user]) as conn:
      cursor = conn.cursor()
      cursor.execute(
          "SELECT type, name, line, position, text FROM user_errors"
          " WHERE attribute = 'ERROR' ORDER BY type, name, sequence"
      )
      return [
          f"{kind} {name} line {line}, column {position}: "
          + " ".join(str(text).split())
          for kind, name, line, position, text in cursor.fetchall()
      ]

  def routines(self, db):
    """{object_id:last_ddl_time: (user, name, object_type)} of user routines."""
    user = db.upper()
    with self.connect(user, self.passwords[user]) as conn:
      cursor = conn.cursor()
      cursor.execute(
          "SELECT object_id || ':' || TO_CHAR(last_ddl_time,"
          " 'YYYYMMDDHH24MISS'), object_name, object_type"
          " FROM user_objects"
          " WHERE object_type IN ('FUNCTION', 'PROCEDURE', 'PACKAGE',"
          " 'PACKAGE BODY', 'TRIGGER', 'TYPE BODY')"
      )
      return {row[0]: (user, row[1], row[2]) for row in cursor.fetchall()}

  def drop(self, db):
    """Drops a temporary Oracle user (schema), retrying active sessions."""
    user = db.upper()
    last = None
    for _ in range(DROP_ATTEMPTS):
      try:
        with self.connect() as conn:
          conn.cursor().execute(f"DROP USER {user} CASCADE")
        return
      except self.oracledb.DatabaseError as e:
        text = str(e)
        if "ORA-01918" in text:  # user does not exist
          return
        if "ORA-01940" not in text:  # not "currently connected"
          raise
        last = e
        time.sleep(1)
    raise last

  def leftovers(self, prefix):
    with self.connect() as conn:
      cursor = conn.cursor()
      cursor.execute(
          "SELECT username FROM all_users WHERE username LIKE :p ESCAPE '\\'",
          p=prefix.upper().replace("_", "\\_") + "%",
      )
      return [row[0] for row in cursor.fetchall()]

  def check(self):
    """Verifies the Oracle validation user has the required privileges."""
    with self.connect() as conn:
      cursor = conn.cursor()
      cursor.execute("SELECT role FROM session_roles")
      roles = {row[0] for row in cursor.fetchall()}
      cursor.execute("SELECT privilege FROM session_privs")
      privileges = {row[0] for row in cursor.fetchall()}
    if "DBA" in roles or "SYSDBA" in privileges:
      return f"Validation user '{self.c['user']}' must not have DBA rights."
    missing = [p for p in self.REQUIRED_PRIVILEGES if p not in privileges]
    if missing:
      return (
          f"Validation user '{self.c['user']}' lacks {', '.join(missing)}; run"
          " db_container.py start --db oracle."
      )
    return None


class Postgres:
  """Temporary databases on PostgreSQL, each owned by an isolated role."""

  def __init__(self, conn):
    self.c = conn
    self.passwords = {}
    import psycopg  # pylint: disable=g-import-not-at-top

    self.psycopg = psycopg

  def connect(self, dbname, user=None, password=None):
    return self.psycopg.connect(
        host=self.c["host"],
        port=str(self.c["port"]),
        user=user or self.c["user"],
        password=password or self.c["password"],
        dbname=dbname,
        autocommit=True,
        connect_timeout=CONNECT_TIMEOUT_SECONDS,
        options=f"-c statement_timeout={QUERY_TIMEOUT_SECONDS * 1000}",
    )

  def create(self, db):
    """Creates a temporary PostgreSQL database and isolated per-case role."""
    password = _random_password()
    with self.connect("postgres") as conn:
      cursor = conn.cursor()
      cursor.execute(
          f'CREATE ROLE "{db}" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE'
          f" PASSWORD '{password}'"
      )
      cursor.execute(f'GRANT "{db}" TO CURRENT_USER')
      cursor.execute(f'CREATE DATABASE "{db}" OWNER "{db}"')
      cursor.execute(f'REVOKE ALL ON DATABASE "{db}" FROM PUBLIC')
      cursor.execute(f'GRANT CONNECT ON DATABASE "{db}" TO "{db}"')
    self.passwords[db] = password
    return {**self.c, "user": db, "password": password, "database": db}

  def apply(self, db, sql, schema=None):
    """Applies PostgreSQL DDL/SQL to a temporary database."""
    del schema  # PostgreSQL keeps the converted schema names.
    user = db if db in self.passwords else None
    password = self.passwords.get(db)
    with self.connect(db, user=user, password=password) as conn:
      try:
        conn.cursor().execute(sql)
      except Exception as e:
        diag = getattr(e, "diag", None)
        pos = getattr(diag, "statement_position", None)
        offset = int(pos) - 1 if pos and str(pos).isdigit() else None
        raise _apply_error(e, sql, offset=offset) from e

  def drop(self, db):
    """Drops a temporary PostgreSQL database and its per-case role."""
    self.passwords.pop(db, None)
    with self.connect("postgres") as conn:
      cursor = conn.cursor()
      cursor.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
      cursor.execute(f'DROP ROLE IF EXISTS "{db}"')

  def routines(self, db):
    """{oid:xmin: (schema, name, prokind)} of the user routines of a database."""
    with self.connect(db) as conn:
      cursor = conn.cursor()
      cursor.execute(
          "SELECT p.oid::text || ':' || p.xmin::text, n.nspname, p.proname,"
          " p.prokind"
          " FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace"
          " WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')"
      )
      return {row[0]: tuple(row[1:]) for row in cursor.fetchall()}

  def leftovers(self, prefix):
    """Returns leftover temporary database or role names matching `prefix`."""
    pattern = prefix.replace("_", "\\_") + "%"
    with self.connect("postgres") as conn:
      cursor = conn.cursor()
      cursor.execute(
          "SELECT datname FROM pg_database WHERE datname LIKE %s"
          " UNION "
          "SELECT rolname FROM pg_roles WHERE rolname LIKE %s",
          (pattern, pattern),
      )
      return [row[0] for row in cursor.fetchall()]

  def check(self):
    """Verifies the PostgreSQL validation role has the required privileges."""
    with self.connect("postgres") as conn:
      cursor = conn.cursor()
      cursor.execute(
          "SELECT rolsuper, rolcreatedb, rolcreaterole"
          " FROM pg_roles WHERE rolname = current_user"
      )
      row = cursor.fetchone()
    if row and row[0]:
      return f"Validation role '{self.c['user']}' must not be a superuser."
    if not row or not row[1] or not row[2]:
      return (
          f"Validation role '{self.c['user']}' lacks CREATEDB/CREATEROLE; run"
          " db_container.py start --db postgres."
      )
    return None


# --- Child process: runs one test --------------------------------------------

# Runs in `python3 -I` with the job on stdin: {engine, connection,
# test_source, oracle_schema}. Prints its result after _CHILD_RESULT.
_CHILD_CODE = r"""
import io, json, re, sys, traceback, types, unittest
job = json.loads(sys.stdin.read())
c = job["connection"]
result = {"status": "FAILED", "error_stage": None, "error_message": None,
          "traceback": None}
conn = None
failed_autocommit = []
try:
  source = job["test_source"]
  if job["engine"] == "oracle":
    import oracledb
    conn = oracledb.connect(user=c["user"], password=c["password"],
                            dsn=f"{c['host']}:{c['port']}/{c['service_name']}",
                            tcp_connect_timeout=%(connect)d)
    conn.call_timeout = %(query)d * 1000
    source = map_python_schema(source, job.get("oracle_schema"), c["user"])
    mod_file = "test_source.py"
  elif job["engine"] == "postgres":
    import psycopg

    class _RecordingCursor(psycopg.Cursor):
      # Remembers the autocommit mode a failing statement ran with: the test
      # may restore or roll back the connection before its error gets here.
      def execute(self, *args, **kwargs):
        try:
          return super().execute(*args, **kwargs)
        except Exception as exc:
          failed_autocommit.append((exc, bool(self.connection.autocommit)))
          raise

      def executemany(self, *args, **kwargs):
        try:
          return super().executemany(*args, **kwargs)
        except Exception as exc:
          failed_autocommit.append((exc, bool(self.connection.autocommit)))
          raise

    conn = psycopg.connect(host=c["host"], port=str(c["port"]),
                           user=c["user"], password=c["password"],
                           dbname=c["database"], autocommit=False,
                           connect_timeout=%(connect)d,
                           options="-c statement_timeout=%(query_ms)d",
                           cursor_factory=_RecordingCursor)
    mod_file = "test_target.py"
  else:
    import pymssql
    conn = pymssql.connect(server=c["host"], port=str(c["port"]),
                           user=c["user"], password=c["password"],
                           database=c["database"], autocommit=False,
                           login_timeout=%(connect)d, timeout=%(query)d)
    mod_file = "test_source.py"
  module = types.ModuleType("unit_test")
  module.__file__ = mod_file
  exec(compile(source, mod_file, "exec"), module.__dict__)
  test_class = getattr(module, "TestCase", None)
  if not test_class:
    for value in list(vars(module).values()):
      if (isinstance(value, type) and value is not unittest.TestCase
          and (issubclass(value, unittest.TestCase)
               or hasattr(value, "run_test"))):
        test_class = value
        break
  if not test_class:
    raise ValueError("Could not find TestCase or a test class with run_test")
  test_class().run_test(conn)
  result["status"] = "PASSED"
except Exception as e:
  # Autocommit mode recorded for this failing statement (walking explicit
  # __cause__ chains); if the failure did not come from a cursor statement,
  # fall back to the connection's current mode.
  is_autocommit = None
  seen, cur_exc = set(), e
  while cur_exc is not None and id(cur_exc) not in seen:
    seen.add(id(cur_exc))
    for recorded_exc, mode in reversed(failed_autocommit):
      if recorded_exc is cur_exc:
        is_autocommit = mode
        break
    if is_autocommit is not None:
      break
    cur_exc = cur_exc.__cause__
  if is_autocommit is None:
    is_autocommit = getattr(conn, "autocommit", False) is True
  cut_procs = job.get("cut_procedures") or ()
  stage, context = classify_error(
      e, job.get("cut_routines"), cut_procs, autocommit=is_autocommit
  )
  message = str(e) or type(e).__name__
  if context and context.strip() not in message:
    message += "\nCONTEXT: " + context.strip()
  sqlstate = getattr(e, "sqlstate", None) or getattr(
      getattr(e, "diag", None), "sqlstate", None
  )
  if stage == "DRIVER_OR_SYNTAX" and not is_autocommit and sqlstate == "2D000":
    message += (
        "\nHINT: PostgreSQL PROCEDURE executed COMMIT/ROLLBACK inside an open"
        " transaction block (autocommit=False); commit setup changes with"
        " conn.commit() and set conn.autocommit = True before CALL."
    )
  result["error_stage"] = stage
  result["error_message"] = message
  result["traceback"] = traceback.format_exc()
finally:
  if conn is not None:
    try:
      conn.close()
    except Exception:
      pass
sys.stdout.flush()
sys.stdout.write("\n%(marker)s\n" + json.dumps(result) + "\n")
sys.stdout.flush()
"""


def _child_program():
  """The child's source: map_schema and classify_error plus _CHILD_CODE."""
  body = _CHILD_CODE % {
      "connect": CONNECT_TIMEOUT_SECONDS,
      "query": QUERY_TIMEOUT_SECONDS,
      "query_ms": QUERY_TIMEOUT_SECONDS * 1000,
      "marker": _CHILD_RESULT,
  }
  return "import re\n" + _MAP_SCHEMA_SOURCE + _CLASSIFY_SOURCE + body


def _failed(stage, message):
  """A FAILED case result (the test did not pass or did not run)."""
  return {
      "status": "FAILED",
      "error_stage": stage,
      "error_message": message,
      "traceback": None,
  }


def _run_child(
    engine,
    connection,
    test_source,
    oracle_schema,
    timeout,
    cut_routines=(),
    cut_procedures=(),
):
  """Runs one test in a child process; returns the child's result dict."""
  child_job = json.dumps({
      "engine": engine,
      "connection": connection,
      "test_source": test_source,
      "oracle_schema": oracle_schema,
      "cut_routines": list(cut_routines),
      "cut_procedures": list(cut_procedures),
  })
  try:
    proc = subprocess.run(
        [sys.executable, "-I", "-c", _child_program()],
        input=child_job,
        capture_output=True,
        text=True,
        timeout=timeout,
        env={"PATH": "/usr/local/bin:/usr/bin:/bin"},
        check=False,
    )
  except subprocess.TimeoutExpired:
    return _failed("DRIVER_OR_SYNTAX", f"Test timed out after {timeout}s")
  _, sep, tail = (proc.stdout or "").rpartition(f"\n{_CHILD_RESULT}\n")
  try:
    result = json.loads(tail.strip().splitlines()[0]) if sep else None
  except (ValueError, IndexError):
    result = None
  return result or _failed(
      "DRIVER_OR_SYNTAX",
      f"Test process exited with code {proc.returncode} without a result",
  )


# --- Modes -------------------------------------------------------------------


def _make_engine(job):
  if job["engine"] == "oracle":
    return Oracle(job["connection"], job.get("schema_privileges") or ())
  if job["engine"] == "postgres":
    return Postgres(job["connection"])
  return SqlServer(job["connection"])


def _routine_snapshot(engine, db):
  """The engine's routines(db) (PostgreSQL and Oracle), or None if unavailable."""
  if not hasattr(engine, "routines"):
    return None
  try:
    return engine.routines(db)
  except Exception:  # pylint: disable=broad-exception-caught
    return None


def _cut_routines(before, after, prokind=None):
  """Names (schema.name and name, lower case) of new or replaced routines."""
  if before is None or after is None:
    return []
  names = set()
  for key, val in after.items():
    if key not in before:
      if prokind is not None and (len(val) < 3 or val[2] != prokind):
        continue
      schema, name = val[0], val[1]
      names.update((f"{schema}.{name}".lower(), name.lower()))
  return sorted(names)


def _setup(stage, what, fn, *args):
  """Returns fn(*args); raises SetupError(stage, "<what>: <error>") instead."""
  try:
    return fn(*args)
  except Exception as e:  # pylint: disable=broad-exception-caught
    raise SetupError(stage, f"{what}: {e}") from e


def _temp_prefix(job):
  """Returns the prefix of a job's temporary database names.

  Short on Oracle: code may store the user in e.g. a `VARCHAR2(10)`.

  Args:
    job: Test job payload dict with `engine` and `call_id`.

  Returns:
    Temporary database name prefix string.
  """
  if job["engine"] == "oracle":
    return f"t{job['call_id']}_"
  return f"tmp_{job['call_id']}_"


def _compile_errors(engine, db):
  """The engine's compile_errors(db) (Oracle), or [] if unavailable."""
  if not hasattr(engine, "compile_errors"):
    return []
  try:
    return list(engine.compile_errors(db))
  except Exception:  # pylint: disable=broad-exception-caught
    return []


def _run_case(engine, job, case):
  """Runs one case end to end; always drops its temporary database.

  On Oracle, code that compiles with errors fails the case at the
  CODE_UNDER_TEST stage with its USER_ERRORS lines; the compile errors of
  dependencies are added to the message of any failed case.

  Args:
    engine: Database engine helper (`SqlServer`, `Oracle`, or `Postgres`).
    job: Test job payload dict.
    case: Single test case dict.

  Returns:
    Result dictionary for the executed test case.
  """
  run = job["run"]
  schema = run.get("oracle_schema")
  db = f"{_temp_prefix(job)}{case['n']}"
  start = time.time()
  result = {
      "n": case["n"],
      "database": db.upper() if job["engine"] == "oracle" else db,
  }
  dep_errors = []
  # Compile errors of skipped optional dependencies (Oracle).
  ignored_errors = []
  try:
    what = f"Failed to create temporary database {db}"
    connection = _setup("ENVIRONMENT", what, engine.create, db)
    for dep in run.get("dependencies", []):
      what = f"Failed to apply dependency {dep['path']}"
      if dep.get("optional"):
        # Maybe not a real dependency (found by scanning code for calls): one
        # that fails to apply, or compiles with errors, is skipped.
        known_errors = _compile_errors(engine, db)
        try:
          engine.apply(db, dep["sql"], schema)
          applied = True
        except Exception:  # pylint: disable=broad-exception-caught
          applied = False
        bad = [e for e in _compile_errors(engine, db) if e not in known_errors]
        if bad or not applied:
          result.setdefault("skipped_dependencies", []).append(dep["path"])
          ignored_errors += bad
        continue
      _setup("DEPENDENCY", what, engine.apply, db, dep["sql"], schema)
    before_cut = _compile_errors(engine, db)
    dep_errors = [e for e in before_cut if e not in ignored_errors]
    before = _routine_snapshot(engine, db)
    what = "Failed to apply code under test"
    _setup("CODE_UNDER_TEST", what, engine.apply, db, run["cut"], schema)
    cut_errors = [e for e in _compile_errors(engine, db) if e not in before_cut]
    if cut_errors:
      raise SetupError(
          "CODE_UNDER_TEST",
          "\n".join(["Code under test compiled with errors:"] + cut_errors),
      )
    after = _routine_snapshot(engine, db)
    cut_routines = _cut_routines(before, after)
    cut_procedures = (
        _cut_routines(before, after, prokind="p")
        if job["engine"] == "postgres"
        else []
    )
    extra = {"cut_procedures": cut_procedures} if cut_procedures else {}
    result.update(
        _run_child(
            job["engine"],
            connection,
            case["test_source"],
            schema,
            run.get("case_timeout", 120),
            cut_routines,
            **extra,
        )
    )
  except SetupError as e:
    result.update(_failed(e.stage, str(e)))
  finally:
    try:
      engine.drop(db)
    except Exception as e:  # pylint: disable=broad-exception-caught
      result["drop_error"] = _trim(str(e), MAX_MESSAGE_CHARS)
  if result.get("status") == "FAILED":
    # Skipped ones are left in the schema (invalid): e.g. a PLS-00905 cause.
    skipped = "Dependencies compiled with errors (skipped best-effort, maybe"
    skipped += " not needed):"
    for title, errors in (
        ("Dependencies compiled with errors:", dep_errors),
        (skipped, ignored_errors),
    ):
      if errors:
        result["error_message"] = "\n".join(
            [result.get("error_message") or "", title, *errors]
        )
  for key, limit in (
      ("error_message", MAX_MESSAGE_CHARS),
      ("traceback", MAX_TRACEBACK_CHARS),
  ):
    if result.get(key) is not None:
      result[key] = _trim(result[key], limit)
  result["duration_ms"] = int((time.time() - start) * 1000)
  return result


def _mode_run(job):
  engine = _make_engine(job)
  cases = job["run"]["cases"]
  parallel = max(1, int(job["run"].get("parallel", 4)))
  with concurrent.futures.ThreadPoolExecutor(max_workers=parallel) as pool:
    results = list(pool.map(lambda c: _run_case(engine, job, c), cases))
  return {"status": "OK", "cases": results}


def _mode_cleanup(job):
  engine = _make_engine(job)
  prefix = _temp_prefix(job)
  dropped, errors = [], {}
  for name in engine.leftovers(prefix):
    try:
      engine.drop(name)
      dropped.append(name)
    except Exception as e:  # pylint: disable=broad-exception-caught
      errors[name] = str(e)
  return {
      "status": "ERROR" if errors else "OK",
      "dropped": dropped,
      **({"errors": errors} if errors else {}),
  }


def _mode_check(job):
  problem = _make_engine(job).check()
  return {
      "status": "FAILED" if problem else "OK",
      "message": problem or "Connected as the non-admin login.",
  }


def main(job):
  """Runs the job and prints its result between markers."""
  try:
    mode = job.get("mode", "run")
    result = {"run": _mode_run, "cleanup": _mode_cleanup, "check": _mode_check}[
        mode
    ](job)
  except Exception as e:  # pylint: disable=broad-exception-caught
    result = {
        "status": "ERROR",
        "message": _trim(f"{type(e).__name__}: {e}", MAX_MESSAGE_CHARS),
    }
  sys.stdout.write(f"{_RESULT_START}\n{json.dumps(result)}\n{_RESULT_END}\n")
  sys.stdout.flush()
