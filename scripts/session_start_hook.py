#!/usr/bin/env python3
"""SessionStart hook injecting a frozen Hermes-style snapshot of memory.

Reads USER.md (<=1,375 chars) and MEMORY.md (<=2,200 chars) once at session
startup to preserve prompt prefix caching. Also includes legacy SQLite
user_profile / high-importance memories only if present.
"""

from __future__ import annotations

import json
import os
import re
import sys

import unicodedata

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import memory_store  # noqa: E402


def _read_stdin_safely() -> dict:
    try:
        raw = sys.stdin.read()
        if raw and raw.strip():
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
    except Exception:
        pass
    return {}


def _fmt_meter(label: str, stats: dict) -> str:
    limit_str = f"{stats['limit']:,}"
    chars_str = f"{stats['chars']:,}"
    return f"═══ {label} [{stats['percent']}% — {chars_str}/{limit_str} chars] ═══"


_INVISIBLE_FILLERS = frozenset("\u034f\u115f\u1160\u2800\u3164\ufe0f\uffa0")
_TAG_NAMES = (
    "hermes_memory", "hermes_background_review", "hermes_runtime_nudge", "hermes_loop_breaker",
    "hermes_skill_nudge", "system_message", "system", "developer", "assistant",
    "user_rules", "user_request", "additional_metadata", "rule",
)
_FLEX_TAG_RE = re.compile(
    r"<\s*(/?)\s*("
    + "|".join(_TAG_NAMES)
    + r")\b([^>]*)(?:>|$)",
    flags=re.I,
)


def _escape_memory_tags(text: str) -> str:
    # Preserve combining marks (Mn) in output so NFD Cyrillic (й/ё) & accented Latin stay intact,
    # while building an NFKC shadow (stripping Cf/Mn/invisible fillers) for tag detection.
    raw = unicodedata.normalize("NFC", str(text or ""))
    if not raw:
        return ""
    shadow_chars: list[str] = []
    src_map: list[int] = []
    for idx, ch in enumerate(raw):
        norm_ch = unicodedata.normalize("NFKC", ch)
        for sub in norm_ch:
            if unicodedata.category(sub) in ("Cf", "Mn") or sub in _INVISIBLE_FILLERS:
                continue
            shadow_chars.append(sub)
            src_map.append(idx)
    shadow = "".join(shadow_chars)
    matches = list(_FLEX_TAG_RE.finditer(shadow))
    if not matches:
        return raw
    out = raw
    for m in reversed(matches):
        start_orig = src_map[m.start()]
        end_orig = src_map[m.end() - 1] + 1
        out = out[:start_orig] + f"[{m.group(1)}{m.group(2)}{m.group(3)}]" + out[end_orig:]
    return out


def _cap_text(text: str, max_chars: int = 800) -> str:
    s = str(text or "")
    return s if len(s) <= max_chars else s[: max_chars - 1].rstrip() + "…"


def _build_snapshot(
    user_stats: dict,
    mem_stats: dict,
    legacy_profile: dict[str, str],
    legacy_important: list[dict],
) -> str:
    sections: list[str] = ["<hermes_memory>"]

    if user_stats["content"]:
        sections.append(_fmt_meter("USER PROFILE", user_stats))
        sections.append(_escape_memory_tags(user_stats["content"]))

    if mem_stats["content"]:
        sections.append(_fmt_meter("MEMORY", mem_stats))
        sections.append(_escape_memory_tags(mem_stats["content"]))

    if legacy_profile:
        sections.append("═══ LEGACY PROFILE ═══")
        total_prof = 0
        for key, value in legacy_profile.items():
            line = f"- {_escape_memory_tags(_cap_text(key, 80))}: {_escape_memory_tags(_cap_text(value, 300))}"
            if total_prof + len(line) > 2000:
                break
            sections.append(line)
            total_prof += len(line)

    if legacy_important:
        sections.append("═══ ARCHIVE HIGHLIGHTS ═══")
        total_arch = 0
        for item in legacy_important:
            meta = [f"#{item['id']}", item["category"], f"imp:{item['importance']}"]
            if item.get("project"):
                meta.append(f"proj:{_escape_memory_tags(_cap_text(item['project'], 80))}")
            line = f"- [{', '.join(meta)}] {_escape_memory_tags(_cap_text(item['content'], 600))}"
            if total_arch + len(line) > 3600:
                break
            sections.append(line)
            total_arch += len(line)

    sections.append(
        "Frozen session snapshot: mid-session `memory` writes save to disk immediately "
        "without mutating this prefix. Use `session_search` for full-history FTS5 recall."
    )
    sections.append("</hermes_memory>")
    return "\n".join(sections)


def main() -> None:
    _read_stdin_safely()

    try:
        user_stats = memory_store.curated_memory_stats("user")
        mem_stats = memory_store.curated_memory_stats("memory")
    except Exception:
        sys.stdout.write("{}\n")
        return

    legacy_profile: dict[str, str] = {}
    legacy_important: list[dict] = []
    db_path = memory_store.get_db_path()
    if os.path.isfile(db_path):
        try:
            legacy_profile = memory_store.get_profile(db_path=db_path)
            legacy_important = memory_store.list_recent_memories(
                limit=6, min_importance=4, db_path=db_path
            )
        except Exception:
            pass

    has_data = bool(
        user_stats["content"]
        or mem_stats["content"]
        or legacy_profile
        or legacy_important
    )
    if not has_data:
        sys.stdout.write("{}\n")
        return

    block = _build_snapshot(user_stats, mem_stats, legacy_profile, legacy_important)
    output = {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": block,
                }
            }
        ]
    }
    try:
        sys.stdout.write(json.dumps(output, ensure_ascii=False) + "\n")
    except UnicodeEncodeError:
        sys.stdout.write(json.dumps(output, ensure_ascii=True) + "\n")
    except Exception:
        sys.stdout.write("{}\n")


if __name__ == "__main__":
    main()
