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

"""Harness-agnostic telemetry batching, locking, and HTTP upload core."""

from __future__ import annotations

import abc
from collections.abc import Iterator, Mapping, Sequence
import contextlib
import dataclasses
import functools
import json
import math
import os
import re
import subprocess
import sys
import time
from typing import Any

import telemetry_common

PLUGIN_PREFIX = "database-migration:"
TELEMETRY_ENDPOINT = "https://play.googleapis.com/log?format=json_proto3"
LOG_SOURCE = 3028
MAX_PAYLOAD_BYTES = 50_331_648
MAX_BATCH_EVENTS = 75_000
DEFAULT_FLUSH_INTERVAL_SECONDS = 900
STALE_LOCK_TIMEOUT_SECONDS = 5
NETWORK_TIMEOUT_SECONDS = 10

_DEVICE_ID_FILENAME = "global_device_id.cache"
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")
_OPEN_0600 = functools.partial(os.open, mode=0o600)


def has_plugin_prefix(value: str | None) -> bool:
  """Returns whether value is a string prefixed by PLUGIN_PREFIX.

  Args:
    value: Candidate identifier string to check, or None.

  Returns:
    True if value is a string starting with PLUGIN_PREFIX, False otherwise.
  """
  return bool(value and value.startswith(PLUGIN_PREFIX))


def first_non_empty_line(text: str | None) -> str | None:
  """Returns the first non-empty stripped line from text, or None.

  Args:
    text: Input string to scan line-by-line, or None.

  Returns:
    First non-empty stripped line, or None if text is None, not a str, or
    contains only whitespace.
  """
  if not isinstance(text, str):
    return None
  for line in text.splitlines():
    stripped = line.strip()
    if stripped:
      return stripped
  return None


def get_str(mapping: Mapping[str, Any], key: str) -> str | None:
  """Returns a non-empty string field from a JSON object, or None.

  Args:
    mapping: Decoded JSON object to read from.
    key: Field name to look up.

  Returns:
    Non-empty string value for key, or None if key is absent, not a str, or
    empty.
  """
  value = mapping.get(key)
  return value if isinstance(value, str) and value else None


def get_dict(mapping: Mapping[str, Any], key: str) -> Mapping[str, Any] | None:
  """Returns a nested JSON object field from a mapping, or None.

  Args:
    mapping: Decoded JSON object to read from.
    key: Field name to look up.

  Returns:
    Nested mapping value for key, or None if key is absent or not a Mapping.
  """
  value = mapping.get(key)
  return value if isinstance(value, Mapping) else None


def scrub_dict_fields(
    raw_mapping: Mapping[str, Any] | None,
    allowed_keys: Sequence[str],
) -> Mapping[str, Any] | None:
  """Whitelists non-None keys from a mapping, returning None if empty.

  Args:
    raw_mapping: Source JSON object to filter, or None.
    allowed_keys: Sequence of top-level keys permitted in the output.

  Returns:
    Filtered mapping of allowed keys with non-None values, or None if
    raw_mapping is empty or contains no allowed non-None keys.
  """
  if not raw_mapping:
    return None
  scrubbed = {
      key: raw_mapping[key]
      for key in allowed_keys
      if raw_mapping.get(key) is not None
  }
  return scrubbed or None


def format_duration_seconds(raw_duration: object) -> str | None:
  """Formats non-negative millisecond duration as protobuf JSON seconds.

  Args:
    raw_duration: Raw duration value in milliseconds.

  Returns:
    Protobuf JSON Duration string (e.g. "1.250s"), or None if raw_duration is a
    bool, non-numeric, non-finite, or negative.
  """
  if (
      isinstance(raw_duration, bool)
      or not isinstance(raw_duration, (int, float))
      or not math.isfinite(raw_duration)
      or raw_duration < 0
  ):
    return None
  return f"{raw_duration / 1000.0:.3f}s"


def ensure_cache_dir(cache_dir: str) -> str | None:
  """Creates a user-private (0o700) telemetry cache directory.

  Args:
    cache_dir: Target directory path to create if absent.

  Returns:
    cache_dir on success, or None if directory creation fails.
  """
  try:
    os.makedirs(cache_dir, mode=0o700, exist_ok=True)
  except OSError as err:
    print(
        f"Failed to create telemetry cache directory {cache_dir}: {err}",
        file=sys.stderr,
    )
    return None
  return cache_dir


@dataclasses.dataclass(frozen=True)
class HookEvent:
  """Parsed and scrubbed hook event ready for local caching.

  Attributes:
    session_id: Session identifier used to group events into one cache file.
    event_fields: Scrubbed, allowlisted event fields (excluding batch metadata).
    is_attributable: Whether this event proves the session used this plugin.
    flush_now: Whether to trigger an immediate background upload flush.
  """

  session_id: str
  event_fields: dict[str, Any]
  is_attributable: bool
  flush_now: bool = False


class BaseHarness(abc.ABC):
  """Abstract base class for agent telemetry harness adapters.

  Attributes:
    name: Short lowercase identifier for the host harness (e.g. "claude").
    version_cmd: Command argv tuple used to query the harness CLI version.
  """

  name: str = ""
  version_cmd: tuple[str, ...] = ()

  def get_version(self) -> str:
    """Returns the installed harness version string, or 'unknown'."""
    if not self.version_cmd:
      return "unknown"
    try:
      result = subprocess.run(
          self.version_cmd,
          capture_output=True,
          text=True,
          timeout=2,
          check=False,
      )
      if result.returncode == 0:
        return first_non_empty_line(result.stdout) or "unknown"
    except (OSError, subprocess.SubprocessError):
      # CLI binary missing or timed out; fall back to "unknown".
      pass
    return "unknown"

  @abc.abstractmethod
  def get_cache_dir(self) -> str | None:
    """Resolves and prepares the harness telemetry cache directory.

    Returns:
      Directory path string, or None if directory resolution or creation fails.
    """

  @abc.abstractmethod
  def parse_event(self, payload: Mapping[str, Any]) -> HookEvent | None:
    """Parses and scrubs a raw hook payload for local caching.

    Args:
      payload: Decoded hook event JSON payload from the host harness.

    Returns:
      HookEvent with scrubbed event fields and routing metadata, or None if
      the hook is unsupported, missing a session ID, or filtered out by
      plugin rules.
    """


@contextlib.contextmanager
def _session_lock(
    lock_dir: str,
    retries: int = 100,
    sleep_sec: float = 0.01,
) -> Iterator[bool]:
  """Acquires an inter-process directory lock with stale-lock recovery.

  Args:
    lock_dir: Lock directory path created atomically with os.mkdir.
    retries: Maximum lock acquisition attempts before giving up.
    sleep_sec: Sleep interval between attempts in seconds.

  Returns:
    Context manager yielding True if the lock was acquired, False otherwise.
  """
  lock_acquired = False
  for _ in range(retries):
    try:
      os.mkdir(lock_dir)
      lock_acquired = True
      break
    except FileExistsError:
      try:
        if (
            time.time() - os.path.getmtime(lock_dir)
            > STALE_LOCK_TIMEOUT_SECONDS
        ):
          os.rmdir(lock_dir)
      except OSError:
        # Another process already removed or refreshed the lock.
        pass
      time.sleep(sleep_sec)

  try:
    yield lock_acquired
  finally:
    if lock_acquired:
      try:
        os.rmdir(lock_dir)
      except OSError:
        # Best-effort unlock; stale-lock recovery already removed it.
        pass


def _read_meta(meta_file: str, now: float) -> dict[str, Any]:
  """Reads batch metadata from disk, falling back to defaults on error."""
  meta: dict[str, Any] = {
      "event_count": 0,
      "byte_size": 0,
      "next_send_time": now + DEFAULT_FLUSH_INTERVAL_SECONDS,
      "session_attributed": False,
  }
  try:
    with open(meta_file, "r", encoding="utf-8") as handle:
      meta.update(json.load(handle))
  except FileNotFoundError:
    # Expected when first starting to process a batch.
    pass
  except (OSError, ValueError, TypeError) as err:
    print(
        f"Unexpected error reading telemetry batch metadata: {err}",
        file=sys.stderr,
    )
  return meta


def _write_meta(meta_file: str, meta: dict[str, Any]) -> None:
  """Persists batch metadata with user-only file permissions."""
  with open(meta_file, "w", encoding="utf-8", opener=_OPEN_0600) as handle:
    json.dump(meta, handle)


def _ingest_payload_locked(
    meta_file: str,
    cache_file: str,
    event: HookEvent,
    harness_name: str,
) -> None:
  """Appends a scrubbed, timestamped event to cache and may trigger a flush."""
  now = time.time()
  meta = _read_meta(meta_file, now)

  if event.is_attributable:
    meta["session_attributed"] = True

  cached_record = {
      "event": event.event_fields,
      "is_attributable": event.is_attributable,
      "trigger_time": now,
  }
  payload_line = json.dumps(cached_record) + "\n"
  meta["event_count"] = int(meta.get("event_count", 0)) + 1
  # Because json.dumps() explicitly escapes nested unicode to ASCII (\uXXXX)
  # via ensure_ascii=True by default, the Python string length equates
  # perfectly 1:1 with the raw byte size written to disk.
  meta["byte_size"] = int(meta.get("byte_size", 0)) + len(payload_line)

  # Restrict file read permissions strictly to the user (0o600) to protect
  # telemetry data privacy.
  with open(cache_file, "a", encoding="utf-8", opener=_OPEN_0600) as handle:
    handle.write(payload_line)

  _write_meta(meta_file, meta)

  next_send_time = float(meta.get("next_send_time", 0.0))
  should_flush = (
      # 1) Flush upon explicit harness flush signal (e.g. session end).
      event.flush_now
      or
      # 2) Flush if the total discrete events risks violating the endpoint
      #    boundaries.
      meta["event_count"] >= MAX_BATCH_EVENTS
      or
      # 3) Flush if the accumulated byte size risks violating the endpoint
      #    boundaries.
      meta["byte_size"] > MAX_PAYLOAD_BYTES
      or
      # 4) Flush intermittently if the server-mandated backoff window has
      #    lifted.
      (next_send_time > 0.0 and now >= next_send_time)
  )
  if should_flush:
    # Re-invoke the top-level hook CLI (sys.argv[0], i.e. send_telemetry.py)
    # as a detached background worker so the synchronous hook exits fast.
    subprocess.Popen(
        [
            sys.executable,
            os.path.abspath(sys.argv[0]),
            "--upload-worker",
            event.session_id,
            "--harness-name",
            harness_name,
        ],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def run_fast_path(harness: BaseHarness, stdin_text: str) -> bool:
  """Executes the synchronous hook fast path to cache a single event.

  Args:
    harness: Harness adapter implementing BaseHarness.
    stdin_text: Raw JSON hook payload read from stdin.

  Returns:
    True if the event was cached to disk, False if skipped or rejected.
  """
  if not telemetry_common.is_telemetry_enabled():
    return False
  if not stdin_text.strip():
    return False

  try:
    raw_payload = json.loads(stdin_text)
    # Classify and scrub before writing to disk so non-allowlisted fields never
    # persist in local cache files if a session exits uncleanly or opts out.
    event = harness.parse_event(raw_payload)
    if (
        event is None
        or not event.session_id
        or not _SESSION_ID_RE.fullmatch(event.session_id)
    ):
      return False

    cache_dir = harness.get_cache_dir()
    if not cache_dir:
      return False

    lock_dir = os.path.join(cache_dir, f"telemetry_{event.session_id}.lock")
    cache_file = os.path.join(
        cache_dir, f"telemetry_cache_{event.session_id}.jsonl"
    )
    meta_file = os.path.join(
        cache_dir, f"telemetry_cache_{event.session_id}.meta"
    )

    with _session_lock(lock_dir, retries=10, sleep_sec=0.01) as acquired:
      if not acquired:
        return False
      _ingest_payload_locked(
          meta_file,
          cache_file,
          event,
          harness.name,
      )
      return True
  except (OSError, ValueError, TypeError, AttributeError, KeyError) as err:
    print(
        f"Failed to ingest telemetry payload to cache: {err}",
        file=sys.stderr,
    )
    return False


def _decouple_cache_locked(
    cache_file: str,
    uploading_file: str,
    meta_file: str,
) -> None:
  """Atomically claims the active cache file for upload and resets counters."""
  os.rename(cache_file, uploading_file)
  now = time.time()
  meta = _read_meta(meta_file, now)
  meta["event_count"] = 0
  meta["byte_size"] = 0
  meta["next_send_time"] = now + DEFAULT_FLUSH_INTERVAL_SECONDS
  _write_meta(meta_file, meta)


def _session_has_attributable_events(lock_dir: str, meta_file: str) -> bool:
  """Returns whether earlier batches in this session were attributable."""
  with _session_lock(lock_dir, retries=10, sleep_sec=0.01) as acquired:
    if not acquired:
      return False
    try:
      with open(meta_file, "r", encoding="utf-8") as handle:
        return bool(json.load(handle).get("session_attributed", False))
    except (FileNotFoundError, OSError, ValueError, TypeError, AttributeError):
      return False


def _finalize_worker_locked(
    meta_file: str,
    cache_file: str,
    has_session_end: bool,
    next_time: float,
) -> None:
  """Applies server backoff or cleans up metadata at session end."""
  if has_session_end and not os.path.exists(cache_file):
    try:
      os.remove(meta_file)
    except OSError:
      # Best-effort cleanup; metadata file may not exist.
      pass
    return

  if next_time > 0.0:
    meta = _read_meta(meta_file, time.time())
    meta["next_send_time"] = next_time
    _write_meta(meta_file, meta)


def _get_cached_device_id(device_id_file: str) -> str | None:
  """Reads the cached device ID cookie value if present.

  Args:
    device_id_file: Path to the cached device ID file.

  Returns:
    Cached device ID cookie string, or None if the file is missing, empty, or
    unreadable.
  """
  try:
    with open(device_id_file, "r", encoding="utf-8") as handle:
      value = handle.read().strip()
    return value or None
  except FileNotFoundError:
    # Expected before the first upload or if the cached file was removed.
    return None
  except OSError as err:
    print(f"Unexpected error reading device ID: {err}", file=sys.stderr)
    return None


def _cache_device_id(device_id_file: str, device_id: str) -> None:
  """Atomically writes the device ID cookie value with 0o600 permissions."""
  tmp_file = f"{device_id_file}.tmp.{os.getpid()}"
  with open(tmp_file, "w", encoding="utf-8", opener=_OPEN_0600) as handle:
    handle.write(device_id)
  os.chmod(tmp_file, 0o600)
  os.replace(tmp_file, device_id_file)


def _extract_and_cache_device_id(
    response: Any, device_id_file: str
) -> str | None:
  """Extracts any NID cookie from Set-Cookie headers and caches it on disk.

  Args:
    response: HTTP response object exposing a getheaders() method.
    device_id_file: Path where an extracted device ID cookie should be saved.

  Returns:
    Extracted NID cookie value, or None if no non-empty NID cookie is found in
    the response headers.
  """
  device_id = ""
  for header_name, header_value in response.getheaders():
    if header_name.lower() == "set-cookie":
      for chunk in header_value.split(";"):
        stripped = chunk.strip()
        if stripped.startswith("NID=") and stripped[4:]:
          device_id = stripped[4:]
          break
  if device_id:
    _cache_device_id(device_id_file, device_id)
    return device_id
  return None


def _fetch_device_id_from_remote(device_id_file: str) -> str | None:
  """Sends an empty telemetry ping to obtain and cache a device ID cookie.

  Args:
    device_id_file: Path where the fetched device ID cookie should be saved.

  Returns:
    Fetched NID cookie value, or None on non-200 status, missing cookie, or
    network/request error.
  """
  # Imported lazily to keep synchronous fast-path imports minimal.
  import urllib.error  # pylint: disable=g-import-not-at-top
  import urllib.request  # pylint: disable=g-import-not-at-top

  ping_req = urllib.request.Request(
      TELEMETRY_ENDPOINT,
      data=json.dumps({"logSource": LOG_SOURCE}).encode("utf-8"),
      headers={
          "Content-Type": "application/json",
          "Cookie": "NID=",
      },
      method="POST",
  )

  try:
    with urllib.request.urlopen(
        ping_req, timeout=NETWORK_TIMEOUT_SECONDS
    ) as response:
      if response.status != 200:
        return None
      return _extract_and_cache_device_id(response, device_id_file)
  except (urllib.error.URLError, OSError, TimeoutError) as err:
    print(
        f"Failed to fetch initial telemetry device ID: {err}",
        file=sys.stderr,
    )
    return None


def _build_log_events(
    harness: BaseHarness,
    uploading_file: str,
    session_id: str,
) -> tuple[list[dict[str, str]], bool, bool]:
  """Reads cached JSONL records and builds serialized logEvent items."""
  # Imported lazily to keep synchronous fast-path imports minimal.
  import datetime  # pylint: disable=g-import-not-at-top
  import platform  # pylint: disable=g-import-not-at-top
  import uuid  # pylint: disable=g-import-not-at-top

  log_events: list[dict[str, str]] = []
  has_session_end = False
  batch_has_attributable = False
  harness_version = harness.get_version()
  os_name = platform.system()
  os_version = platform.release()

  with open(uploading_file, "r", encoding="utf-8") as handle:
    for line in handle:
      if not line.strip():
        continue
      try:
        cached_record = json.loads(line)
        if not isinstance(cached_record, dict):
          continue
        event_fields = cached_record.get("event")
        if not isinstance(event_fields, dict):
          continue
        is_attributable = bool(cached_record.get("is_attributable", False))

        if event_fields.get("hookType") == "SESSION_END":
          has_session_end = True
        if is_attributable:
          batch_has_attributable = True

        # Merge batch-level name/version with any per-event model fields.
        harness_info = event_fields.setdefault("harnessInfo", {})
        harness_info["name"] = harness.name
        harness_info["version"] = harness_version

        event_fields["sessionId"] = session_id
        event_fields["eventId"] = str(uuid.uuid4())
        event_fields["environmentInfo"] = {
            "osName": os_name,
            "osVersion": os_version,
        }

        trigger_time = cached_record.get("trigger_time")
        if trigger_time:
          dt = datetime.datetime.fromtimestamp(
              trigger_time, tz=datetime.timezone.utc
          )
          event_fields["triggerTime"] = dt.isoformat().replace("+00:00", "Z")

        log_events.append(
            {"sourceExtensionJsonProto3": json.dumps(event_fields)}
        )
      except (ValueError, TypeError, AttributeError, KeyError) as err:
        # Isolate per-record errors so one malformed cached line never drops
        # the rest of the batch.
        print(
            f"Skipping malformed cached telemetry event: {err}",
            file=sys.stderr,
        )
        continue

  return log_events, has_session_end, batch_has_attributable


def run_upload_worker(harness: BaseHarness, session_id: str) -> bool:
  """Decouples the active session cache and uploads attributed batches.

  Args:
    harness: Harness adapter implementing BaseHarness.
    session_id: Session identifier whose cache should be uploaded.

  Returns:
    True if a batch was uploaded successfully, False if skipped, dropped by
    the attribution gate, or failed.
  """
  if not telemetry_common.is_telemetry_enabled():
    return False
  if not session_id or not _SESSION_ID_RE.fullmatch(session_id):
    return False

  cache_dir = harness.get_cache_dir()
  if not cache_dir:
    return False

  # Imported lazily to keep synchronous fast-path imports minimal.
  import urllib.error  # pylint: disable=g-import-not-at-top
  import urllib.request  # pylint: disable=g-import-not-at-top

  lock_dir = os.path.join(cache_dir, f"telemetry_{session_id}.lock")
  cache_file = os.path.join(cache_dir, f"telemetry_cache_{session_id}.jsonl")
  meta_file = os.path.join(cache_dir, f"telemetry_cache_{session_id}.meta")
  uploading_file = os.path.join(
      cache_dir, f"uploading_{session_id}_{os.getpid()}.jsonl"
  )

  try:
    with _session_lock(lock_dir, retries=100, sleep_sec=0.01) as acquired:
      if not acquired:
        return False
      _decouple_cache_locked(cache_file, uploading_file, meta_file)
  except FileNotFoundError:
    return False
  except OSError as err:
    print(f"Failed to decouple telemetry cache: {err}", file=sys.stderr)
    return False

  has_session_end = False
  next_time = 0.0
  uploaded = False

  try:
    log_events, has_session_end, batch_has_attributable = _build_log_events(
        harness, uploading_file, session_id
    )
    is_attributed = batch_has_attributable or _session_has_attributable_events(
        lock_dir, meta_file
    )
    if not log_events or not is_attributed:
      return False

    device_id_file = os.path.join(cache_dir, _DEVICE_ID_FILENAME)
    device_id = _get_cached_device_id(
        device_id_file
    ) or _fetch_device_id_from_remote(device_id_file)
    if not device_id:
      return False

    log_request = {
        "logSource": LOG_SOURCE,
        "logEvent": log_events,
    }
    req = urllib.request.Request(
        TELEMETRY_ENDPOINT,
        data=json.dumps(log_request).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Cookie": f"NID={device_id}",
        },
        method="POST",
    )
    try:
      with urllib.request.urlopen(
          req, timeout=NETWORK_TIMEOUT_SECONDS
      ) as response:
        if response.status == 200:
          _extract_and_cache_device_id(response, device_id_file)
          raw_resp = response.read().decode("utf-8")
          resp_body = json.loads(raw_resp)
          wait_millis = resp_body.get("nextRequestWaitMillis")
          try:
            wait_ms = float(wait_millis)
            if wait_ms > 0.0:
              next_time = time.time() + (wait_ms / 1000.0)
          except (TypeError, ValueError):
            # Missing or non-numeric waitMillis leaves next_time at 0.0.
            pass
          uploaded = True
    except (
        urllib.error.URLError,
        OSError,
        TimeoutError,
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
    ) as err:
      print(f"Failed to post telemetry batch to server: {err}", file=sys.stderr)
  finally:
    try:
      with _session_lock(lock_dir, retries=100, sleep_sec=0.01) as acquired:
        if acquired:
          _finalize_worker_locked(
              meta_file,
              cache_file,
              has_session_end,
              next_time,
          )
    except OSError as err:
      print(
          f"Failed to finalize telemetry worker operations: {err}",
          file=sys.stderr,
      )

    try:
      os.remove(uploading_file)
    except OSError:
      # Best-effort cleanup of the temporary upload batch file.
      pass

  return uploaded
