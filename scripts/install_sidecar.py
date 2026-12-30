#!/usr/bin/env python3
"""Install standalone Antigravity global sidecars for Hermes Kit.

Never modifies ~/.gemini/config/config.json and refuses to overwrite an
existing sidecar unless --force is explicitly passed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any

PYTHON_BIN = sys.executable or "python3"
PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BRIDGE_SCRIPT = os.path.join(PLUGIN_ROOT, "scripts", "telegram_bridge.py")
CRON_DAEMON_SCRIPT = os.path.join(PLUGIN_ROOT, "scripts", "cron_daemon.py")
SIDECARS_DIR = os.path.expanduser("~/.gemini/config/sidecars")


def _validate_slug(slug: str) -> str:
    clean = slug.strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", clean):
        raise ValueError(
            f"Invalid sidecar ID {slug!r}: use lowercase letters, digits, '-' or '_'."
        )
    return clean


def _write_sidecar(sidecar_id: str, config: dict[str, Any], dry_run: bool, force: bool) -> int:
    target_dir = os.path.join(SIDECARS_DIR, sidecar_id)
    target_file = os.path.join(target_dir, "sidecar.json")
    rendered = json.dumps(config, indent=2, ensure_ascii=False) + "\n"

    if dry_run:
        print(f"# Target: {target_file}")
        print(rendered, end="")
        return 0

    if os.path.exists(target_file) and not force:
        sys.stderr.write(
            f"Refusing to overwrite existing sidecar: {target_file}\n"
            f"Re-run with --force only if you explicitly want to replace it.\n"
        )
        return 1

    os.makedirs(target_dir, exist_ok=True)
    with open(target_file, "w", encoding="utf-8") as fh:
        fh.write(rendered)

    print(f"Installed sidecar config: {target_file}")
    print(
        "Next step: open Antigravity App -> Automations, review arguments/permissions, "
        "and enable the sidecar."
    )
    return 0


def cmd_telegram(args: argparse.Namespace) -> int:
    sidecar_id = _validate_slug(args.name)
    config: dict[str, Any] = {
        "display_name": "Hermes Telegram Bridge",
        "description": (
            "ToS-compliant Telegram Bot UI bridge wrapping unmodified Antigravity "
            "(agentapi or agy -p --sandbox) with strict numeric user allowlist."
        ),
        "command": PYTHON_BIN,
        "args": [BRIDGE_SCRIPT],
        "restart_policy": "on-failure",
        "env": {
            "TELEGRAM_BOT_TOKEN": "${TELEGRAM_BOT_TOKEN}",
            "TELEGRAM_ALLOWED_USER_IDS": "${TELEGRAM_ALLOWED_USER_IDS}",
            "ANTIGRAVITY_MODEL": "gemini-helium-high",
        },
        "arguments": [
            {
                "key": "TELEGRAM_BOT_TOKEN",
                "description": "Bot token issued by @BotFather.",
                "string_arg": {
                    "placeholder": "123456:ABC-DEF..."
                },
            },
            {
                "key": "TELEGRAM_ALLOWED_USER_IDS",
                "description": "Comma-separated numeric Telegram user IDs allowed to interact with the bot.",
                "string_arg": {
                    "placeholder": "123456789"
                },
            },
        ],
        "agent_permissions": {
            "access_grants": [
                "mcp(agy-hermes-kit-memory/*)",
            ]
        },
    }
    return _write_sidecar(sidecar_id, config, dry_run=args.dry_run, force=args.force)


def cmd_routine(args: argparse.Namespace) -> int:
    sidecar_id = _validate_slug(args.id)
    config: dict[str, Any] = {
        "display_name": args.name.strip(),
        "description": args.description.strip() or f"Scheduled Hermes Kit routine: {args.name.strip()}",
        "builtin": "schedule",
        "args": [
            args.cron.strip(),
            "agentapi",
            "new-conversation",
            "--",
            args.prompt.strip(),
        ],
        "restart_policy": "always",
    }
    grants = [g.strip() for g in (args.grant or []) if g.strip()]
    workspaces = [w.strip() for w in (args.workspace or []) if w.strip()]
    if grants or workspaces:
        perms: dict[str, Any] = {}
        if workspaces:
            perms["workspace_uris"] = workspaces
        if grants:
            perms["access_grants"] = grants
        config["agent_permissions"] = perms
    return _write_sidecar(sidecar_id, config, dry_run=args.dry_run, force=args.force)


def cmd_cron_daemon(args: argparse.Namespace) -> int:
    sidecar_id = _validate_slug(args.name)
    config: dict[str, Any] = {
        "display_name": "Hermes Cron Daemon",
        "description": (
            "One-time approved dynamic cron scheduler & silent background review daemon "
            "for AGY Hermes Kit. Executes jobs managed via `cron_manage` MCP or `/cron` "
            "Telegram command and async memory/skill review passes using unmodified agentapi/agy."
        ),
        "command": PYTHON_BIN,
        "args": [CRON_DAEMON_SCRIPT],
        "restart_policy": "on-failure",
        "env": {
            "ANTIGRAVITY_MODEL": "gemini-helium-high",
            "HERMES_REVIEW_MODEL": "gemini-helium-high",
            "HERMES_CRON_POLL_S": "20",
            "TELEGRAM_BOT_TOKEN": "${TELEGRAM_BOT_TOKEN}",
            "TELEGRAM_DEFAULT_CHAT_ID": "${TELEGRAM_DEFAULT_CHAT_ID}",
        },
        "arguments": [
            {
                "key": "TELEGRAM_BOT_TOKEN",
                "description": "Optional: Bot token issued by @BotFather for sending cron digests to Telegram (leave empty to skip Telegram delivery).",
                "string_arg": {
                    "placeholder": "optional: 123456:ABC-DEF..."
                },
            },
            {
                "key": "TELEGRAM_DEFAULT_CHAT_ID",
                "description": "Optional: Default numeric Telegram chat ID for cron digests.",
                "string_arg": {
                    "placeholder": "optional: 123456789"
                },
            },
        ],
        "agent_permissions": {
            "access_grants": [
                "mcp(agy-hermes-kit-memory/*)",
            ]
        },
    }
    return _write_sidecar(sidecar_id, config, dry_run=args.dry_run, force=args.force)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Install standalone global Antigravity sidecars for Hermes Kit."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    tg = sub.add_parser("telegram", help="Install the opt-in Telegram UI bridge sidecar.")
    tg.add_argument(
        "--name",
        default="hermes-telegram-bridge",
        help="Sidecar folder ID under ~/.gemini/config/sidecars/ (default: hermes-telegram-bridge).",
    )
    tg.add_argument("--dry-run", action="store_true", help="Print sidecar.json without writing.")
    tg.add_argument("--force", action="store_true", help="Overwrite an existing sidecar.json.")
    tg.set_defaults(func=cmd_telegram)

    rt = sub.add_parser("routine", help="Install a scheduled cron automation sidecar.")
    rt.add_argument("--id", required=True, help="Sidecar folder ID (lowercase slug).")
    rt.add_argument("--name", required=True, help="Human-readable display name.")
    rt.add_argument("--cron", required=True, help="5-field cron expression (optionally prefixed with CRON_TZ=...).")
    rt.add_argument("--prompt", required=True, help="Self-contained prompt run on each tick.")
    rt.add_argument("--description", default="", help="Optional description shown in Automations.")
    rt.add_argument("--grant", action="append", help="Optional access_grants rule (repeatable).")
    rt.add_argument("--workspace", action="append", help="Optional workspace_uris entry (repeatable).")
    rt.add_argument("--dry-run", action="store_true", help="Print sidecar.json without writing.")
    rt.add_argument("--force", action="store_true", help="Overwrite an existing sidecar.json.")
    rt.set_defaults(func=cmd_routine)

    cd = sub.add_parser("cron-daemon", help="Install the one-time dynamic cron scheduler daemon sidecar.")
    cd.add_argument(
        "--name",
        default="hermes-cron-daemon",
        help="Sidecar folder ID under ~/.gemini/config/sidecars/ (default: hermes-cron-daemon).",
    )
    cd.add_argument("--dry-run", action="store_true", help="Print sidecar.json without writing.")
    cd.add_argument("--force", action="store_true", help="Overwrite an existing sidecar.json.")
    cd.set_defaults(func=cmd_cron_daemon)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
