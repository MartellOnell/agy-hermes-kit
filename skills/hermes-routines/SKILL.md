---
name: hermes-routines
description: >-
  Create and manage scheduled background cron automations and recurring digests
  using Antigravity native schedule sidecars (via install_sidecar.py) or
  in-session timers. Use when the user asks for daily briefings, recurring
  checks, scheduled Telegram/Gmail reports, or automated maintenance routines.
---

# Hermes Routines (Scheduled Automations)

Use Antigravity's native scheduling mechanisms — 100% ToS-compliant, zero external daemons:

- **One-off or temporary in-session timer**: use the built-in `schedule` tool (or tell the user about `/schedule`).
- **Persistent cron automation** (runs even across chats via Antigravity App **Automations**): install a global sidecar into `~/.gemini/config/sidecars/<id>/sidecar.json` using `~/.gemini/config/plugins/agy-hermes-kit/scripts/install_sidecar.py routine`.

## Installer Command

Always preview with `--dry-run` first, confirm the cron timezone and permission grants, then install:

```bash
python3 ~/.gemini/config/plugins/agy-hermes-kit/scripts/install_sidecar.py routine \
  --id "<slug>" \
  --name "<Display Name>" \
  --cron "CRON_TZ=UTC 0 9 * * *" \
  --prompt "<Self-contained task prompt>" \
  --grant "mcp(agy-hermes-kit-memory/*)" \
  --grant "mcp(telegram/telegram-send-message)"
```

## Ready-to-Use Templates

### 1. Morning Briefing (Gmail + Memory -> Telegram)
- **Cron**: `CRON_TZ=UTC 0 9 * * *`
- **Grants**: `mcp(agy-hermes-kit-memory/*)`, `mcp(telegram/telegram-send-message)` (plus Gmail read tool if needed)
- **Prompt**: summarize unread important emails, surface high-importance active notes from `agy-hermes-kit-memory`, and send one concise morning digest to the user's Telegram chat.

### 2. Repo / PR Health Check (Weekdays)
- **Cron**: `CRON_TZ=UTC 30 9 * * 1-5`
- **Grants**: `command(git status)`, `command(git log)`, `mcp(agy-hermes-kit-memory/*)` (or `command(gh pr list)`)
- **Prompt**: check repository status, recent failures, or open PRs, save notable regressions to memory, and summarize concisely.

### 3. Weekly Memory Curator (Hermes Two-Tier Consolidation)
- **Cron**: `CRON_TZ=UTC 0 20 * * 0`
- **Grants**: `mcp(agy-hermes-kit-memory/*)`, `mcp(telegram/telegram-send-message)`
- **Prompt**: call `memory_read("all")`, scan recent topics via `session_search` and `memory_list_recent(limit=50)`, propose or perform safe deduplication/tightening of `MEMORY.md` (<=2,200 chars) and `USER.md` (<=1,375 chars) without deleting ambiguous facts, move overflow details to `memory_save`, and send a short weekly cleanup digest.

## Safety & Activation Rules

1. Never edit `~/.gemini/config/config.json` directly.
2. Never overwrite an existing sidecar (especially `~/.gemini/config/sidecars/telegram-auto-reply/`) without explicit user confirmation and `--force`.
3. After installing, tell the user to open **Automations** in Antigravity App, review the requested `access_grants`, and toggle the routine **On**.
4. Remind the user that sidecar automations run in Antigravity App (not headless CLI).
