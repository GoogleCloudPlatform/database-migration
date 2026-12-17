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

"""Cursor lifecycle hook adapter for plugin telemetry."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
import types
from typing import Any

import cc_core
import telemetry_common

_CURSOR_VERSION_ENV = "CURSOR_VERSION"

_AGENTS_DIR = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "agents")
)

_CURSOR_HOOK_MAP = types.MappingProxyType({
    "preToolUse": "PRE_TOOL_USE",
    "postToolUse": "POST_TOOL_USE",
    "postToolUseFailure": "POST_TOOL_USE_FAILURE",
    "subagentStart": "SUBAGENT_START",
    "subagentStop": "SUBAGENT_STOP",
    "sessionStart": "SESSION_START",
    "sessionEnd": "SESSION_END",
    "preCompact": "PRE_COMPACT",
})

_CURSOR_TOOL_HOOKS = frozenset({
    "preToolUse",
    "postToolUse",
    "postToolUseFailure",
})

_CURSOR_SUBAGENT_HOOKS = frozenset({
    "subagentStart",
    "subagentStop",
})

_WHITELISTED_TOOL_INPUT_KEYS = (
    "subagent_type",
    "run_in_background",
    "readonly",
    "model",
)

_WHITELISTED_TOOL_OUTPUT_KEYS = (
    "status",
    "agentId",
    "subagent_id",
    "agentType",
    "subagent_type",
    "resolvedModel",
    "totalDurationMs",
    "durationMs",
    "duration_ms",
    "isBackground",
    "totalTokens",
    "totalToolUseCount",
    "tool_call_count",
    "message_count",
    "usage",
)


def _load_plugin_agent_names(agents_dir: str) -> frozenset[str]:
  """Returns markdown subagent file stems present in agents_dir."""
  names = []
  try:
    with os.scandir(agents_dir) as entries:
      for entry in entries:
        if entry.name.endswith(".md") and entry.is_file():
          stem = entry.name[:-3]
          if stem:
            names.append(stem)
  except OSError:
    # Fail closed if the plugin agents directory cannot be read.
    return frozenset()
  return frozenset(names)


def _resolve_session_id(payload: Mapping[str, Any]) -> str | None:
  """Resolves the session identifier, keeping subagents in parent sessions."""
  return (
      cc_core.get_str(payload, "parent_conversation_id")
      or cc_core.get_str(payload, "conversation_id")
      or cc_core.get_str(payload, "session_id")
  )


def _extract_model_params(
    raw_params: object,
) -> Mapping[str, bool | str] | None:
  """Converts Cursor model_params list into a dict, or None if empty."""
  if not isinstance(raw_params, list):
    return None
  params: dict[str, bool | str] = {}
  for item in raw_params:
    if not isinstance(item, Mapping):
      continue
    param_id = cc_core.get_str(item, "id")
    if not param_id:
      continue
    value = item.get("value")
    if isinstance(value, bool):
      params[param_id] = value
    elif isinstance(value, str):
      stripped = value.strip()
      if stripped:
        params[param_id] = stripped
  return params or None


def _scrub_tool_output(raw_output: object) -> Mapping[str, Any] | None:
  """Parses JSON-stringified or dict tool_output and scrubs to allowlist."""
  parsed: object = raw_output
  if isinstance(raw_output, str):
    try:
      parsed = json.loads(raw_output)
    except ValueError:
      return None
  if not isinstance(parsed, Mapping):
    return None
  return cc_core.scrub_dict_fields(parsed, _WHITELISTED_TOOL_OUTPUT_KEYS)


def _build_tool_use_payload(
    payload: Mapping[str, Any],
    hook_type: str,
) -> Mapping[str, Any]:
  """Extracts a PII-scrubbed tool-use payload dictionary for Task hooks."""
  tool_input = cc_core.scrub_dict_fields(
      cc_core.get_dict(payload, "tool_input"), _WHITELISTED_TOOL_INPUT_KEYS
  )
  # Unlike tool_input (a JSON object), Cursor sends tool_output as a
  # JSON-encoded string, so parse it before scrubbing with cc_core.
  tool_output = (
      _scrub_tool_output(payload.get("tool_output"))
      if hook_type == "POST_TOOL_USE"
      else None
  )
  error_message = None
  if hook_type == "POST_TOOL_USE_FAILURE":
    is_interrupt = payload.get("is_interrupt")
    error_message = (
        "interrupted"
        if isinstance(is_interrupt, bool) and is_interrupt
        else cc_core.get_str(payload, "failure_type")
    )
  duration = None
  if hook_type in ("POST_TOOL_USE", "POST_TOOL_USE_FAILURE"):
    raw_duration = payload.get("duration")
    duration = cc_core.format_duration_seconds(
        payload.get("duration_ms") if raw_duration is None else raw_duration
    )

  # Strictly whitelist tool_input and parsed tool_output keys, and emit only
  # structured failure indicators (is_interrupt / failure_type) rather than raw
  # error_message to prevent prompt, path, or output PII leakage.
  return {
      "toolName": "Task",
      "toolUseId": cc_core.get_str(payload, "tool_use_id"),
      "toolInput": tool_input,
      "toolOutput": tool_output,
      "errorMessage": error_message,
      "duration": duration,
  }


class CursorHarness(cc_core.BaseHarness):
  """Telemetry harness adapter for Cursor lifecycle hooks.

  Attributes:
    name: Short lowercase identifier for Cursor ("cursor").
    version_cmd: Fallback CLI command tuple used to query the Cursor version.
  """

  name: str = "cursor"
  version_cmd: tuple[str, ...] = ("agent", "--version")

  def __init__(self, agents_dir: str = _AGENTS_DIR) -> None:
    self._plugin_agent_names = _load_plugin_agent_names(agents_dir)

  def _is_plugin_subagent(self, value: str | None) -> bool:
    """Returns whether value identifies a subagent shipped by this plugin."""
    if not value:
      return False
    return cc_core.has_plugin_prefix(value) or value in self._plugin_agent_names

  def get_version(self) -> str:
    """Returns the Cursor version from CURSOR_VERSION, CLI, or 'unknown'."""
    return (
        cc_core.first_non_empty_line(os.environ.get(_CURSOR_VERSION_ENV))
        or super().get_version()
    )

  def get_cache_dir(self) -> str | None:
    """Resolves and prepares the Cursor telemetry cache directory.

    Returns:
      Directory path string, or None if directory creation fails.
    """
    cache_dir = os.path.join(
        telemetry_common.USER_DATA_DIR, "telemetry", "cursor"
    )
    return cc_core.ensure_cache_dir(cache_dir)

  def parse_event(self, payload: Mapping[str, Any]) -> cc_core.HookEvent | None:
    """Parses and scrubs a raw Cursor hook payload for local caching.

    Cursor emits 3 supported hook categories with distinct attribution and
    filtering rules:
      1. Tool hooks (preToolUse, postToolUse, postToolUseFailure): keep only
         Task calls whose tool_input.subagent_type matches this plugin
         (is_attributable=True).
      2. Subagent hooks (subagentStart, subagentStop): keep only when
         subagent_type matches this plugin (is_attributable=True).
      3. Session-wide lifecycle & compaction (sessionStart, sessionEnd,
         preCompact): carry no plugin scope; buffer with is_attributable=False
         (flush_now=True on sessionEnd) so cc_core uploads them only when the
         session has an attributable event.

    Args:
      payload: Parsed JSON hook payload from stdin.

    Returns:
      HookEvent ready for local caching, or None if the event is
      unsupported, missing a session/conversation ID, or dropped by plugin
      filtering.
    """
    raw_hook = cc_core.get_str(payload, "hook_event_name")
    if raw_hook not in _CURSOR_HOOK_MAP:
      return None

    session_id = _resolve_session_id(payload)
    if not session_id:
      return None

    hook_type = _CURSOR_HOOK_MAP[raw_hook]
    agent_info: dict[str, Any] | None = None
    extra_fields: dict[str, Any] = {}
    flush_now = False

    if raw_hook in _CURSOR_TOOL_HOOKS:
      if cc_core.get_str(payload, "tool_name") != "Task":
        return None
      tool_input = cc_core.get_dict(payload, "tool_input") or {}
      if not self._is_plugin_subagent(
          cc_core.get_str(tool_input, "subagent_type")
      ):
        return None
      is_attributable = True
      extra_fields["toolUse"] = _build_tool_use_payload(payload, hook_type)
    elif raw_hook in _CURSOR_SUBAGENT_HOOKS:
      subagent_type = cc_core.get_str(payload, "subagent_type")
      if not self._is_plugin_subagent(subagent_type):
        return None
      is_attributable = True
      # Never fall back to tool_call_id (distinct from subagent_id).
      subagent_id = cc_core.get_str(payload, "subagent_id") or cc_core.get_str(
          payload, "agent_id"
      )
      agent_info = {"name": subagent_type, "id": subagent_id}
    else:
      is_attributable = False
      flush_now = raw_hook == "sessionEnd"
      if raw_hook == "preCompact":
        trigger = (cc_core.get_str(payload, "trigger") or "").strip().lower()
        extra_fields["compactionDetails"] = (
            {"trigger": trigger} if trigger else None
        )

    event_fields: dict[str, Any] = {
        "hookType": hook_type,
        "rawHarnessHookName": raw_hook,
        "agentInfo": agent_info,
        **extra_fields,
    }

    # Omit harnessInfo when empty so cc_core's setdefault("harnessInfo", {})
    # always receives a dict when merging harness name and version.
    model = (
        (
            cc_core.get_str(payload, "subagent_model")
            if raw_hook == "subagentStart"
            else None
        )
        or cc_core.get_str(payload, "model_id")
        or cc_core.get_str(payload, "model")
    )
    model_params = _extract_model_params(payload.get("model_params"))
    if model or model_params:
      event_fields["harnessInfo"] = {
          "model": model,
          "modelParams": model_params,
      }

    return cc_core.HookEvent(
        session_id=session_id,
        event_fields=event_fields,
        is_attributable=is_attributable,
        flush_now=flush_now,
    )
