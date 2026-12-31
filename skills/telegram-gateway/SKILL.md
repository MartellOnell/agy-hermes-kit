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
- Bot tokens are redacted from error messages and stderr logs (including media download failures).
- Supported bot commands:
  - `/start`, `/help` — show usage.
  - `/model [name]` — show or switch the model for this chat (default: `gemini-helium-high`; aliases: `helium`, `helium-med`, `helium-low`, `neon`, `pro`, or any exact model ID; any `hydrogen`/`flash` input maps to `gemini-helium-high`).
  - `/new`, `/reset` — reset the mapped Antigravity conversation ID for that chat (next message starts a fresh conversation).
  - `/sessions`, `/switch <idx|conv_id>` — list recent conversations for this chat and switch the active conversation by 1-based index or ID/prefix.
  - `/retry` — re-execute the last prompt sent in this chat.
  - `/cron [list | pause <id> | resume <id> | run <id> | remove <id>]` — inspect and control dynamic jobs managed by `cron_manage` / `hermes-cron-daemon`.
  - `/backend [status | list | use <profile> | autoroute on|off]` — inspect backends, switch default profile, or toggle transparent `run_command` auto-routing.
  - `/rollover` — flush durable memory and transparently roll over the active chat into a fresh conversation seeded with a concise handoff summary.
  - `/stop` — real cancel + non-blocking stop: writes a cancel flag consumed by `PreInvocation`/`PostInvocation` (`terminationBehavior: "terminate"`), cancels any buffered debounce messages, aborts waiting on `transcript_full.jsonl`, or terminates a running `agy` subprocess immediately.
  - `/status` — display active backend (`agentapi` or `agy`), active model, mapped conversation ID, debounce window, progress update flag, and whether a task is currently running.

## Runtime Features & Env Vars

- **Inbound debounce**: rapid consecutive non-command messages are coalesced into a single prompt.
  - `TELEGRAM_DEBOUNCE_S` (default `1.8`, set `0` to disable)
  - `TELEGRAM_MAX_DEBOUNCE_S` (default `8.0`)
- **Rich message inputs**: supports `caption`, `reply_to_message` quote context, and downloads `photo` (largest size), `document`, `voice`, and `audio` attachments (up to 20 MB) into `<data_dir>/telegram_media/`. Downloaded `voice`/`audio` attachments include a hint to transcribe/listen via native `read_file`.
- **Early error/cancel exit**: detects `CANCELED` and `ERROR_MESSAGE` / `status == "ERROR"` entries in `transcript_full.jsonl` with a short grace window (3s for terminal errors, 15s for retryable attempts) and resets cleanly if a newer recovery step appears.
- **Persistent polling offset**: saved atomically to `<data_dir>/telegram_offset.json` so restarts never replay old updates.
- **Forum topics (`message_thread_id`)**: each topic in a supergroup gets an isolated conversation session, model override, history, debounce buffer, and active-run slot (`chat_id:thread_id`).
- **Outbound media/files**: lines formatted as `MEDIA:<path>` or `[send_file:<path>]` are extracted and sent via `sendPhoto`/`sendVoice`/`sendAudio`/`sendDocument` (pure stdlib multipart upload; blocks `.ssh`/`.aws`/`.gnupg`/`.kube`, `.env*`, `config.json`, `*.pem`/`*.key` and files > 20 MB). Disable with `TELEGRAM_OUTBOUND_MEDIA=0`.
- **Live progress status message**: during multi-tool runs, posts a single temporary message (`⏳ Выполняю задачу...`) updated via `editMessageText` (with optional intermediate text preview) and deleted automatically when the final answer arrives.
  - `TELEGRAM_PROGRESS_UPDATES` (default `1`, set `0` to disable)
  - `TELEGRAM_STREAM_PREVIEW` (default `1`, set `0` to disable intermediate text snippet)
- **Mid-loop steering**: non-command messages sent while a turn is actively running are pushed to `loop_control` and injected into the active loop on the next `PreInvocation`/`PostInvocation` as a `userMessage` (`TELEGRAM_MID_LOOP_STEERING`, default `1`).
- **External context rollover**: automatically triggers a memory flush + handoff into a fresh session once context exceeds `TELEGRAM_ROLLOVER_TOKENS` (default `220000`, set `0` to disable), or manually via `/rollover`.
- **Other optional env vars**: `ANTIGRAVITY_MODEL` (default `gemini-helium-high`), `REPLY_TIMEOUT_S` (default `300`), `BRIDGE_BACKEND` (`agentapi` or `agy`).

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

When running in `agentapi` mode, `telegram_bridge.py` submits the user's message directly via `agentapi new-conversation` / `send-message` and watches `<brain_dir>/<conversationId>/.system_generated/logs/transcript_full.jsonl` (with fallback to `transcript.jsonl`) across `~/.gemini/antigravity/brain`, `~/.gemini/antigravity-cli/brain`, and `~/.gemini/antigravity-ide/brain` (preferring App first for `agentapi`, or CLI first when running standalone with `BRIDGE_BACKEND=agy`; overridable via `HERMES_BRAIN_DIR` / `HERMES_BRAIN_DIRS`) on a background worker thread until a final `PLANNER_RESPONSE` (`status == "DONE"` without pending `tool_calls`), a `CANCELED` marker, a terminal error (after grace period), or `/stop`. While waiting, it sends Telegram `typing` actions and optional live progress edits, then removes the temporary progress message and posts the full answer via `sendMessage`, keeping `getUpdates` polling non-blocking and per-chat turns serialized.

Note: `agy` CLI does not manage App sidecars (`sidecar.json` / `agentapi`). On CLI-only machines, run `scripts/telegram_bridge.py` (and `scripts/cron_daemon.py`) standalone under `launchd`, `systemd`, or `tmux` with `BRIDGE_BACKEND=agy`.
