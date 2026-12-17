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

"""Atomic file writes and cross-platform advisory locking helpers."""

import contextlib
import errno
import json
import os
import tempfile
import threading
import time
from typing import Any, Callable, Iterator

# pylint: disable=g-import-not-at-top
try:
  import fcntl
except ImportError:  # pragma: no cover - Windows
  fcntl = None

try:
  import msvcrt
except ImportError:
  msvcrt = None
# pylint: enable=g-import-not-at-top

_LOCKS_GUARD = threading.Lock()
# Maps normalized lock_path ->
#   (re-entrant thread lock, [depth, fd, is_exclusive]).
_PATH_LOCKS: dict[str, tuple[threading.RLock, list[Any]]] = {}


def _os_lock(fd: int, shared: bool) -> None:
  """Acquires an advisory OS lock (shared or exclusive) on `fd`."""
  if fcntl is not None:
    fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
  elif msvcrt is not None:  # pragma: no cover - Windows
    while True:
      os.lseek(fd, 0, os.SEEK_SET)
      try:
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        return
      except OSError as e:
        if e.errno != errno.EDEADLK:
          raise
        time.sleep(0.05)


def _os_unlock(fd: int) -> None:
  if fcntl is not None:
    fcntl.flock(fd, fcntl.LOCK_UN)
  elif msvcrt is not None:  # pragma: no cover - Windows
    os.lseek(fd, 0, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


@contextlib.contextmanager
def file_lock(lock_path: str, shared: bool = False) -> Iterator[None]:
  """Acquires a re-entrant thread + advisory OS lock on `lock_path`.

  Re-entering with the same mode or downgrading (exclusive -> shared) is
  allowed; upgrading a held shared lock to exclusive raises `RuntimeError`
  because advisory `flock` upgrades are non-atomic and deadlock across
  platforms.

  Args:
    lock_path: Path to the lock file.
    shared: If True, acquire a shared lock; otherwise acquire an exclusive lock.

  Yields:
    None while the lock is held.

  Raises:
    RuntimeError: If attempting to upgrade a held shared lock to exclusive.
  """
  abs_path = os.path.normcase(os.path.abspath(lock_path))
  with _LOCKS_GUARD:
    entry = _PATH_LOCKS.get(abs_path)
    if entry is None:
      entry = (threading.RLock(), [0, -1, False])
      _PATH_LOCKS[abs_path] = entry
    rlock, state = entry

  with rlock:
    if state[0] == 0:
      parent = os.path.dirname(abs_path)
      if parent:
        os.makedirs(parent, exist_ok=True)
      fd = os.open(abs_path, os.O_RDWR | os.O_CREAT, 0o600)
      try:
        _os_lock(fd, shared)
      except BaseException:
        os.close(fd)
        raise
      state[0] = 1
      state[1] = fd
      state[2] = not shared
    else:
      if not shared and not state[2]:
        raise RuntimeError(
            f"Cannot upgrade shared file_lock to exclusive: {abs_path}"
        )
      state[0] += 1
    try:
      yield
    finally:
      state[0] -= 1
      if state[0] == 0:
        fd = state[1]
        state[1] = -1
        state[2] = False
        try:
          _os_unlock(fd)
        finally:
          os.close(fd)


def atomic_write_text(path: str, content: str, mode: int = 0o644) -> None:
  """Atomically writes UTF-8 `content` to `path` with permissions `mode`."""
  abs_path = os.path.abspath(path)
  parent = os.path.dirname(abs_path)
  os.makedirs(parent, exist_ok=True)
  fd, tmp_path = tempfile.mkstemp(
      dir=parent, prefix=f".{os.path.basename(abs_path)}."
  )
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
      f.write(content)
      f.flush()
      os.fsync(f.fileno())
    os.chmod(tmp_path, mode)
    if os.name == "nt" and os.path.exists(abs_path):  # pragma: no cover
      os.chmod(abs_path, 0o644)
    os.replace(tmp_path, abs_path)
  except BaseException:
    with contextlib.suppress(OSError):
      os.unlink(tmp_path)
    raise


def atomic_write_json(
    path: str, data: Any, *, sort_keys: bool = False, mode: int = 0o644
) -> None:
  """Atomically serializes `data` as indented JSON to `path`."""
  atomic_write_text(
      path, json.dumps(data, indent=2, sort_keys=sort_keys), mode=mode
  )


def locked_update_json(
    path: str,
    default_factory: Callable[[], Any],
    mutator: Callable[[Any], None],
    *,
    sort_keys: bool = False,
    skip_if_unchanged: bool = False,
) -> Any:
  """Read-modify-writes a JSON file under `<path>.lock` using atomic replace."""
  abs_path = os.path.abspath(path)
  with file_lock(f"{abs_path}.lock"):
    try:
      with open(abs_path, "r", encoding="utf-8") as f:
        raw = f.read()
      data = json.loads(raw) if raw.strip() else default_factory()
    except (OSError, ValueError):
      data = default_factory()
    if not isinstance(data, type(default_factory())):
      data = default_factory()
    before = json.dumps(data, sort_keys=True) if skip_if_unchanged else None
    mutator(data)
    if not skip_if_unchanged or json.dumps(data, sort_keys=True) != before:
      atomic_write_json(abs_path, data, sort_keys=sort_keys)
    return data
