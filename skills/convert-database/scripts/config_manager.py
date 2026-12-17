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

"""Module for managing configuration."""

from collections.abc import Mapping
import os
import re
from typing import Any, Dict

from fs_utils import atomic_write_text
from fs_utils import file_lock


def _require_yaml() -> Any:
  """Imports PyYAML on demand so MCP startup does not require it."""
  import yaml  # pylint: disable=g-import-not-at-top,import-outside-toplevel

  return yaml


# The local temporary database password is kept out of dms-conversion.yaml
# (which agents read) in a file of its own, next to it, containing only the
# password. Only the skill's scripts read it (db_container.py, pg_executor.py).
DB_PASSWORD_FILE = "db_temp_password.txt"
CONFIG_FILE = "dms-conversion.yaml"
DEFAULT_POSTGRES_VERSION = "latest"
_PG_VERSION_RE = re.compile(r"^[1-9]\d*$")


def conversion_config(config: Mapping[str, Any]) -> Mapping[str, Any]:
  """Returns the `conversion` mapping from loaded config, or {}."""
  section = config.get("conversion")
  return section if isinstance(section, Mapping) else {}


def test_container_config(
    config: Mapping[str, Any], key: str
) -> Mapping[str, Any]:
  """Returns the `test_containers.<key>` mapping from loaded config, or {}."""
  containers = config.get("test_containers")
  if not isinstance(containers, Mapping):
    return {}
  section = containers.get(key)
  return section if isinstance(section, Mapping) else {}


def normalize_postgres_version(raw: Any) -> str:
  """Validates and normalizes `test_containers.postgres.version`.

  Accepts None/empty (defaults to 'latest'), 'latest' (case-insensitive), or a
  positive integer major PostgreSQL version (e.g. 15, 16, '17').

  Args:
    raw: Raw `test_containers.postgres.version` value from config.

  Returns:
    The normalized version string ('latest' or a positive integer string).

  Raises:
    ValueError: If `raw` is not 'latest' or a positive integer.
  """
  if raw is None:
    return DEFAULT_POSTGRES_VERSION
  if isinstance(raw, bool):
    raise ValueError(
        f"Invalid test_containers.postgres.version {raw!r}: must be 'latest' or"
        " a positive integer major version (e.g. 15, 16, 17)."
    )
  if isinstance(raw, int):
    if raw > 0:
      return str(raw)
    raise ValueError(
        f"Invalid test_containers.postgres.version {raw!r}: must be 'latest' or"
        " a positive integer major version (e.g. 15, 16, 17)."
    )
  if isinstance(raw, str):
    val = raw.strip().lower()
    if not val or val == DEFAULT_POSTGRES_VERSION:
      return DEFAULT_POSTGRES_VERSION
    if _PG_VERSION_RE.match(val):
      return val
  raise ValueError(
      f"Invalid test_containers.postgres.version {raw!r}: must be 'latest' or"
      " a positive integer major version (e.g. 15, 16, 17)."
  )


def postgres_version(config: Mapping[str, Any]) -> str:
  """Returns the normalized target PostgreSQL version from loaded config."""
  return normalize_postgres_version(
      test_container_config(config, "postgres").get("version")
  )


def _load_yaml_mapping(path: str, label: str) -> Dict[str, Any]:
  """Loads a YAML file and verifies its top-level value is a mapping."""
  yaml = _require_yaml()
  with open(path, "r", encoding="utf-8") as f:
    try:
      data = yaml.safe_load(f)
    except yaml.YAMLError as e:
      raise ValueError(
          f"Syntax error parsing {label} configuration file: {e}"
      ) from e
  if data is None:
    return {}
  if not isinstance(data, dict):
    raise ValueError(
        f"{label} must contain a mapping at the top level, got"
        f" {type(data).__name__}"
    )
  return data


class ConfigManager:
  """Reads and writes a workspace's dms-conversion.yaml and its password file."""

  def __init__(self, workspace_dir: str):
    self.workspace_dir = workspace_dir
    self.config_path = os.path.join(workspace_dir, CONFIG_FILE)
    self.password_path = os.path.join(workspace_dir, DB_PASSWORD_FILE)

  def read_db_password(self) -> str | None:
    """Returns the local temporary database password, or None if not set."""
    if not os.path.isfile(self.password_path):
      return None
    with open(self.password_path, "r") as f:
      return f.read().strip() or None

  def require_db_password(self) -> str:
    """Returns the local temporary database password.

    Raises:
      ValueError: If the password is not set.
    """
    password = self.read_db_password()
    if not password:
      raise ValueError(
          "Database password not set: db_temp_password.txt is missing or"
          " empty (it is created by `db_container.py start`)."
      )
    return password

  def write_db_password(self, password: str) -> None:
    """Saves the password to db_temp_password.txt, readable by the owner only."""
    fd = os.open(
        self.password_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
    )
    with os.fdopen(fd, "w") as f:
      f.write(password + "\n")
    os.chmod(self.password_path, 0o600)

  def load_config(self) -> Dict[str, Any]:
    """Loads dms-conversion.yaml and fills missing defaults in memory (read-only).

    Returns:
      The loaded configuration dictionary with defaults populated.

    Raises:
      FileNotFoundError: If the configuration file does not exist on disk.
      ValueError: If the YAML file contains parsing syntax errors or is not a
        mapping at the top level.
    """
    if not os.path.exists(self.config_path):
      raise FileNotFoundError(
          f"DMS Conversion configuration file not found at: {self.config_path}"
      )
    config = _load_yaml_mapping(self.config_path, CONFIG_FILE)

    if not isinstance(config.get("conversion"), dict):
      config["conversion"] = {}
    conversion = config["conversion"]
    if conversion.get("interactive_approval") is None:
      conversion["interactive_approval"] = False
    if conversion.get("stalled_worker_timeout") is None:
      conversion["stalled_worker_timeout"] = 900
    if conversion.get("generate_tests") is None:
      conversion["generate_tests"] = True

    if not isinstance(config.get("test_containers"), dict):
      config["test_containers"] = {}
    containers = config["test_containers"]
    if not isinstance(containers.get("postgres"), dict):
      containers["postgres"] = {}
    pg = containers["postgres"]
    if not pg.get("port"):
      pg["port"] = 5433
    raw_version = pg.get("version")
    if raw_version is None or (
        isinstance(raw_version, str) and not raw_version.strip()
    ):
      pg["version"] = DEFAULT_POSTGRES_VERSION
    else:
      normalized_version = normalize_postgres_version(raw_version)
      if isinstance(raw_version, str):
        pg["version"] = normalized_version

    return config

  def _save_config(self, config: Dict[str, Any]) -> None:
    """Atomically overwrites dms-conversion.yaml with the given configuration."""
    yaml = _require_yaml()
    atomic_write_text(
        self.config_path,
        yaml.safe_dump(config, default_flow_style=False, sort_keys=False),
    )

  def update_config_field(self, section: str, field: str, value: Any) -> None:
    """Sets config[section][field] = value and rewrites dms-conversion.yaml."""
    with file_lock(f"{self.config_path}.lock"):
      config = self.load_config()
      if not isinstance(config.get(section), dict):
        config[section] = {}
      config[section][field] = value
      self._save_config(config)
