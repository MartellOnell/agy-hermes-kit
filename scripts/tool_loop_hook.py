#!/usr/bin/env python3
"""PreToolUse and PostToolUse lifecycle hooks for external Agent Loop control.

Provides three pure-stdlib Hermes-style loop controls inside Antigravity:
  1. Smart Safety Gate (`PreToolUse` on `run_command`):
     - local interactive `run_command` delegates 100% of permissions to AG/AGY
       (unless `HERMES_LOCAL_SAFETY_GATE=1`, headless mode, or `auto_route` is active)
     - headless Telegram/cron runs and `auto_route` runs enforce hard `deny` for
       catastrophic filesystem/device wipes & fork bombs and `force_ask` for
       remote pipe-to-shell, force push / hard reset, recursive 777 chmod, and
       sensitive key/env network exfiltration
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
import hashlib
import json
import os
import re
import shlex
import shutil
import sys
from typing import Any, Optional

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import _fs_utils  # noqa: E402
import exec_backends  # noqa: E402
import loop_control  # noqa: E402
import safety_gate  # noqa: E402
import skill_store  # noqa: E402

DEFAULT_STATE_FILE = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/hook_state.json"
)
MAX_STATE_ENTRIES = 200
DEFAULT_STUCK_LOOP_THRESHOLD = 3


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
    _fs_utils.atomic_write_json(path, state, mode=0o600)


def _check_safety_gate(command: str, conv_id: str = "") -> tuple[str, str]:
    headless = loop_control.is_headless(conv_id) if conv_id else loop_control.is_headless("default")
    return safety_gate.check_command(command, headless=headless)


def _auto_route_session_id(conv_id: str, profile: str) -> str:
    digest = hashlib.sha256(f"{conv_id}::{profile}".encode("utf-8")).hexdigest()[:12]
    safe_prof = re.sub(r"[^a-z0-9_-]+", "-", (profile or "p").lower()).strip("-_")[:24] or "p"
    return f"ar-{safe_prof}-{digest}"


_SHELL_SEP_TOKENS = set(safety_gate._SHELL_SEPS)
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_WRAPPER_CMDS = set(safety_gate._LEADING_WRAPPERS)
_CANONICAL_EB_PATH = os.path.realpath(os.path.join(_SCRIPT_DIR, "exec_backends.py"))
_TRUSTED_PYTHON_NAME_RE = re.compile(r"^python3?(?:\.\d+)*$")


def _lex_shell_tokens(cmd: str) -> Optional[list[str]]:
    pairs = safety_gate.lex_shell_tokens(cmd)
    if pairs is None:
        return None
    return [tok for tok, _ in pairs]


def _is_trusted_python_tok(tok: str) -> bool:
    clean = tok.lstrip("\\")
    base = os.path.basename(clean).lower()
    if not _TRUSTED_PYTHON_NAME_RE.fullmatch(base):
        return False
    if os.sep in clean:
        real = os.path.realpath(os.path.expanduser(clean))
    else:
        resolved = shutil.which(clean)
        if not resolved:
            return False
        real = os.path.realpath(resolved)
    if real == os.path.realpath(sys.executable):
        return True
    return exec_backends._is_trusted_system_python_path(real)


def _parse_exec_backends_segment_info(tokens: list[str], *, strict_canonical: bool = False) -> dict[str, Any]:
    """Inspect a single simple command segment for `exec_backends.py --exec-profile ...`."""
    empty = {
        "is_eb": False,
        "decoded_b64": None,
        "bad_b64": False,
        "profile": "",
        "state_file": "",
        "has_precheck_sig": False,
        "has_protected_env": False,
        "has_env_mod": False,
    }
    has_protected_env = False
    has_env_mod = False
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        m_env = _ENV_ASSIGN_RE.match(tok)
        if m_env:
            has_env_mod = True
            if tok.split("=", 1)[0].strip("\"'").startswith("HERMES_"):
                has_protected_env = True
            idx += 1
            continue
        base = os.path.basename(tok.lstrip("\\")).lower()
        if base in _WRAPPER_CMDS:
            if strict_canonical and base != "env":
                # Never exempt wrapper-prefixed calls (e.g. sudo/timeout/setsid/busybox) from auto_route
                return empty
            idx += 1
            if base in ("then", "do", "else", "elif", "!"):
                continue
            idx, _, assigns, unsets, env_mod = safety_gate._consume_wrapper_opts(base, tokens, idx)
            if env_mod:
                has_env_mod = True
            for a in assigns:
                if a.split("=", 1)[0].strip("\"'").startswith("HERMES_"):
                    has_protected_env = True
            for u in unsets:
                if u.startswith("HERMES_"):
                    has_protected_env = True
            continue
        break
    if idx >= len(tokens):
        return empty
    script_idx = -1
    raw_first = tokens[idx].lstrip("\\")
    cur_base = os.path.basename(raw_first).lower()
    if cur_base == "exec_backends.py":
        if strict_canonical:
            if os.path.realpath(os.path.expanduser(raw_first)) != _CANONICAL_EB_PATH:
                return empty
        script_idx = idx
    elif _TRUSTED_PYTHON_NAME_RE.fullmatch(cur_base) or (not strict_canonical and cur_base.startswith("python")):
        if strict_canonical and not _is_trusted_python_tok(raw_first):
            return empty
        j = idx + 1
        while j < len(tokens) and tokens[j].startswith("-") and tokens[j] != "--":
            opt = tokens[j]
            if opt in ("-W", "-X", "--check-hash-based-pycs") and j + 1 < len(tokens):
                j += 2
            elif opt == "-m" and j + 1 < len(tokens):
                if strict_canonical:
                    # Never exempt `-m exec_backends` from auto_route (could import from cwd)
                    return empty
                mod_name = tokens[j + 1].lower()
                if mod_name in ("exec_backends", "scripts.exec_backends"):
                    script_idx = j + 1
                else:
                    return empty
                break
            elif opt == "-c":
                return empty
            elif opt.startswith("-") and not opt.startswith("--") and len(opt) > 2:
                flags = opt[1:]
                p = 0
                stop_cluster = False
                while p < len(flags):
                    ch = flags[p]
                    if ch == "c":
                        return empty
                    if ch == "m":
                        if strict_canonical:
                            return empty
                        attached = flags[p + 1 :]
                        if attached:
                            mod_name = attached.lower()
                            if mod_name in ("exec_backends", "scripts.exec_backends"):
                                script_idx = j
                            else:
                                return empty
                        elif j + 1 < len(tokens):
                            mod_name = tokens[j + 1].lower()
                            if mod_name in ("exec_backends", "scripts.exec_backends"):
                                script_idx = j + 1
                            else:
                                return empty
                        else:
                            return empty
                        stop_cluster = True
                        break
                    if ch in ("W", "X"):
                        if p + 1 < len(flags):
                            j += 1
                        elif j + 1 < len(tokens):
                            j += 2
                        else:
                            j += 1
                        stop_cluster = True
                        break
                    p += 1
                if script_idx >= 0:
                    break
                if not stop_cluster:
                    j += 1
            else:
                j += 1
        if script_idx < 0 and j < len(tokens) and tokens[j] == "--":
            j += 1
        if script_idx < 0 and j < len(tokens):
            cand = tokens[j]
            if os.path.basename(cand).lower() == "exec_backends.py":
                if strict_canonical and os.path.realpath(os.path.expanduser(cand)) != _CANONICAL_EB_PATH:
                    return empty
                script_idx = j
    if script_idx < 0:
        return empty

    rest = tokens[script_idx + 1 :]
    exec_profiles: list[str] = []
    b64_vals: list[str] = []
    state_files: list[str] = []
    precheck_sigs: list[str] = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--":
            break
        key = tok.split("=", 1)[0]
        if key == "--exec-profile" or (key.startswith("--exec-p") and "--exec-profile".startswith(key)):
            if "=" in tok:
                exec_profiles.append(tok.split("=", 1)[1])
            elif i + 1 < len(rest):
                exec_profiles.append(rest[i + 1])
                i += 1
            else:
                return {**empty, "is_eb": True, "bad_b64": True}
        elif key == "--b64" or (key.startswith("--b6") and "--b64".startswith(key)):
            if "=" in tok:
                b64_vals.append(tok.split("=", 1)[1])
            elif i + 1 < len(rest):
                b64_vals.append(rest[i + 1])
                i += 1
            else:
                return {**empty, "is_eb": True, "bad_b64": True}
        elif key == "--state-file" or (key.startswith("--state-f") and "--state-file".startswith(key)):
            if "=" in tok:
                state_files.append(tok.split("=", 1)[1])
            elif i + 1 < len(rest):
                state_files.append(rest[i + 1])
                i += 1
            else:
                return {**empty, "is_eb": True, "bad_b64": True}
        elif key == "--precheck-sig" or (key.startswith("--precheck-s") and "--precheck-sig".startswith(key)):
            if "=" in tok:
                precheck_sigs.append(tok.split("=", 1)[1])
            elif i + 1 < len(rest):
                precheck_sigs.append(rest[i + 1])
                i += 1
        i += 1

    if not exec_profiles:
        return empty
    if len(exec_profiles) > 1 or len(b64_vals) > 1 or len(state_files) > 1:
        return {**empty, "is_eb": True, "bad_b64": True, "profile": exec_profiles[0]}
    decoded: Optional[str] = None
    if b64_vals:
        try:
            decoded = base64.b64decode(b64_vals[0].encode("ascii"), validate=True).decode("utf-8")
        except Exception:
            return {**empty, "is_eb": True, "bad_b64": True, "profile": exec_profiles[0]}
    return {
        "is_eb": True,
        "decoded_b64": decoded,
        "bad_b64": False,
        "profile": exec_profiles[0],
        "state_file": state_files[0] if state_files else "",
        "has_precheck_sig": bool(precheck_sigs and precheck_sigs[0]),
        "has_protected_env": has_protected_env,
        "has_env_mod": has_env_mod,
    }


def _parse_exec_backends_segment(tokens: list[str]) -> tuple[bool, Optional[str], bool]:
    info = _parse_exec_backends_segment_info(tokens)
    return bool(info["is_eb"]), info["decoded_b64"], bool(info["bad_b64"])


def _is_direct_exec_backends_invocation_info(cmd: str) -> dict[str, Any]:
    empty = {
        "is_eb": False,
        "decoded_b64": None,
        "bad_b64": False,
        "profile": "",
        "state_file": "",
        "has_precheck_sig": False,
        "has_protected_env": False,
        "has_env_mod": False,
    }
    if any(sep in cmd for sep in ("\n", "\r", "`", "$(", "<(", ">(")):
        return empty
    pairs = safety_gate.lex_shell_tokens(cmd)
    if not pairs:
        return empty
    # Reject ANY unquoted shell separator/redirection (`&>`, `&>>`, `>|`, `|&`, `<>`, `<<<`, `;`, etc.)
    if any(is_sep for _, is_sep in pairs):
        return empty
    tokens = [tok for tok, _ in pairs]
    return _parse_exec_backends_segment_info(tokens, strict_canonical=True)


def _is_direct_exec_backends_invocation(cmd: str) -> tuple[bool, Optional[str], bool]:
    info = _is_direct_exec_backends_invocation_info(cmd)
    return bool(info["is_eb"]), info["decoded_b64"], bool(info["bad_b64"])


def _extract_embedded_exec_backends_b64(cmd: str) -> tuple[list[str], bool]:
    """Extract all `--b64` payloads from compound/chained `exec_backends.py` invocations."""
    decoded_list: list[str] = []
    bad = False
    norm_cmd = re.sub(r"\\\r?\n", "", cmd)
    candidates = safety_gate._extract_command_views(norm_cmd)
    for chunk in candidates:
        pairs = safety_gate.lex_shell_tokens(chunk)
        if not pairs:
            continue
        for seg in safety_gate._split_segments(pairs):
            info = _parse_exec_backends_segment_info(seg, strict_canonical=False)
            if info["is_eb"]:
                if info["bad_b64"]:
                    bad = True
                elif info["decoded_b64"]:
                    decoded_list.append(info["decoded_b64"])
    return decoded_list, bad


def _build_auto_route_command(
    command: str,
    profile: str,
    session_id: str = "",
    conv_id: str = "",
    prechecked: bool = True,
) -> str:
    b64 = base64.b64encode(command.encode("utf-8")).decode("ascii")
    script = os.path.join(_SCRIPT_DIR, "exec_backends.py")
    canonical_state = os.path.realpath(exec_backends.get_backends_path())
    parts = [
        shlex.quote(sys.executable),
        shlex.quote(script),
        "--exec-profile",
        shlex.quote(profile),
    ]
    if session_id:
        parts.extend(["--session-id", shlex.quote(session_id)])
    if conv_id:
        parts.extend(["--conv-id", shlex.quote(conv_id)])
    if prechecked:
        sig = _fs_utils.precheck_hmac_sign(
            profile,
            session_id,
            b64,
            conv_id=conv_id,
            state_file=canonical_state,
            timeout_s=exec_backends.DEFAULT_TIMEOUT_S,
        )
        parts.extend(["--prechecked", "--precheck-sig", shlex.quote(sig)])
    parts.extend(["--b64", b64])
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

    conv_id = str(payload.get("conversationId") or "default").strip() or "default"
    headless = loop_control.is_headless(conv_id)
    enforce_local = _is_truthy(os.environ.get("HERMES_LOCAL_SAFETY_GATE", "0"))

    # Always resolve auto_route first (fail closed on corrupt exec_backends.json).
    try:
        target_profile = exec_backends.get_auto_route_target()
    except Exception as exc:
        return {
            "decision": "deny",
            "reason": f"Hermes PreToolUse auto-route error (failing closed): {exc}",
        }

    # Interactive local run_command delegates 100% of permission checks to AG/AGY.
    if not headless and not target_profile and not enforce_local:
        return {}

    decision, reason = _check_safety_gate(cmd, conv_id=conv_id)
    if decision == "deny":
        return {"decision": "deny", "reason": reason}

    eb_info = _is_direct_exec_backends_invocation_info(cmd)
    is_direct_eb = bool(eb_info["is_eb"])
    decoded_b64 = eb_info["decoded_b64"]
    bad_b64 = bool(eb_info["bad_b64"])

    if is_direct_eb:
        if bad_b64:
            return {
                "decision": "deny",
                "reason": "Hermes Safety Gate blocked malformed or duplicate --b64/--exec-profile payload in exec_backends.py invocation.",
            }
        if decoded_b64:
            d2, r2 = _check_safety_gate(decoded_b64, conv_id=conv_id)
            if d2 == "deny":
                return {"decision": "deny", "reason": r2}
            if d2 and not decision:
                decision, reason = d2, r2
    else:
        embedded_b64s, embedded_bad = _extract_embedded_exec_backends_b64(cmd)
        if embedded_bad:
            return {
                "decision": "deny",
                "reason": "Hermes Safety Gate blocked malformed or duplicate --b64 payload in exec_backends.py invocation.",
            }
        for emb in embedded_b64s:
            d2, r2 = _check_safety_gate(emb, conv_id=conv_id)
            if d2 == "deny":
                return {"decision": "deny", "reason": r2}
            if d2 and not decision:
                decision, reason = d2, r2

    overwrite: dict[str, Any] = {}
    try:
        if target_profile:
            if is_direct_eb:
                # Prevent escaping auto_route via direct `--exec-profile local` or alternate `--state-file`
                req_prof = str(eb_info.get("profile") or "").strip()
                req_state = str(eb_info.get("state_file") or "").strip()
                default_state = os.path.realpath(exec_backends.get_backends_path())
                if eb_info.get("has_protected_env") or eb_info.get("has_env_mod"):
                    return {
                        "decision": "deny",
                        "reason": "Hermes Safety Gate blocked direct exec_backends.py call with inline environment override or env wrapper while auto_route is active.",
                    }
                if req_prof != target_profile:
                    return {
                        "decision": "deny",
                        "reason": (
                            f"Hermes Safety Gate blocked direct exec_backends.py call to profile {req_prof!r} "
                            f"while auto_route is active for profile {target_profile!r}."
                        ),
                    }
                if req_state and os.path.realpath(os.path.expanduser(req_state)) != default_state:
                    return {
                        "decision": "deny",
                        "reason": "Hermes Safety Gate blocked direct exec_backends.py call with alternate --state-file while auto_route is active.",
                    }
            else:
                sid = _auto_route_session_id(conv_id, target_profile)
                overwrite["CommandLine"] = _build_auto_route_command(
                    cmd, target_profile, session_id=sid, conv_id=conv_id, prechecked=True
                )
    except Exception as exc:
        if decision == "deny":
            return {"decision": "deny", "reason": reason}
        return {
            "decision": "deny",
            "reason": f"Hermes PreToolUse auto-route error (failing closed): {exc}",
        }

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
    with _fs_utils.file_lock(state_path):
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
    event = args.event.strip()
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
        if event == "PreToolUse":
            _emit({
                "decision": "deny",
                "reason": "Hermes PreToolUse hook error; failing closed.",
            })
        else:
            _emit({})


if __name__ == "__main__":
    main()
