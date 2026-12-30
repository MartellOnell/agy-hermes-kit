#!/usr/bin/env python3
"""PreToolUse and PostToolUse lifecycle hooks for external Agent Loop control.

Provides three pure-stdlib Hermes-style loop controls inside Antigravity:
  1. Smart Safety Gate (`PreToolUse` on `run_command`):
     - hard `deny` for catastrophic filesystem/device wipes & fork bombs
     - `force_ask` for remote pipe-to-shell, force push / hard reset,
       recursive 777 chmod, and sensitive key/env network exfiltration
  2. Transparent `run_command` backend routing (`PreToolUse` `overwrite`):
     - when `exec_backends.get_auto_route_target()` returns a non-local profile,
       rewrites `CommandLine` to execute through `exec_backends.py --exec-profile`
       (which also auto-redacts secrets and caps stdout size).
  3. `PostToolUse` loop telemetry:
     - auto-touches `skills_meta.json` when `read_file` reads a `SKILL.md`
     - detects repeated identical tool failures (stuck-loop breaker) and queues
       a warning delivered on the next `PreInvocation`.

Always emits strict protojson on stdout and exits 0.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import shlex
import sys
from typing import Any, Optional

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import exec_backends  # noqa: E402
import skill_store  # noqa: E402

DEFAULT_STATE_FILE = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/hook_state.json"
)
MAX_STATE_ENTRIES = 200
DEFAULT_STUCK_LOOP_THRESHOLD = 3

_DENY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "catastrophic recursive delete on root/home directory",
        re.compile(
            r"(?:^|[;&|]\s*)(?:sudo\s+)?rm\s+(?:-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*|-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*)\s+(?:/(?:\*|\s|$|[;&|])|~(?:/|\s|$|[;&|])|\$HOME(?:/|\s|$|[;&|]))"
        ),
    ),
    (
        "shell fork bomb",
        re.compile(r":\(\)\s*\{.*:\|:.*\}"),
    ),
    (
        "raw filesystem format (mkfs)",
        re.compile(r"\bmkfs\.[a-z0-9]+\b", re.I),
    ),
    (
        "raw block device overwrite (dd of=/dev/...)",
        re.compile(r"\bdd\b[^\n]*\bof=/dev/(?:disk|sd|nvme|hd)", re.I),
    ),
]

_FORCE_ASK_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "remote script piped directly into shell/interpreter",
        re.compile(r"\b(?:curl|wget)\b[^|\n]*\|\s*(?:sudo\s+)?(?:sh|bash|zsh|python3?)\b", re.I),
    ),
    (
        "destructive git push (--force) or git reset --hard",
        re.compile(
            r"\bgit\s+push\b[^\n]*(?:--force\b|--force-with-lease\b|\s-f(?:\s|$))|\bgit\s+reset\s+--hard\b",
            re.I,
        ),
    ),
    (
        "global recursive chmod 777",
        re.compile(r"\bchmod\s+-R\s+777\b", re.I),
    ),
    (
        "potential network transfer of sensitive key/env file",
        re.compile(
            r"\b(?:curl|wget|nc|ncat|scp)\b[^\n]*(?:\.ssh/|\.aws/|\.gnupg/|\.env\b|\.pem\b|\.key\b)",
            re.I,
        ),
    ),
]


def _is_truthy(val: str) -> bool:
    return (val or "").strip().lower() in ("1", "true", "yes", "on")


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


def _emit(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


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
            return data if isinstance(data, dict) else {}
    except Exception:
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
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _check_safety_gate(command: str) -> tuple[str, str]:
    if _is_truthy(os.environ.get("HERMES_DISABLE_SAFETY_GATE", "0")):
        return "", ""
    for label, pattern in _DENY_PATTERNS:
        if pattern.search(command):
            return "deny", f"Hermes Safety Gate blocked command ({label})."
    for label, pattern in _FORCE_ASK_PATTERNS:
        if pattern.search(command):
            return "force_ask", f"Hermes Safety Gate requires confirmation ({label})."
    return "", ""


def _build_auto_route_command(command: str, profile: str) -> str:
    b64 = base64.b64encode(command.encode("utf-8")).decode("ascii")
    script = os.path.join(_SCRIPT_DIR, "exec_backends.py")
    parts = [
        shlex.quote(sys.executable),
        shlex.quote(script),
        "--exec-profile",
        shlex.quote(profile),
        "--b64",
        b64,
    ]
    return " ".join(parts)


def _handle_pre_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return {}
    if str(tool_call.get("name") or "") != "run_command":
        return {}
    args = tool_call.get("args")
    if not isinstance(args, dict):
        return {}
    cmd = str(args.get("CommandLine") or "").strip()
    if not cmd:
        return {}

    decision, reason = _check_safety_gate(cmd)
    if decision == "deny":
        return {"decision": "deny", "reason": reason}

    overwrite: dict[str, Any] = {}
    if not ("exec_backends.py" in cmd and "--exec-profile" in cmd):
        target_profile = exec_backends.get_auto_route_target()
        if target_profile:
            overwrite["CommandLine"] = _build_auto_route_command(cmd, target_profile)

    if not decision and not overwrite:
        return {}

    out: dict[str, Any] = {"decision": decision or "allow"}
    if reason:
        out["reason"] = reason
    if overwrite:
        out["overwrite"] = overwrite
    return out


def _auto_touch_skill_if_applicable(payload: dict[str, Any], raw_path: str) -> None:
    if not raw_path or os.path.basename(raw_path) != "SKILL.md":
        return
    try:
        real_path = os.path.realpath(os.path.expanduser(raw_path))
        skill_dir = os.path.dirname(real_path)
        skill_name = os.path.basename(skill_dir)
        skills_root = os.path.dirname(skill_dir)
        if not skill_name or skill_name.startswith("."):
            return
        allowed_roots: list[str] = [skill_store.get_skills_dir()]
        for ws in payload.get("workspacePaths") or []:
            ws_str = str(ws or "").strip()
            if ws_str:
                allowed_roots.append(os.path.abspath(os.path.join(ws_str, ".agents", "skills")))
        matched_root: Optional[str] = None
        real_skills_root = os.path.realpath(skills_root)
        for root in allowed_roots:
            if real_skills_root == os.path.realpath(root):
                matched_root = root
                break
        if matched_root:
            skill_store.manage_skill("touch", name=skill_name, skills_dir=matched_root)
    except Exception:
        pass


def _stuck_loop_threshold() -> int:
    raw = os.environ.get("HERMES_STUCK_LOOP_THRESHOLD", "").strip()
    if raw:
        try:
            val = int(raw)
        except ValueError:
            return DEFAULT_STUCK_LOOP_THRESHOLD
        if val <= 0:
            return 0
        return max(2, val)
    return DEFAULT_STUCK_LOOP_THRESHOLD


def _handle_post_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_name = str(tool_call.get("name") or "").strip()
    tool_args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    err = str(payload.get("error") or "").strip()

    # 1. Auto skill freshness tracking when SKILL.md is read via read_file
    if tool_name == "read_file" and not err:
        raw_path = str(tool_args.get("Path") or tool_args.get("path") or "").strip()
        _auto_touch_skill_if_applicable(payload, raw_path)

    # 2. Stuck-loop detector across repeated identical tool failures
    if _is_truthy(os.environ.get("HERMES_DISABLE_NUDGES", "0")):
        return {}
    threshold = _stuck_loop_threshold()
    if threshold <= 0 or not tool_name:
        return {}

    conv_id = str(payload.get("conversationId") or "default").strip() or "default"
    state_path = _state_file_path(payload)
    state = _load_state(state_path)
    conv_state = state.get(conv_id) if isinstance(state.get(conv_id), dict) else {}
    dirty = False

    if err:
        norm_err = re.sub(r"\s+", " ", err)[:120]
        sig = f"{tool_name}::{norm_err}"
        if conv_state.get("last_error_sig") == sig:
            streak = int(conv_state.get("error_streak") or 0) + 1
        else:
            conv_state["last_error_sig"] = sig
            streak = 1
        conv_state["error_streak"] = streak
        dirty = True
        if streak >= threshold:
            conv_state["pending_stuck_loop_nudge"] = {
                "tool": tool_name,
                "streak": streak,
                "error": re.sub(r"\s+", " ", err)[:180],
            }
            conv_state["error_streak"] = 0
    elif conv_state.get("error_streak") or conv_state.get("last_error_sig"):
        conv_state["error_streak"] = 0
        conv_state["last_error_sig"] = ""
        dirty = True

    if dirty:
        conv_state["updated_at"] = _now_iso()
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
        if event == "PreToolUse":
            _emit(_handle_pre_tool_use(payload))
        elif event == "PostToolUse":
            _emit(_handle_post_tool_use(payload))
        else:
            _emit({})
    except Exception:
        _emit({})


if __name__ == "__main__":
    main()
