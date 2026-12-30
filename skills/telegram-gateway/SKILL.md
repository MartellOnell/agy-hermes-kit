---
name: telegram-gateway
description: >-
  Set up, configure, and troubleshoot the opt-in ToS-compliant Telegram Bot UI
  bridge sidecar for Antigravity (using install_sidecar.py and
  telegram_bridge.py). Use when the user wants to control or chat with
  Antigravity from their own Telegram bot.
---

# Telegram Gateway (Opt-In UI Bridge)

`telegram_bridge.py` acts strictly as a **third-party user interface wrapper** around the unmodified Antigravity runtime (`agentapi` when running as an Antigravity App sidecar, or `agy -p --output-format json --sandbox` if run standalone with `agy` installed). It does **not** extract OAuth tokens or expose an OpenAI-compatible proxy.

## Security Model

- **Mandatory allowlist**: `TELEGRAM_BOT_TOKEN` and `TELEGRAM_ALLOWED_USER_IDS` (comma-separated numeric Telegram user IDs) are both required; the script refuses to start if either is missing.
- Messages from any user ID not in `TELEGRAM_ALLOWED_USER_IDS` are silently ignored.
- Supported bot commands:
  - `/start`, `/help` — show usage.
  - `/model [name]` — show or switch the model for this chat (default: `gemini-helium-high`; aliases: `helium`, `helium-med`, `helium-low`, `neon`, `hydrogen`, `flash`, `pro`, or any exact model ID).
  - `/new` — reset the mapped Antigravity conversation ID for that chat (next message starts a fresh conversation).
  - `/status` — display active backend (`agentapi` or `agy`), active model, and current mapped conversation ID.

## Setup Steps

1. **Create a bot in Telegram** via `@BotFather` (`/newbot`) and copy the bot token.
2. **Find your numeric Telegram user ID** (e.g., via `@userinfobot` or from `telegram` MCP `telegram-get-profile`).
3. **Preview the sidecar config**:
   ```bash
   python3 ~/.gemini/config/plugins/agy-hermes-kit/scripts/install_sidecar.py telegram --dry-run
   ```
4. **Install the global sidecar**:
   ```bash
   python3 ~/.gemini/config/plugins/agy-hermes-kit/scripts/install_sidecar.py telegram
   ```
   This writes `~/.gemini/config/sidecars/hermes-telegram-bridge/sidecar.json` without touching `config.json` or any existing sidecar.
5. **Enable in Antigravity App**:
   - Open the **Automations** tab.
   - Click to enable **Hermes Telegram Bridge**.
   - Enter `TELEGRAM_BOT_TOKEN` and `TELEGRAM_ALLOWED_USER_IDS` in the setup dialog.
   - Review the declared `agent_permissions` (`mcp(agy-hermes-kit-memory/*)`) and confirm.

## Diagnostics

- Fail-closed config check (safe to run without starting polling):
  ```bash
  python3 ~/.gemini/config/plugins/agy-hermes-kit/scripts/telegram_bridge.py --check
  ```
- Logs in Antigravity App live under `~/.gemini/antigravity/sidecar_data/hermes-telegram-bridge/logs/`.
- Session mappings are stored in `$ANTIGRAVITY_EXECUTABLE_DATA_DIR/telegram_sessions.json` (fallback `~/.gemini/config/plugin-data/agy-hermes-kit/telegram_sessions.json`).

## How `agentapi` Replies Work

When running in `agentapi` mode, `telegram_bridge.py` submits the user's message directly via `agentapi new-conversation` / `send-message` and watches `~/.gemini/antigravity/brain/<conversationId>/.system_generated/logs/transcript_full.jsonl` (with fallback to `transcript.jsonl`) on a background worker thread until the final `PLANNER_RESPONSE` (`status == "DONE"` without pending `tool_calls`) is written. While waiting, it sends Telegram `typing` actions, then posts the full answer straight back through the Bot API (`sendMessage`), keeping `getUpdates` polling non-blocking and per-chat turns strictly serialized.
