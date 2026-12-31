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

import _fs_utils  # noqa: E402
import loop_control  # noqa: E402
import memory_store  # noqa: E402
import review_queue  # noqa: E402
import session_start_hook  # noqa: E402

DEFAULT_STATE_FILE = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/hook_state.json"
)
MAX_STATE_ENTRIES = 200
DEFAULT_MEMORY_NUDGE_STEPS = 35
MIN_MEMORY_NUDGE_STEPS = 5
DEFAULT_MEMORY_NUDGE_TOKENS = 100_000
MIN_MEMORY_NUDGE_TOKENS = 10_000
TAIL_READ_BYTES = 524_288
DEFAULT_SKILL_NUDGE_TOOL_STEPS = 12
MIN_SKILL_NUDGE_TOOL_STEPS = 3


def _escape_untrusted(text: str) -> str:
    scrubbed = session_start_hook._escape_memory_tags(str(text or ""))
    return (
        scrubbed.replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("\uff1c", "&lt;")
        .replace("\uff1e", "&gt;")
        .replace("\ufe64", "&lt;")
        .replace("\ufe65", "&gt;")
    )


def _is_truthy(val: str) -> bool:
    return (val or "").strip().lower() in ("1", "true", "yes", "on")


def _is_falsy(val: str) -> bool:
    return (val or "").strip().lower() in ("0", "false", "no", "off")


def _background_review_mode() -> str:
    raw = os.environ.get("HERMES_BACKGROUND_REVIEW", "auto").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return "off"
    if raw in ("1", "true", "yes", "on", "daemon"):
        return "on"
    return "auto"


def _should_use_background_review() -> bool:
    mode = _background_review_mode()
    if mode == "off":
        return False
    if mode == "on":
        return True
    return review_queue.is_daemon_alive()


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
    _fs_utils.atomic_write_json(path, state, mode=0o600)


def _emit(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _read_tail_lines(path: str, max_bytes: int) -> list[str]:
    import stat
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, open_flags)
    try:
        st = os.fstat(fd)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return []
        file_size = st.st_size
        offset = max(0, file_size - max_bytes)
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            if offset > 0:
                fh.seek(offset)
            raw_lines = fh.read(max_bytes + 1).decode("utf-8", errors="replace").split("\n")
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if offset > 0 and len(raw_lines) > 1:
        raw_lines = raw_lines[1:]
    return raw_lines


def _analyze_last_turn(transcript_path: str) -> tuple[int, int, int, bool]:
    """Return (last_user_step, max_step, tool_steps_since_user, already_forged)."""
    last_user_step = -1
    max_step = 0
    entries: list[dict[str, Any]] = []
    max_read_bytes = 2 * 1024 * 1024
    raw_lines = _read_tail_lines(transcript_path, max_read_bytes)
    for line in raw_lines:
        line = line.rstrip("\r").strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        entries.append(entry)
        step_idx = entry.get("step_index")
        if isinstance(step_idx, int) and not isinstance(step_idx, bool) and step_idx > max_step:
            max_step = step_idx
        if entry.get("type") == "USER_INPUT":
            if isinstance(step_idx, int) and not isinstance(step_idx, bool):
                last_user_step = step_idx

    last_user_pos = -1
    for idx_e, entry in enumerate(entries):
        if entry.get("type") == "USER_INPUT":
            last_user_pos = idx_e
    turn_entries = entries[last_user_pos + 1 :] if last_user_pos >= 0 else entries

    planner_tool_calls = 0
    generic_steps = 0
    already_forged = False

    for entry in turn_entries:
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
                    if (tc_name == "skill_manage" or tc_name.endswith("_skill_manage")) and isinstance(tc_args, dict):
                        sm_act = str(tc_args.get("action") or "").strip().lower()
                        if sm_act in ("create", "patch", "write_file"):
                            already_forged = True
                    elif tc_name in ("call_mcp_tool", "mcp_tool") and isinstance(tc_args, dict):
                        tn = str(tc_args.get("ToolName") or "")
                        if tn == "skill_manage" or tn.endswith("_skill_manage"):
                            mcp_args = tc_args.get("Arguments")
                            if isinstance(mcp_args, str):
                                try:
                                    mcp_args = json.loads(mcp_args)
                                except Exception:
                                    mcp_args = None
                            if isinstance(mcp_args, dict):
                                sm_act = str(mcp_args.get("action") or "").strip().lower()
                                if sm_act in ("create", "patch", "write_file"):
                                    already_forged = True
                    elif isinstance(tc_args, dict):
                        if tc_name in ("write_file", "edit_file"):
                            target_path = str(tc_args.get("Path") or tc_args.get("path") or "")
                            if os.path.basename(target_path) == "SKILL.md":
                                already_forged = True
        elif etype == "GENERIC":
            generic_steps += 1

    tool_steps = planner_tool_calls if planner_tool_calls > 0 else generic_steps
    return last_user_step, max_step, tool_steps, already_forged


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
        lines = _read_tail_lines(transcript_path, TAIL_READ_BYTES)
        for line in reversed(lines):
            raw = line.rstrip("\r").strip()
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
    transcript_path = str(payload.get("transcriptPath") or "").strip()
    conv_id = str(payload.get("conversationId") or "default").strip() or "default"

    # A. Real /stop termination (runs ALWAYS, even for background reviews or disabled nudges)
    cancel = loop_control.consume_cancel(conv_id)
    if cancel:
        loop_control.clear_steer(conv_id)
        return {
            "injectSteps": [
                {
                    "errorMessage": {
                        "userMessage": str(cancel.get("reason") or "Stopped via /stop.")
                    }
                }
            ],
            "terminationBehavior": "terminate",
        }

    is_auth_review = loop_control.is_background_review(conv_id)
    if is_auth_review:
        return {}

    steps: list[dict[str, Any]] = []

    # B. Mid-loop steering messages (runs on ANY invocationNum; never suppressed by user transcript text)
    steers = loop_control.pop_steer_messages(conv_id)
    if steers:
        steer_text = "\n\n".join(str(s.get("text") or "").strip() for s in steers if s.get("text"))
        if steer_text:
            steps.append(
                {
                    "userMessage": "[Mid-loop steering update from user]:\n" + steer_text,
                }
            )

    if (
        _is_truthy(os.environ.get("HERMES_NO_REVIEW", "0"))
        or loop_control.is_no_review(conv_id)
        or (transcript_path and review_queue.is_background_review_transcript(transcript_path))
    ):
        return {"injectSteps": steps} if steps else {}

    if _is_truthy(os.environ.get("HERMES_DISABLE_NUDGES", "0")):
        return {"injectSteps": steps} if steps else {}

    state_path = _state_file_path(payload)
    notes: list[str] = []
    try:
        with _fs_utils.file_lock(state_path):
            state = _load_state(state_path)
            conv_state = state.get(conv_id)
            if not isinstance(conv_state, dict):
                conv_state = {}

            dirty = False

            # C. Stuck-loop breaker warning (runs on ANY invocationNum)
            pending_stuck = conv_state.pop("pending_stuck_loop_nudge", None)
            if isinstance(pending_stuck, dict):
                dirty = True
                s_tool = _escape_untrusted(str(pending_stuck.get("tool") or "tool"))
                try:
                    s_streak = int(pending_stuck.get("streak") or 3)
                except (TypeError, ValueError):
                    s_streak = 3
                s_err = _escape_untrusted(str(pending_stuck.get("error") or ""))
                steps.append(
                    {
                        "systemMessage": {
                            "systemMessage": (
                                "<hermes_loop_breaker>\n"
                                f"Stuck-loop warning: tool `{s_tool}` failed {s_streak} times in a row "
                                f"with the same untrusted tool error output ({s_err}). Pause, re-examine your assumptions, "
                                "inspect actual state/logs, or switch strategy instead of repeating the same call.\n"
                                "</hermes_loop_breaker>"
                            )
                        }
                    }
                )

            # D. Turn-start memory flush & skill-forge nudges (invocationNum == 0 only)
            invocation_num = payload.get("invocationNum")
            is_turn_start = False
            if invocation_num is not None:
                try:
                    is_turn_start = int(invocation_num) == 0
                except (TypeError, ValueError):
                    is_turn_start = False

            if is_turn_start:
                # 0. Emergency memory flush queued when previous turn hit hard cap offline
                pending_mem = conv_state.pop("pending_memory_nudge", None)
                if isinstance(pending_mem, dict):
                    dirty = True
                    p_reason = _escape_untrusted(str(pending_mem.get("reason") or "hard limit"))
                    notes.append(
                        f"Emergency memory flush check: the previous turn stopped due to `{p_reason}`. "
                        "Save any durable facts, decisions, or pitfalls via `memory(action=\"add\"|\"replace\", ...)` "
                        "(or `memory_save(...)` for overflow notes) before continuing. Never save secrets."
                    )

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
                    try:
                        t_steps = int(pending_skill.get("tool_steps") or 0)
                    except (TypeError, ValueError):
                        t_steps = 0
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
    except Exception:
        # Never drop already-popped mid-loop steering messages if state_path fails.
        notes = []

    if notes:
        body = "<hermes_runtime_nudge>\n" + "\n\n".join(notes) + "\n</hermes_runtime_nudge>"
        steps.append({"systemMessage": {"systemMessage": body}})

    if not steps:
        return {}
    return {"injectSteps": steps}


def _handle_post_invocation(payload: dict[str, Any]) -> dict[str, Any]:
    transcript_path = str(payload.get("transcriptPath") or "").strip()
    conv_id = str(payload.get("conversationId") or "default").strip() or "default"
    cancel = loop_control.consume_cancel(conv_id)
    if cancel:
        loop_control.clear_steer(conv_id)
        return {
            "injectSteps": [
                {
                    "errorMessage": {
                        "userMessage": str(cancel.get("reason") or "Stopped via /stop.")
                    }
                }
            ],
            "terminationBehavior": "terminate",
        }

    if loop_control.is_background_review(conv_id):
        return {}

    steers = loop_control.pop_steer_messages(conv_id)
    if steers:
        steer_text = "\n\n".join(str(s.get("text") or "").strip() for s in steers if s.get("text"))
        if steer_text:
            return {
                "injectSteps": [
                    {
                        "userMessage": "[Mid-loop steering update from user]:\n" + steer_text,
                    }
                ],
                "terminationBehavior": "force_continue",
            }
    return {}


def _handle_stop(payload: dict[str, Any]) -> dict[str, Any]:
    if (
        _is_truthy(os.environ.get("HERMES_DISABLE_NUDGES", "0"))
        or _is_truthy(os.environ.get("HERMES_NO_REVIEW", "0"))
    ):
        return {}
    term_reason = str(payload.get("terminationReason") or "")
    transcript_path = str(payload.get("transcriptPath") or "").strip()
    if not transcript_path or not os.path.isfile(transcript_path):
        return {}
    conv_id = str(payload.get("conversationId") or "default").strip() or "default"
    if (
        loop_control.is_background_review(conv_id)
        or loop_control.is_no_review(conv_id)
        or review_queue.is_background_review_transcript(transcript_path)
    ):
        return {}

    # Emergency memory flush on hard cap stops (never force continue here)
    if term_reason in ("MAX_TOKEN_BUDGET_EXCEEDED", "MAX_INVOCATIONS"):
        if _background_review_mode() != "off":
            last_user_step, _, tool_steps, _ = _analyze_last_turn(transcript_path)
            context_tokens, _, _ = _read_latest_context_tokens(transcript_path)
            conv_id = str(payload.get("conversationId") or "default").strip() or "default"
            enqueued_ok = False
            if _should_use_background_review():
                try:
                    digest = review_queue.extract_turn_digest(transcript_path)
                    review_queue.enqueue_review(
                        conv_id=conv_id,
                        review_type="memory",
                        transcript_path=transcript_path,
                        user_step=last_user_step,
                        tool_steps=tool_steps,
                        context_tokens=context_tokens,
                        digest=digest,
                    )
                    enqueued_ok = True
                except Exception:
                    enqueued_ok = False
            if not enqueued_ok:
                state_path = _state_file_path(payload)
                with _fs_utils.file_lock(state_path):
                    state = _load_state(state_path)
                    conv_state = state.get(conv_id)
                    if not isinstance(conv_state, dict):
                        conv_state = {}
                    conv_state["pending_memory_nudge"] = {
                        "reason": term_reason,
                        "context_tokens": context_tokens,
                    }
                    conv_state["updated_at"] = _now_iso()
                    state[conv_id] = conv_state
                    _save_state(state_path, state)
        return {}

    if term_reason != "NO_TOOL_CALL":
        return {}
    if not payload.get("fullyIdle", True):
        return {}
    if payload.get("continuationActive", False):
        return {}

    last_user_step, max_step, tool_steps, already_forged = _analyze_last_turn(transcript_path)
    context_tokens, _, _ = _read_latest_context_tokens(transcript_path)
    threshold = _int_env(
        "HERMES_SKILL_NUDGE_TOOL_STEPS",
        DEFAULT_SKILL_NUDGE_TOOL_STEPS,
        MIN_SKILL_NUDGE_TOOL_STEPS,
    )
    step_bucket_size = _int_env(
        "HERMES_MEMORY_NUDGE_STEPS", DEFAULT_MEMORY_NUDGE_STEPS, MIN_MEMORY_NUDGE_STEPS
    )
    tok_bucket_size = _token_bucket_size()
    use_bg_review = _should_use_background_review()
    force_review = _is_truthy(os.environ.get("HERMES_STOP_FORCE_REVIEW", "0"))
    skill_enabled = not _is_falsy(os.environ.get("HERMES_SKILL_NUDGE_ENABLED", "1"))

    conv_id = str(payload.get("conversationId") or "default").strip() or "default"
    state_path = _state_file_path(payload)
    # Decide whether to extract turn digest BEFORE acquiring file_lock
    need_digest = False
    with _fs_utils.file_lock(state_path):
        state = _load_state(state_path)
        conv_state = state.get(conv_id)
        if not isinstance(conv_state, dict):
            conv_state = {}
        last_nudged_user_step = int(conv_state.get("last_skill_nudge_user_step", -1))
        last_nudged_max_step = int(conv_state.get("last_skill_nudge_max_step", -1))
        step_dedup_ok = (
            (last_user_step > last_nudged_user_step)
            if last_user_step >= 0
            else (max_step > last_nudged_max_step)
        )
        skill_due = (
            skill_enabled
            and tool_steps >= threshold
            and not already_forged
            and step_dedup_ok
        )
        step_bucket = max_step // step_bucket_size if step_bucket_size > 0 else 0
        last_step_bucket = int(conv_state.get("last_memory_bucket") or 0)
        step_triggered = step_bucket >= 1 and step_bucket > last_step_bucket
        token_bucket = (
            context_tokens // tok_bucket_size if (tok_bucket_size > 0 and context_tokens > 0) else 0
        )
        last_token_bucket = int(conv_state.get("last_token_bucket") or 0)
        token_triggered = token_bucket >= 1 and token_bucket > last_token_bucket
        memory_due = step_triggered or token_triggered
        need_digest = bool((skill_due or memory_due) and use_bg_review and not (skill_due and force_review))

    pre_digest = ""
    if need_digest:
        try:
            pre_digest = review_queue.extract_turn_digest(transcript_path)
        except Exception:
            pre_digest = ""

    with _fs_utils.file_lock(state_path):
        state = _load_state(state_path)
        conv_state = state.get(conv_id)
        if not isinstance(conv_state, dict):
            conv_state = {}

        last_nudged_user_step = int(conv_state.get("last_skill_nudge_user_step", -1))
        last_nudged_max_step = int(conv_state.get("last_skill_nudge_max_step", -1))
        step_dedup_ok = (
            (last_user_step > last_nudged_user_step)
            if last_user_step >= 0
            else (max_step > last_nudged_max_step)
        )
        skill_due = (
            skill_enabled
            and tool_steps >= threshold
            and not already_forged
            and step_dedup_ok
        )

        # Check if memory threshold was crossed for silent background review
        step_bucket = max_step // step_bucket_size if step_bucket_size > 0 else 0
        last_step_bucket = int(conv_state.get("last_memory_bucket") or 0)
        step_triggered = step_bucket >= 1 and step_bucket > last_step_bucket
        token_bucket = (
            context_tokens // tok_bucket_size if (tok_bucket_size > 0 and context_tokens > 0) else 0
        )
        last_token_bucket = int(conv_state.get("last_token_bucket") or 0)
        token_triggered = token_bucket >= 1 and token_bucket > last_token_bucket
        memory_due = step_triggered or token_triggered

        if skill_due and force_review:
            if last_user_step >= 0:
                conv_state["last_skill_nudge_user_step"] = last_user_step
            conv_state["last_skill_nudge_max_step"] = max(last_nudged_max_step, max_step)
            conv_state["updated_at"] = _now_iso()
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

        if (skill_due or memory_due) and use_bg_review:
            if skill_due and memory_due:
                review_type = "both"
            elif skill_due:
                review_type = "skill"
            else:
                review_type = "memory"

            enqueued_ok = False
            try:
                review_queue.enqueue_review(
                    conv_id=conv_id,
                    review_type=review_type,
                    transcript_path=transcript_path,
                    user_step=last_user_step,
                    tool_steps=tool_steps,
                    context_tokens=context_tokens,
                    digest=pre_digest,
                )
                enqueued_ok = True
            except Exception:
                enqueued_ok = False
            if enqueued_ok:
                if skill_due:
                    if last_user_step >= 0:
                        conv_state["last_skill_nudge_user_step"] = last_user_step
                    conv_state["last_skill_nudge_max_step"] = max(last_nudged_max_step, max_step)
                if memory_due:
                    conv_state["last_memory_bucket"] = max(last_step_bucket, step_bucket)
                    conv_state["last_token_bucket"] = max(last_token_bucket, token_bucket)
                conv_state["updated_at"] = _now_iso()
                state[conv_id] = conv_state
                _save_state(state_path, state)
                return {}
            # Fall through to pending_skill_nudge if skill_due and queue enqueue failed
            if not skill_due:
                return {}

        if not skill_due:
            return {}

        if last_user_step >= 0:
            conv_state["last_skill_nudge_user_step"] = last_user_step
        conv_state["last_skill_nudge_max_step"] = max(last_nudged_max_step, max_step)
        conv_state["updated_at"] = _now_iso()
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
        payload = _read_stdin_safely()
        event = (args.event or str(payload.get("hookEventName") or "")).strip()
        if event == "PreInvocation":
            _emit(_handle_pre_invocation(payload))
        elif event == "PostInvocation":
            _emit(_handle_post_invocation(payload))
        elif event == "Stop":
            _emit(_handle_stop(payload))
        else:
            _emit({})
    except Exception:
        _emit({})


if __name__ == "__main__":
    main()
