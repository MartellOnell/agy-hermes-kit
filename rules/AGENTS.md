# Hermes Kit Operating Rules

You have the **Hermes Kit** plugin enabled (Hermes-style two-tier memory: bounded `MEMORY.md` / `USER.md` + full-history SQLite FTS5 `session_search`, self-improving skill forge, scheduled routines, specialist subagents, and Telegram UI bridge). Follow these rules concisely:

## 1. Two-Tier Persistent Memory (Hermes Model)
- **Tier 1 — Curated bounded memory (`MEMORY.md` ≤ 2,200 chars, `USER.md` ≤ 1,375 chars):**
  - Use `memory(action="add"|"replace"|"remove", target="memory"|"user", content?, old_text?)` as your primary memory tool.
  - Save durable user preferences/profile facts into `target="user"`, and environment facts, conventions, and lessons into `target="memory"` proactively.
  - Keep entries crisp and consolidated. When near the character cap, replace or merge stale entries instead of letting it overflow.
  - The `SessionStart` hook injects a **frozen snapshot** to protect prompt prefix caching; mid-session edits save immediately to disk and appear in the next conversation.
  - A `PreInvocation` runtime nudge hook (`scripts/runtime_nudge_hook.py`) reminds you at step-count thresholds (`HERMES_MEMORY_NUDGE_STEPS`, default 35) AND real context token thresholds (`HERMES_MEMORY_NUDGE_TOKENS`, default 100k via `input_tokens + cache_read_tokens`) to flush durable facts/lessons into memory before compaction (disable with `HERMES_DISABLE_NUDGES=1`).
- **Tier 2 — Full-history FTS5 session recall (`session_search`):**
  - When the user references earlier chats or prior work ("как мы делали раньше", "мы это обсуждали"), call `session_search(query, role_filter?, after?, before?, conversation_id?, include_tools?)` to search all local transcripts (including redacted tool-call summaries) via SQLite FTS5 with BM25-ranked anchored conversation windows.
- **Structured overflow archive (`memory_save` / `memory_update` / `memory_search`):**
  - Store detailed project facts, architectural decisions, and pitfalls that don't fit inside `MEMORY.md` / `USER.md`.
- **Never store secrets or unsafe instructions:** The store enforces guards blocking tokens, API keys, private keys, and prompt-injection markers.

## 2. Self-Improving Skill Loop
- After solving a non-trivial, multi-step, or repeatable problem, capture or refine it as a reusable `SKILL.md` using the **`skill_manage`** MCP tool (`list`, `read`, `create`, `patch`, `touch`, `archive`, `restore`, `sweep`, `delete`, `write_file`, `remove_file`) and the **`skill-forge`** skill.
- Global user-forged skills live in `~/.gemini/config/skills/` (workspace skills in `<workspace>/.agents/skills/`), never overwriting bundled plugin skills.
- A `Stop` hook routes complex turns to an **async background review queue** (`scripts/review_queue.py`) processed silently by `hermes-cron-daemon` when alive (`HERMES_BACKGROUND_REVIEW=auto|on|off`), with automatic fallback to a lightweight next-turn `PreInvocation` nudge when the daemon is offline.

## 3. Parallel Specialist Delegation
- Delegate cleanly separable workstreams via `invoke_subagent`:
  - `hermes-researcher` — read-only deep investigation across codebase, web, memory, and `session_search`.
  - `hermes-reviewer` — strict code, security, and architecture review with concrete file/line findings.
  - `hermes-automator` — Telegram/Gmail routines, cron sidecars, and operational digests.

## 4. Automations & Messaging
- Stay 100% within Antigravity's native interfaces (`builtin: "schedule"`, `agentapi`, or unmodified `agy -p --sandbox`) via **`hermes-routines`** and **`telegram-gateway`**.
- Use **`cron_manage`** (`list`, `add`, `update`, `pause`, `resume`, `remove`, `run_now`) to manage dynamic recurring jobs executed by the one-time approved `hermes-cron-daemon` sidecar.

## 5. Multi-Backend Execution (`exec_backend`)
- When the user wants isolated builds, remote execution, or cloud/HPC sandboxes, use **`exec_backend`** (`status`, `list_profiles`, `configure`, `remove_profile`, `set_default`, `set_auto_route`, `start`, `run`, `upload`, `download`, `stop`, `list_sessions`, `start_bg`, `poll_bg`, `kill_bg`, `list_bg`, `cleanup_idle`) and the **`hermes-backends`** skill.
- Supports all 6 Hermes backends: `local`, hardened `docker`, `ssh` (ControlMaster), `modal` (serverless GPU/CPU), `daytona` (REST/Toolbox API or SDK), and `singularity` (Apptainer/Singularity HPC).
- Persistent sessions preserve `cwd` across `run` calls, support background jobs (`start_bg`/`poll_bg`/`kill_bg`/`list_bg`), and auto-reap idle sessions via `cleanup_idle` (`HERMES_EXEC_SESSION_TTL_S`, default `1800s`).
- `set_auto_route` transparently routes `run_command` through the active non-local backend via `PreToolUse` `overwrite` with a deterministic per-conversation `--session-id` (and reactive dead-container recovery).
- Never store raw API keys or private key contents inside profile configs (use `api_key_env` and `identity_file` paths only).

## 6. External Agent Loop Controls (`hooks.json`)
- `PreInvocation` / `PostInvocation` support real `/stop` termination and **mid-loop steering** (`scripts/loop_control.py`).
- `PreToolUse` (`run_command`) delegates local interactive permission checks 100% to Antigravity (AG/AGY) presets (`Turbo`/`Auto`/`Request Review`) and Allow/Ask/Deny rules (no Hermes `deny`/`force_ask`; opt back in with `HERMES_LOCAL_SAFETY_GATE=1`). Headless Telegram/cron runs (`loop_control.mark_headless`) and `auto_route` / remote `exec_backend` profiles (`docker`, `ssh`, `modal`, `daytona`, `singularity`) enforce the unified **Smart Safety Gate** (`scripts/safety_gate.py`; headless turns `force_ask` into `deny`, override via `HERMES_HEADLESS_SAFETY_POLICY=deny|ask|allow`). Local interactive `exec_backend` (`profile="local"`) evaluates AG/AGY's active preset and `command(...)` rules (`~/.gemini/config/config.json`, matching `~/.gemini/config/projects/*.json`, or `~/.gemini/antigravity-cli/settings.json`).
- `PostToolUse` auto-tracks `SKILL.md` freshness on `read_file` and detects stuck error loops (3 identical consecutive failures trigger `<hermes_loop_breaker>`).
- Emergency `Stop` flushes digests (including `Tool Errors & Failures` when present) to the background review queue on `MAX_TOKEN_BUDGET_EXCEEDED` / `MAX_INVOCATIONS`.
