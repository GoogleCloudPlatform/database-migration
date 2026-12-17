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

"""Simplified State machine for the Loop Manager to coordinate entity processing."""

import datetime
import json
import os
import sys
import time
from typing import Any, Dict, List

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
# pylint: disable=g-import-not-at-top
from cache_manager import CacheManager
from cache_manager import CONVERTED_FLAG
from cache_manager import INFERRED_KEY
from cache_manager import path_to_fullname
from cache_manager import SUMMARY_FILE
from config_manager import ConfigManager
from config_manager import conversion_config
from dependency_discovery import load_discovered
from fs_utils import atomic_write_json
from fs_utils import atomic_write_text
from generate_dashboard import BLOCKED_RESULTS
from generate_dashboard import FAILED_RESULTS
from generate_dashboard import generate_dashboard
import pool_manager

# pylint: enable=g-import-not-at-top

# FAILED_COMMIT is deliberately not in FailedStates: the fix passed validation
# and is in the local pg.sql, but DMS does not have it. Dependents compile
# against it, and a retry would pass the baseline check as OK_BASELINE, hiding
# that DMS never received the fix.
FailedStates = sorted((FAILED_RESULTS - {"FAILED_COMMIT"}) | BLOCKED_RESULTS)
# Results that make a dependency broken for its dependents: dispatch passes them
# as `broken_dependencies`, and pg_syntax_test fails with DEPENDENCY_ERROR.
# IMPROVED_WITH_ISSUES compiles and was committed, so dependents are verified
# against it.
BROKEN_DEPENDENCY_RESULTS = frozenset(FailedStates) - {"IMPROVED_WITH_ISSUES"}

# The DDL cannot compile or run only because it references objects that no
# entity of the workspace creates (e.g. tables missing from the migration).
# Terminal and not fixed: the DBA adds the objects or removes the references,
# then retries the entity. The state keeps the names in `missing_objects`.
BLOCKED_MISSING_OBJECTS = "BLOCKED_MISSING_OBJECTS"
# Results that keep a conversion of source.sql (no DMS draft) and can be
# retried (`reset_failed`): offline, its pending backup is kept at DONE so the
# retry can still ask for approval, or go back to no draft on rejection. Online
# the conversion was committed, so it simply becomes a DMS draft.
# (FAILED_COMMIT is never retried: see FailedStates.)
_RETRYABLE_CONVERSION_RESULTS = (
    BLOCKED_MISSING_OBJECTS,
    "IMPROVED_WITH_ISSUES",
)

# File-based approval flow. A worker whose fix is promoted to pg.sql (backed
# up in `.cache/pending/`) records the request (status AWAITING_APPROVAL) and
# exits, so no agent waits for the user. Only the top-level agent can ask the
# user: it records the answer (status APPROVAL_DECIDED; a rejection reverts the
# fix at once), and the next dispatch hands the entity to a new worker along
# with the decision.
AWAITING_APPROVAL = "AWAITING_APPROVAL"
APPROVAL_DECIDED = "APPROVAL_DECIDED"
APPROVAL_STATUSES = pool_manager.APPROVAL_STATUSES
IDLE_STATUSES = pool_manager.IDLE_STATUSES
APPROVAL_REQUEST_FILE = "approval_request.json"
CANDIDATE_DIFF_FILE = "fix.diff"


def _load_state(state_file: str) -> Dict[str, Any]:
  return pool_manager.load_json(state_file, {"entities": {}, "history": []})


def _touch(ent_state: Dict[str, Any]) -> None:
  ent_state["last_updated"] = time.time()
  ent_state["last_updated_dt"] = datetime.datetime.now(
      datetime.timezone.utc
  ).strftime("%Y-%m-%d %H:%M:%S")


def touch_entity(cm: CacheManager, entity_path: str) -> None:
  """Records progress of an entity whose worker waits on a long check.

  Only an unfinished entity with a worker is touched: the stall check
  (pool_manager._evict_stalled_workers) then keeps its worker.

  Args:
    cm: CacheManager instance.
    entity_path: The hierarchical entity path.
  """
  state_file = cm.get_state_file_path()
  state = _load_state(state_file)
  ent_state = state.get("entities", {}).get(entity_path)
  if (
      ent_state
      and ent_state.get("worker_assigned")
      and ent_state.get("status") not in IDLE_STATUSES
  ):
    _touch(ent_state)
    pool_manager.save_json(state_file, state)


def _load_config(workspace_dir: str) -> Dict[str, Any]:
  """Returns dms-conversion.yaml, or {} if it is missing or cannot be parsed."""
  try:
    return ConfigManager(workspace_dir).load_config()
  except (OSError, ValueError):
    return {}


def _generate_tests_enabled(config: Dict[str, Any]) -> bool:
  """True unless `conversion.generate_tests` is explicitly false."""
  val = conversion_config(config).get("generate_tests")
  return not (isinstance(val, bool) and not val)


def generate_tests_enabled(workspace_dir: str) -> bool:
  """Whether `conversion.generate_tests` is enabled (default true)."""
  return _generate_tests_enabled(_load_config(workspace_dir))


# Default number of entities converted in parallel. With unit tests on, an
# entity spends most of its time in agents (test generation and conversion)
# and short container runs, so more of them fit at once.
DEFAULT_MAX_CONCURRENT_ENTITIES = 5
DEFAULT_MAX_CONCURRENT_ENTITIES_WITH_TESTS = 8


def max_concurrent_entities(workspace_dir: str) -> int:
  """`conversion.max_concurrent_entities`, or the default for the conversion."""
  config = _load_config(workspace_dir)
  value = conversion_config(config).get("max_concurrent_entities")
  try:
    if (
        value is not None
        and not isinstance(value, (bool, float))
        and int(value) > 0
    ):
      return int(value)
  except (TypeError, ValueError):
    pass
  if _generate_tests_enabled(config):
    return DEFAULT_MAX_CONCURRENT_ENTITIES_WITH_TESTS
  return DEFAULT_MAX_CONCURRENT_ENTITIES


def in_progress_entities(workspace_dir: str, workspace_id: str) -> set[str]:
  """Returns entity paths currently claimed or running (even before registration)."""
  cm = CacheManager(workspace_dir, workspace_id, create=False)
  state = _load_state(cm.get_state_file_path())
  return {
      eid
      for eid, ent in state.get("entities", {}).items()
      if ent.get("status", "INIT") not in IDLE_STATUSES
  }


def retire_finished_workers(
    workspace_dir: str, workspace_id: str, exited_workers=()
) -> Dict[str, str]:
  """Retires the pool's workers whose entity no longer needs them.

  The state file, not the workers' messages, decides: a worker whose entity is
  idle (IDLE_STATUSES) has finished. A worker in `exited_workers` (its
  run ended, as reported by the runtime) whose entity is not finished is lost:
  its entity is reset for one retry, or failed (FAILED_WORKER_LOST).

  Args:
    workspace_dir: The workspace directory.
    workspace_id: The conversion workspace ID.
    exited_workers: IDs of workers whose run the runtime reported ended.

  Returns:
    {worker_id: entity_path} of the retired workers, already removed from the
    pool (the caller stops them).
  """
  cm = CacheManager(workspace_dir, workspace_id)
  state_file = cm.get_state_file_path()
  pool_file = cm.get_pool_file_path()
  state = _load_state(state_file)
  pool = pool_manager.load_json(pool_file, {"active": {}})
  active = pool.get("active", {})
  exited = set(exited_workers or ())
  retired = {}
  now = time.time()
  for worker_id, entity_path in list(active.items()):
    ent_state = state.get("entities", {}).get(entity_path)
    status = (ent_state or {}).get("status", "INIT")
    if ent_state is None or status in IDLE_STATUSES:
      message = f"Worker {worker_id} retired (entity {status})"
    elif worker_id in exited:
      if pool_manager._reset_or_fail(  # pylint: disable=protected-access
          ent_state, now, "FAILED_WORKER_LOST"
      ):
        message = (
            f"Worker {worker_id} lost: run ended with entity status {status};"
            " resetting entity for retry (attempt 1/1)"
        )
      else:
        ent_state["message"] = "Worker ended without finishing the entity"
        message = (
            f"Worker {worker_id} lost: run ended with entity status {status};"
            " entity failed (FAILED_WORKER_LOST)"
        )
      # Only a worker that ended without finishing loses its unfinished fix; an
      # idle entity (first branch) keeps its files.
      pool_manager.revert_unfinished_fix(
          workspace_dir, workspace_id, entity_path, ent_state
      )
    else:
      continue
    retired[worker_id] = entity_path
    del active[worker_id]
    if ent_state is not None:
      ent_state.pop("worker_assigned", None)
    cm.append_log_entry("Session", message, entity_path=entity_path)
  if retired:
    pool["active"] = active
    pool_manager.save_json(pool_file, pool)
    pool_manager.save_json(state_file, state)
    _refresh_dashboard(cm, state)
  return retired


def _refresh_dashboard(cm: CacheManager, state: Dict[str, Any]) -> None:
  """Rewrites migration_progress.md; a failure never fails the caller."""
  try:
    logs_dir = os.path.dirname(cm.get_log_file_path())
    output_file = os.path.join(logs_dir, "migration_progress.md")
    generate_dashboard(state, output_file, cm.workspace_id)
  except Exception:  # pylint: disable=broad-except
    pass


def get_next_entity(
    workspace_dir: str, workspace_id: str
) -> Dict[str, Any] | None:
  """Claims the next entity that is ready to be processed (marks it RUNNING).

  Args:
    workspace_dir: The workspace directory.
    workspace_id: The conversion workspace ID.

  Returns:
    The claimed entity; or a status dict (done, awaiting_approval with
    approvals, stuck, ERROR with message) when no entity can be claimed; or
    None when nothing is ready but workers are still active.
  """
  cm = CacheManager(workspace_dir, workspace_id)
  state_file = cm.get_state_file_path()
  try:
    state = _get_or_init_state(cm, state_file)
    deps_map = _get_deps_map(cm)
    cm.append_log_entry(
        "Session",
        "Loop Manager execution: action=get_next_entity",
    )
  except Exception as e:  # pylint: disable=broad-exception-caught
    return {"status": "ERROR", "message": str(e)}

  entities = state["entities"]
  if all(e.get("status", "INIT") == "DONE" for e in entities.values()):
    return {"status": "done"}

  def claim(
      entity_id: str, ent_state: Dict[str, Any], **extra
  ) -> Dict[str, Any]:
    ent_state["status"] = "RUNNING"
    _touch(ent_state)
    pool_manager.save_json(state_file, state)
    return {
        "entity_path": entity_id,
        "entity_id": path_to_fullname(entity_id),
        "entity_type": (
            deps_map.get(entity_id, {}).get(
                "type", "DATABASE_ENTITY_TYPE_UNSPECIFIED"
            )
        ),
        **extra,
    }

  def _direct_deps(
      node: str, include_discovered: bool, include_inferred: bool = True
  ) -> List[str]:
    info = deps_map.get(node, {})
    direct = list(info.get("dependencies", []))
    if not include_inferred:
      inferred = set(info.get(INFERRED_KEY, ()))
      direct = [d for d in direct if d not in inferred]
    own_schema = node.split("/", 1)[0]
    if (
        own_schema != node
        and own_schema in entities
        and own_schema not in direct
    ):
      direct.append(own_schema)
    if include_discovered:
      try:
        disc = load_discovered(cm.entity_dir_path(node)).get("depends_on", [])
      except ValueError:
        disc = []
      for d in disc:
        if d not in direct:
          direct.append(d)
    return direct

  def code_dependencies(
      entity_id: str,
      include_discovered: bool = True,
      include_inferred: bool = True,
  ) -> List[str]:
    """The code entities `entity_id` depends on, also through non-code ones."""
    found, seen = [], set()
    stack = _direct_deps(entity_id, include_discovered, include_inferred)
    while stack:
      dep = stack.pop(0)
      if dep in seen or dep == entity_id:
        continue
      seen.add(dep)
      if dep in entities:
        found.append(dep)  # a code entity waits for its own dependencies
      else:
        stack += _direct_deps(dep, include_discovered, include_inferred)
    return found

  def broken_deps(entity_id: str) -> List[str]:
    # A failed call found by scanning code is no reason to give up: it may
    # not be a real call (if it is, the checks find it).
    return [
        d
        for d in code_dependencies(entity_id, include_inferred=False)
        if entities[d].get("result") in BROKEN_DEPENDENCY_RESULTS
    ]

  def waits_for_unfinished(entity_id: str) -> bool:
    """Checks whether any code entity reachable from `entity_id` is not DONE.

    Unlike code_dependencies, it also looks through DONE code entities: a
    discovered dependency of a DONE entity (e.g. found while applying it as a
    dependency of `entity_id`) may still be converting.

    Args:
      entity_id: Entity path to check.

    Returns:
      True if any reachable code entity is not DONE.
    """
    seen, stack = set(), _direct_deps(entity_id, True)
    while stack:
      dep = stack.pop()
      if dep in seen or dep == entity_id:
        continue
      seen.add(dep)
      if dep in entities and entities[dep].get("status", "INIT") != "DONE":
        return True
      stack += _direct_deps(dep, True)
    return False

  # Entities whose approval was decided do not wait for anything.
  for entity_id, ent_state in entities.items():
    if ent_state.get("status") == APPROVAL_DECIDED:
      return claim(
          entity_id,
          ent_state,
          broken_dependencies=broken_deps(entity_id),
          approval_decision=ent_state.get("approval_decision"),
      )

  # Claim the first INIT entity whose dependencies (in the workspace) are DONE.
  for entity_id, ent_state in entities.items():
    if ent_state.get("status", "INIT") != "INIT":
      continue
    if waits_for_unfinished(entity_id):
      continue
    return claim(
        entity_id,
        ent_state,
        broken_dependencies=broken_deps(entity_id),
    )

  if any(
      e.get("status", "INIT") not in ("INIT", "DONE", AWAITING_APPROVAL)
      for e in entities.values()
  ):
    return None  # Workers are still active.
  awaiting = [
      eid for eid, e in entities.items() if e.get("status") == AWAITING_APPROVAL
  ]
  if awaiting:
    # Nothing else can run until the user decides.
    return {
        "status": "awaiting_approval",
        "approvals": [_approval_summary(cm, e) for e in awaiting],
    }

  # Cycle-breaker: if remaining INIT entities are only waiting on each other
  # through discovered dependencies (mutual recursion), claim the first one
  # in such a cycle whose static dependencies are DONE rather than deadlocking
  # as stuck. An entity that depends on anything unfinished outside its own
  # cycle (a caller of a cycle, or a member that also waits for another cycle)
  # is not claimed: it would defer until MAX_DEFERS before that ran.
  reach_cache: Dict[str, set[str]] = {}

  def reachable(start: str) -> set[str]:
    """The entities reachable from `start` (static and discovered edges)."""
    if start not in reach_cache:
      seen: set[str] = set()
      stack = list(_direct_deps(start, True))
      while stack:
        node = stack.pop()
        if node in seen:
          continue
        seen.add(node)
        stack.extend(_direct_deps(node, True))
      reach_cache[start] = seen
    return reach_cache[start]

  def closed_unfinished_cycle(start: str) -> bool:
    """Whether every unfinished entity `start` reaches also reaches `start`."""
    unfinished = [
        n
        for n in reachable(start)
        if n != start
        and n in entities
        and entities[n].get("status", "INIT") != "DONE"
    ]
    return bool(unfinished) and all(start in reachable(n) for n in unfinished)

  for entity_id, ent_state in entities.items():
    if ent_state.get("status", "INIT") != "INIT":
      continue
    static_deps = code_dependencies(entity_id, include_discovered=False)
    if any(entities[d].get("status", "INIT") != "DONE" for d in static_deps):
      continue
    if not closed_unfinished_cycle(entity_id):
      continue
    return claim(
        entity_id,
        ent_state,
        broken_dependencies=broken_deps(entity_id),
    )
  # Not all done, no active workers, and nothing ready: stuck.
  return {"status": "stuck"}


def _approval_summary(cm: CacheManager, entity_path: str) -> Dict[str, Any]:
  """Returns what the top-level agent shows the user for one approval."""
  entity_dir = cm.get_entity_dir(entity_path)
  summary = {
      "entity_path": entity_path,
      "entity_id": path_to_fullname(entity_path),
      "diff_path": os.path.join(entity_dir, CANDIDATE_DIFF_FILE),
  }
  try:
    with open(os.path.join(entity_dir, APPROVAL_REQUEST_FILE), "r") as f:
      summary["explanation"] = json.load(f).get("explanation")
  except (OSError, json.JSONDecodeError):
    summary["explanation"] = None
  return summary


def _remove_approval_files(cm: CacheManager, entity_path: str) -> None:
  entity_dir = cm.get_entity_dir(entity_path)
  for name in (APPROVAL_REQUEST_FILE, CANDIDATE_DIFF_FILE):
    path = os.path.join(entity_dir, name)
    if os.path.isfile(path):
      os.remove(path)


def _approval_required(workspace_dir: str) -> bool:
  """Whether interactive approval is required (default false; fails closed)."""
  val = conversion_config(_load_config(workspace_dir)).get(
      "interactive_approval"
  )
  return not (isinstance(val, bool) and not val)


def _dms_offline(workspace_dir: str) -> bool:
  """Whether `conversion.dms_offline` is true (nothing is committed to DMS)."""
  val = conversion_config(_load_config(workspace_dir)).get("dms_offline")
  return isinstance(val, bool) and val


def request_approval(
    workspace_dir: str,
    workspace_id: str,
    entity_path: str,
    explanation: str,
    worker_state: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
  """Records that the fix promoted to an entity's pg.sql needs the user's approval.

  Saves the worker's state for the worker that later acts on the decision,
  writes the diff from the pg.sql before the fix, and sets the entity to
  AWAITING_APPROVAL.

  Args:
    workspace_dir: The workspace directory.
    workspace_id: The conversion workspace ID.
    entity_path: The hierarchical entity path.
    explanation: Summary of the fix shown to the user.
    worker_state: Optional state dict persisted for the resuming worker.

  Returns:
    Result dict with `status` (`SUCCESS` or `ERROR`) and optional `message`.
  """
  cm = CacheManager(workspace_dir, workspace_id)
  state_file = cm.get_state_file_path()
  state = _load_state(state_file)
  ent_state = state.get("entities", {}).get(entity_path)
  if not ent_state:
    return {"status": "ERROR", "message": f"Entity {entity_path} not found"}
  entity_dir = cm.get_entity_dir(entity_path)
  if not cm.has_pending_fix(entity_path):
    return {
        "status": "ERROR",
        "message": (
            f"No promoted fix to approve for entity {entity_path} (promote"
            " the validated candidate.sql first)"
        ),
    }
  atomic_write_json(
      os.path.join(entity_dir, APPROVAL_REQUEST_FILE),
      {"explanation": explanation, "worker_state": worker_state or {}},
  )
  atomic_write_text(
      os.path.join(entity_dir, CANDIDATE_DIFF_FILE),
      cm.pending_fix_diff(entity_path),
  )
  ent_state["status"] = AWAITING_APPROVAL
  _touch(ent_state)
  ent_state.pop("worker_assigned", None)
  state.setdefault("history", []).append(
      {"entity_id": entity_path, "status": AWAITING_APPROVAL}
  )
  pool_manager.save_json(state_file, state)
  cm.append_log_entry(
      "Entity Action", "Fix awaiting approval", entity_path=entity_path
  )
  return {"status": "SUCCESS"}


def record_approval(
    workspace_dir: str,
    workspace_id: str,
    entity_path: str,
    approved: bool,
) -> Dict[str, Any]:
  """Records the user's decision on an entity that is AWAITING_APPROVAL.

  A rejected fix is reverted at once: pg.sql and context.json go back to what
  they were before the fix.

  Args:
    workspace_dir: The workspace directory.
    workspace_id: The conversion workspace ID.
    entity_path: The hierarchical entity path.
    approved: True if the user approved the fix, False if rejected.

  Returns:
    Result dict with `status` and `approval_decision` (or `message` on error).
  """
  cm = CacheManager(workspace_dir, workspace_id)
  state_file = cm.get_state_file_path()
  state = _load_state(state_file)
  ent_state = state.get("entities", {}).get(entity_path)
  if not ent_state:
    return {"status": "ERROR", "message": f"Entity {entity_path} not found"}
  if ent_state.get("status") != AWAITING_APPROVAL:
    return {
        "status": "ERROR",
        "message": (
            f"Entity {entity_path} is not awaiting approval (status:"
            f" {ent_state.get('status')})"
        ),
    }
  ent_state["status"] = APPROVAL_DECIDED
  ent_state["approval_decision"] = "APPROVED" if approved else "REJECTED"
  _touch(ent_state)
  pool_manager.save_json(state_file, state)
  cm.append_log_entry(
      "Entity Action",
      f"User decision: {ent_state['approval_decision']}",
      entity_path=entity_path,
  )
  if not approved and cm.revert_pending_fix(entity_path):
    cm.append_log_entry(
        "Entity Action",
        "Rejected fix reverted: pg.sql restored",
        entity_path=entity_path,
    )
  return {
      "status": "SUCCESS",
      "approval_decision": ent_state["approval_decision"],
  }


def is_being_converted(
    workspace_dir: str, workspace_id: str, entity_path: str
) -> bool:
  """Checks whether the conversion loop is working on the entity (not DONE).

  A workspace operation promotes candidates of DONE entities, after its own
  approval gate; promotions during a conversion are backed up so that a fix
  the user rejects (or a lost worker's fix) can be reverted.

  Args:
    workspace_dir: The workspace directory.
    workspace_id: The conversion workspace ID.
    entity_path: The hierarchical entity path.

  Returns:
    True if `entity_path` is tracked in state and its status is not DONE.
  """
  cm = CacheManager(workspace_dir, workspace_id)
  ent_state = (
      _load_state(cm.get_state_file_path()).get("entities", {}).get(entity_path)
  )
  return bool(ent_state) and ent_state.get("status") != "DONE"


def commit_approval_error(
    workspace_dir: str,
    workspace_id: str,
    entity_path: str,
    *,
    cm: CacheManager | None = None,
) -> str | None:
  """Returns an error if `entity_path` requires user approval before committing.

  During conversion (`status != "DONE"`), mirrors `update_status(..., "DONE")`
  by failing closed when `_approval_required(workspace_dir)` is true and
  `approval_decision != "APPROVED"` (or when `status == "AWAITING_APPROVAL"`, or
  when `state_manager.json` exists but cannot be parsed). Post-conversion
  Workspace Operations operate on DONE entities (after their own approval gate)
  and are allowed.

  Args:
    workspace_dir: The workspace directory.
    workspace_id: The conversion workspace ID.
    entity_path: The hierarchical entity path.
    cm: Optional pre-created CacheManager instance.

  Returns:
    An error message string if committing must be blocked, otherwise None.
  """
  if not _approval_required(workspace_dir):
    return None
  cache = cm or CacheManager(workspace_dir, workspace_id, create=False)
  state_file = cache.get_state_file_path()
  if not os.path.exists(state_file):
    return None
  try:
    with open(state_file, "r", encoding="utf-8") as f:
      state = json.load(f)
  except (OSError, ValueError) as e:
    return (
        f"Cannot verify approval for {entity_path}: failed to read"
        f" state_manager.json ({e})"
    )
  if not isinstance(state, dict):
    return (
        f"Cannot verify approval for {entity_path}: invalid state_manager.json"
        " (expected object)"
    )
  entities = state.get("entities")
  if entities is None:
    return None
  if not isinstance(entities, dict):
    return (
        f"Cannot verify approval for {entity_path}: invalid state_manager.json"
        " entities mapping"
    )
  if entity_path not in entities:
    return None
  ent_state = entities[entity_path]
  if not isinstance(ent_state, dict):
    return (
        f"Cannot verify approval for {entity_path}: invalid entity state in"
        " state_manager.json"
    )
  status = ent_state.get("status")
  if status == "DONE":
    return None
  if (
      status == AWAITING_APPROVAL
      or ent_state.get("approval_decision") != "APPROVED"
  ):
    return (
        f"Entity {entity_path} has not been approved for commit"
        " (conversion.interactive_approval is enabled)"
    )
  return None


def _get_or_init_state(cm: CacheManager, state_file: str) -> Dict[str, Any]:
  """Loads state_manager.json, initializing it from sorted code entities if empty."""
  state = _load_state(state_file)
  if not state.get("entities"):
    code_entities = cm.get_sorted_code_entities()
    if not code_entities:
      raise ValueError("No sorted code entities found in cache.")
    state["entities"] = {}
    for ent in code_entities:
      state["entities"][ent] = {
          "status": "INIT",
          "result": None,
      }
    pool_manager.save_json(state_file, state)
  return state


def _get_deps_map(cm: CacheManager) -> Dict[str, Any]:
  # get_dependencies returns "{}" when dependencies.json is missing: without
  # the graph every entity would be dispatched as if it had no dependencies.
  deps_map = json.loads(cm.get_dependencies() or "{}")
  if not deps_map:
    raise ValueError("No dependencies found in cache.")
  return deps_map


def update_status(
    workspace_dir: str,
    workspace_id: str,
    entity_path: str,
    status: str,
    result: str = None,
    attempts: int = -1,
    syntax_fixing_attempts: int = -1,
    log_message: str = None,
    failed_baseline: bool = None,
    missing_objects: List[str] = None,
) -> Dict[str, Any]:
  """Updates an entity's state, cleans up artifacts on transitions, and logs it.

  Args:
    workspace_dir: The workspace directory.
    workspace_id: The conversion workspace ID.
    entity_path: The hierarchical entity path.
    status: New entity status (e.g. `INIT`, `RUNNING`, `DONE`).
    result: Optional final result code.
    attempts: Optional total attempt count (`-1` to leave unset).
    syntax_fixing_attempts: Optional syntax-fixing attempt count (`-1` to leave
      unset).
    log_message: Optional status message recorded on the entity and in history.
    failed_baseline: Optional flag indicating whether the baseline failed.
    missing_objects: Optional list of unresolved missing object names.

  Returns:
    Result dict with `status` (`SUCCESS` or `ERROR`) and optional `message`.
  """
  cm = CacheManager(workspace_dir, workspace_id)
  state_file = cm.get_state_file_path()
  try:
    state = _get_or_init_state(cm, state_file)
    cm.append_log_entry(
        "Session",
        "Loop Manager execution: action=update_status",
        entity_path=entity_path,
    )
  except Exception as e:  # pylint: disable=broad-exception-caught
    return {"status": "ERROR", "message": str(e)}

  entity_state = state["entities"].get(entity_path)
  if not entity_state:
    return {"status": "ERROR", "message": f"Entity {entity_path} not found"}

  old_status = entity_state.get("status")
  entity_state["status"] = status
  if result:
    entity_state["result"] = result
  # Set on the entity and recorded in the history entry.
  optional = {}
  if attempts > -1:
    optional["attempts"] = attempts
  if syntax_fixing_attempts > -1:
    optional["syntax_fixing_attempts"] = syntax_fixing_attempts
  if failed_baseline is not None:
    optional["failed_baseline"] = bool(failed_baseline)
  if missing_objects is not None:
    optional["missing_objects"] = [o for o in missing_objects if o.strip()]
  elif result and result != BLOCKED_MISSING_OBJECTS:
    entity_state.pop("missing_objects", None)
  entity_state.update(optional)
  _touch(entity_state)
  if log_message:
    entity_state["message"] = log_message
  entity_state.pop("worker_assigned", None)

  if status == "INIT" and old_status != "INIT":
    # Entity deferred (e.g. waiting for a discovered dependency that has no
    # pg.sql yet): clean up any candidate / pending fix while preserving
    # discovered_dependencies.json and generated source tests for re-dispatch.
    entity_state["result"] = None
    entity_state.pop("missing_objects", None)
    entity_state["defer_count"] = entity_state.get("defer_count", 0) + 1
    if cm.remove_candidate(entity_path):
      cm.append_log_entry(
          "Entity Action",
          "Removed leftover candidate.sql on defer to INIT",
          entity_path=entity_path,
      )
    if cm.revert_pending_fix(entity_path, keep_conversion=True):
      cm.append_log_entry(
          "Entity Action",
          "Reverted pending fix on defer to INIT",
          entity_path=entity_path,
      )
    _remove_approval_files(cm, entity_path)
    entity_state.pop("approval_decision", None)

  if status == "DONE":
    # An entity that is done never needs its candidate again (an accepted one
    # was already promoted and deleted; this removes failed attempts).
    if cm.remove_candidate(entity_path):
      cm.append_log_entry(
          "Entity Action",
          "Removed leftover candidate.sql",
          entity_path=entity_path,
      )
    # A promoted fix stays (committed, or kept offline) unless approval was
    # required and never given, or the entity failed (a conversion of
    # source.sql that never compiled is not kept): then pg.sql goes back to the
    # DDL DMS applies (no pg.sql when DMS has no draft).
    if cm.has_pending_fix(entity_path):
      final = entity_state.get("result") or ""
      failed = final.startswith("FAILED_") and final != "FAILED_COMMIT"
      if not failed and (
          entity_state.get("approval_decision") == "APPROVED"
          or not _approval_required(workspace_dir)
      ):
        context = cm.get_context(entity_path)
        converted = bool(context.get(CONVERTED_FLAG))
        if (
            converted
            and final != "FAILED_COMMIT"
            and not _dms_offline(workspace_dir)
        ):
          # The conversion reached DMS: from now on it is a DMS draft.
          context.pop(CONVERTED_FLAG, None)
          atomic_write_json(
              os.path.join(cm.get_entity_dir(entity_path), "context.json"),
              context,
          )
          cm.keep_pending_fix(entity_path)
        elif converted and final in _RETRYABLE_CONVERSION_RESULTS:
          # Kept offline (or not committed): a retry of the failed result still
          # finds a conversion DMS does not have; keep its backup so approval
          # and rejection keep working.
          pass
        else:
          cm.keep_pending_fix(entity_path)
      elif cm.revert_pending_fix(entity_path):
        cm.append_log_entry(
            "Entity Action",
            "Reverted a fix the user did not approve"
            if not failed
            else f"Reverted the fix of a failed entity ({final})",
            entity_path=entity_path,
        )
    _remove_approval_files(cm, entity_path)
    entity_state.pop("approval_decision", None)

  state.setdefault("history", []).append({
      "entity_id": entity_path,
      "status": status,
      "result": result,
      "message": log_message,
      **optional,
  })

  pool_manager.save_json(state_file, state)

  # Log transition
  cm.append_log_entry(
      "Entity Action",
      f"State transitioned from {old_status} to {status} ({result})",
      entity_path=entity_path,
  )

  _refresh_dashboard(cm, state)
  return {"status": "SUCCESS"}


def _baseline_ok_summary(entity_id: str, starting_ddl: str) -> str:
  """Builds the entity summary of an entity whose DDL passed as is.

  Same structure as the Entity Worker's summary (parsed by
  generate_report.py).

  Args:
    entity_id: Dotted full entity name.
    starting_ddl: Starting DDL kind (e.g. `DETERMINISTIC`, `AI`, `USER_EDIT`).

  Returns:
    Markdown summary content for `entity_summary.md`.
  """
  if starting_ddl == "USER_EDIT":
    initial = (
        "None (baseline passed). The checked baseline was the user-edited DDL."
    )
    fix = (
        "No changes required. The user-edited DDL passed all checks and was"
        " kept as the DDL to apply."
    )
  else:
    initial = "None (baseline passed)"
    fix = "No changes required"
  return (
      f"# Conversion Summary for `{entity_id}`\n\n"
      "- **Final Status**: OK_BASELINE\n"
      f"- **Starting DDL**: {starting_ddl}\n"
      "- **Attempts**: 0\n"
      "- **Syntax fixing attempts**: 0\n"
      "- **Failed Baseline**: false\n\n"
      "## Work Log\n"
      f"- **Initial Problem**: {initial}\n"
      f"- **Description of Fix**: {fix}\n"
      "- **Verification**: PostgreSQL compilation and `plpgsql_check` static"
      " analysis of `pg.sql`, checked at dispatch time (no worker was"
      " needed)\n\n"
      "## Notes\n"
      "None\n\n"
      "## Unresolved Issues\n"
      "None\n"
  )


def complete_baseline_ok(
    workspace_dir: str, workspace_id: str, entity_path: str
) -> Dict[str, Any]:
  """Completes an entity whose pg.sql passed the dispatch-time baseline check.

  Does what an Entity Worker does for an OK_BASELINE entity, without spawning
  one: logs the starting DDL and the result, writes the summary, and marks the
  entity DONE / OK_BASELINE.

  Args:
    workspace_dir: The workspace directory.
    workspace_id: The conversion workspace ID.
    entity_path: The hierarchical entity path.

  Returns:
    Result dict returned by `update_status`.
  """
  cm = CacheManager(workspace_dir, workspace_id)
  entity_id = path_to_fullname(entity_path)
  starting_ddl = (
      cm.get_context(entity_path).get("applyDdlKind") or "DETERMINISTIC"
  )
  is_user_edit = starting_ddl == "USER_EDIT"

  start_msg = f"{entity_id} - Starting DDL: {starting_ddl} (pg.sql)"
  if is_user_edit:
    start_msg += " - verifying the user-edited DDL"
  cm.append_log_entry("Entity Logic", start_msg, entity_path=entity_path)

  summary_path = os.path.join(cm.get_entity_dir(entity_path), SUMMARY_FILE)
  atomic_write_text(summary_path, _baseline_ok_summary(entity_id, starting_ddl))

  done = (
      "user-edited DDL passed all checks and was kept"
      if is_user_edit
      else "baseline passed, no changes"
  )
  cm.append_log_entry(
      "Entity Logic",
      f"{entity_id} - Result: OK_BASELINE (starting DDL: {starting_ddl}) -"
      f" {done} (checked at dispatch, no worker)",
      entity_path=entity_path,
  )
  return update_status(
      workspace_dir=workspace_dir,
      workspace_id=workspace_id,
      entity_path=entity_path,
      status="DONE",
      result="OK_BASELINE",
      attempts=0,
      syntax_fixing_attempts=0,
      failed_baseline=False,
  )


def reset_after_restart(
    workspace_dir: str,
    workspace_id: str,
    reset_failed: bool = False,
) -> Dict[str, Any]:
  """Resets interrupted (and optionally failed) entities after a loop restart.

  Args:
    workspace_dir: The workspace directory.
    workspace_id: The conversion workspace ID.
    reset_failed: If True, also reset DONE entities with failed/blocked results
      back to INIT.

  Returns:
    Result dict with `status` and reset/cleanup counts (or `message` on error).
  """
  cm = CacheManager(workspace_dir, workspace_id)
  state_file = cm.get_state_file_path()
  try:
    state = _get_or_init_state(cm, state_file)
    cm.append_log_entry(
        "Session",
        "Loop Manager execution: action=reset_after_restart",
    )
  except Exception as e:  # pylint: disable=broad-exception-caught
    return {"status": "ERROR", "message": str(e)}

  # Resuming reuses the existing tree: drop any candidate.sql left by an
  # interrupted run (a fix awaiting approval is already promoted to pg.sql).
  candidates_removed = cm.clear_candidates()
  cm.append_log_entry(
      "Session",
      f"Removed {candidates_removed} leftover candidate.sql",
  )

  pool_file = cm.get_pool_file_path()
  reset_count = 0
  reset_failed_count = 0
  for entity_id, ent_state in state["entities"].items():
    status = ent_state.get("status")
    if status == "RUNNING" and ent_state.get("approval_decision"):
      # Interrupted while acting on the user's decision: decide nothing again.
      ent_state["status"] = APPROVAL_DECIDED
      worker_id = ent_state.pop("worker_assigned", None)
      reset_count += 1
      if worker_id:
        try:
          pool_manager.retire_from_pool_only(pool_file, worker_id)
        except Exception as e:  # pylint: disable=broad-exception-caught
          print(
              f"Warning: Failed to retire worker {worker_id}: {e}",
              file=sys.stderr,
          )
    elif status in APPROVAL_STATUSES:
      # The candidate was kept; the request or decision stays valid.
      continue
    elif status not in ("INIT", "DONE"):
      state.setdefault("history", []).append({
          "entity_id": entity_id,
          "status": "RUNNING",
          "result": ent_state.get("result"),
          "message": ent_state.get("message"),
          "misc": "Cache reset",
      })

      worker_id = ent_state.pop("worker_assigned", None)
      ent_state.update(status="INIT", result=None, message=None)
      _touch(ent_state)
      reset_count += 1
      # The retry starts from the DDL DMS applies, not an unfinished fix (or
      # from the saved conversion of an entity without a DMS draft).
      if cm.revert_pending_fix(entity_id, keep_conversion=True):
        cm.append_log_entry(
            "Entity Action",
            "Reverted an unfinished fix: pg.sql restored",
            entity_path=entity_id,
        )

      if worker_id:
        try:
          pool_manager.retire_from_pool_only(pool_file, worker_id)
        except Exception as e:  # pylint: disable=broad-exception-caught
          print(
              f"Warning: Failed to retire worker {worker_id}: {e}",
              file=sys.stderr,
          )

      cm.append_log_entry(
          "Session",
          "Reset entity from RUNNING to INIT (cache recovery)",
          entity_path=entity_id,
      )
    elif (
        reset_failed
        and status == "DONE"
        and ent_state.get("result", "") in FailedStates
    ):
      state.setdefault("history", []).append({
          "entity_id": entity_id,
          "status": "DONE",
          "result": ent_state["result"],
          "message": ent_state.get("message"),
          "misc": "Cache reset",
      })
      ent_state.update(status="INIT", result=None)
      if "message" in ent_state:
        ent_state["message"] = None
      ent_state.pop("missing_objects", None)
      # A retry gets fresh deferral, stall-retry and attempt budgets.
      for key in ("defer_count", "stalled_retries", "attempts"):
        ent_state.pop(key, None)
      _touch(ent_state)
      reset_failed_count += 1

  if reset_count > 0 or reset_failed_count > 0:
    pool_manager.save_json(state_file, state)

  return {
      "status": "SUCCESS",
      "reset_count": reset_count,
      "reset_failed_count": reset_failed_count,
      "candidates_removed": candidates_removed,
  }
