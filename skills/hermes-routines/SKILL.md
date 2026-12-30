---
name: hermes-routines
description: >-
  Create and manage scheduled background cron automations and recurring digests
  using the dynamic `cron_manage` MCP tool + `hermes-cron-daemon` sidecar,
  Antigravity native schedule sidecars (via install_sidecar.py), or in-session
  timers. Use when the user asks for daily briefings, recurring checks,
  scheduled Telegram/Gmail reports, or automated maintenance routines.
---

# Hermes Routines (Scheduled Automations)

Choose the scheduling mode that best fits — 100% ToS-compliant, executing only through unmodified `agentapi` or `agy -p --sandbox`:

- **Mode A — Dynamic `cron_manage` MCP + one-time `hermes-cron-daemon` (recommended, Hermes-style)**:
  - Install and approve **one** daemon sidecar once, then create/pause/resume/remove/run jobs dynamically via the `cron_manage` MCP tool or `/cron` in Telegram without touching **Automations** again:
    ```bash
    python3 ~/.gemini/config/plugins/agy-hermes-kit/scripts/install_sidecar.py cron-daemon --dry-run
    python3 ~/.gemini/config/plugins/agy-hermes-kit/scripts/install_sidecar.py cron-daemon
    ```
  - Enable **Hermes Cron Daemon** in Antigravity App -> **Automations** (optional: provide `TELEGRAM_BOT_TOKEN` and `TELEGRAM_DEFAULT_CHAT_ID` to deliver job outputs straight to Telegram).
  - Manage jobs anytime with `cron_manage(action="add"|"list"|"update"|"pause"|"resume"|"remove"|"run_now", ...)`.
  - Supports `CRON_TZ=<UTC|UTC+6|IANA>` prefixes, `@hourly` / `@daily` / `@weekly` / `@monthly` shorthands, **one-shot jobs** via `run_at` (ISO-8601 or `+30m`/`+2h`/`+1d`, optional `delete_after_run`), and **catch-up** for missed slots (`catch_up=true`, `catch_up_window_m=60`).
  - Also executes silent asynchronous **background memory/skill reviews** queued by `runtime_nudge_hook.py` (uses `HERMES_REVIEW_MODEL=gemini-helium-high`, guarded by `<hermes_background_review>` marker) and waits for real `agentapi` completion status (`HERMES_CRON_WAIT_FOR_COMPLETION=1`).
  - Diagnostics: `python3 ~/.gemini/config/plugins/agy-hermes-kit/scripts/cron_daemon.py --check`.
- **Mode B — Standalone per-routine native `builtin: "schedule"` sidecar**:
  - Good for isolated routines that need their own dedicated `access_grants`:
    ```bash
    python3 ~/.gemini/config/plugins/agy-hermes-kit/scripts/install_sidecar.py routine \
      --id "<slug>" \
      --name "<Display Name>" \
      --cron "CRON_TZ=UTC 0 9 * * *" \
      --prompt "<Self-contained task prompt>" \
      --grant "mcp(agy-hermes-kit-memory/*)" \
      --grant "mcp(telegram/telegram-send-message)"
    ```
- **Mode C — One-off or temporary in-session timer**:
  - Use the built-in `schedule` tool (or tell the user about `/schedule`).

## Ready-to-Use Templates

### 1. Morning Briefing (Gmail + Memory -> Telegram)
- **Cron**: `CRON_TZ=UTC 0 9 * * *`
- **Prompt**: summarize unread important emails, surface high-importance active notes from `agy-hermes-kit-memory`, and send one concise morning digest to the user's Telegram chat.

### 2. Repo / PR Health Check (Weekdays)
- **Cron**: `CRON_TZ=UTC 30 9 * * 1-5`
- **Prompt**: check repository status, recent failures, or open PRs, save notable regressions to memory, and summarize concisely.

### 3. Weekly Memory Curator (Hermes Two-Tier Consolidation)
- **Cron**: `CRON_TZ=UTC 0 20 * * 0`
- **Prompt**: call `memory_read("all")`, scan recent topics via `session_search` and `memory_list_recent(limit=50)`, propose or perform safe deduplication/tightening of `MEMORY.md` (<=2,200 chars) and `USER.md` (<=1,375 chars) without deleting ambiguous facts, move overflow details to `memory_save`, and send a short weekly cleanup digest.

## Safety & Activation Rules

1. Never edit `~/.gemini/config/config.json` directly.
2. Never overwrite an existing sidecar without explicit user confirmation and `--force`.
3. Never store tokens, passwords, or secrets inside cron job prompts.
4. Remind the user that sidecar automations run in Antigravity App (not headless CLI).
