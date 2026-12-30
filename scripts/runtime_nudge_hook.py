#!/usr/bin/env python3
"""PreInvocation and Stop lifecycle hooks for Hermes Kit runtime nudges.

Implements two lightweight, fail-open, pure-stdlib runtime nudges:
  1. Periodic / pre-compression memory flush nudge (`PreInvocation`, gated on
     `invocationNum == 0` and deduplicated per step-count bucket).
  2. Post-task skill-forge nudge (`Stop` records a pending nudge after a
     complex multi-tool turn, delivered on the next `PreInvocation`, or
     optionally forces an immediate continuation when HERMES_STOP_FORCE_REVIEW=1).

Emits strict protojson-compatible JSON objects on stdout and always exits 0.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from typing import Any

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import memory_store  # noqa: E402

DEFAULT_STATE_FILE = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/hook_state.json"
)
MAX_STATE_ENTRIES = 200
DEFAULT_MEMORY_NUDGE_STEPS = 35
MIN_MEMORY_NUDGE_STEPS = 5
DEFAULT_MEMORY_NUDGE_TOKENS = 100_000
MIN_MEMORY_NUDGE_TOKENS = 10_000
TAIL_READ_BYTES = 131_072
DEFAULT_SKILL_NUDGE_TOOL_STEPS = 12
MIN_SKILL_NUDGE_TOOL_STEPS = 3


def _is_truthy(val: str) -> bool:
    return (val or "").strip().lower() in ("1", "true", "yes", "on")


def _is_falsy(val: str) -> bool:
    return (val or "").strip().lower() in ("0", "false", "no", "off")


def _int_env(name: str, default: int, minimum: int) -> int:
    raw = os.environ.get(name, "").strip()
    if raw:
        try:
            return max(minimum, int(raw))
        except ValueError:
            pass
    return default


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _read_stdin_safely() -> dict[str, Any]:
    try:
        raw = sys.stdin.read()
        if raw and raw.strip():
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
    except Exception:
        pass
    return {}


def _state_file_path(payload: dict[str, Any]) -> str:
    override = os.environ.get("HERMES_HOOK_STATE_FILE", "").strip()
    if override:
        return os.path.expanduser(override)
    artifact_dir = str(payload.get("artifactDirectoryPath") or "").strip()
    if artifact_dir:
        return os.path.join(artifact_dir, "scratch", ".hermes_hook_state.json")
    return DEFAULT_STATE_FILE


def _load_state(path: str) -> dict[str, Any]:
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_state(path: str, state: dict[str, Any]) -> None:
    if len(state) > MAX_STATE_ENTRIES:
        ordered = sorted(
            state.items(),
            key=lambda kv: str((kv[1] or {}).get("updated_at", "")) if isinstance(kv[1], dict) else "",
            reverse=True,
        )[:MAX_STATE_ENTRIES]
        state = dict(ordered)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def _emit(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _analyze_last_turn(transcript_path: str) -> tuple[int, int, bool]:
    """Return (last_user_step, tool_steps_since_user, already_forged)."""
    last_user_step = -1
    entries: list[dict[str, Any]] = []
    with open(transcript_path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            entries.append(entry)
            if entry.get("type") == "USER_INPUT":
                step_idx = entry.get("step_index")
                if isinstance(step_idx, int):
                    last_user_step = step_idx

    planner_tool_calls = 0
    generic_steps = 0
    already_forged = False

    for entry in entries:
        step_idx = entry.get("step_index")
        if last_user_step >= 0 and isinstance(step_idx, int) and step_idx <= last_user_step:
            continue
        etype = entry.get("type")
        if etype == "PLANNER_RESPONSE":
            tcs = entry.get("tool_calls")
            if isinstance(tcs, list):
                planner_tool_calls += len(tcs)
                for tc in tcs:
                    if not isinstance(tc, dict):
                        continue
                    tc_name = str(tc.get("name") or "")
                    tc_args = tc.get("args")
                    if tc_name == "skill_manage":
                        already_forged = True
                    elif tc_name in ("call_mcp_tool", "mcp_tool") and isinstance(tc_args, dict):
                        if str(tc_args.get("ToolName") or "") == "skill_manage":
                            already_forged = True
                    elif isinstance(tc_args, dict):
                        raw_args = json.dumps(tc_args, ensure_ascii=False)
                        if tc_name in ("write_file", "edit_file") and "SKILL.md" in raw_args:
                            already_forged = True
                        elif "skill_manage" in raw_args and tc_name in ("call_mcp_tool",):
                            already_forged = True
        elif etype == "GENERIC":
            generic_steps += 1

    tool_steps = planner_tool_calls if planner_tool_calls > 0 else generic_steps
    return last_user_step, tool_steps, already_forged


def _token_bucket_size() -> int:
    raw = os.environ.get("HERMES_MEMORY_NUDGE_TOKENS", "").strip()
    if raw:
        try:
            val = int(raw)
        except ValueError:
            return DEFAULT_MEMORY_NUDGE_TOKENS
        if val <= 0:
            return 0
        return max(MIN_MEMORY_NUDGE_TOKENS, val)
    return DEFAULT_MEMORY_NUDGE_TOKENS


def _read_latest_context_tokens(transcript_path: str) -> tuple[int, int, int]:
    """Return (context_tokens, input_tokens, cache_read_tokens) from transcript tail."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return 0, 0, 0
    try:
        file_size = os.path.getsize(transcript_path)
        if file_size <= 0:
            return 0, 0, 0
        with open(transcript_path, "rb") as fh:
            offset = max(0, file_size - TAIL_READ_BYTES)
            fh.seek(offset)
            chunk = fh.read()
        lines = chunk.decode("utf-8", errors="replace").splitlines()
        if offset > 0 and lines:
            lines = lines[1:]
        for line in reversed(lines):
            raw = line.strip()
            if not raw:
                continue
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            if entry.get("type") != "PLANNER_RESPONSE":
                continue
            if "input_tokens" not in entry and "cache_read_tokens" not in entry:
                continue
            inp = entry.get("input_tokens")
            cache = entry.get("cache_read_tokens")
            in_tok = int(inp) if isinstance(inp, (int, float)) and not isinstance(inp, bool) else 0
            cache_tok = int(cache) if isinstance(cache, (int, float)) and not isinstance(cache, bool) else 0
            total = max(0, in_tok) + max(0, cache_tok)
            if total > 0:
                return total, max(0, in_tok), max(0, cache_tok)
    except Exception:
        return 0, 0, 0
    return 0, 0, 0


def _handle_pre_invocation(payload: dict[str, Any]) -> dict[str, Any]:
    invocation_num = payload.get("invocationNum")
    if invocation_num is None:
        return {}
    try:
        if int(invocation_num) != 0:
            return {}
    except (TypeError, ValueError):
        return {}

    conv_id = str(payload.get("conversationId") or "default").strip() or "default"
    state_path = _state_file_path(payload)
    state = _load_state(state_path)
    conv_state = state.get(conv_id)
    if not isinstance(conv_state, dict):
        conv_state = {}

    notes: list[str] = []
    dirty = False

    # 1. Periodic / pre-compression memory flush nudge (steps OR real context tokens)
    try:
        initial_steps = int(payload.get("initialNumSteps") or 0)
    except (TypeError, ValueError):
        initial_steps = 0
    step_bucket_size = _int_env(
        "HERMES_MEMORY_NUDGE_STEPS", DEFAULT_MEMORY_NUDGE_STEPS, MIN_MEMORY_NUDGE_STEPS
    )
    step_bucket = initial_steps // step_bucket_size if step_bucket_size > 0 else 0
    last_step_bucket = int(conv_state.get("last_memory_bucket") or 0)
    step_triggered = step_bucket >= 1 and step_bucket > last_step_bucket

    transcript_path = str(payload.get("transcriptPath") or "").strip()
    context_tokens, _, _ = _read_latest_context_tokens(transcript_path)
    tok_bucket_size = _token_bucket_size()
    token_bucket = (
        context_tokens // tok_bucket_size if (tok_bucket_size > 0 and context_tokens > 0) else 0
    )
    last_token_bucket = int(conv_state.get("last_token_bucket") or 0)
    token_triggered = token_bucket >= 1 and token_bucket > last_token_bucket

    if step_triggered or token_triggered:
        conv_state["last_memory_bucket"] = max(last_step_bucket, step_bucket)
        conv_state["last_token_bucket"] = max(last_token_bucket, token_bucket)
        dirty = True
        mem_usage = ""
        try:
            mem_stats = memory_store.curated_memory_stats("memory")
            user_stats = memory_store.curated_memory_stats("user")
            mem_usage = (
                f" (MEMORY.md: {mem_stats['percent']}% [{mem_stats['chars']}/{mem_stats['limit']} chars], "
                f"USER.md: {user_stats['percent']}% [{user_stats['chars']}/{user_stats['limit']} chars])"
            )
        except Exception:
            pass
        trigger_parts = [f"step {initial_steps}"]
        if context_tokens > 0:
            trigger_parts.append(f"~{max(1, context_tokens // 1000)}k context tokens")
        notes.append(
            f"Memory flush check at {', '.join(trigger_parts)}{mem_usage}: "
            "before context compaction or wrapping up, save any new durable user preferences, "
            "environment conventions, key decisions, or pitfalls via `memory(action=\"add\"|\"replace\", ...)` "
            "(or `memory_save(...)` for overflow notes). Never save secrets. Skip silently if nothing durable emerged."
        )

    # 2. Queued skill-forge nudge from a completed complex turn
    pending_skill = conv_state.pop("pending_skill_nudge", None)
    if isinstance(pending_skill, dict):
        dirty = True
        t_steps = int(pending_skill.get("tool_steps") or 0)
        notes.append(
            f"Skill forge check: the previous turn executed {t_steps} tool steps. "
            "If it solved a repeatable, multi-step workflow, consider capturing or patching a reusable "
            "skill with `skill_manage(action=\"create\"|\"patch\", ...)` (or suggest it briefly to the user). "
            "Skip silently if it was a one-off task."
        )

    if dirty:
        conv_state["updated_at"] = _now_iso()
        state[conv_id] = conv_state
        _save_state(state_path, state)

    if not notes:
        return {}

    body = "<hermes_runtime_nudge>\n" + "\n\n".join(notes) + "\n</hermes_runtime_nudge>"
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": body,
                }
            }
        ]
    }


def _handle_stop(payload: dict[str, Any]) -> dict[str, Any]:
    if _is_falsy(os.environ.get("HERMES_SKILL_NUDGE_ENABLED", "1")):
        return {}
    if payload.get("terminationReason") != "NO_TOOL_CALL":
        return {}
    if not payload.get("fullyIdle", True):
        return {}
    if payload.get("continuationActive", False):
        return {}

    transcript_path = str(payload.get("transcriptPath") or "").strip()
    if not transcript_path or not os.path.isfile(transcript_path):
        return {}

    last_user_step, tool_steps, already_forged = _analyze_last_turn(transcript_path)
    threshold = _int_env(
        "HERMES_SKILL_NUDGE_TOOL_STEPS",
        DEFAULT_SKILL_NUDGE_TOOL_STEPS,
        MIN_SKILL_NUDGE_TOOL_STEPS,
    )
    if tool_steps < threshold or already_forged:
        return {}

    conv_id = str(payload.get("conversationId") or "default").strip() or "default"
    state_path = _state_file_path(payload)
    state = _load_state(state_path)
    conv_state = state.get(conv_id)
    if not isinstance(conv_state, dict):
        conv_state = {}

    last_nudged_user_step = int(conv_state.get("last_skill_nudge_user_step", -1))
    if last_user_step >= 0 and last_user_step <= last_nudged_user_step:
        return {}

    if last_user_step >= 0:
        conv_state["last_skill_nudge_user_step"] = last_user_step
    conv_state["updated_at"] = _now_iso()

    if _is_truthy(os.environ.get("HERMES_STOP_FORCE_REVIEW", "0")):
        state[conv_id] = conv_state
        _save_state(state_path, state)
        reason = (
            f"<hermes_skill_nudge>\n"
            f"This turn executed {tool_steps} tool steps without updating any skill. "
            "Briefly evaluate whether a durable, repeatable workflow should be saved or patched "
            "via `skill_manage(action=\"create\"|\"patch\", ...)` (never secrets). "
            "If it was a one-off task, conclude concisely without modifying skills.\n"
            f"</hermes_skill_nudge>"
        )
        return {"decision": "continue", "reason": reason}

    conv_state["pending_skill_nudge"] = {
        "tool_steps": tool_steps,
        "user_step": last_user_step,
    }
    state[conv_id] = conv_state
    _save_state(state_path, state)
    return {}


def main() -> None:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--event", default="")
    args, _ = parser.parse_known_args()

    try:
        if _is_truthy(os.environ.get("HERMES_DISABLE_NUDGES", "0")):
            _emit({})
            return
        payload = _read_stdin_safely()
        event = (args.event or str(payload.get("hookEventName") or "")).strip()
        if event == "PreInvocation":
            _emit(_handle_pre_invocation(payload))
        elif event == "Stop":
            _emit(_handle_stop(payload))
        else:
            _emit({})
    except Exception:
        _emit({})


if __name__ == "__main__":
    main()
