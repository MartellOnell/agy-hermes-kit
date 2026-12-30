#!/usr/bin/env python3
"""Pure-stdlib MCP stdio server exposing Hermes-identical two-tier memory."""

from __future__ import annotations

import json
import os
import sys
from typing import Any

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import cron_store  # noqa: E402
import exec_backends  # noqa: E402
import memory_store  # noqa: E402
import skill_store  # noqa: E402

SERVER_NAME = "agy-hermes-kit-memory"
SERVER_VERSION = "2.5.0"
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
                    "type": "string",
                    "description": "Optional comma-separated tags for filtering and search.",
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
                    "type": "string",
                    "description": "Replacement comma-separated tags.",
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
            "Supports status, list_profiles, configure, remove_profile, set_default, start, run, "
            "upload, download, stop, and list_sessions. Never stores raw API keys in config — "
            "use api_key_env or identity_file paths."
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
            },
            "required": ["action"],
        },
    },
]


def _send(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _log(msg: str) -> None:
    sys.stderr.write(f"[{SERVER_NAME}] {msg}\n")
    sys.stderr.flush()


def _dispatch_tool(name: str, args: dict[str, Any]) -> Any:
    if name == "memory":
        return memory_store.mutate_curated_memory(
            action=args.get("action", ""),
            target=args.get("target", ""),
            content=args.get("content", ""),
            old_text=args.get("old_text", ""),
        )
    if name == "memory_read":
        return memory_store.read_curated_memory(target=args.get("target", "all"))
    if name == "session_search":
        return memory_store.session_search(
            query=args.get("query", ""),
            role_filter=args.get("role_filter"),
            limit=args.get("limit", 5),
            context_window=args.get("context_window", 2),
            after=args.get("after"),
            before=args.get("before"),
            conversation_id=args.get("conversation_id"),
            include_tools=bool(args.get("include_tools", True)),
        )
    if name == "memory_save":
        return memory_store.save_memory(
            content=args.get("content", ""),
            category=args.get("category", "fact"),
            tags=args.get("tags", ""),
            project=args.get("project", ""),
            importance=args.get("importance", 3),
        )
    if name == "memory_update":
        mem_id = args.get("memory_id")
        if mem_id is None:
            raise ValueError("memory_id is required")
        return memory_store.update_memory(
            memory_id=int(mem_id),
            content=args.get("content"),
            category=args.get("category"),
            tags=args.get("tags"),
            project=args.get("project"),
            importance=args.get("importance"),
        )
    if name == "memory_search":
        return memory_store.search_memories(
            query=args.get("query", ""),
            category=args.get("category"),
            project=args.get("project"),
            limit=args.get("limit", 10),
        )
    if name == "memory_list_recent":
        return memory_store.list_recent_memories(
            limit=args.get("limit", 15),
            category=args.get("category"),
            project=args.get("project"),
            min_importance=args.get("min_importance", 1),
        )
    if name == "memory_delete":
        mem_id = args.get("memory_id")
        if mem_id is None:
            raise ValueError("memory_id is required")
        deleted = memory_store.delete_memory(int(mem_id))
        return {"memory_id": int(mem_id), "deleted": deleted}
    if name == "memory_get_profile":
        return memory_store.get_profile()
    if name == "memory_set_profile":
        return memory_store.set_profile(
            key=args.get("key", ""),
            value=args.get("value", ""),
        )
    if name == "memory_search_transcripts":
        return memory_store.search_transcripts(
            query=args.get("query", ""),
            limit=args.get("limit", 10),
        )
    if name == "skill_manage":
        return skill_store.manage_skill(
            action=args.get("action", ""),
            name=args.get("name", ""),
            scope=args.get("scope", "global"),
            workspace_path=args.get("workspace_path"),
            description=args.get("description", ""),
            body=args.get("body", ""),
            content=args.get("content", ""),
            old_text=args.get("old_text", ""),
            new_text=args.get("new_text", ""),
            append_text=args.get("append_text", ""),
            file_path=args.get("file_path", ""),
            file_content=args.get("file_content", ""),
            overwrite=bool(args.get("overwrite", False)),
            include_archived=bool(args.get("include_archived", False)),
            stale_days=args.get("stale_days", 14),
            archive_days=args.get("archive_days", 30),
            dry_run=bool(args.get("dry_run", True)),
        )
    if name == "cron_manage":
        return cron_store.manage_cron(
            action=args.get("action", ""),
            id=args.get("id", ""),
            name=args.get("name", ""),
            cron=args.get("cron", ""),
            prompt=args.get("prompt", ""),
            model=args.get("model"),
            notify_telegram_chat_id=args.get("notify_telegram_chat_id"),
            enabled=args.get("enabled"),
            run_at=args.get("run_at"),
            one_shot=args.get("one_shot"),
            delete_after_run=args.get("delete_after_run"),
            catch_up=args.get("catch_up"),
            catch_up_window_m=args.get("catch_up_window_m"),
        )
    if name == "exec_backend":
        return exec_backends.manage_exec_backend(
            action=args.get("action", ""),
            profile=args.get("profile", ""),
            backend=args.get("backend", ""),
            config=args.get("config"),
            command=args.get("command", ""),
            session_id=args.get("session_id", ""),
            workdir=args.get("workdir", ""),
            env=args.get("env"),
            timeout_s=args.get("timeout_s", 120),
            persistent=args.get("persistent"),
            local_path=args.get("local_path", ""),
            remote_path=args.get("remote_path", ""),
            set_default=bool(args.get("set_default", False)),
            all_sessions=bool(args.get("all_sessions", False)),
            enabled=args.get("enabled"),
        )
    raise KeyError(f"Unknown tool: {name}")


def _handle_request(req: dict[str, Any]) -> None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    if req_id is None:
        return

    if method == "initialize":
        proto = params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION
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
        arguments = params.get("arguments") or {}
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
            result = _dispatch_tool(tool_name, arguments)
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(result, ensure_ascii=False, indent=2),
                            }
                        ],
                        "isError": False,
                    },
                }
            )
        except KeyError as exc:
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": str(exc)},
                }
            )
        except Exception as exc:
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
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


def main() -> None:
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except json.JSONDecodeError as exc:
            _log(f"Invalid JSON input: {exc}")
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
            )
            continue
        if isinstance(req, dict):
            _handle_request(req)


if __name__ == "__main__":
    main()
