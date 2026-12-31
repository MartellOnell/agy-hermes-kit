#!/usr/bin/env python3
"""Pure-stdlib MCP stdio server exposing Hermes-identical two-tier memory."""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Optional

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import cron_store  # noqa: E402
import exec_backends  # noqa: E402
import memory_store  # noqa: E402
import skill_store  # noqa: E402

SERVER_NAME = "agy-hermes-kit-memory"
SERVER_VERSION = "1.5.0"
MAX_MCP_LINE_BYTES = 2 * 1024 * 1024
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "memory",
        "description": (
            "Hermes-style curated bounded persistent memory backed by MEMORY.md (<=2,200 chars) "
            "and USER.md (<=1,375 chars). Supports action='add'|'replace'|'remove' on "
            "target='memory'|'user'. Frozen into SessionStart snapshot to protect prompt cache; "
            "mid-session edits save immediately to disk. Rejects secrets and prompt injections."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["add", "replace", "remove"],
                    "description": "Mutation action: add, replace, or remove.",
                },
                "target": {
                    "type": "string",
                    "enum": ["memory", "user"],
                    "description": "'memory' (MEMORY.md: facts, conventions, lessons) or 'user' (USER.md: profile, preferences).",
                },
                "content": {
                    "type": "string",
                    "description": "New entry text (required for 'add' and 'replace').",
                },
                "old_text": {
                    "type": "string",
                    "description": "Unique case-insensitive substring matching exactly one existing entry (required for 'replace' and 'remove').",
                },
            },
            "required": ["action", "target"],
        },
    },
    {
        "name": "memory_read",
        "description": "Read current curated bounded memory (USER.md and/or MEMORY.md) with live character usage telemetry.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "enum": ["all", "memory", "user"],
                    "default": "all",
                    "description": "Which curated memory store to read.",
                },
            },
        },
    },
    {
        "name": "session_search",
        "description": (
            "Hermes-style full-history SQLite FTS5 search over ALL local Antigravity conversation "
            "transcripts (incrementally synced). Returns BM25-ranked anchored conversation windows "
            "with surrounding context turns."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search keywords or phrase (Cyrillic, English, punctuation-safe).",
                },
                "role_filter": {
                    "type": "string",
                    "enum": ["user", "assistant", "tool"],
                    "description": "Optional role filter ('user', 'assistant', or 'tool').",
                },
                "after": {
                    "type": "string",
                    "description": "Optional lower ISO date/datetime bound (e.g. '2026-12-01').",
                },
                "before": {
                    "type": "string",
                    "description": "Optional upper ISO date/datetime bound (e.g. '2026-12-31').",
                },
                "conversation_id": {
                    "type": "string",
                    "description": "Optional exact conversation ID filter.",
                },
                "include_tools": {
                    "type": "boolean",
                    "default": True,
                    "description": "Include pure tool-call steps in results (defaults true).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum conversations to return (1..20).",
                    "minimum": 1,
                    "maximum": 20,
                    "default": 5,
                },
                "context_window": {
                    "type": "integer",
                    "description": "Adjacent messages to include before and after the top hit (0..5).",
                    "minimum": 0,
                    "maximum": 5,
                    "default": 2,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_save",
        "description": (
            "Save an overflow structured note/fact/decision/pitfall into the SQLite FTS5 archive "
            "(with automatic exact-duplicate deduplication). Never store secrets."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "Concise, self-contained fact or note to remember.",
                },
                "category": {
                    "type": "string",
                    "description": "Category: fact, preference, decision, project, pitfall, procedure, or note.",
                    "default": "fact",
                },
                "tags": {
                    "type": ["string", "array"],
                    "items": {"type": "string"},
                    "description": "Optional comma-separated tags (or array of tag strings) for filtering and search.",
                    "default": "",
                },
                "project": {
                    "type": "string",
                    "description": "Optional project or workspace identifier.",
                    "default": "",
                },
                "importance": {
                    "type": "integer",
                    "description": "Importance from 1 (low) to 5 (high).",
                    "minimum": 1,
                    "maximum": 5,
                    "default": 3,
                },
            },
            "required": ["content"],
        },
    },
    {
        "name": "memory_update",
        "description": "Update specific fields of an existing record in the SQLite FTS5 memory archive by numeric ID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_id": {
                    "type": "integer",
                    "description": "Numeric ID of the memory record to update.",
                },
                "content": {
                    "type": "string",
                    "description": "Replacement content text.",
                },
                "category": {
                    "type": "string",
                    "description": "Replacement category.",
                },
                "tags": {
                    "type": ["string", "array"],
                    "items": {"type": "string"},
                    "description": "Replacement comma-separated tags (or array of tag strings).",
                },
                "project": {
                    "type": "string",
                    "description": "Replacement project identifier.",
                },
                "importance": {
                    "type": "integer",
                    "description": "Replacement importance (1..5).",
                    "minimum": 1,
                    "maximum": 5,
                },
            },
            "required": ["memory_id"],
        },
    },
    {
        "name": "memory_search",
        "description": (
            "Search the structured SQLite FTS5 memory archive (BM25 + importance + recency) with "
            "automatic LIKE fallback. Safe for Cyrillic, English, and punctuation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query text."},
                "category": {"type": "string", "description": "Optional category filter."},
                "project": {"type": "string", "description": "Optional project filter."},
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of results (1..100).",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 10,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_list_recent",
        "description": "List the most recently updated records in the SQLite FTS5 memory archive.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 15},
                "category": {"type": "string"},
                "project": {"type": "string"},
                "min_importance": {"type": "integer", "minimum": 1, "maximum": 5, "default": 1},
            },
        },
    },
    {
        "name": "memory_delete",
        "description": "Delete a record from the SQLite FTS5 memory archive by its numeric ID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_id": {"type": "integer", "description": "Numeric ID to remove."},
            },
            "required": ["memory_id"],
        },
    },
    {
        "name": "memory_get_profile",
        "description": "Return legacy structured key/value user_profile rows from SQLite.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "memory_set_profile",
        "description": "Set or delete (empty value) a legacy key/value attribute in SQLite user_profile.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string"},
                "value": {"type": "string"},
            },
            "required": ["key", "value"],
        },
    },
    {
        "name": "memory_search_transcripts",
        "description": "Backwards-compatible alias that delegates to the indexed FTS5 session_search.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "skill_manage",
        "description": (
            "Hermes-style self-improving skill manager for user-owned SKILL.md directories "
            "(defaults to ~/.gemini/config/skills/ so plugin updates never overwrite them; "
            "or <workspace>/.agents/skills/ with scope='workspace'). Supports list, read, "
            "create, patch, touch, archive, restore, sweep (stale >=14d, archive >=30d), delete, "
            "write_file, and remove_file (for supporting files like references/ or scripts/). "
            "Validates kebab-case names, YAML frontmatter, secrets, and prompt injections."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "list",
                        "read",
                        "create",
                        "patch",
                        "touch",
                        "archive",
                        "restore",
                        "sweep",
                        "delete",
                        "write_file",
                        "remove_file",
                    ],
                    "description": "Lifecycle action to perform.",
                },
                "name": {
                    "type": "string",
                    "description": "Skill directory name in lowercase kebab-case (required except for list/sweep).",
                },
                "scope": {
                    "type": "string",
                    "enum": ["global", "workspace"],
                    "default": "global",
                    "description": "Where skills live: global (~/.gemini/config/skills) or workspace (<workspace>/.agents/skills).",
                },
                "workspace_path": {
                    "type": "string",
                    "description": "Absolute workspace root path (required when scope='workspace').",
                },
                "description": {
                    "type": "string",
                    "description": "Skill YAML frontmatter description (for create or patch).",
                },
                "body": {
                    "type": "string",
                    "description": "Markdown body for create when raw 'content' is not provided.",
                },
                "content": {
                    "type": "string",
                    "description": "Full raw SKILL.md content including YAML frontmatter (for create).",
                },
                "old_text": {
                    "type": "string",
                    "description": "Unique exact substring to replace during patch.",
                },
                "new_text": {
                    "type": "string",
                    "description": "Replacement text paired with old_text during patch.",
                },
                "append_text": {
                    "type": "string",
                    "description": "Markdown section to append during patch.",
                },
                "file_path": {
                    "type": "string",
                    "description": "Relative path inside the skill folder (e.g. 'references/api.md' or 'scripts/check.py') for read/write_file/remove_file.",
                },
                "file_content": {
                    "type": "string",
                    "description": "UTF-8 text content for action='write_file' (secrets and injections rejected).",
                },
                "overwrite": {
                    "type": "boolean",
                    "default": False,
                    "description": "Allow overwriting an existing skill on create or restore.",
                },
                "include_archived": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include archived skills (.archive/) when action='list'.",
                },
                "stale_days": {
                    "type": "integer",
                    "minimum": 1,
                    "default": 14,
                    "description": "Days without use before a skill is marked stale.",
                },
                "archive_days": {
                    "type": "integer",
                    "minimum": 1,
                    "default": 30,
                    "description": "Days without use before a skill becomes an archive candidate.",
                },
                "dry_run": {
                    "type": "boolean",
                    "default": True,
                    "description": "Preview sweep actions without moving directories (set false to archive).",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "cron_manage",
        "description": (
            "Hermes-style dynamic cron job manager backed by cron_jobs.json and executed by "
            "the one-time approved `hermes-cron-daemon` sidecar (via unmodified agentapi/agy). "
            "Supports list, add, update, pause, resume, remove, and run_now. Supports CRON_TZ= "
            "prefixes (UTC, UTC+6, IANA zones) and @hourly/@daily/@weekly/@monthly shorthands."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "add", "update", "pause", "resume", "remove", "run_now"],
                    "description": "Cron job management action.",
                },
                "id": {
                    "type": "string",
                    "description": "Lowercase slug identifier (optional on add, auto-derived from name).",
                },
                "name": {
                    "type": "string",
                    "description": "Human-readable routine name.",
                },
                "cron": {
                    "type": "string",
                    "description": "5-field POSIX cron expression (optional CRON_TZ= prefix or @daily/@hourly/etc.).",
                },
                "prompt": {
                    "type": "string",
                    "description": "Self-contained prompt to execute when the job fires (no secrets).",
                },
                "model": {
                    "type": "string",
                    "description": "Optional model alias or ID override for this job.",
                },
                "notify_telegram_chat_id": {
                    "type": "string",
                    "description": "Optional numeric Telegram chat ID to deliver the job result.",
                },
                "enabled": {
                    "type": "boolean",
                    "description": "Optional enabled flag (defaults true on add).",
                },
                "run_at": {
                    "type": "string",
                    "description": "Optional one-shot run time: ISO-8601 datetime or relative duration (+30m, +2h, +1d).",
                },
                "one_shot": {
                    "type": "boolean",
                    "description": "If true, disables (or deletes) the job after its first scheduled run.",
                },
                "delete_after_run": {
                    "type": "boolean",
                    "description": "If true on a one_shot job, removes it automatically after execution.",
                },
                "catch_up": {
                    "type": "boolean",
                    "description": "If true, executes the latest missed scheduled slot after downtime within catch_up_window_m.",
                },
                "catch_up_window_m": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1440,
                    "default": 60,
                    "description": "Lookback window in minutes for catch_up (default 60, max 1440).",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "exec_backend",
        "description": (
            "Hermes-style 6 execution backends manager & runner: local, docker (hardened), "
            "ssh (ControlMaster multiplexing), modal (serverless GPU/CPU SDK), daytona "
            "(cloud sandbox REST/Toolbox API or SDK), and singularity (Apptainer/Singularity HPC). "
            "Supports status, list_profiles, configure, remove_profile, set_default, set_auto_route, "
            "start, run (stateful cwd per session + Safety Gate), upload, download, stop, list_sessions, "
            "background processes (start_bg, poll_bg, kill_bg, list_bg), and idle cleanup (cleanup_idle). "
            "Never stores raw API keys in config — use api_key_env or identity_file paths."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "status",
                        "list_profiles",
                        "configure",
                        "remove_profile",
                        "set_default",
                        "set_auto_route",
                        "start",
                        "run",
                        "upload",
                        "download",
                        "stop",
                        "list_sessions",
                        "start_bg",
                        "poll_bg",
                        "kill_bg",
                        "list_bg",
                        "cleanup_idle",
                    ],
                    "description": "Execution backend action to perform.",
                },
                "profile": {
                    "type": "string",
                    "description": "Named backend profile (lowercase slug, e.g. 'local', 'docker-py', 'vps-prod').",
                },
                "backend": {
                    "type": "string",
                    "enum": ["local", "docker", "ssh", "modal", "daytona", "singularity"],
                    "description": "Backend driver type (used with configure or to select a matching profile).",
                },
                "config": {
                    "type": "object",
                    "description": "Backend configuration object for action='configure' (no raw secrets).",
                },
                "command": {
                    "type": "string",
                    "description": "Shell command to execute for action='run'.",
                },
                "session_id": {
                    "type": "string",
                    "description": "Persistent session identifier for start/run/upload/download/stop.",
                },
                "workdir": {
                    "type": "string",
                    "description": "Optional working directory override for action='run'.",
                },
                "env": {
                    "type": "object",
                    "description": "Optional environment variables mapping for action='run'.",
                },
                "timeout_s": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1800,
                    "default": 120,
                    "description": "Command/operation timeout in seconds (1..1800).",
                },
                "persistent": {
                    "type": "boolean",
                    "description": "Override whether action='run' uses a persistent sandbox session.",
                },
                "local_path": {
                    "type": "string",
                    "description": "Local file path for upload/download.",
                },
                "remote_path": {
                    "type": "string",
                    "description": "Remote/container file path for upload/download.",
                },
                "set_default": {
                    "type": "boolean",
                    "default": False,
                    "description": "Set configured profile as default during action='configure'.",
                },
                "all_sessions": {
                    "type": "boolean",
                    "default": False,
                    "description": "Stop all tracked sessions when action='stop'.",
                },
                "enabled": {
                    "type": "boolean",
                    "description": "Enable/disable transparent run_command auto-routing for action='set_auto_route'.",
                },
                "job_id": {
                    "type": "string",
                    "description": "Background job ID for action='poll_bg' or action='kill_bg'.",
                },
                "tail_lines": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1000,
                    "default": 80,
                    "description": "Trailing log lines to return for action='poll_bg'.",
                },
                "force": {
                    "type": "boolean",
                    "default": False,
                    "description": "Send SIGKILL instead of SIGTERM for action='kill_bg'.",
                },
                "idle_ttl_s": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Idle TTL in seconds for action='cleanup_idle' (0 disables).",
                },
            },
            "required": ["action"],
        },
    },
]


_TOOL_NAMES = {t["name"] for t in TOOLS}


def _as_bool(args: dict[str, Any], key: str, default: bool) -> bool:
    val = args.get(key)
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    raise ValueError(f"Parameter {key!r} must be a boolean, got {type(val).__name__}.")


def _as_int(
    args: dict[str, Any],
    key: str,
    default: int | None = None,
    *,
    required: bool = False,
    reject_null: bool = False,
) -> int | None:
    if key in args and args.get(key) is None and reject_null:
        raise ValueError(f"Parameter {key!r} must be an integer, got null.")
    val = args.get(key)
    if val is None:
        if required:
            raise ValueError(f"{key} is required")
        return default
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"Parameter {key!r} must be an integer, got {type(val).__name__}.")
    return val


def _as_str(args: dict[str, Any], key: str, default: str = "", *, required: bool = False) -> str:
    if key not in args or args.get(key) is None:
        if required:
            raise ValueError(f"{key} is required and must be a string.")
        if key in args and args.get(key) is None:
            raise ValueError(f"Parameter {key!r} must be a string, got null.")
        return default
    val = args.get(key)
    if not isinstance(val, str):
        raise ValueError(f"Parameter {key!r} must be a string, got {type(val).__name__}.")
    return val


def _send(payload: dict[str, Any]) -> None:
    try:
        try:
            rendered = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        except UnicodeEncodeError:
            rendered = json.dumps(payload, ensure_ascii=True, allow_nan=False)
        sys.stdout.write(rendered + "\n")
        sys.stdout.flush()
    except BrokenPipeError:
        sys.exit(0)
    except UnicodeEncodeError:
        sys.stdout.write(json.dumps(payload, ensure_ascii=True, allow_nan=False) + "\n")
        sys.stdout.flush()


def _log(msg: str) -> None:
    sys.stderr.write(f"[{SERVER_NAME}] {memory_store.redact_secrets(str(msg))}\n")
    sys.stderr.flush()


def _dispatch_tool(name: str, args: dict[str, Any], meta: Optional[dict[str, Any]] = None) -> Any:
    env_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    meta_cids: list[str] = []
    if isinstance(meta, dict):
        for mkey in ("conversationId", "conversation_id"):
            raw_cid = meta.get(mkey)
            if isinstance(raw_cid, str) and raw_cid.strip():
                meta_cids.append(raw_cid.strip())
    if len(set(meta_cids)) > 1:
        raise ValueError("Conflicting conversationId/conversation_id in request metadata.")
    meta_cid = meta_cids[0] if meta_cids else ""
    if env_cid and meta_cid and meta_cid != env_cid:
        raise ValueError("Mismatched conversationId between environment and request metadata.")
    # Never trust client-supplied params._meta as authoritative conv_id when env is unset;
    # keeping conv_id="" preserves fail-closed headless enforcement (from_mcp=True).
    conv_id = env_cid
    if name == "memory":
        return memory_store.mutate_curated_memory(
            action=_as_str(args, "action", ""),
            target=_as_str(args, "target", ""),
            content=_as_str(args, "content", ""),
            old_text=_as_str(args, "old_text", ""),
        )
    if name == "memory_read":
        return memory_store.read_curated_memory(target=_as_str(args, "target", "all"))
    if name == "session_search":
        return memory_store.session_search(
            query=_as_str(args, "query", ""),
            role_filter=None if args.get("role_filter") is None else _as_str(args, "role_filter", ""),
            limit=_as_int(args, "limit", 5),
            context_window=_as_int(args, "context_window", 2),
            after=None if args.get("after") is None else _as_str(args, "after", ""),
            before=None if args.get("before") is None else _as_str(args, "before", ""),
            conversation_id=None if args.get("conversation_id") is None else _as_str(args, "conversation_id", ""),
            include_tools=_as_bool(args, "include_tools", True),
        )
    if name == "memory_save":
        if "tags" in args and args.get("tags") is None:
            raise ValueError("Parameter 'tags' must be a string or array, got null.")
        raw_tags = args.get("tags", "")
        if not isinstance(raw_tags, (str, list)):
            raise ValueError(f"Parameter 'tags' must be a string or array, got {type(raw_tags).__name__}.")
        if isinstance(raw_tags, list) and not all(isinstance(t, str) for t in raw_tags):
            raise ValueError("Parameter 'tags' array must contain only strings.")
        return memory_store.save_memory(
            content=_as_str(args, "content", ""),
            category=_as_str(args, "category", "fact"),
            tags=raw_tags,
            project=_as_str(args, "project", ""),
            importance=_as_int(args, "importance", 3, reject_null=True),
        )
    if name == "memory_update":
        mem_id = _as_int(args, "memory_id", required=True)
        raw_tags = args.get("tags")
        if raw_tags is not None and not isinstance(raw_tags, (str, list)):
            raise ValueError(f"Parameter 'tags' must be a string or array, got {type(raw_tags).__name__}.")
        if isinstance(raw_tags, list) and not all(isinstance(t, str) for t in raw_tags):
            raise ValueError("Parameter 'tags' array must contain only strings.")
        return memory_store.update_memory(
            memory_id=mem_id,
            content=None if args.get("content") is None else _as_str(args, "content", ""),
            category=None if args.get("category") is None else _as_str(args, "category", ""),
            tags=raw_tags,
            project=None if args.get("project") is None else _as_str(args, "project", ""),
            importance=_as_int(args, "importance", None),
        )
    if name == "memory_search":
        return memory_store.search_memories(
            query=_as_str(args, "query", ""),
            category=None if args.get("category") is None else _as_str(args, "category", ""),
            project=None if args.get("project") is None else _as_str(args, "project", ""),
            limit=_as_int(args, "limit", 10),
        )
    if name == "memory_list_recent":
        return memory_store.list_recent_memories(
            limit=_as_int(args, "limit", 15),
            category=None if args.get("category") is None else _as_str(args, "category", ""),
            project=None if args.get("project") is None else _as_str(args, "project", ""),
            min_importance=_as_int(args, "min_importance", 1),
        )
    if name == "memory_delete":
        mem_id = _as_int(args, "memory_id", required=True)
        deleted = memory_store.delete_memory(mem_id)
        return {"memory_id": mem_id, "deleted": deleted}
    if name == "memory_get_profile":
        return memory_store.get_profile()
    if name == "memory_set_profile":
        return memory_store.set_profile(
            key=_as_str(args, "key", "", required=True),
            value=_as_str(args, "value", "", required=True),
        )
    if name == "memory_search_transcripts":
        return memory_store.search_transcripts(
            query=_as_str(args, "query", ""),
            limit=_as_int(args, "limit", 10),
        )
    if name == "skill_manage":
        return skill_store.manage_skill(
            action=_as_str(args, "action", ""),
            name=_as_str(args, "name", ""),
            scope=_as_str(args, "scope", "global"),
            workspace_path=None if args.get("workspace_path") is None else _as_str(args, "workspace_path", ""),
            description=_as_str(args, "description", ""),
            body=_as_str(args, "body", ""),
            content=_as_str(args, "content", ""),
            old_text=_as_str(args, "old_text", ""),
            new_text=_as_str(args, "new_text", ""),
            append_text=_as_str(args, "append_text", ""),
            file_path=_as_str(args, "file_path", ""),
            file_content=_as_str(args, "file_content", ""),
            overwrite=_as_bool(args, "overwrite", False),
            include_archived=_as_bool(args, "include_archived", False),
            stale_days=_as_int(args, "stale_days", 14),
            archive_days=_as_int(args, "archive_days", 30),
            dry_run=_as_bool(args, "dry_run", True),
            conv_id=conv_id,
            from_mcp=True,
        )
    if name == "cron_manage":
        return cron_store.manage_cron(
            action=_as_str(args, "action", ""),
            id=_as_str(args, "id", ""),
            name=_as_str(args, "name", ""),
            cron=None if args.get("cron") is None else _as_str(args, "cron", ""),
            prompt=_as_str(args, "prompt", ""),
            model=None if args.get("model") is None else _as_str(args, "model", ""),
            notify_telegram_chat_id=args.get("notify_telegram_chat_id"),
            enabled=None if args.get("enabled") is None else _as_bool(args, "enabled", True),
            run_at=None if args.get("run_at") is None else _as_str(args, "run_at", ""),
            one_shot=None if args.get("one_shot") is None else _as_bool(args, "one_shot", False),
            delete_after_run=None if args.get("delete_after_run") is None else _as_bool(args, "delete_after_run", False),
            catch_up=None if args.get("catch_up") is None else _as_bool(args, "catch_up", False),
            catch_up_window_m=_as_int(args, "catch_up_window_m", None),
        )
    if name == "exec_backend":
        # Never expose allow_unsafe to LLM/MCP callers.
        return exec_backends.manage_exec_backend(
            action=_as_str(args, "action", ""),
            profile=_as_str(args, "profile", ""),
            backend=_as_str(args, "backend", ""),
            config=args.get("config"),
            command=_as_str(args, "command", ""),
            session_id=_as_str(args, "session_id", ""),
            workdir=_as_str(args, "workdir", ""),
            env=args.get("env"),
            timeout_s=_as_int(args, "timeout_s", 120),
            persistent=None if args.get("persistent") is None else _as_bool(args, "persistent", True),
            local_path=_as_str(args, "local_path", ""),
            remote_path=_as_str(args, "remote_path", ""),
            set_default=_as_bool(args, "set_default", False),
            all_sessions=_as_bool(args, "all_sessions", False),
            enabled=None if args.get("enabled") is None else _as_bool(args, "enabled", True),
            job_id=_as_str(args, "job_id", ""),
            tail_lines=_as_int(args, "tail_lines", 80),
            force=_as_bool(args, "force", False),
            allow_unsafe=False,
            idle_ttl_s=_as_int(args, "idle_ttl_s", None),
            conv_id=conv_id,
        )
    raise ValueError(f"Unknown tool: {name}")


def _handle_request(req: dict[str, Any]) -> None:
    if "id" not in req:
        return
    req_id = _sanitize_req_id(req.get("id"))
    method = req.get("method")
    if not isinstance(method, str) or not method:
        _send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": "Invalid Request: missing method"},
            }
        )
        return
    raw_params = req.get("params")
    if raw_params is None:
        params: dict[str, Any] = {}
    elif isinstance(raw_params, dict):
        params = raw_params
    else:
        _send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params: expected JSON object"},
            }
        )
        return

    if method == "initialize":
        proto = params.get("protocolVersion")
        if not isinstance(proto, str) or not proto.strip() or len(proto) > 32 or not all(
            ch.isalnum() or ch in "-._" for ch in proto
        ):
            proto = DEFAULT_PROTOCOL_VERSION
        _send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            }
        )
        return

    if method == "ping":
        _send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        return

    if method == "tools/list":
        _send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        return

    if method == "tools/call":
        tool_name = params.get("name", "")
        if not isinstance(tool_name, str) or tool_name not in _TOOL_NAMES:
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown tool: {tool_name}"},
                }
            )
            return
        raw_args = params.get("arguments")
        arguments = {} if raw_args is None else raw_args
        if not isinstance(arguments, dict):
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32602,
                        "message": "Tool arguments must be a JSON object",
                    },
                }
            )
            return
        try:
            meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else None
            result = _dispatch_tool(tool_name, arguments, meta=meta)
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False),
                            }
                        ],
                        "isError": False,
                    },
                }
            )
        except Exception as exc:
            safe_msg = memory_store.redact_secrets(str(exc))
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error: {safe_msg}"}],
                        "isError": True,
                    },
                }
            )
        return

    _send(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    )


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {token}")


def _sanitize_req_id(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, str):
        try:
            val.encode("utf-8")
            return val
        except UnicodeEncodeError:
            return val.encode("utf-8", errors="replace").decode("utf-8")
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        import math
        return val if math.isfinite(val) else None
    return None


def main() -> None:
    while True:
        raw_bytes = sys.stdin.buffer.readline(MAX_MCP_LINE_BYTES + 1)
        if not raw_bytes:
            break
        if len(raw_bytes) > MAX_MCP_LINE_BYTES:
            while raw_bytes and not raw_bytes.endswith(b"\n"):
                raw_bytes = sys.stdin.buffer.readline(MAX_MCP_LINE_BYTES + 1)
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Request line exceeds max size limit"},
                }
            )
            continue
        try:
            line = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            _log(f"Invalid UTF-8 input: {exc}")
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: invalid UTF-8 ({exc})"},
                }
            )
            continue
        raw = line.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw, parse_constant=_reject_non_finite)
        except (json.JSONDecodeError, ValueError, RecursionError) as exc:
            _log(f"Invalid JSON input: {exc}")
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
            )
            continue
        if not isinstance(req, dict):
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Invalid Request: expected JSON object"},
                }
            )
            continue
        try:
            _handle_request(req)
        except Exception as exc:
            _log(f"Unhandled request error: {exc}")
            if "id" in req:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": _sanitize_req_id(req.get("id")),
                        "error": {"code": -32603, "message": f"Internal error: {memory_store.redact_secrets(str(exc))}"},
                    }
                )


if __name__ == "__main__":
    main()
