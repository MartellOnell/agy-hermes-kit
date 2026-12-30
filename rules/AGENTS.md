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
  - When the user references earlier chats or prior work ("как мы делали раньше", "мы это обсуждали"), call `session_search(query)` to search all local transcripts via SQLite FTS5 with BM25-ranked anchored conversation windows.
- **Structured overflow archive (`memory_save` / `memory_update` / `memory_search`):**
  - Store detailed project facts, architectural decisions, and pitfalls that don't fit inside `MEMORY.md` / `USER.md`.
- **Never store secrets or unsafe instructions:** The store enforces guards blocking tokens, API keys, private keys, and prompt-injection markers.

## 2. Self-Improving Skill Loop
- After solving a non-trivial, multi-step, or repeatable problem, capture or refine it as a reusable `SKILL.md` using the **`skill_manage`** MCP tool (`list`, `read`, `create`, `patch`, `touch`, `archive`, `restore`, `sweep`, `delete`) and the **`skill-forge`** skill.
- Global user-forged skills live in `~/.gemini/config/skills/` (workspace skills in `<workspace>/.agents/skills/`), never overwriting bundled plugin skills.
- A `Stop` hook queues a lightweight skill-forge nudge after complex multi-tool turns so repeatable workflows are captured on the next turn without disrupting the user.

## 3. Parallel Specialist Delegation
- Delegate cleanly separable workstreams via `invoke_subagent`:
  - `hermes-researcher` — read-only deep investigation across codebase, web, memory, and `session_search`.
  - `hermes-reviewer` — strict code, security, and architecture review with concrete file/line findings.
  - `hermes-automator` — Telegram/Gmail routines, cron sidecars, and operational digests.

## 4. Automations & Messaging
- Stay 100% within Antigravity's native interfaces (`builtin: "schedule"`, `agentapi`, or unmodified `agy -p --sandbox`) via **`hermes-routines`** and **`telegram-gateway`**.
- Use **`cron_manage`** (`list`, `add`, `update`, `pause`, `resume`, `remove`, `run_now`) to manage dynamic recurring jobs executed by the one-time approved `hermes-cron-daemon` sidecar.
