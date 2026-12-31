---
name: hermes-memory
description: >-
  Manage Hermes-style two-tier persistent memory: curated bounded MEMORY.md
  (<=2,200 chars) and USER.md (<=1,375 chars) with add/replace/remove,
  full-history SQLite FTS5 session_search over all transcripts, and the
  structured overflow archive. Use when asked to remember, update, forget,
  consolidate, or recall memories or earlier conversations.
---

# Hermes Memory Runbook

Hermes Kit mirrors Hermes Agent's exact two-tier memory architecture, stored locally at `~/.gemini/config/plugin-data/agy-hermes-kit/`:

- **Tier 1 (Curated bounded Markdown):**
  - `memories/USER.md` (limit **1,375 chars**) — user profile, preferences, communication style.
  - `memories/MEMORY.md` (limit **2,200 chars**) — durable environment facts, conventions, lessons.
  - Injected **once** at `SessionStart` as a frozen snapshot with usage meters (`[X% — A/B chars]`) to protect prompt prefix caching.
- **Tier 2 (Full-history SQLite FTS5 session index):**
  - `memory.db` (`session_messages` + `session_messages_fts`, `unicode61`) incrementally indexes **all** local Antigravity transcript roots (`~/.gemini/antigravity/brain`, `~/.gemini/antigravity-cli/brain`, and `~/.gemini/antigravity-ide/brain`, `*/.system_generated/logs/transcript.jsonl`; overridable via `HERMES_BRAIN_DIR` / `HERMES_BRAIN_DIRS`), including redacted `tool_calls` summaries (`role="tool"` / appended to `assistant`). Auto-reindexes on `parser_version` upgrades.
- **Overflow structured archive:**
  - `memories` + `memories_fts` inside `memory.db` for longer/tagged project notes that shouldn't bloat `MEMORY.md`.

## MCP Tools

- **`memory(action="add"|"replace"|"remove", target="memory"|"user", content?, old_text?)`** — primary Hermes tool. Rejects duplicates, budget overflows, secrets, and prompt-injection markers. `old_text` must uniquely match one entry for `replace`/`remove`.
- **`memory_read(target="all"|"memory"|"user")`** — inspect exact entries and live character usage (`X/Y chars`).
- **`session_search(query, role_filter?, limit=5, context_window=2, after?, before?, conversation_id?, include_tools=true)`** — incremental FTS5 sync + BM25 search returning anchored conversation windows (`±context_window` surrounding turns) and `conversation://` links. Supports `role_filter="user"|"assistant"|"tool"`, ISO date bounds (`after`/`before`), exact `conversation_id`, and toggling pure tool steps (`include_tools`).
- **`memory_save` / `memory_update` / `memory_search` / `memory_list_recent` / `memory_delete`** — structured archive with deduplication and partial updates.
- **`memory_get_profile` / `memory_set_profile` / `memory_search_transcripts`** — backwards-compatible aliases (`memory_search_transcripts` delegates to the indexed FTS5 `session_search`).

## Workflow

1. **Before saving into `MEMORY.md` / `USER.md`**, check `memory_read` if you're unsure about existing entries or budget.
   - Use `action="replace"` to update an evolving fact instead of appending a duplicate.
   - If the budget is near 100%, consolidate multiple entries or move low-priority details into `memory_save`.
2. **Recalling past work**: call `session_search(query)` first (and `memory_search(query)` if checking archived project notes).
3. **Consolidating memory**:
   - Call `memory_read("all")` and `memory_list_recent(limit=50)`.
   - Remove stale facts, merge overlapping bullets, and tighten phrasing so `USER.md` and `MEMORY.md` stay sharp and well under their limits.
4. **Never store secrets**: tokens, API keys, passwords, and private keys are automatically rejected.
