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

"""Controls the local database containers (podman or docker).

Agents run this script instead of raw `podman`/`docker` commands, so users do
not need to allowlist the container engine (which would allow arbitrary command
execution) in their CLI.

Usage:
  db_container.py check [--workspace_dir DIR] [--engine podman|docker]
  db_container.py start --db DB [--workspace_dir DIR] [--with_test_runner]
  [--rebuild]
  db_container.py stop  --db DB|all [--workspace_dir DIR]

Actions (each prints exactly one JSON line to stdout):
  check  Detect the container engine, check that it can run containers (e.g.
         the Podman VM is started), and store it in dms-conversion.yaml under
         `test_containers.container_engine`.
  start  Generate the database password if db_temp_password.txt does not exist,
         make sure the image exists (build or pull), (re)start the container,
         wait until it is ready, and run the database-specific post-start
         setup. For the networks it sets up (PostgreSQL on 127.0.0.1 only;
         source databases on an internal test network only), see the test
         runner section below.
  stop   Stop the container(s).

Supported databases are described by `DbSpec` entries in `DB_SPECS`. Add a new
spec to support another database. The password (in db_temp_password.txt next to
dms-conversion.yaml, shared by all containers) is passed to the container engine
through the environment, never on the command line, and is never printed.

Every container gets a non-admin login (`test_containers.<db>.validator_user` in
the config,
default `dms_validator`, with the same password) that the skill's scripts use
for anything that runs workspace code. Requirement for that login: it must be
able to create and drop databases, and have full access to the databases it
creates (create/alter/drop any object, insert/update/delete data, run code):
  postgres   CREATEDB, CREATEROLE; creates per-case databases and roles.
  sqlserver  CREATE ANY DATABASE; creates partial-containment databases with
             per-case contained users.
  oracle     A "database" is a schema (user) in FREEPDB1: the login may
             CREATE/DROP USER and grants the new user the object privileges it
             holds WITH ADMIN OPTION; tests then connect as that user, which
             has full access to its own schema.
"""

import argparse
import dataclasses
import json
import os
import platform
import secrets
import string
import subprocess
import sys
import time
from typing import Any, Callable

from config_manager import ConfigManager
from config_manager import conversion_config
from config_manager import postgres_version
from config_manager import test_container_config

SUPPORTED_ENGINES = ("podman", "docker")
COMMAND_TIMEOUT_SECONDS = 120
IMAGE_TIMEOUT_SECONDS = 1800
PASSWORD_LENGTH = 10


@dataclasses.dataclass(frozen=True)
class DbSpec:
  """Describes how to run and check one database container.

  Attributes:
    key: Database name used on the command line and as the dms-conversion.yaml
      section holding `port` (and other per-database settings).
    container_name: Name of the container.
    image: Image reference. For locally built images, the bare name passed to
      `<engine> build -t`.
    build_context: Directory under `assets/` to build the image from, or None to
      pull `image` from its registry.
    container_port: Port the database listens on inside the container.
    default_port: Host port used when the config has no
      `test_containers.<key>.port`.
    password_env: Environment variable through which the image receives the
      admin password.
    env: Additional (non-secret) environment variables.
    run_args: Additional `<engine> run` arguments (e.g. `--platform`).
    command: Command and arguments appended after the image.
    ready_cmd: Command run with `<engine> exec` that succeeds once the database
      is ready, or None.
    ready_log_marker: Text in the container logs that signals readiness, or
      None. At least one of `ready_cmd` / `ready_log_marker` must be set.
    ready_timeout: Seconds to wait for readiness.
    post_start: Optional hook `(engine, spec, config, password) -> None` run
      after the container is ready; raises on failure.
  """

  key: str
  container_name: str
  image: str
  build_context: str | None
  container_port: int
  default_port: int
  password_env: str
  env: dict[str, str] = dataclasses.field(default_factory=dict)
  run_args: tuple[str, ...] = ()
  command: tuple[str, ...] = ()
  ready_cmd: tuple[str, ...] | None = None
  ready_log_marker: str | None = None
  ready_timeout: int = 90
  post_start: Callable[..., None] | None = None


# --- Engine & process helpers ------------------------------------------------


def _emit(payload: dict[str, Any]) -> None:
  print(json.dumps(payload))


def _run(
    cmd: list[str],
    env: dict[str, str] | None = None,
    timeout: int = COMMAND_TIMEOUT_SECONDS,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
  """Runs a command without a shell and captures its output."""
  return subprocess.run(
      cmd,
      capture_output=True,
      text=True,
      check=False,
      env=env,
      timeout=timeout,
      input=input_text,
  )


def _tail(text: str, lines: int = 20) -> str:
  return "\n".join((text or "").strip().splitlines()[-lines:])


def _engine_version(engine: str) -> str | None:
  try:
    proc = _run([engine, "--version"], timeout=30)
  except (OSError, subprocess.TimeoutExpired):  # OSError: not installed
    return None
  if proc.returncode != 0:
    return None
  return proc.stdout.strip()


def _engine_unreachable(engine: str) -> str | None:
  """Returns why the engine cannot run containers, or None if it can.

  `--version` only needs the client, so a stopped Podman VM or Docker daemon
  passes it; `info` needs the engine itself.

  Args:
    engine: Container engine name (`podman` or `docker`).

  Returns:
    An error message if the engine is unreachable, or None if it is ready.
  """
  try:
    proc = _run([engine, "info"], timeout=60)
    if proc.returncode == 0:
      return None
    detail = _tail(proc.stderr or proc.stdout, 3)
  except subprocess.TimeoutExpired:
    detail = f"`{engine} info` did not answer within 60s."
  if engine == "podman":
    hint = (
        "On macOS and Windows, start the Podman VM with `podman machine"
        " start` (run `podman machine init` first if `podman machine list`"
        " shows none)."
    )
  else:
    hint = "Start Docker Desktop or the Docker daemon."
  return f"{engine} is installed but cannot run containers. {hint}\n{detail}"


def _amd64_emulation_problem(engine: str, spec: DbSpec) -> str | None:
  """Returns why an amd64-only image will crash on this host, or None.

  On Apple Silicon, amd64 images run in the engine's Linux VM, under QEMU
  unless Rosetta is enabled. The SQL Server image segfaults under QEMU.
  Only Podman exposes the setting; Docker failures get the hint after the
  container exits (see `_AMD64_HINT`).

  Args:
    engine: Container engine name (`podman` or `docker`).
    spec: Database container specification.

  Returns:
    An error message if QEMU emulation would crash the image, or None.
  """
  if (
      "linux/amd64" not in spec.run_args
      or platform.system() != "Darwin"
      or platform.machine() != "arm64"
      or engine != "podman"
  ):
    return None
  proc = _run(["podman", "machine", "inspect", "--format", "{{.Rosetta}}"])
  if proc.returncode != 0 or proc.stdout.strip().lower() != "false":
    return None
  return (
      f"The {spec.image} image is amd64 only, and the Podman VM runs amd64"
      f" images under QEMU, where it crashes. {_AMD64_HINT}"
  )


_AMD64_HINT = (
    "On Apple Silicon, amd64 images need Rosetta. Install it with"
    " `softwareupdate --install-rosetta --agree-to-license`. Podman: Rosetta"
    " is set only when the VM is created (`rosetta = true` under `[machine]`"
    " in containers.conf, the default), so recreate the VM: `podman machine"
    " rm`, `podman machine init`, `podman machine start` (this deletes its"
    " images and volumes), and check that `podman machine inspect --format"
    " '{{.Rosetta}}'` prints true. Docker Desktop: enable 'Use Rosetta for"
    " x86_64/amd64 emulation on Apple Silicon' in Settings > General."
)


def _resolve_engine(
    cm: ConfigManager, config: dict[str, Any], override: str | None
) -> tuple[str | None, str | None]:
  """Returns (engine, version), preferring --engine, then the config value."""
  containers = config.get("test_containers")
  configured = (
      containers.get("container_engine")
      if isinstance(containers, dict)
      else None
  )
  candidates = dict.fromkeys(
      e
      for e in (override, configured, *SUPPORTED_ENGINES)
      if e in SUPPORTED_ENGINES
  )
  for engine in candidates:
    version = _engine_version(engine)
    if version:
      if engine != configured:
        cm.update_config_field("test_containers", "container_engine", engine)
      return engine, version
  return None, None


def _assets_dir() -> str:
  skill_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
  return os.path.join(skill_dir, "assets")


def _local_image_ref(engine: str, image: str) -> str:
  # podman stores locally built images under the `localhost/` registry.
  name = image if ":" in image else f"{image}:latest"
  return f"localhost/{name}" if engine == "podman" else name


def _ensure_image(
    engine: str,
    image: str,
    build_context: str | None,
    rebuild: bool,
    pull_args: list[str] | tuple[str, ...] = (),
    build_args: dict[str, str] | None = None,
) -> tuple[str, str | None]:
  """Builds (from assets/<build_context>) or pulls `image` if it is missing.

  A locally built image is also rebuilt with `rebuild`; a pulled image (no
  `build_context`) never is.

  Args:
    engine: Container engine name (`podman` or `docker`).
    image: Image name or registry reference.
    build_context: Subdirectory under `assets/` to build from, or None to pull.
    rebuild: Whether to force rebuilding a locally built image.
    pull_args: Extra arguments passed to `<engine> pull`.
    build_args: Optional `--build-arg` key-value pairs for `<engine> build`.

  Returns:
    A `(image_ref, error)` tuple where `error` is None on success.
  """
  if build_context is None:
    ref, what, rebuild = image, "Pulling", False
    cmd = [engine, "pull", *pull_args, ref]
  else:
    ref, what = _local_image_ref(engine, image), "Building"
    context = os.path.join(_assets_dir(), build_context)
    extra = []
    for k, v in (build_args or {}).items():
      extra.extend(("--build-arg", f"{k}={v}"))
    cmd = [engine, "build", *extra, "-t", image, context]
  if not rebuild and _run([engine, "image", "inspect", ref]).returncode == 0:
    return ref, None
  print(
      f"{what} the {ref} image; this can take a few minutes...",
      file=sys.stderr,
      flush=True,
  )
  try:
    proc = _run(cmd, timeout=IMAGE_TIMEOUT_SECONDS)
  except subprocess.TimeoutExpired:
    return ref, f"{what} {ref} timed out after {IMAGE_TIMEOUT_SECONDS}s"
  if proc.returncode != 0:
    return ref, f"{what} {ref} failed:\n{_tail(proc.stderr or proc.stdout)}"
  return ref, None


def _platform_args(spec: DbSpec) -> list[str]:
  args = list(spec.run_args)
  if "--platform" in args:
    i = args.index("--platform")
    return args[i : i + 2]
  return []


# --- Password ----------------------------------------------------------------


def _generate_password() -> str:
  """Generates an alphanumeric password with lower, upper and digit chars.

  The mix satisfies the SQL Server SA password policy (3 of 4 character
  classes); alphanumeric only, so it never needs quoting.

  Returns:
    A newly generated alphanumeric password string.
  """
  classes = (string.ascii_lowercase, string.ascii_uppercase, string.digits)
  chars = [secrets.choice(c) for c in classes]
  alphabet = string.ascii_letters + string.digits
  chars += [secrets.choice(alphabet) for _ in range(PASSWORD_LENGTH - 3)]
  secrets.SystemRandom().shuffle(chars)
  return "".join(chars)


def _ensure_password(cm: ConfigManager) -> tuple[str, bool]:
  """Returns `(password, generated)`, generating and saving one if missing.

  The password lives in db_temp_password.txt (not in dms-conversion.yaml).

  Args:
    cm: ConfigManager for the workspace.

  Returns:
    A `(password, generated)` tuple.
  """
  password = cm.read_db_password()
  if password:
    return password, False
  password = _generate_password()
  cm.write_db_password(password)
  return password, True


# --- Readiness ---------------------------------------------------------------


def _wait_until_ready(engine: str, spec: DbSpec) -> str | None:
  """Polls the readiness command/log marker. Returns an error or None."""
  deadline = time.monotonic() + spec.ready_timeout
  while time.monotonic() < deadline:
    state = _run([
        engine,
        "inspect",
        "--format",
        "{{.State.Running}}",
        spec.container_name,
    ])
    if state.stdout.strip().lower() != "true":
      return "Container exited before becoming ready."
    ready = True
    if spec.ready_cmd:
      proc = _run([engine, "exec", spec.container_name, *spec.ready_cmd])
      ready = proc.returncode == 0
    if ready and spec.ready_log_marker:
      logs = _run([engine, "logs", spec.container_name])
      ready = spec.ready_log_marker in (logs.stdout + logs.stderr)
    if ready:
      return None
    time.sleep(2)
  return f"{spec.key} was not ready within {spec.ready_timeout}s."


# --- Post-start setup (validation logins) ------------------------------------

VALIDATOR_USER = "dms_validator"
# Extensions pre-created in template1 so every temp DB created by the
# non-superuser validation role inherits them (creating them requires
# superuser).
POSTGRES_TEMPLATE_EXTENSIONS = ("postgis", "plpgsql_check", "pgtt")
# Pluggable database of the Oracle Free image; the validator lives there.
ORACLE_SERVICE_NAME = "FREEPDB1"
# System privileges the Oracle validator holds WITH ADMIN OPTION, so it can
# grant them to the throwaway test schemas it creates (test runner harness).
ORACLE_SCHEMA_PRIVILEGES = (
    "CREATE SESSION",
    "CREATE TABLE",
    "CREATE VIEW",
    "CREATE MATERIALIZED VIEW",
    "CREATE PROCEDURE",
    "CREATE SEQUENCE",
    "CREATE TRIGGER",
    "CREATE TYPE",
    "CREATE SYNONYM",
)
SQLCMD_PATHS = ("/opt/mssql-tools18/bin/sqlcmd", "/opt/mssql-tools/bin/sqlcmd")
SQLSERVER_LOGIN_ATTEMPTS = 10


def _sql_literal(value: str) -> str:
  return "'" + value.replace("'", "''") + "'"


def validator_user(config: dict[str, Any], key: str) -> str:
  """Returns the non-admin login name for database `key`."""
  return (
      test_container_config(config, key).get("validator_user") or VALIDATOR_USER
  )


def _simple_identifier(name: str, setting: str) -> str:
  """Rejects names that would need quoting in SQL Server/Oracle.

  Args:
    name: The login or service name to check.
    setting: The dms-conversion.yaml setting it came from, for the error
      message.

  Returns:
    The validated `name` unchanged.

  Raises:
    ValueError: If `name` is not a simple ASCII identifier.
  """
  if not (name[:1].isalpha() and name.replace("_", "").isalnum()):
    raise ValueError(f"Unsupported {setting} name: {name!r}")
  return name


def _oracle_service(config: dict[str, Any]) -> str:
  return (
      test_container_config(config, "oracle").get("service_name")
      or ORACLE_SERVICE_NAME
  )


def _exec_stdin(
    engine: str,
    spec: DbSpec,
    argv: list[str],
    sql: str,
    exec_opts: tuple[str, ...] = (),
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
  """Runs `argv` in the container with `sql` on stdin (never on argv)."""
  return _run(
      [engine, "exec", "-i", *exec_opts, spec.container_name, *argv],
      env=env,
      input_text=sql,
  )


def _postgres_post_start(
    engine: str, spec: DbSpec, config: dict[str, Any], password: str
) -> None:
  """Syncs the superuser password and provisions the validation role.

  The `pgdata` volume keeps the superuser password from the first start, which
  can differ from a newly generated `db_password`. The password is therefore
  (re)set over the container-local socket (trusted by the official image), with
  the SQL passed on stdin so it never appears on a command line.

  Args:
    engine: Container engine name (`podman` or `docker`).
    spec: Database container specification.
    config: Loaded workspace configuration.
    password: Shared database password.

  Raises:
    RuntimeError: If `psql` setup fails in either `postgres` or `template1`.
  """
  admin_user = "postgres"  # the official image's superuser
  validator = validator_user(config, spec.key)
  ident = lambda name: '"' + name.replace('"', '""') + '"'

  role_sql = (
      f"ALTER ROLE {ident(admin_user)} PASSWORD {_sql_literal(password)};\n"
      "DO $$BEGIN\n"
      "  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname ="
      f" {_sql_literal(validator)}) THEN\n"
      f"    CREATE ROLE {ident(validator)};\n"
      "  END IF;\n"
      "END$$;\n"
      f"ALTER ROLE {ident(validator)} LOGIN INHERIT CREATEDB NOSUPERUSER"
      " CREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD"
      f" {_sql_literal(password)};\n"
      "REVOKE CONNECT ON DATABASE template1 FROM PUBLIC;\n"
      f"GRANT CONNECT ON DATABASE template1 TO {ident(validator)};\n"
      "REVOKE CONNECT ON DATABASE postgres FROM PUBLIC;\n"
      f"GRANT CONNECT ON DATABASE postgres TO {ident(validator)};\n"
  )
  template_sql = "".join(
      f"CREATE EXTENSION IF NOT EXISTS {ident(ext)};\n"
      for ext in POSTGRES_TEMPLATE_EXTENSIONS
  ) + (
      # pgtt keeps its global temporary table registry in pgtt_schema.
      f"GRANT USAGE, CREATE ON SCHEMA pgtt_schema TO {ident(validator)},"
      " PUBLIC;\n"
      "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA"
      f" pgtt_schema TO {ident(validator)}, PUBLIC;\n"
  )
  for dbname, sql in (("postgres", role_sql), ("template1", template_sql)):
    proc = _exec_stdin(
        engine,
        spec,
        ["psql", "-U", admin_user, "-d", dbname, "-v", "ON_ERROR_STOP=1", "-q"],
        sql,
    )
    if proc.returncode != 0:
      raise RuntimeError(
          f"PostgreSQL setup failed in {dbname}: {_tail(proc.stderr)}"
      )


def _sqlserver_post_start(
    engine: str, spec: DbSpec, config: dict[str, Any], password: str
) -> None:
  """Creates the validation login (not sysadmin; may create databases).

  Runs `sqlcmd` inside the container as `sa`. The password reaches sqlcmd via
  the SQLCMDPASSWORD environment variable and the SQL via stdin, so neither
  appears on a command line. A database created by the login is owned by it,
  so it has full control there and can drop it again.

  Args:
    engine: Container engine name (`podman` or `docker`).
    spec: Database container specification.
    config: Loaded workspace configuration.
    password: Shared database password.

  Raises:
    RuntimeError: If `sqlcmd` is missing or setup fails after retries.
  """
  validator = _simple_identifier(
      validator_user(config, spec.key),
      f"test_containers.{spec.key}.validator_user",
  )
  login_options = (
      f"WITH PASSWORD = N{_sql_literal(password)}, CHECK_POLICY = OFF;\n"
  )
  sql = (
      "SET NOCOUNT ON;\n"
      "EXEC sp_configure 'contained database authentication', 1;\n"
      "RECONFIGURE;\n"
      f"IF SUSER_ID(N'{validator}') IS NULL\n"
      f"  CREATE LOGIN [{validator}] {login_options}"
      "ELSE\n"
      f"  ALTER LOGIN [{validator}] {login_options}"
      f"GRANT CREATE ANY DATABASE TO [{validator}];\n"
      "GO\n"
  )
  env = dict(os.environ, SQLCMDPASSWORD=password)
  sqlcmd = next(
      (
          path
          for path in SQLCMD_PATHS
          if _run(
              [engine, "exec", spec.container_name, "test", "-x", path]
          ).returncode
          == 0
      ),
      None,
  )
  if not sqlcmd:
    raise RuntimeError("sqlcmd not found in the container")
  error = ""
  # The log marker can precede the moment `sa` logins succeed: retry.
  for _ in range(SQLSERVER_LOGIN_ATTEMPTS):
    proc = _exec_stdin(
        engine,
        spec,
        [sqlcmd, "-S", "localhost", "-U", "sa", "-C", "-b"],
        sql,
        exec_opts=("-e", "SQLCMDPASSWORD"),
        env=env,
    )
    if proc.returncode == 0:
      return
    error = _tail(proc.stderr + proc.stdout)
    time.sleep(3)
  raise RuntimeError(f"SQL Server setup failed: {error}")


def _oracle_post_start(
    engine: str, spec: DbSpec, config: dict[str, Any], password: str
) -> None:
  """Creates the validation user in the pluggable database (no DBA role).

  Runs `sqlplus / as sysdba` inside the container (OS authentication, no
  password needed), with the SQL on stdin. Besides creating objects in its own
  schema, the user may create and drop users and grant them the same object
  privileges, so tests can use a throwaway schema each.

  Args:
    engine: Container engine name (`podman` or `docker`).
    spec: Database container specification.
    config: Loaded workspace configuration.
    password: Shared database password.

  Raises:
    RuntimeError: If `sqlplus` setup exits with a non-zero status.
  """
  validator = _simple_identifier(
      validator_user(config, spec.key),
      f"test_containers.{spec.key}.validator_user",
  ).upper()
  service = _simple_identifier(
      _oracle_service(config), f"test_containers.{spec.key}.service_name"
  )
  # The password is alphanumeric (see _generate_password).
  identified_by = f'IDENTIFIED BY "{password}"'
  create_user = (
      f"CREATE USER {validator} {identified_by}"
      " DEFAULT TABLESPACE users QUOTA UNLIMITED ON users"
  )
  alter_user = f"ALTER USER {validator} {identified_by} ACCOUNT UNLOCK"
  privileges = ", ".join(ORACLE_SCHEMA_PRIVILEGES)
  sql = (
      "WHENEVER SQLERROR EXIT FAILURE\n"
      f"ALTER SESSION SET CONTAINER = {service};\n"
      "DECLARE\n"
      "  n NUMBER;\n"
      "BEGIN\n"
      "  SELECT COUNT(*) INTO n FROM dba_users WHERE username ="
      f" {_sql_literal(validator)};\n"
      "  IF n = 0 THEN\n"
      f"    EXECUTE IMMEDIATE {_sql_literal(create_user)};\n"
      "  ELSE\n"
      f"    EXECUTE IMMEDIATE {_sql_literal(alter_user)};\n"
      "  END IF;\n"
      "END;\n"
      "/\n"
      f"GRANT {privileges} TO {validator} WITH ADMIN OPTION;\n"
      f"GRANT CREATE USER, DROP USER TO {validator};\n"
      "EXIT\n"
  )
  proc = _exec_stdin(engine, spec, ["sqlplus", "-s", "-L", "/ as sysdba"], sql)
  if proc.returncode != 0:
    raise RuntimeError(
        f"Oracle setup failed: {_tail(proc.stdout + proc.stderr)}"
    )


# --- Database specs ----------------------------------------------------------

DB_SPECS: dict[str, DbSpec] = {
    spec.key: spec
    for spec in (
        DbSpec(
            key="postgres",
            container_name="postgres-dev",
            image="dms-postgres-rcc",
            build_context=".",
            container_port=5432,
            default_port=5433,
            password_env="POSTGRES_PASSWORD",
            env={"POSTGRES_DB": "postgres", "POSTGRES_USER": "postgres"},
            run_args=("-v", "pgdata:/var/lib/postgresql"),
            command=("postgres", "-c", "session_preload_libraries=pgtt"),
            # TCP inside the container only answers after initialization
            # (the init-time server listens on the Unix socket only).
            ready_cmd=("pg_isready", "-h", "127.0.0.1", "-U", "postgres"),
            ready_timeout=90,
            post_start=_postgres_post_start,
        ),
        # Source-database containers, started when `conversion.generate_tests`
        # is true (the bootstrapper starts the one matching
        # `workspace.source_database`).
        DbSpec(
            key="sqlserver",
            container_name="sqlserver-dev",
            image="mcr.microsoft.com/mssql/server:2022-latest",
            build_context=None,
            container_port=1433,
            default_port=1433,
            password_env="MSSQL_SA_PASSWORD",
            env={"ACCEPT_EULA": "Y"},
            run_args=("--platform", "linux/amd64"),
            # The image defines no HEALTHCHECK.
            ready_log_marker="SQL Server is now ready for client connections",
            ready_timeout=180,
            post_start=_sqlserver_post_start,
        ),
        DbSpec(
            key="oracle",
            container_name="oracle-dev",
            image="container-registry.oracle.com/database/free:latest",
            build_context=None,
            container_port=1521,
            default_port=1521,
            password_env="ORACLE_PWD",
            ready_log_marker="DATABASE IS READY TO USE!",
            ready_timeout=600,
            post_start=_oracle_post_start,
        ),
    )
}


# --- Test runner (generated unit tests) --------------------------------------
#
# Generated tests are untrusted code, so they never run on the host: each
# unit_test call runs them in a throwaway `dms-test-runner` container (image:
# Python + drivers, built from assets/test_runner). The runner is attached only
# to the internal test network of the engine its job targets (no route to the
# internet or the host), which that database container joins, and reaches it by
# container name. Each engine family has its own network: all containers share
# one password and the `dms_validator` login name, so a test for one engine must
# not be able to reach another engine's database. The harness code, DDLs, tests
# and credentials go in on stdin as one JSON job.
#
# Networks of `action_start` (which also builds the runner image and creates
# missing networks): a source database (sqlserver, oracle) joins only its
# internal test network and is not published on the host. PostgreSQL is
# published on 127.0.0.1 only (for host pg_syntax_test / pg_exec); when
# pg_test_runner_enabled, it also joins its internal test network, alongside
# HOST_BRIDGE_NETWORK.

TEST_RUNNER_IMAGE = "dms-test-runner"
TEST_RUNNER_BUILD_CONTEXT = "test_runner"
TEST_RUNNER_HARNESS = "test_harness.py"
# Shared SQL lexer the harness imports (sent with it; the image has no skill
# code).
TEST_RUNNER_LEXER = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "sql_lex.py"
)
# Non-internal bridge network used alongside an internal test network when a
# database container must be reachable from the host (127.0.0.1 port forward)
# AND from throwaway test runner containers (rootless podman's default pasta
# network cannot be combined with a bridge network).
HOST_BRIDGE_NETWORK = "dms-host-bridge"
# Internal test network per database whose container joins it when it starts
# (and that the runner joins for jobs on that engine). A workspace has a single
# source database, so SQL Server and Oracle share the source network; PostgreSQL
# has its own internal network so source and target tests cannot reach each
# other's database.
TEST_NETWORKS = {
    "sqlserver": "dms-tests-source",
    "oracle": "dms-tests-source",
    "postgres": "dms-tests-pg",
}
SOURCE_TEST_DBS = ("sqlserver", "oracle")
TEST_RUNNER_LIMITS = (
    "--memory",
    "512m",
    "--cpus",
    "1",
    "--pids-limit",
    "128",
)
# Reads the job (JSON) from stdin, registers the shared SQL lexer as the
# `sql_lex` module, and runs the harness the job contains.
_TEST_RUNNER_BOOTSTRAP = (
    "import json, sys, types; job = json.load(sys.stdin);"
    " lex = types.ModuleType('sql_lex');"
    " exec(compile(job.pop('sql_lex'), 'sql_lex.py', 'exec'), lex.__dict__);"
    " sys.modules['sql_lex'] = lex; g = {'__name__': 'test_harness'};"
    " exec(compile(job.pop('harness'), 'test_harness.py', 'exec'), g);"
    " g['main'](job)"
)


def pg_test_runner_enabled(
    config: dict[str, Any], with_test_runner: bool
) -> bool:
  """Whether postgres-dev joins the test network (target unit tests)."""
  conversion = conversion_config(config)
  gen = conversion.get("generate_tests")
  generate_tests = not (isinstance(gen, bool) and not gen)
  return bool(
      generate_tests
      or conversion.get("always_generate_tests_for_changes")
      or with_test_runner
  )


def _prepare_test_runner(
    engine: str, network: str, host_bridge: bool = False, rebuild: bool = False
) -> str | None:
  """Ensures the runner image and the test network(s) exist.

  Args:
    engine: Container engine name (`podman` or `docker`).
    network: Internal test network name to create if missing.
    host_bridge: Whether to also ensure `HOST_BRIDGE_NETWORK` exists.
    rebuild: Whether to force rebuilding the test runner image.

  Returns:
    An error string on failure, or None on success.
  """
  _, error = _ensure_image(
      engine, TEST_RUNNER_IMAGE, TEST_RUNNER_BUILD_CONTEXT, rebuild
  )
  if error:
    return error
  networks = [(network, ["--internal"])]
  if host_bridge:
    networks.append((HOST_BRIDGE_NETWORK, []))
  for name, options in networks:
    if _run([engine, "network", "inspect", name]).returncode != 0:
      proc = _run([engine, "network", "create", *options, name])
      if proc.returncode != 0:
        return f"Creating network {name} failed:\n{_tail(proc.stderr)}"
  return None


def test_runner_connection(config: dict[str, Any], key: str, password: str):
  """Connection parameters of database `key` as seen from the test runner.

  The runner reaches the database container by name on TEST_NETWORKS[key], on
  the port inside the container (not the host port).

  Args:
    config: Loaded workspace configuration.
    key: Database key in `DB_SPECS`.
    password: Shared database password.

  Returns:
    A connection dictionary with host, port, user, password, and (for Oracle)
    service_name.
  """
  spec = DB_SPECS[key]
  connection = {
      "host": spec.container_name,
      "port": spec.container_port,
      "user": validator_user(config, key),
      "password": password,
  }
  if key == "oracle":
    connection["service_name"] = _oracle_service(config)
  return connection


def run_test_runner(
    cm: ConfigManager, config: dict[str, Any], job: dict[str, Any], timeout: int
) -> dict[str, Any]:
  """Runs one job in a throwaway test runner container.

  Args:
    cm: ConfigManager of the workspace (to resolve the container engine).
    config: The loaded configuration.
    job: The job for assets/test_runner/test_harness.py (without `harness` and
      `sql_lex`, which are added here). Its `engine` selects the test network.
    timeout: Seconds before the container is killed and removed.

  Returns:
    The harness result, or {"status": "ERROR", "message": ...} if the
    container could not run, timed out or printed no result.
  """
  network = TEST_NETWORKS.get(job.get("engine"))
  if not network:
    return {
        "status": "ERROR",
        "message": f"No test network for engine {job.get('engine')!r}.",
    }
  engine, _ = _resolve_engine(cm, config, None)
  if not engine:
    return {
        "status": "ERROR",
        "message": "Neither podman nor docker is available.",
    }
  harness_path = os.path.join(
      _assets_dir(), TEST_RUNNER_BUILD_CONTEXT, TEST_RUNNER_HARNESS
  )
  with open(harness_path, encoding="utf-8") as f:
    harness = f.read()
  with open(TEST_RUNNER_LEXER, encoding="utf-8") as f:
    job = {**job, "harness": harness, "sql_lex": f.read()}
  name = f"{TEST_RUNNER_IMAGE}-{secrets.token_hex(6)}"
  cmd = [
      engine,
      "run",
      "--rm",
      # The runner image is built locally: never look it up in a registry.
      "--pull=never",
      # stdin carries the job. Never add -t: a terminal would interpret
      # control characters and translate line endings.
      "-i",
      "--name",
      name,
      "--network",
      network,
      "--read-only",
      "--tmpfs",
      "/tmp",
      "--user",
      "65534:65534",
      "--cap-drop",
      "ALL",
      "--security-opt",
      "no-new-privileges",
      *TEST_RUNNER_LIMITS,
      _local_image_ref(engine, TEST_RUNNER_IMAGE),
      "python3",
      "-I",
      "-c",
      _TEST_RUNNER_BOOTSTRAP,
  ]
  try:
    proc = _run(cmd, timeout=timeout, input_text=json.dumps(job))
  except subprocess.TimeoutExpired:
    _run([engine, "rm", "-f", name])
    return {
        "status": "ERROR",
        "message": f"Test runner timed out after {timeout}s",
    }
  out = proc.stdout or ""
  start, end = "---RUNNER_RESULT---\n", "\n---END_RUNNER_RESULT---"
  if start in out and end in out:
    try:
      return json.loads(out.split(start, 1)[1].split(end, 1)[0])
    except ValueError:
      pass
  return {
      "status": "ERROR",
      "message": (
          f"Test runner exited with code {proc.returncode} without a result:\n"
          f"{_tail(proc.stderr or out)}"
      ),
  }


# --- Actions -----------------------------------------------------------------


def _engine_or_error(cm, config, args, action) -> tuple[str | None, str | None]:
  """Returns (engine, version) of an engine that can run containers.

  Emits the ERROR result and returns (None, None) if there is none.

  Args:
    cm: ConfigManager for the workspace.
    config: Loaded workspace configuration.
    args: Parsed CLI arguments.
    action: Action name included in emitted error JSON.

  Returns:
    A `(engine, version)` tuple, or `(None, None)` on error.
  """
  engine, version = _resolve_engine(cm, config, args.engine)
  message = (
      _engine_unreachable(engine)
      if engine
      else "Neither podman nor docker is available."
  )
  if message:
    _emit({"status": "ERROR", "action": action, "message": message})
    return None, None
  return engine, version


def action_check(cm: ConfigManager, config: dict[str, Any], args) -> int:
  engine, version = _engine_or_error(cm, config, args, "check")
  if not engine:
    return 1
  _emit(
      {"status": "OK", "action": "check", "engine": engine, "version": version}
  )
  return 0


def action_start(cm: ConfigManager, config: dict[str, Any], args) -> int:
  """Ensures the image, (re)starts the container and waits until ready."""
  engine, _ = _engine_or_error(cm, config, args, "start")
  if not engine:
    return 1
  spec = DB_SPECS[args.db]
  pg_ver: str | None = None
  build_args: dict[str, str] | None = None
  if spec.key == "postgres":
    pg_ver = postgres_version(config)
    volume, pg_mount = "pgdata", "/var/lib/postgresql"
    if pg_ver != "latest":
      volume += f"-{pg_ver}"
      if int(pg_ver) < 18:
        # Images before PostgreSQL 18 keep the data directory (their VOLUME)
        # in /var/lib/postgresql/data. A `pgdata-<ver>` volume once mounted at
        # the parent holds an empty `data/` initdb refuses: use a new name.
        volume += "-data"
        pg_mount += "/data"
    spec = dataclasses.replace(
        spec,
        image=f"{spec.image}:{pg_ver}",
        run_args=("-v", f"{volume}:{pg_mount}"),
    )
    build_args = {"PG_VERSION": pg_ver}
  fail = lambda msg, **extra: (
      _emit({
          "status": "ERROR",
          "action": "start",
          "db": spec.key,
          "message": msg,
          **extra,
      }),
      1,
  )[1]

  password, generated = _ensure_password(cm)
  port = int(
      test_container_config(config, spec.key).get("port") or spec.default_port
  )
  is_source_db = spec.key in SOURCE_TEST_DBS
  # Networks: see the test runner section.
  if is_source_db or (
      spec.key == "postgres"
      and pg_test_runner_enabled(config, args.with_test_runner)
  ):
    test_network = TEST_NETWORKS[spec.key]
  else:
    test_network = None
  dual_network = spec.key == "postgres" and bool(test_network)

  # Before pulling: the SQL Server image alone is over 1 GB.
  error = _amd64_emulation_problem(engine, spec)
  if error:
    return fail(error)
  image_ref, error = _ensure_image(
      engine,
      spec.image,
      spec.build_context,
      args.rebuild,
      _platform_args(spec),
      build_args=build_args,
  )
  if error:
    return fail(error)
  if test_network:
    error = _prepare_test_runner(
        engine, test_network, host_bridge=dual_network, rebuild=args.rebuild
    )
    if error:
      return fail(f"Test runner setup failed: {error}")

  # Remove any previous container (running or stopped) with the same name.
  _run([engine, "rm", "-f", spec.container_name])

  env = dict(os.environ)
  env[spec.password_env] = password
  cmd = [engine, "run", "-d", "--name", spec.container_name, *spec.run_args]
  for name, value in spec.env.items():
    cmd += ["-e", f"{name}={value}"]
  # Value taken from the environment, so it never appears in argv.
  cmd += ["-e", spec.password_env]
  if is_source_db:
    cmd += ["--network", test_network]  # not published on the host
  else:
    if dual_network:
      # docker joins the test network after the start (below).
      cmd += ["--network", HOST_BRIDGE_NETWORK]
      if engine == "podman":
        cmd += ["--network", test_network]
    # Loopback only: the database must not be reachable from the network.
    cmd += ["-p", f"127.0.0.1:{port}:{spec.container_port}"]
  cmd += [image_ref, *spec.command]

  def abort(msg, **extra):
    # The container runs detached: remove it so a failed start leaves no
    # database running (or created but stopped) in the background.
    _run([engine, "rm", "-f", spec.container_name])
    return fail(msg, **extra)

  proc = _run(cmd, env=env)
  if proc.returncode != 0:
    return abort(f"Failed to start container:\n{_tail(proc.stderr)}")

  if dual_network and engine != "podman":
    cproc = _run(
        [engine, "network", "connect", test_network, spec.container_name]
    )
    if cproc.returncode != 0 and "already" not in (cproc.stderr or "").lower():
      return abort(
          f"Connecting {spec.container_name} to {test_network} failed:\n"
          f"{_tail(cproc.stderr)}"
      )

  error = _wait_until_ready(engine, spec)
  if error:
    logs = _run([engine, "logs", "--tail", "20", spec.container_name])
    log_text = _tail(logs.stdout + logs.stderr)
    if (
        "linux/amd64" in spec.run_args
        and platform.machine() in ("arm64", "aarch64")
        and "Segmentation fault" in log_text
    ):
      error = f"{error} {_AMD64_HINT}"
    return abort(error, container_logs=log_text)

  if spec.post_start:
    try:
      spec.post_start(engine, spec, config, password)
    except Exception as e:  # pylint: disable=broad-exception-caught
      return abort(f"Post-start setup failed: {e}")

  where = {
      "address": (
          f"{spec.container_name}:{spec.container_port}"
          if is_source_db
          else f"127.0.0.1:{port}"
      )
  }
  if test_network:
    where.update(network=test_network, test_runner=TEST_RUNNER_IMAGE)
  if pg_ver is not None:
    where["version"] = pg_ver
  _emit({
      "status": "OK",
      "action": "start",
      "db": spec.key,
      "engine": engine,
      "container": spec.container_name,
      **where,
      "password_generated": generated,
  })
  return 0


def action_stop(cm: ConfigManager, config: dict[str, Any], args) -> int:
  """Stops one or all database containers; missing containers are OK."""
  engine, _ = _engine_or_error(cm, config, args, "stop")
  if not engine:
    return 1
  keys = list(DB_SPECS) if args.db == "all" else [args.db]
  stopped, not_found, errors = [], [], {}
  for key in keys:
    name = DB_SPECS[key].container_name
    proc = _run([engine, "stop", "--time", "5", name])
    if proc.returncode == 0:
      stopped.append(name)
      continue
    err = (proc.stderr or "").lower()
    if "no such container" in err or "no container with name" in err:
      not_found.append(name)
    else:
      errors[name] = _tail(proc.stderr)
  _emit({
      "status": "ERROR" if errors else "OK",
      "action": "stop",
      "stopped": stopped,
      "not_found": not_found,
      **({"errors": errors} if errors else {}),
  })
  return 1 if errors else 0


def main() -> int:
  parser = argparse.ArgumentParser(
      description="Control the local database containers."
  )
  parser.add_argument("action", choices=["check", "start", "stop"])
  parser.add_argument(
      "--db",
      choices=[*DB_SPECS, "all"],
      help="Database container (required for start/stop; 'all' for stop).",
  )
  parser.add_argument(
      "--workspace_dir", default=".", help="Directory of dms-conversion.yaml."
  )
  parser.add_argument(
      "--engine",
      choices=SUPPORTED_ENGINES,
      help="Container engine to use (default: from config, else detected).",
  )
  parser.add_argument(
      "--with_test_runner",
      action="store_true",
      help=(
          "For postgres: also build dms-test-runner and attach postgres-dev to"
          " dms-tests-pg even when conversion.generate_tests is false."
      ),
  )
  parser.add_argument(
      "--rebuild",
      action="store_true",
      help="Rebuild a locally built image even if it exists (start only).",
  )
  args = parser.parse_args()
  if args.action in ("start", "stop") and not args.db:
    parser.error(f"--db is required for {args.action}")
  if args.action == "start" and args.db == "all":
    parser.error("start requires a single --db")

  cm = ConfigManager(args.workspace_dir)
  try:
    config = cm.load_config()
  except Exception as e:  # pylint: disable=broad-exception-caught
    _emit({"status": "ERROR", "action": args.action, "message": str(e)})
    return 1

  actions = {"check": action_check, "start": action_start, "stop": action_stop}
  return actions[args.action](cm, config, args)


if __name__ == "__main__":
  sys.exit(main())
