#!/usr/bin/env python3
"""SessionStart hook injecting a frozen Hermes-style snapshot of memory.

Reads USER.md (<=1,375 chars) and MEMORY.md (<=2,200 chars) once at session
startup to preserve prompt prefix caching. Also includes legacy SQLite
user_profile / high-importance memories only if present.
"""

from __future__ import annotations

import json
import os
import sys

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


def _build_snapshot(
    user_stats: dict,
    mem_stats: dict,
    legacy_profile: dict[str, str],
    legacy_important: list[dict],
) -> str:
    sections: list[str] = ["<hermes_memory>"]

    if user_stats["content"]:
        sections.append(_fmt_meter("USER PROFILE", user_stats))
        sections.append(user_stats["content"])

    if mem_stats["content"]:
        sections.append(_fmt_meter("MEMORY", mem_stats))
        sections.append(mem_stats["content"])

    if legacy_profile:
        sections.append("═══ LEGACY PROFILE ═══")
        for key, value in legacy_profile.items():
            sections.append(f"- {key}: {value}")

    if legacy_important:
        sections.append("═══ ARCHIVE HIGHLIGHTS ═══")
        for item in legacy_important:
            meta = [f"#{item['id']}", item["category"], f"imp:{item['importance']}"]
            if item.get("project"):
                meta.append(f"proj:{item['project']}")
            sections.append(f"- [{', '.join(meta)}] {item['content']}")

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
    sys.stdout.write(json.dumps(output, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
