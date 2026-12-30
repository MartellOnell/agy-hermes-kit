#!/usr/bin/env python3
"""Pure-stdlib async background review queue and daemon heartbeat for Hermes Kit.

Enables Hermes-style asynchronous background reflection (2.A.1) without
violating Antigravity ToS or altering the core harness:
  - `cron_daemon.py` writes a periodic heartbeat file.
  - `runtime_nudge_hook.py` (`Stop`) checks whether the daemon is alive and
    enqueues a redacted turn digest into `review_queue.json`.
  - `cron_daemon.py` claims pending review items and spawns a silent,
    separate `agentapi new-conversation` (or `agy -p`) pass tagged with
    `<hermes_background_review>` so hooks never recurse on review sessions.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import threading
import time
import uuid
from typing import Any, Optional

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import memory_store  # noqa: E402

BACKGROUND_REVIEW_MARKER = "<hermes_background_review>"
DEFAULT_REVIEW_QUEUE_FILE = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/review_queue.json"
)
DEFAULT_HEARTBEAT_FILE = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/cron_daemon_heartbeat.json"
)
MAX_QUEUE_ITEMS = 50
DEFAULT_DIGEST_MAX_CHARS = 8000
VALID_REVIEW_TYPES = {"skill", "memory", "both"}
_QUEUE_LOCK = threading.Lock()


def get_review_queue_path(queue_path: Optional[str] = None) -> str:
    if queue_path:
        return os.path.abspath(os.path.expanduser(queue_path))
    env_path = os.environ.get("HERMES_REVIEW_QUEUE_FILE", "").strip()
    if env_path:
        return os.path.abspath(os.path.expanduser(env_path))
    return os.path.abspath(DEFAULT_REVIEW_QUEUE_FILE)


def get_heartbeat_path(heartbeat_path: Optional[str] = None) -> str:
    if heartbeat_path:
        return os.path.abspath(os.path.expanduser(heartbeat_path))
    env_path = os.environ.get("HERMES_DAEMON_HEARTBEAT_FILE", "").strip()
    if env_path:
        return os.path.abspath(os.path.expanduser(env_path))
    return os.path.abspath(DEFAULT_HEARTBEAT_FILE)


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _atomic_write_json(path: str, data: dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def redact_secrets(text: str) -> str:
    cleaned = str(text or "")
    if not cleaned:
        return ""
    for _, pattern in memory_store._SECRET_PATTERNS:
        cleaned = pattern.sub("<REDACTED_SECRET>", cleaned)
    return cleaned


def write_daemon_heartbeat(
    pid: int,
    backend: str,
    poll_interval_s: float,
    heartbeat_path: Optional[str] = None,
) -> dict[str, Any]:
    path = get_heartbeat_path(heartbeat_path)
    payload: dict[str, Any] = {
        "pid": int(pid),
        "backend": str(backend or "none"),
        "poll_interval_s": float(poll_interval_s),
        "updated_at": _now_iso(),
        "epoch": time.time(),
    }
    _atomic_write_json(path, payload)
    return payload


def is_daemon_alive(
    heartbeat_path: Optional[str] = None,
    max_age_s: Optional[float] = None,
) -> bool:
    path = get_heartbeat_path(heartbeat_path)
    if not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return False
        epoch = float(data.get("epoch", 0.0))
        poll_s = float(data.get("poll_interval_s", 20.0))
        limit = float(max_age_s) if max_age_s is not None else max(90.0, poll_s * 4.0)
        return epoch > 0.0 and (time.time() - epoch) <= limit
    except Exception:
        return False


def is_background_review_transcript(transcript_path: str) -> bool:
    if not transcript_path or not os.path.isfile(transcript_path):
        return False
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as fh:
            for idx, raw_line in enumerate(fh):
                if idx >= 30:
                    break
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                if entry.get("type") != "USER_INPUT":
                    continue
                for field in ("content", "message", "text"):
                    val = entry.get(field)
                    if isinstance(val, str) and BACKGROUND_REVIEW_MARKER in val:
                        return True
    except Exception:
        return False
    return False


def _clean_user_text(raw: str, max_chars: int = 1500) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    match = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", text, flags=re.S)
    if match:
        text = match.group(1).strip()
    else:
        text = re.sub(
            r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", "", text, flags=re.S
        ).strip()
    text = re.sub(r"\s+", " ", text)
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text


def _summarize_arg_dict(args: Any, max_chars: int = 140) -> str:
    if not isinstance(args, dict) or not args:
        return ""
    parts: list[str] = []
    for k, v in args.items():
        if isinstance(v, str):
            val = re.sub(r"\s+", " ", v.strip())
            if len(val) > 60:
                val = val[:59].rstrip() + "…"
            parts.append(f'{k}="{val}"')
        elif isinstance(v, (int, float, bool)) or v is None:
            parts.append(f"{k}={v}")
        else:
            rendered = json.dumps(v, ensure_ascii=False)
            if len(rendered) > 60:
                rendered = rendered[:59].rstrip() + "…"
            parts.append(f"{k}={rendered}")
        joined = ", ".join(parts)
        if len(joined) >= max_chars:
            return joined[: max_chars - 1].rstrip() + "…"
    return ", ".join(parts)


def extract_turn_digest(
    transcript_path: str,
    max_chars: int = DEFAULT_DIGEST_MAX_CHARS,
) -> str:
    if not transcript_path or not os.path.isfile(transcript_path):
        return ""
    entries: list[dict[str, Any]] = []
    last_user_idx = -1
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    entry = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                entries.append(entry)
                if entry.get("type") == "USER_INPUT":
                    last_user_idx = len(entries) - 1
    except Exception:
        return ""

    turn_entries = entries[last_user_idx:] if last_user_idx >= 0 else entries[-40:]
    user_text = ""
    tool_lines: list[str] = []
    assistant_text = ""

    for entry in turn_entries:
        etype = entry.get("type")
        if etype == "USER_INPUT":
            raw_user = ""
            for field in ("content", "message", "text"):
                val = entry.get(field)
                if isinstance(val, str) and val.strip():
                    raw_user = val
                    break
            user_text = _clean_user_text(raw_user, max_chars=1500)
        elif etype == "PLANNER_RESPONSE":
            tcs = entry.get("tool_calls")
            if isinstance(tcs, list):
                for tc in tcs:
                    if len(tool_lines) >= 30:
                        break
                    if not isinstance(tc, dict):
                        continue
                    tc_name = str(tc.get("name") or "tool")
                    arg_summary = _summarize_arg_dict(tc.get("args"), max_chars=140)
                    if arg_summary:
                        tool_lines.append(f"- {tc_name}({arg_summary})")
                    else:
                        tool_lines.append(f"- {tc_name}()")
            content = entry.get("content")
            if isinstance(content, str) and content.strip():
                assistant_text = content.strip()

    if len(assistant_text) > 2500:
        assistant_text = assistant_text[:2499].rstrip() + "…"

    sections: list[str] = []
    if user_text:
        sections.append(f"### User Request\n{user_text}")
    if tool_lines:
        sections.append("### Tool Calls\n" + "\n".join(tool_lines))
    if assistant_text:
        sections.append(f"### Final Assistant Reply\n{assistant_text}")

    digest = redact_secrets("\n\n".join(sections).strip())
    if len(digest) > max_chars:
        digest = digest[: max_chars - 1].rstrip() + "…"
    return digest


def _merge_review_types(a: str, b: str) -> str:
    if a == b:
        return a
    return "both"


def _covers_review_type(existing: str, requested: str) -> bool:
    return existing == "both" or existing == requested


def _load_queue(path: str) -> list[dict[str, Any]]:
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return [x for x in data["items"] if isinstance(x, dict)]
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
    except Exception:
        return []
    return []


def _prune_queue(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(items) <= MAX_QUEUE_ITEMS:
        return items
    active = [x for x in items if x.get("status") in ("pending", "running")]
    finished = [x for x in items if x.get("status") not in ("pending", "running")]
    keep_finished = max(0, MAX_QUEUE_ITEMS - len(active))
    return (active + finished[-keep_finished:])[-MAX_QUEUE_ITEMS:]


def _save_queue(path: str, items: list[dict[str, Any]]) -> None:
    pruned = _prune_queue(items)
    _atomic_write_json(path, {"version": 1, "items": pruned})


def enqueue_review(
    conv_id: str,
    review_type: str,
    transcript_path: str = "",
    user_step: int = -1,
    tool_steps: int = 0,
    context_tokens: int = 0,
    digest: str = "",
    queue_path: Optional[str] = None,
) -> dict[str, Any]:
    rtype = (review_type or "").strip().lower()
    if rtype not in VALID_REVIEW_TYPES:
        raise ValueError(
            f"Invalid review_type {review_type!r}: expected one of {sorted(VALID_REVIEW_TYPES)}."
        )
    cid = str(conv_id or "default").strip() or "default"
    ustep = int(user_step if user_step is not None else -1)
    safe_digest = redact_secrets(digest)[:DEFAULT_DIGEST_MAX_CHARS]
    now = _now_iso()
    path = get_review_queue_path(queue_path)

    with _QUEUE_LOCK:
        items = _load_queue(path)
        for existing in items:
            if str(existing.get("conv_id")) != cid:
                continue
            if int(existing.get("user_step", -1)) != ustep:
                continue
            st = str(existing.get("status") or "")
            if st == "pending":
                existing["review_type"] = _merge_review_types(
                    str(existing.get("review_type") or rtype), rtype
                )
                existing["tool_steps"] = max(int(existing.get("tool_steps") or 0), int(tool_steps or 0))
                existing["context_tokens"] = max(
                    int(existing.get("context_tokens") or 0), int(context_tokens or 0)
                )
                if transcript_path:
                    existing["transcript_path"] = transcript_path
                if safe_digest:
                    existing["digest"] = safe_digest
                existing["updated_at"] = now
                _save_queue(path, items)
                out = dict(existing)
                out["merged"] = True
                return out
            if st in ("running", "done") and _covers_review_type(
                str(existing.get("review_type") or ""), rtype
            ):
                out = dict(existing)
                out["duplicate"] = True
                return out

        item: dict[str, Any] = {
            "id": uuid.uuid4().hex[:12],
            "conv_id": cid,
            "user_step": ustep,
            "review_type": rtype,
            "transcript_path": str(transcript_path or ""),
            "tool_steps": int(tool_steps or 0),
            "context_tokens": int(context_tokens or 0),
            "digest": safe_digest,
            "status": "pending",
            "created_at": now,
            "updated_at": now,
            "completed_at": "",
            "review_conv_id": "",
            "error": "",
        }
        items.append(item)
        _save_queue(path, items)
        return dict(item)


def list_reviews(
    status: Optional[str] = None,
    queue_path: Optional[str] = None,
) -> list[dict[str, Any]]:
    path = get_review_queue_path(queue_path)
    want = (status or "").strip().lower()
    with _QUEUE_LOCK:
        items = _load_queue(path)
    if want:
        return [dict(x) for x in items if str(x.get("status") or "").lower() == want]
    return [dict(x) for x in items]


def claim_pending_reviews(
    limit: int = 3,
    queue_path: Optional[str] = None,
) -> list[dict[str, Any]]:
    path = get_review_queue_path(queue_path)
    max_items = max(1, int(limit or 1))
    now = _now_iso()
    claimed: list[dict[str, Any]] = []
    with _QUEUE_LOCK:
        items = _load_queue(path)
        for item in items:
            if len(claimed) >= max_items:
                break
            if str(item.get("status") or "") == "pending":
                item["status"] = "running"
                item["updated_at"] = now
                claimed.append(dict(item))
        if claimed:
            _save_queue(path, items)
    return claimed


def complete_review(
    review_id: str,
    status: str,
    review_conv_id: str = "",
    error: str = "",
    queue_path: Optional[str] = None,
) -> bool:
    rid = str(review_id or "").strip()
    if not rid:
        return False
    final_status = "done" if (status or "").strip().lower() in ("done", "ok") else "error"
    now = _now_iso()
    path = get_review_queue_path(queue_path)
    with _QUEUE_LOCK:
        items = _load_queue(path)
        for item in items:
            if str(item.get("id") or "") == rid:
                item["status"] = final_status
                item["updated_at"] = now
                item["completed_at"] = now
                item["review_conv_id"] = str(review_conv_id or "")
                item["error"] = redact_secrets(str(error or ""))[:500]
                _save_queue(path, items)
                return True
    return False


def build_review_prompt(
    item: dict[str, Any],
    user_stats: dict[str, Any],
    mem_stats: dict[str, Any],
    existing_skills: list[dict[str, Any]],
) -> str:
    rtype = str(item.get("review_type") or "both").lower()
    conv_id = str(item.get("conv_id") or "")
    tool_steps = int(item.get("tool_steps") or 0)
    context_tokens = int(item.get("context_tokens") or 0)
    digest = str(item.get("digest") or "").strip() or "(no turn digest available)"

    tasks: list[str] = []
    if rtype in ("memory", "both"):
        tasks.append(
            "- **Memory curation**: Save only genuinely durable user preferences (`target=\"user\"`) "
            "or environment facts/conventions/pitfalls (`target=\"memory\"`) via "
            "`memory(action=\"add\"|\"replace\", ...)`. Use `memory_save(...)` for longer overflow notes."
        )
    if rtype in ("skill", "both"):
        tasks.append(
            "- **Skill forge**: If the completed turn solved a repeatable, multi-step workflow, "
            "create or patch a concise reusable skill via `skill_manage(action=\"create\"|\"patch\", ...)`. "
            "Avoid near-duplicates of existing skills."
        )

    skill_lines: list[str] = []
    for sk in existing_skills[:40]:
        if not isinstance(sk, dict):
            continue
        sname = str(sk.get("name") or "").strip()
        sdesc = re.sub(r"\s+", " ", str(sk.get("description") or "").strip())
        if len(sdesc) > 120:
            sdesc = sdesc[:119].rstrip() + "…"
        if sname:
            skill_lines.append(f"- `{sname}`: {sdesc}" if sdesc else f"- `{sname}`")
    skills_block = "\n".join(skill_lines) if skill_lines else "(none yet)"

    user_content = str(user_stats.get("content") or "").strip() or "(empty)"
    mem_content = str(mem_stats.get("content") or "").strip() or "(empty)"

    return (
        f"{BACKGROUND_REVIEW_MARKER}\n"
        "You are running a **silent asynchronous background reflection pass** triggered after a completed "
        f"turn in conversation `{conv_id}` (review_type=`{rtype}`, tool_steps={tool_steps}, "
        f"context_tokens={context_tokens}).\n\n"
        "Rules:\n"
        "- Do NOT send messages to Telegram, email, or any external channel.\n"
        "- Do NOT edit workspace files or run unrelated commands.\n"
        "- Never store secrets, tokens, passwords, or ephemeral one-off noise.\n"
        "- If nothing durable or repeatable emerged, make NO tool calls and conclude briefly.\n\n"
        "Your review scope:\n"
        + "\n".join(tasks)
        + "\n\n"
        f"## Current USER.md ({user_stats.get('usage', '0/1375 chars')})\n{user_content}\n\n"
        f"## Current MEMORY.md ({mem_stats.get('usage', '0/2200 chars')})\n{mem_content}\n\n"
        f"## Existing Global Skills\n{skills_block}\n\n"
        f"## Completed Turn Digest\n{digest}\n\n"
        "When done, finish with a single concise one-line summary of what was saved/updated (or 'No updates needed.').\n"
        "</hermes_background_review>"
    )
