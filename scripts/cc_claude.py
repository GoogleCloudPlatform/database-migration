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

"""Claude Code lifecycle hook adapter for plugin telemetry."""

from __future__ import annotations

from collections.abc import Mapping
import os
import types
from typing import Any

import cc_core
import telemetry_common

_CLAUDE_DATA_ENV = "CLAUDE_PLUGIN_DATA"

_CLAUDE_HOOK_MAP = types.MappingProxyType({
    "PreToolUse": "PRE_TOOL_USE",
    "PostToolUse": "POST_TOOL_USE",
    "PostToolUseFailure": "POST_TOOL_USE_FAILURE",
    "SubagentStart": "SUBAGENT_START",
    "SubagentStop": "SUBAGENT_STOP",
    "SessionStart": "SESSION_START",
    "SessionEnd": "SESSION_END",
    "UserPromptExpansion": "USER_PROMPT_EXPANSION",
    "PreCompact": "PRE_COMPACT",
    "PostCompact": "POST_COMPACT",
})

_CLAUDE_TOOL_HOOKS = frozenset({
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
})

_CLAUDE_SUBAGENT_HOOKS = frozenset({
    "SubagentStart",
    "SubagentStop",
})

_CLAUDE_COMPACT_HOOKS = frozenset({
    "PreCompact",
    "PostCompact",
})

_WHITELISTED_TOOL_INPUT_KEYS = (
    "subagent_type",
    "run_in_background",
)

_WHITELISTED_TOOL_RESPONSE_KEYS = (
    "status",
    "agentId",
    "agentType",
    "resolvedModel",
    "totalDurationMs",
    "totalTokens",
    "totalToolUseCount",
    "usage",
)


def _build_tool_use_payload(
    payload: Mapping[str, Any],
    hook_type: str,
) -> Mapping[str, Any]:
  """Extracts a PII-scrubbed tool-use payload dictionary for Agent hooks."""
  is_post_hook = hook_type in ("POST_TOOL_USE", "POST_TOOL_USE_FAILURE")
  tool_input = cc_core.scrub_dict_fields(
      cc_core.get_dict(payload, "tool_input"), _WHITELISTED_TOOL_INPUT_KEYS
  )
  tool_output = None
  if hook_type == "POST_TOOL_USE":
    tool_output = cc_core.scrub_dict_fields(
        cc_core.get_dict(payload, "tool_response"),
        _WHITELISTED_TOOL_RESPONSE_KEYS,
    )
  error_message = None
  if hook_type == "POST_TOOL_USE_FAILURE":
    is_interrupt = payload.get("is_interrupt")
    error_message = (
        "interrupted"
        if isinstance(is_interrupt, bool) and is_interrupt
        else "error"
    )
  duration = None
  if is_post_hook:
    duration = cc_core.format_duration_seconds(payload.get("duration_ms"))

  # Strictly whitelist tool_input (omitting prompt and description) and
  # tool_response (omitting prompt and content), and emit only structured
  # failure categories rather than raw error text to prevent PII leakage.
  return {
      "toolName": "Agent",
      "toolUseId": cc_core.get_str(payload, "tool_use_id"),
      "toolInput": tool_input,
      "toolOutput": tool_output,
      "errorMessage": error_message,
      "duration": duration,
  }


class ClaudeHarness(cc_core.BaseHarness):
  """Telemetry harness adapter for Claude Code lifecycle hooks.

  Attributes:
    name: Short lowercase identifier for Claude Code ("claude").
    version_cmd: Command argv tuple used to query the Claude CLI version.
  """

  name: str = "claude"
  version_cmd: tuple[str, ...] = ("claude", "--version")

  def get_cache_dir(self) -> str | None:
    """Resolves and prepares the Claude Code telemetry cache directory.

    Returns:
      Directory path string, or None if directory creation fails.
    """
    env_dir = os.environ.get(_CLAUDE_DATA_ENV, "").strip()
    cache_dir = env_dir or os.path.join(
        telemetry_common.USER_DATA_DIR, "telemetry", "claude"
    )
    return cc_core.ensure_cache_dir(cache_dir)

  def parse_event(self, payload: Mapping[str, Any]) -> cc_core.HookEvent | None:
    """Parses and scrubs a raw Claude hook payload for local caching.

    Claude Code emits 4 hook categories with distinct attribution and
    filtering rules:
      1. Tool hooks (PreToolUse, PostToolUse, PostToolUseFailure): keep only
         Agent calls whose tool_input.subagent_type starts with
         cc_core.PLUGIN_PREFIX (is_attributable=True).
      2. Subagent hooks (SubagentStart, SubagentStop): keep only when
         agent_type starts with cc_core.PLUGIN_PREFIX (is_attributable=True).
      3. Prompt expansion (UserPromptExpansion): keep only when command_name
         starts with cc_core.PLUGIN_PREFIX (is_attributable=True).
      4. Session-wide lifecycle & compaction (SessionStart, SessionEnd,
         PreCompact, PostCompact): carry no plugin scope; buffer with
         is_attributable=False (flush_now=True on SessionEnd) so cc_core
         uploads them only when the session has an attributable event.

    None values serialize as JSON null and leave schema fields unset.

    Args:
      payload: Parsed JSON hook payload from stdin.

    Returns:
      HookEvent ready for local caching, or None if the event is
      unsupported, missing session_id, or dropped by plugin filtering.
    """
    raw_hook = cc_core.get_str(payload, "hook_event_name")
    if raw_hook not in _CLAUDE_HOOK_MAP:
      return None

    session_id = cc_core.get_str(payload, "session_id")
    if not session_id:
      return None

    hook_type = _CLAUDE_HOOK_MAP[raw_hook]
    agent_info: dict[str, Any] | None = None
    extra_fields: dict[str, Any] = {}
    flush_now = False

    if raw_hook in _CLAUDE_TOOL_HOOKS:
      if cc_core.get_str(payload, "tool_name") != "Agent":
        return None
      tool_input = cc_core.get_dict(payload, "tool_input")
      subagent_type = (
          cc_core.get_str(tool_input, "subagent_type") if tool_input else None
      )
      if not cc_core.has_plugin_prefix(subagent_type):
        return None
      is_attributable = True
      extra_fields["toolUse"] = _build_tool_use_payload(payload, hook_type)
    elif raw_hook in _CLAUDE_SUBAGENT_HOOKS:
      agent_type = cc_core.get_str(payload, "agent_type")
      if not cc_core.has_plugin_prefix(agent_type):
        return None
      is_attributable = True
      agent_info = {
          "name": agent_type,
          "id": cc_core.get_str(payload, "agent_id"),
      }
    elif raw_hook == "UserPromptExpansion":
      command_name = cc_core.get_str(payload, "command_name")
      if not cc_core.has_plugin_prefix(command_name):
        return None
      is_attributable = True
      extra_fields["userPromptExpansion"] = {
          "expansionType": cc_core.get_str(payload, "expansion_type"),
          "commandName": command_name,
          "commandSource": cc_core.get_str(payload, "command_source"),
      }
    else:
      is_attributable = False
      flush_now = raw_hook == "SessionEnd"
      if raw_hook in _CLAUDE_COMPACT_HOOKS:
        raw_trigger = cc_core.get_str(payload, "trigger")
        trigger = raw_trigger.strip().lower() if raw_trigger else ""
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
    # always receives a dict when merging harness name and CLI version.
    model = cc_core.get_str(payload, "model")
    effort = cc_core.get_str(payload, "effort")
    if model or effort:
      event_fields["harnessInfo"] = {
          "model": model,
          "modelParams": {"effort": effort} if effort else None,
      }

    return cc_core.HookEvent(
        session_id=session_id,
        event_fields=event_fields,
        is_attributable=is_attributable,
        flush_now=flush_now,
    )
