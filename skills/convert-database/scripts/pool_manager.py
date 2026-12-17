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

"""Manage the worker pool and locks for database conversion."""

import json
import os
import tempfile
import time
from typing import Any, Dict
from cache_manager import CacheManager
from config_manager import ConfigManager


def load_json(path: str, default: Dict[str, Any]) -> Dict[str, Any]:
  """Returns the JSON stored in `path`, or `default` if missing or invalid."""
  if not os.path.exists(path):
    return default
  with open(path, "r") as f:
    try:
      return json.load(f)
    except json.JSONDecodeError:
      return default


def save_json(path: str, data: Dict[str, Any]):
  """Writes `data` to `path` atomically.

  The JSON goes to a temporary file in the same directory that then replaces
  `path`, so a failed write or a concurrent reader never sees a truncated file
  (which load_json would silently turn into the default, losing the state).

  Args:
    path: Destination JSON file path.
    data: JSON-serializable dictionary to write.
  """
  directory = os.path.dirname(path)
  os.makedirs(directory, exist_ok=True)
  fd, tmp = tempfile.mkstemp(
      dir=directory, prefix=f".{os.path.basename(path)}.", suffix=".tmp"
  )
  try:
    with os.fdopen(fd, "w") as f:
      json.dump(data, f, indent=2)
    os.replace(tmp, path)
  except BaseException:
    try:
      os.remove(tmp)
    except OSError:
      pass
    raise


def get_status(pool_file: str, state_file: str) -> Dict[str, Any]:
  evicted_workers = {}
  finished_workers = sync_locks(
      pool_file,
      state_file,
      retire_finished=True,
      evicted_workers=evicted_workers,
  )

  pool = load_json(pool_file, {"active": {}})
  state = load_json(state_file, {"entities": {}})
  return {
      "active_count": len(pool.get("active", {})),
      # Entities with a candidate waiting for (or acting on) the user's
      # decision; a workspace operation must not start while there are any.
      "awaiting_approval": [
          entity_id
          for entity_id, ent_state in state.get("entities", {}).items()
          if ent_state.get("status") in APPROVAL_STATUSES
      ],
      "active_workers": pool.get("active", {}),
      # Workers whose entity finished (an idle status) more than
      # FINISHED_WORKER_GRACE_SECONDS ago but were never retired. They have
      # been removed from the pool; the caller should terminate these
      # sub-agents.
      "finished_workers": finished_workers,
      # Workers evicted because their (non-DONE) entity stopped progressing
      # for stalled_worker_timeout. Their entity was reset to INIT (or failed
      # on the second time); the caller must terminate these sub-agents so
      # they cannot keep writing to the entity.
      "evicted_workers": evicted_workers,
  }


def register_active(
    pool_file: str, worker_id: str, entity_path: str, state_file: str
) -> Dict[str, Any]:
  """Registers `worker_id` as the active worker for `entity_path`."""
  pool = load_json(pool_file, {"active": {}})
  # An entity has one worker: a new registration replaces any earlier one, so a
  # stale entry cannot hold a pool slot.
  active = {w: e for w, e in pool.get("active", {}).items() if e != entity_path}
  active[worker_id] = entity_path
  pool["active"] = active
  save_json(pool_file, pool)

  state = load_json(state_file, {"entities": {}})
  if entity_path in state["entities"]:
    state["entities"][entity_path]["worker_assigned"] = worker_id
    state["entities"][entity_path]["last_updated"] = time.time()
    save_json(state_file, state)

  return {"status": "SUCCESS"}


def retire_from_pool_only(pool_file: str, worker_id: str):
  pool = load_json(pool_file, {"active": {}})
  pool.setdefault("active", {}).pop(worker_id, None)
  save_json(pool_file, pool)


# How long a worker whose entity is finished (an idle status) may
# stay in the pool before get_status retires it. The normal path (the dispatch
# tool, state_manager.retire_finished_workers) retires it at once.
FINISHED_WORKER_GRACE_SECONDS = 120
# Entity statuses waiting for (or acting on) the user's approval decision.
APPROVAL_STATUSES = ("AWAITING_APPROVAL", "APPROVAL_DECIDED")
# Statuses in which no worker works on the entity (one still in the pool has
# finished).
IDLE_STATUSES = ("INIT", "DONE", *APPROVAL_STATUSES)


def _log_session(wdir: str, wid: str, message: str, entity_path: str):
  try:
    CacheManager(wdir, wid).append_log_entry(
        "Session", message, entity_path=entity_path
    )
  except Exception:  # pylint: disable=broad-except
    pass


def _reset_or_fail(
    ent_state: dict[str, Any], current_time: float, final_result: str
) -> bool:
  """Resets an evicted worker's entity to INIT once; fails it the next time.

  Args:
    ent_state: Mutable entity state dict to update in place.
    current_time: Current UNIX timestamp.
    final_result: Result value assigned if the entity has already been retried.

  Returns:
    True if the entity was reset for a retry, False if it was failed.
  """
  ent_state.pop("worker_assigned", None)
  ent_state["last_updated"] = current_time
  stalled_retries = ent_state.get("stalled_retries", 0)
  if stalled_retries < 1:
    ent_state["stalled_retries"] = stalled_retries + 1
    # A worker acting on the user's decision retries that, not the whole fix.
    ent_state["status"] = (
        "APPROVAL_DECIDED" if ent_state.get("approval_decision") else "INIT"
    )
    ent_state["result"] = None
    ent_state["attempts"] = 0
    return True
  ent_state["status"] = "DONE"
  ent_state["result"] = final_result
  return False


def revert_unfinished_fix(
    wdir: str, wid: str, entity_id: str, ent_state: dict[str, Any]
) -> None:
  """Reverts a lost worker's promoted fix after `_reset_or_fail`.

  The fix stays only when the retry acts on the user's decision
  (APPROVAL_DECIDED); a reset (INIT) or failed (DONE) entity goes back to the
  DDL DMS applies. A reset entity without a DMS draft keeps its saved
  conversion of source.sql (it is not converted again). Never raises: a
  failure is logged.

  Args:
    wdir: Workspace directory path.
    wid: Conversion workspace ID.
    entity_id: Entity path whose pending fix may be reverted.
    ent_state: Entity state dict after `_reset_or_fail`.
  """
  if ent_state.get("status") == "APPROVAL_DECIDED":
    return
  try:
    if CacheManager(wdir, wid).revert_pending_fix(
        entity_id, keep_conversion=ent_state.get("status") == "INIT"
    ):
      _log_session(
          wdir, wid, "Reverted an unfinished fix: pg.sql restored.", entity_id
      )
  except (OSError, ValueError) as e:
    _log_session(wdir, wid, f"Could not revert the fix: {e}", entity_id)


def _evict_stalled_workers(
    pool_file: str,
    pool: dict[str, Any],
    state_file: str,
    state: dict[str, Any],
    active_workers: dict[str, str],
    finished_workers: dict[str, str],
    evicted_workers: dict[str, str],
) -> bool:
  """Removes finished and stalled workers from the pool.

  Workers whose entity is finished (an idle status) are never
  treated as stalled (their state is never reset). Such a worker is retired
  once its entity has been finished for more than
  FINISHED_WORKER_GRACE_SECONDS and recorded in `finished_workers`; before
  that it is left for the dispatch tool to retire
  (state_manager.retire_finished_workers). A worker whose unfinished entity
  made no progress for `stalled_worker_timeout` is evicted, recorded in
  `evicted_workers`, and its entity is reset to INIT once, then failed
  (FAILED_STAGNATION).

  Args:
    pool_file: Path to worker_pool.json.
    pool: Loaded worker pool dict.
    state_file: Path to state_manager.json.
    state: Loaded entity state dict.
    active_workers: Mapping of active worker IDs to entity paths.
    finished_workers: Dict populated with retired finished workers.
    evicted_workers: Dict populated with evicted stalled workers.

  Returns:
    True if the entity state was changed.
  """
  changed_state = False
  current_time = time.time()

  wdir = os.path.dirname(
      os.path.dirname(os.path.dirname(os.path.dirname(state_file)))
  )
  try:
    timeout = ConfigManager(wdir).load_config()["conversion"][
        "stalled_worker_timeout"
    ]
  except Exception:  # pylint: disable=broad-except
    timeout = 900

  wid = os.path.basename(os.path.dirname(os.path.dirname(state_file)))

  # Evict stalled workers based on entity last_updated
  stalled_workers = []
  for worker_id, entity_id in active_workers.items():
    ent_state = state["entities"].get(entity_id, {})
    last_updated = ent_state.get("last_updated")

    if ent_state.get("status") in IDLE_STATUSES:
      if (
          last_updated is not None
          and current_time - last_updated <= FINISHED_WORKER_GRACE_SECONDS
      ):
        # Normal finish in progress: the next dispatch retires the worker.
        continue
      # The entity finished long ago but its worker was never retired. Retire
      # it from the pool without resetting the (final) entity state.
      stalled_workers.append(worker_id)
      finished_workers[worker_id] = entity_id
      _log_session(
          wdir,
          wid,
          f"Worker {worker_id} finished but was not retired; retired from"
          " pool.",
          entity_id,
      )
      continue

    if last_updated is None:
      ent_state["last_updated"] = current_time
      changed_state = True
      continue

    if current_time - last_updated > timeout:
      stalled_workers.append(worker_id)
      evicted_workers[worker_id] = entity_id
      changed_state = True
      retried = _reset_or_fail(ent_state, current_time, "FAILED_STAGNATION")
      if retried:
        msg = (
            f"Worker {worker_id} stalled. Resetting entity to INIT for retry"
            " (attempt 1/1)."
        )
      else:
        msg = f"Worker {worker_id} stalled on retry. Evicted."
      _log_session(wdir, wid, msg, entity_id)
      # Unless the retry acts on the user's decision, the entity does not keep
      # the lost worker's unfinished fix.
      revert_unfinished_fix(wdir, wid, entity_id, ent_state)

  for worker_id in stalled_workers:
    del active_workers[worker_id]

  if stalled_workers:
    pool["active"] = active_workers
    save_json(pool_file, pool)

  return changed_state


def sync_locks(
    pool_file: str,
    state_file: str,
    retire_finished: bool = False,
    evicted_workers: dict[str, str] | None = None,
) -> Dict[str, str]:
  """Syncs pool and entity locks; returns workers retired as finished.

  Args:
    pool_file: Path to worker_pool.json.
    state_file: Path to state_manager.json.
    retire_finished: Retire workers whose entity has been finished for longer
      than FINISHED_WORKER_GRACE_SECONDS, and evict stalled workers (see
      _evict_stalled_workers). Only get_status sets it, so implicit syncs before
      other tools never remove a worker and every removed worker is reported to
      the orchestrator, which terminates it.
    evicted_workers: Optional dict that receives {worker_id: entity_path} of the
      evicted stalled workers.

  Returns:
    Mapping of `{worker_id: entity_path}` for workers retired as finished.
  """
  pool = load_json(pool_file, {"active": {}})
  state = load_json(state_file, {"entities": {}})

  active_workers = pool.get("active", {})
  finished_workers = {}

  changed_state = retire_finished and _evict_stalled_workers(
      pool_file,
      pool,
      state_file,
      state,
      active_workers,
      finished_workers,
      {} if evicted_workers is None else evicted_workers,
  )

  # Sync locks
  entity_to_worker = {ent: wkr for wkr, ent in active_workers.items()}
  for entity_id, ent_state in state["entities"].items():
    expected_worker = entity_to_worker.get(entity_id)
    if expected_worker:
      if ent_state.get("worker_assigned") != expected_worker:
        ent_state["worker_assigned"] = expected_worker
        changed_state = True
    elif ent_state.get("worker_assigned") is not None:
      del ent_state["worker_assigned"]
      changed_state = True

  if changed_state:
    save_json(state_file, state)

  return finished_workers
