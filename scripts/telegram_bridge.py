#!/usr/bin/env python3
"""Opt-in, ToS-compliant Telegram Bot UI bridge for unmodified Antigravity.

Acts strictly as a third-party UI wrapper over `agentapi` (Antigravity App
sidecar) or `agy -p --output-format json --sandbox` (CLI). Does NOT extract
OAuth tokens and does NOT expose an OpenAI-compatible proxy API.

Features:
  - strict numeric user allowlist (`TELEGRAM_ALLOWED_USER_IDS`)
  - inbound message debounce (`TELEGRAM_DEBOUNCE_S`, default 1.8s)
  - `caption`, `reply_to_message`, and photo/document/voice/audio downloads
  - non-blocking `/stop` (cancels pending debounce, polling wait, or `agy` proc)
  - `/new` / `/reset`, `/model`, `/status`, `/help`
  - early exit on transcript `CANCELED` / `ERROR_MESSAGE` with retry grace window
  - live editable progress status message (`TELEGRAM_PROGRESS_UPDATES`)
"""

from __future__ import annotations

import json
import math
import mimetypes
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable, Optional

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import _fs_utils  # noqa: E402
import cron_store  # noqa: E402
import exec_backends  # noqa: E402
import loop_control  # noqa: E402
import memory_store  # noqa: E402

DEFAULT_SESSION_FILE = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/telegram_sessions.json"
)
DEFAULT_BRAIN_DIR = _fs_utils.DEFAULT_APP_BRAIN_DIR
DEFAULT_CLI_BRAIN_DIR = _fs_utils.DEFAULT_CLI_BRAIN_DIR
DEFAULT_IDE_BRAIN_DIR = _fs_utils.DEFAULT_IDE_BRAIN_DIR
DEFAULT_MODEL = "gemini-helium-high"
MODEL_ALIASES: dict[str, str] = {
    "helium": "gemini-helium-high",
    "helium-high": "gemini-helium-high",
    "default": "gemini-helium-high",
    "helium-medium": "gemini-helium-medium",
    "helium-med": "gemini-helium-medium",
    "helium-low": "gemini-helium-low",
    "neon": "gemini-4-neon-high",
    "neon-high": "gemini-4-neon-high",
    "hydrogen": "gemini-helium-high",
    "flash": "gemini-helium-high",
    "pro": "pro",
}
MAX_TG_MESSAGE_LEN = 4000
MAX_TG_CAPTION_LEN = 1024
MAX_MEDIA_BYTES = 20 * 1024 * 1024
MAX_MEDIA_DIR_BYTES = 200 * 1024 * 1024
MAX_MEDIA_AGE_S = 7 * 86400
MAX_OUTBOUND_FILES_PER_REPLY = 5
MAX_REPLY_QUOTE_CHARS = 500
POLL_TIMEOUT_S = 25
DEFAULT_REPLY_TIMEOUT_S = 300
TRANSCRIPT_POLL_INTERVAL_S = 1.5
TYPING_INTERVAL_S = 4.5
DEFAULT_DEBOUNCE_S = 1.8
DEFAULT_MAX_DEBOUNCE_S = 8.0
DEFAULT_ERROR_GRACE_S = 3.0
DEFAULT_RETRY_ERROR_GRACE_S = 15.0
DEFAULT_PROGRESS_DELAY_S = 6.0
DEFAULT_PROGRESS_EDIT_INTERVAL_S = 5.0
DEFAULT_ROLLOVER_TOKENS = 220_000
MAX_SESSION_HISTORY = 20
SLASH_COMMANDS = (
    "/start",
    "/help",
    "/model",
    "/new",
    "/reset",
    "/stop",
    "/status",
    "/sessions",
    "/switch",
    "/retry",
    "/cron",
    "/backend",
    "/rollover",
)

_SESSIONS_LOCK = threading.Lock()
_CHAT_LOCKS_GUARD = threading.Lock()
_CHAT_LOCKS: dict[str, threading.Lock] = {}
_ACTIVE_RUNS_LOCK = threading.Lock()
_ACTIVE_RUNS: dict[str, dict[str, Any]] = {}

_SENSITIVE_PATH_SEGMENTS = {
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".config",
    ".docker",
    ".azure",
    ".gcloud",
    ".terraform",
    ".helm",
    ".google",
}
_SENSITIVE_BASENAMES = {
    ".env",
    "config.json",
    "application_default_credentials.json",
    "credentials.json",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    "id_ed25519_sk",
    "authorized_keys",
    "known_hosts",
    ".netrc",
    ".git-credentials",
    ".npmrc",
    ".pypirc",
    "telegram_sessions.json",
    "telegram_models.json",
    "telegram_session_history.json",
    "telegram_offset.json",
    "exec_backends.json",
    "cron_jobs.json",
    "review_queue.json",
    "memory.db",
    "memory.db-wal",
    "memory.db-shm",
    "memory.db-journal",
    "memory.md",
    "user.md",
    "sidecar.json",
    "hooks.json",
    "mcp_config.json",
    "plugin.json",
    "settings.json",
    "oauth_creds.json",
    "skills_meta.json",
    "cron_daemon_heartbeat.json",
    "hook_state.json",
    ".hermes_hook_state.json",
    ".zsh_history",
    ".bash_history",
    ".python_history",
    ".precheck_key",
    ".precheck_nonces.json",
}
_SENSITIVE_EXTENSIONS = {
    ".pem", ".key", ".p12", ".pfx", ".ppk", ".kdbx",
    ".keychain-db", ".tfstate", ".jks", ".ovpn",
    ".db", ".sqlite", ".sqlite3", ".env",
}
_CHILD_SECRET_ENV_EXACT = set(_fs_utils.PROTECTED_HERMES_ENV_NAMES) | {
    "LD_PRELOAD",
    "DYLD_INSERT_LIBRARIES",
}
_BOT_USERNAME_CACHE: dict[str, str] = {}
MAX_AGY_OUTPUT_BYTES = 4 * 1024 * 1024
MAX_PHOTO_BYTES = 10 * 1024 * 1024
_VALID_CONV_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,127}$")
_VALID_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_BOT_URL_SECRET_RE = re.compile(r"(/(?:file/)?bot)[^/\s]+/")
_PHOTO_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
_VOICE_EXTENSIONS = {".ogg", ".opus"}
_AUDIO_EXTENSIONS = {".mp3", ".m4a", ".wav", ".flac"}
_OUTBOUND_MEDIA_RE = re.compile(
    r"^(?:MEDIA:\s*(.+)|\[send_file:\s*(.+)\])$", flags=re.IGNORECASE
)


def _log(msg: str) -> None:
    sys.stderr.write(f"[hermes-telegram-bridge] {msg}\n")
    sys.stderr.flush()


def _is_falsy(val: str) -> bool:
    return (val or "").strip().lower() in ("0", "false", "no", "off")


def _float_env(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.environ.get(name, "").strip()
    if raw:
        try:
            val = float(raw)
            if math.isfinite(val):
                return max(minimum, val)
        except ValueError:
            pass
    return default


def _redact_token(text: str, token: str) -> str:
    clean = str(text or "")
    if token:
        clean = clean.replace(token, "<REDACTED>")
        encoded = urllib.parse.quote(token, safe="")
        if encoded != token:
            clean = clean.replace(encoded, "<REDACTED>")
    clean = _BOT_URL_SECRET_RE.sub(r"\1<REDACTED>/", clean)
    if token:
        encoded = urllib.parse.quote(token, safe="")
        if encoded != token:
            clean = re.sub(re.escape(encoded), "<REDACTED>", clean, flags=re.I)
    return clean


def _clean_child_env(extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("TELEGRAM_", "LD_", "DYLD_")) and k not in _CHILD_SECRET_ENV_EXACT
    }
    if extra:
        allowed_explicit = {"HERMES_HEADLESS_MODE", "HERMES_NO_REVIEW"}
        for k, v in extra.items():
            if k in allowed_explicit or (
                not k.startswith(("TELEGRAM_", "LD_", "DYLD_")) and k not in _CHILD_SECRET_ENV_EXACT
            ):
                env[k] = v
    return env


def _is_valid_conv_id(conv_id: str) -> bool:
    return bool(conv_id and _VALID_CONV_ID_RE.fullmatch(conv_id.strip()))


def _parse_allowed_ids(raw: str) -> set[int]:
    allowed: set[int] = set()
    for part in (raw or "").split(","):
        token = part.strip()
        if not token:
            continue
        try:
            uid = int(token)
        except ValueError:
            raise ValueError(
                f"Invalid numeric user ID in TELEGRAM_ALLOWED_USER_IDS: {token!r}"
            )
        if uid <= 0:
            raise ValueError(
                f"Invalid numeric user ID in TELEGRAM_ALLOWED_USER_IDS: {token!r} (must be positive)"
            )
        allowed.add(uid)
    return allowed


def _detect_backend() -> str:
    forced = os.environ.get("BRIDGE_BACKEND", "").strip().lower()
    if forced in ("agentapi", "agy"):
        return forced
    if shutil.which("agentapi"):
        return "agentapi"
    if shutil.which("agy"):
        return "agy"
    return "none"


def _session_file_path() -> str:
    data_dir = os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR", "").strip()
    if data_dir:
        return os.path.join(data_dir, "telegram_sessions.json")
    return DEFAULT_SESSION_FILE


def _models_file_path() -> str:
    return os.path.join(os.path.dirname(_session_file_path()), "telegram_models.json")


def _history_file_path() -> str:
    return os.path.join(os.path.dirname(_session_file_path()), "telegram_session_history.json")


def _offset_file_path() -> str:
    return os.path.join(os.path.dirname(_session_file_path()), "telegram_offset.json")


def _media_dir_path() -> str:
    return os.path.join(os.path.dirname(_session_file_path()), "telegram_media")


def _session_key(chat_id: int, message_thread_id: Optional[int] = None) -> str:
    if message_thread_id is not None:
        return f"{chat_id}:{message_thread_id}"
    return str(chat_id)


def _resolve_model(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not cleaned:
        return DEFAULT_MODEL
    lowered = cleaned.lower()
    if "hydrogen" in lowered:
        return DEFAULT_MODEL
    mapped = MODEL_ALIASES.get(lowered, cleaned)
    if not _VALID_MODEL_RE.fullmatch(mapped):
        raise ValueError(f"Invalid model identifier: {raw!r}")
    return mapped


def _default_model() -> str:
    env_model = os.environ.get("ANTIGRAVITY_MODEL", "").strip()
    return _resolve_model(env_model) if env_model else DEFAULT_MODEL


def _brain_dir_paths(override: Optional[str] = None) -> list[str]:
    if _detect_backend() == "agy":
        default_dirs: tuple[str, ...] = (
            DEFAULT_CLI_BRAIN_DIR,
            DEFAULT_BRAIN_DIR,
            DEFAULT_IDE_BRAIN_DIR,
        )
    else:
        default_dirs = (
            DEFAULT_BRAIN_DIR,
            DEFAULT_CLI_BRAIN_DIR,
            DEFAULT_IDE_BRAIN_DIR,
        )
    return _fs_utils.resolve_brain_dirs(
        override,
        default_dirs=default_dirs,
        default_single=DEFAULT_BRAIN_DIR,
        expected_default_single=_fs_utils.DEFAULT_APP_BRAIN_DIR,
    )


def _brain_dir_path(override: Optional[str] = None) -> str:
    return _brain_dir_paths(override)[0]


def _reply_timeout_s() -> int:
    raw = os.environ.get("REPLY_TIMEOUT_S", "").strip()
    if raw:
        try:
            return max(5, int(raw))
        except ValueError:
            pass
    return DEFAULT_REPLY_TIMEOUT_S


def _debounce_window_s() -> float:
    return _float_env("TELEGRAM_DEBOUNCE_S", DEFAULT_DEBOUNCE_S, 0.0)


def _max_debounce_s() -> float:
    return _float_env("TELEGRAM_MAX_DEBOUNCE_S", DEFAULT_MAX_DEBOUNCE_S, 0.0)


def _progress_updates_enabled() -> bool:
    return not _is_falsy(os.environ.get("TELEGRAM_PROGRESS_UPDATES", "1"))


def _stream_preview_enabled() -> bool:
    return not _is_falsy(os.environ.get("TELEGRAM_STREAM_PREVIEW", "1"))


def _outbound_media_enabled() -> bool:
    return not _is_falsy(os.environ.get("TELEGRAM_OUTBOUND_MEDIA", "1"))


def _mid_loop_steering_enabled() -> bool:
    return not _is_falsy(os.environ.get("TELEGRAM_MID_LOOP_STEERING", "1"))


def _rollover_tokens_threshold() -> int:
    raw = os.environ.get("TELEGRAM_ROLLOVER_TOKENS", "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    return DEFAULT_ROLLOVER_TOKENS


def _read_conv_context_tokens(conv_id: str, brain_dir: Optional[str] = None) -> int:
    path = _transcript_path(conv_id, brain_dir=brain_dir)
    if not path or not os.path.isfile(path):
        return 0
    try:
        file_size = os.path.getsize(path)
        if file_size <= 0:
            return 0
        with open(path, "rb") as fh:
            offset = max(0, file_size - 524_288)
            fh.seek(offset)
            chunk = fh.read()
        lines = chunk.decode("utf-8", errors="replace").split("\n")
        if offset > 0 and lines:
            lines = lines[1:]
        for line in reversed(lines):
            raw = line.rstrip("\r").strip()
            if not raw:
                continue
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict) or entry.get("type") != "PLANNER_RESPONSE":
                continue
            if "input_tokens" not in entry and "cache_read_tokens" not in entry:
                continue
            inp = entry.get("input_tokens")
            cache = entry.get("cache_read_tokens")
            in_tok = int(inp) if isinstance(inp, (int, float)) and not isinstance(inp, bool) else 0
            cache_tok = int(cache) if isinstance(cache, (int, float)) and not isinstance(cache, bool) else 0
            total = max(0, in_tok) + max(0, cache_tok)
            if total > 0:
                return total
    except Exception:
        return 0
    return 0


def _get_chat_lock(chat_id: int, message_thread_id: Optional[int] = None) -> threading.Lock:
    key = _session_key(chat_id, message_thread_id)
    with _CHAT_LOCKS_GUARD:
        lock = _CHAT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _CHAT_LOCKS[key] = lock
        return lock


def _is_slash_command(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped.startswith("/"):
        return False
    first = stripped.split(None, 1)[0].split("@", 1)[0].lower()
    return first in SLASH_COMMANDS


def _normalize_command(text: str) -> str:
    stripped = (text or "").strip()
    if not _is_slash_command(stripped):
        return stripped
    parts = stripped.split(None, 1)
    cmd = parts[0].split("@", 1)[0].lower()
    if len(parts) == 1:
        return cmd
    return f"{cmd} {parts[1]}"


def _is_command_for_other_bot(text: str, bot_username: str) -> bool:
    if not bot_username:
        return False
    stripped = (text or "").strip()
    if not _is_slash_command(stripped):
        return False
    first = stripped.split(None, 1)[0]
    if "@" not in first:
        return False
    target = first.split("@", 1)[1].strip().lower()
    return bool(target and target != bot_username.lower())


class ChatDebouncer:
    """Coalesce rapid consecutive messages per chat (or forum topic) into a single prompt."""

    def __init__(
        self,
        window_s: float,
        max_wait_s: float,
        on_flush: Callable[[int, str], None],
        on_flush_with_thread: Optional[Callable[[int, Optional[int], str], None]] = None,
    ) -> None:
        self.window_s = max(0.0, float(window_s))
        self.max_wait_s = max(self.window_s, float(max_wait_s))
        self.on_flush = on_flush
        self.on_flush_with_thread = on_flush_with_thread
        self._lock = threading.Lock()
        self._buffers: dict[str, dict[str, Any]] = {}

    def _emit_flush(
        self, chat_id: int, message_thread_id: Optional[int], combined: str
    ) -> None:
        if self.on_flush_with_thread is not None:
            self.on_flush_with_thread(chat_id, message_thread_id, combined)
        else:
            self.on_flush(chat_id, combined)

    def add(
        self, chat_id: int, text: str, message_thread_id: Optional[int] = None
    ) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return
        if self.window_s <= 0.0:
            t = threading.Thread(
                target=self._emit_flush,
                args=(chat_id, message_thread_id, cleaned),
                daemon=True,
            )
            t.start()
            return

        key = _session_key(chat_id, message_thread_id)
        now = time.monotonic()
        with self._lock:
            entry = self._buffers.get(key)
            if entry is None:
                entry = {
                    "chat_id": chat_id,
                    "thread_id": message_thread_id,
                    "parts": [cleaned],
                    "first_at": now,
                    "timer": None,
                    "gen": 1,
                }
                self._buffers[key] = entry
            else:
                entry["parts"].append(cleaned)
                entry["gen"] = int(entry.get("gen") or 0) + 1
                old_timer = entry.get("timer")
                if old_timer is not None:
                    old_timer.cancel()

            expected_gen = int(entry["gen"])
            elapsed = now - float(entry["first_at"])
            remaining_max = max(0.0, self.max_wait_s - elapsed)
            delay = min(self.window_s, remaining_max)
            timer = threading.Timer(delay, self._flush_key, args=(key, expected_gen))
            timer.daemon = True
            entry["timer"] = timer
            timer.start()

    def _flush_key(self, key: str, expected_gen: Optional[int] = None) -> None:
        with self._lock:
            entry = self._buffers.get(key)
            if not entry:
                return
            if expected_gen is not None and int(entry.get("gen") or 0) != expected_gen:
                return
            self._buffers.pop(key, None)
        combined = "\n\n".join(entry["parts"]).strip()
        if combined:
            self._emit_flush(int(entry["chat_id"]), entry.get("thread_id"), combined)

    def cancel(self, chat_id: int, message_thread_id: Optional[int] = None) -> bool:
        key = _session_key(chat_id, message_thread_id)
        with self._lock:
            entry = self._buffers.pop(key, None)
        if not entry:
            return False
        timer = entry.get("timer")
        if timer is not None:
            timer.cancel()
        return True

    def flush_all(self) -> None:
        with self._lock:
            keys = list(self._buffers.keys())
        for key in keys:
            self._flush_key(key)


def _load_sessions() -> dict[str, str]:
    with _SESSIONS_LOCK:
        path = _session_file_path()
        if not os.path.exists(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
                if isinstance(data, dict):
                    return {str(k): str(v) for k, v in data.items()}
        except Exception as exc:
            _log(f"Failed to load sessions file {path}: {exc}")
        return {}


def _save_sessions(sessions: dict[str, str]) -> None:
    path = _session_file_path()
    with _SESSIONS_LOCK, _fs_utils.file_lock(path):
        _fs_utils.atomic_write_json(path, sessions, mode=0o600)


def _load_models() -> dict[str, str]:
    path = _models_file_path()
    with _SESSIONS_LOCK, _fs_utils.file_lock(path):
        if not os.path.exists(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
                if isinstance(data, dict):
                    return {str(k): str(v) for k, v in data.items()}
        except Exception as exc:
            _log(f"Failed to load models file {path}: {exc}")
        return {}


def _save_models(models: dict[str, str]) -> None:
    path = _models_file_path()
    with _SESSIONS_LOCK, _fs_utils.file_lock(path):
        _fs_utils.atomic_write_json(path, models, mode=0o600)


def _load_history_unlocked(path: str) -> dict[str, dict[str, Any]]:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
            if isinstance(data, dict):
                return {str(k): v for k, v in data.items() if isinstance(v, dict)}
    except Exception as exc:
        _log(f"Failed to load history file {path}: {exc}")
    return {}


def _load_history() -> dict[str, dict[str, Any]]:
    path = _history_file_path()
    with _SESSIONS_LOCK, _fs_utils.file_lock(path):
        return _load_history_unlocked(path)


def _save_history(history: dict[str, dict[str, Any]]) -> None:
    path = _history_file_path()
    with _SESSIONS_LOCK, _fs_utils.file_lock(path):
        _fs_utils.atomic_write_json(path, history, mode=0o600)


def _load_offset() -> int:
    path = _offset_file_path()
    with _SESSIONS_LOCK, _fs_utils.file_lock(path):
        if not os.path.exists(path):
            return 0
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                val = data.get("offset", 0)
                if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                    return val
        except Exception as exc:
            _log(f"Failed to load offset file {path}: {exc}")
        return 0


def _save_offset(offset: int) -> None:
    path = _offset_file_path()
    with _SESSIONS_LOCK, _fs_utils.file_lock(path):
        _fs_utils.atomic_write_json(path, {"offset": int(max(0, offset))}, mode=0o600)


def _record_chat_prompt(
    chat_id: int, prompt: str, message_thread_id: Optional[int] = None
) -> None:
    key = _session_key(chat_id, message_thread_id)
    path = _history_file_path()
    with _SESSIONS_LOCK, _fs_utils.file_lock(path):
        history = _load_history_unlocked(path)
        entry = history.get(key) or {"sessions": [], "last_prompt": ""}
        entry["last_prompt"] = (prompt or "").strip()
        history[key] = entry
        _fs_utils.atomic_write_json(path, history, mode=0o600)


def _record_session_entry(
    chat_id: int,
    conv_id: str,
    preview: str = "",
    message_thread_id: Optional[int] = None,
) -> None:
    if not conv_id:
        return
    key = _session_key(chat_id, message_thread_id)
    now_str = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    clean_preview = memory_store.redact_secrets(
        re.sub(r"\s+", " ", (preview or "").strip())
    )[:80]
    path = _history_file_path()
    with _SESSIONS_LOCK, _fs_utils.file_lock(path):
        history = _load_history_unlocked(path)
        entry = history.get(key) or {"sessions": [], "last_prompt": ""}
        items = entry.get("sessions")
        if not isinstance(items, list):
            items = []
        existing = next((s for s in items if isinstance(s, dict) and s.get("conv_id") == conv_id), None)
        if existing is not None:
            existing["last_used_at"] = now_str
            if clean_preview and not existing.get("preview"):
                existing["preview"] = clean_preview
            items = [existing] + [s for s in items if s is not existing]
        else:
            items.insert(
                0,
                {
                    "conv_id": conv_id,
                    "created_at": now_str,
                    "last_used_at": now_str,
                    "preview": clean_preview,
                },
            )
        entry["sessions"] = items[:MAX_SESSION_HISTORY]
        history[key] = entry
        _fs_utils.atomic_write_json(path, history, mode=0o600)


def _get_chat_history_entry(
    chat_id: int, message_thread_id: Optional[int] = None
) -> dict[str, Any]:
    history = _load_history()
    entry = history.get(_session_key(chat_id, message_thread_id))
    if not isinstance(entry, dict):
        return {"sessions": [], "last_prompt": ""}
    if not isinstance(entry.get("sessions"), list):
        entry["sessions"] = []
    return entry


def _tg_api(
    token: str, method: str, payload: dict[str, Any], timeout: int = 35
) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{token}/{method}"
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _tg_api_multipart(
    token: str,
    method: str,
    fields: dict[str, Any],
    file_field: str,
    file_path: str,
    timeout: int = 60,
) -> dict[str, Any]:
    boundary = f"----HermesKitBoundary{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for k, v in fields.items():
        if v is None:
            continue
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                f"{v}\r\n"
            ).encode("utf-8")
        )
    raw_filename = os.path.basename(file_path)
    filename = re.sub(r'[\r\n"\\]+', "_", raw_filename) or "attachment.bin"
    guessed_mime, _ = mimetypes.guess_type(filename)
    mime = re.sub(r"[\r\n]+", "", guessed_mime or "application/octet-stream") or "application/octet-stream"
    max_allowed = MAX_PHOTO_BYTES if method == "sendPhoto" else MAX_MEDIA_BYTES
    file_bytes = _fs_utils.read_regular_file_bounded(file_path, max_allowed)
    parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode("utf-8")
        + file_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)
    url = f"https://api.telegram.org/bot{token}/{method}"
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _allowed_outbound_roots() -> list[str]:
    env_roots = os.environ.get("TELEGRAM_OUTBOUND_ALLOWED_ROOTS", "").strip()
    if env_roots:
        return [
            os.path.realpath(os.path.expanduser(p.strip()))
            for p in env_roots.split(os.pathsep)
            if p.strip()
        ]
    data_dir = os.path.dirname(_session_file_path())
    return [
        os.path.realpath(os.path.join(data_dir, "telegram_outbox")),
    ]


def _is_safe_outbound_file(file_path: str) -> tuple[bool, str]:
    raw_in = str(file_path or "")
    if "\x00" in raw_in:
        return False, "недопустимый путь к файлу"
    raw = os.path.expanduser(raw_in.strip())
    if not raw:
        return False, "пустой путь к файлу"
    abs_path = os.path.abspath(raw)
    real_path = os.path.realpath(abs_path)
    if not os.path.isfile(real_path):
        return False, "файл не найден"
    segments = {seg.lower() for seg in real_path.replace("\\", "/").split("/") if seg}
    if segments & _SENSITIVE_PATH_SEGMENTS:
        return False, "отказ: путь находится в защищённой директории"
    base = os.path.basename(real_path).lower()
    if (
        base in _SENSITIVE_BASENAMES
        or base.startswith(".env.")
        or base.endswith(("-wal", "-shm", "-journal", ".bak", ".tmp", ".lock"))
        or ".corrupt." in base
        or ".db." in base
    ):
        return False, "отказ: потенциально чувствительный файл"
    _, ext = os.path.splitext(base)
    if ext in _SENSITIVE_EXTENSIONS:
        return False, "отказ: файл ключа/сертификата запрещён к отправке"
    roots = _allowed_outbound_roots()
    in_allowed = False
    for root in roots:
        try:
            if os.path.commonpath([root, real_path]) == root:
                in_allowed = True
                break
        except ValueError:
            continue
    if not in_allowed:
        return False, "отказ: файл находится вне разрешённых директорий"
    try:
        size = os.path.getsize(real_path)
    except OSError:
        return False, "ошибка доступа к файлу"
    if size > MAX_MEDIA_BYTES:
        return False, f"файл превышает лимит {MAX_MEDIA_BYTES} байт"
    return True, real_path


def _send_tg_file(
    token: str,
    chat_id: int,
    file_path: str,
    caption: str = "",
    message_thread_id: Optional[int] = None,
) -> tuple[bool, Optional[str]]:
    ok, info = _is_safe_outbound_file(file_path)
    if not ok:
        return False, info
    abs_path = info
    ext = os.path.splitext(abs_path)[1].lower()
    if ext in _PHOTO_EXTENSIONS:
        try:
            fsize = os.path.getsize(abs_path)
        except OSError:
            fsize = 0
        if fsize > MAX_PHOTO_BYTES:
            method, field = "sendDocument", "document"
        else:
            method, field = "sendPhoto", "photo"
    elif ext in _VOICE_EXTENSIONS:
        method, field = "sendVoice", "voice"
    elif ext in _AUDIO_EXTENSIONS:
        method, field = "sendAudio", "audio"
    else:
        method, field = "sendDocument", "document"
    fields: dict[str, Any] = {"chat_id": chat_id}
    if message_thread_id is not None:
        fields["message_thread_id"] = message_thread_id
    if caption and caption.strip():
        fields["caption"] = _truncate_utf16(caption.strip(), MAX_TG_CAPTION_LEN)
    try:
        resp = _tg_api_multipart(token, method, fields, field, abs_path, timeout=60)
        if not resp.get("ok"):
            return False, f"Telegram {method} returned ok=false"
        return True, None
    except urllib.error.HTTPError as exc:
        _close_http_error(exc)
        safe_err = f"HTTP {exc.code} {_redact_token(str(exc.reason), token)}"
        _log(f"{method} failed for chat {chat_id}: {safe_err}")
        return False, safe_err
    except Exception as exc:
        safe_err = _redact_token(str(exc), token)
        _log(f"{method} failed for chat {chat_id}: {safe_err}")
        return False, safe_err


def _extract_outbound_media(reply_text: str) -> tuple[str, list[str]]:
    if not reply_text:
        return "", []
    kept: list[str] = []
    media_paths: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in re.split(r"\r\n|\n|\r", reply_text):
        stripped = line.strip()
        # CommonMark fenced code blocks permit only 0-3 leading ASCII spaces (never 4 spaces or tab)
        fence_match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence_match:
            run = fence_match.group(1)
            info = fence_match.group(2)
            if not in_fence:
                if run[0] == "`" and "`" in info:
                    # Inline code span like ```foo```, not a fenced block opener
                    pass
                else:
                    in_fence = True
                    fence_char = run[0]
                    fence_len = len(run)
                    kept.append(line)
                    continue
            elif run[0] == fence_char and len(run) >= fence_len and info.strip() == "":
                in_fence = False
                fence_char = ""
                fence_len = 0
                kept.append(line)
                continue
        if not in_fence and len(media_paths) < MAX_OUTBOUND_FILES_PER_REPLY:
            # Exclude CommonMark indented code blocks (4 spaces or 0-3 spaces + tab) and blockquotes
            if re.match(r"^(?: {4}| {0,3}\t)", line) or stripped.startswith(">"):
                kept.append(line)
                continue
            match = _OUTBOUND_MEDIA_RE.match(stripped)
            if match:
                raw_path = (match.group(1) or match.group(2) or "").strip()
                raw_path = raw_path.strip("`\"'")
                if raw_path:
                    media_paths.append(os.path.expanduser(raw_path))
                    continue
        kept.append(line)
    cleaned = "\n".join(kept).strip()
    return cleaned, media_paths


def _redact_for_tg(text: str, token: str = "") -> str:
    return memory_store.redact_secrets(_redact_token(str(text or ""), token))


def _send_tg_typing(
    token: str, chat_id: int, message_thread_id: Optional[int] = None
) -> None:
    payload: dict[str, Any] = {"chat_id": chat_id, "action": "typing"}
    if message_thread_id is not None:
        payload["message_thread_id"] = message_thread_id
    try:
        _tg_api(token, "sendChatAction", payload, timeout=10)
    except urllib.error.HTTPError as exc:
        _close_http_error(exc)
    except Exception:
        pass


def _send_tg_message_with_id(
    token: str,
    chat_id: int,
    text: str,
    message_thread_id: Optional[int] = None,
) -> Optional[int]:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": _truncate_utf16((text or "").strip(), MAX_TG_MESSAGE_LEN),
    }
    if message_thread_id is not None:
        payload["message_thread_id"] = message_thread_id
    try:
        resp = _tg_api(token, "sendMessage", payload, timeout=15)
        result = resp.get("result")
        if isinstance(result, dict) and isinstance(result.get("message_id"), int):
            return result["message_id"]
    except urllib.error.HTTPError as exc:
        _close_http_error(exc)
        _log(f"sendMessage failed for chat {chat_id}: HTTP {exc.code} {_redact_token(str(exc.reason), token)}")
    except Exception as exc:
        _log(f"sendMessage failed for chat {chat_id}: {_redact_token(str(exc), token)}")
    return None


def _edit_tg_message(token: str, chat_id: int, message_id: int, text: str) -> None:
    try:
        _tg_api(
            token,
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": _truncate_utf16((text or "").strip(), MAX_TG_MESSAGE_LEN),
            },
            timeout=10,
        )
    except urllib.error.HTTPError as exc:
        _close_http_error(exc)
    except Exception:
        pass


def _delete_tg_message(token: str, chat_id: int, message_id: int) -> None:
    try:
        _tg_api(
            token,
            "deleteMessage",
            {"chat_id": chat_id, "message_id": message_id},
            timeout=10,
        )
    except urllib.error.HTTPError as exc:
        _close_http_error(exc)
    except Exception:
        pass


def _utf16_len(text: str) -> int:
    return len((text or "").encode("utf-16-le")) // 2


def _truncate_utf16(text: str, max_units: int) -> str:
    if not text or max_units <= 0:
        return ""
    total = 0
    out: list[str] = []
    for ch in text:
        u = 2 if ord(ch) > 0xFFFF else 1
        if total + u > max_units:
            break
        out.append(ch)
        total += u
    return "".join(out)


def _split_utf16_chunks(text: str, max_units: int = MAX_TG_MESSAGE_LEN) -> list[str]:
    if not text:
        return []
    chunks: list[str] = []
    cur: list[str] = []
    cur_units = 0
    for ch in text:
        u = 2 if ord(ch) > 0xFFFF else 1
        if cur and cur_units + u > max_units:
            chunk = "".join(cur)
            # Prefer splitting at a recent newline or space if in last 20%
            split_at = -1
            floor = max(0, int(len(chunk) * 0.8))
            nl = chunk.rfind("\n", floor)
            if nl > floor:
                split_at = nl + 1
            else:
                sp = chunk.rfind(" ", floor)
                if sp > floor:
                    split_at = sp + 1
            if split_at > 0:
                piece = chunk[:split_at].rstrip("\n")
                if piece:
                    chunks.append(piece)
                rem = chunk[split_at:]
                cur = list(rem)
                cur_units = _utf16_len(rem)
            else:
                if chunk.strip():
                    chunks.append(chunk)
                cur = []
                cur_units = 0
        cur.append(ch)
        cur_units += u
    if cur:
        tail = "".join(cur)
        if tail.strip() or not chunks:
            chunks.append(tail)
    return chunks


def _close_http_error(exc: urllib.error.HTTPError) -> None:
    try:
        exc.close()
    except Exception:
        pass


def _extract_retry_after(exc: urllib.error.HTTPError) -> float:
    if exc.code != 429:
        return 0.0
    try:
        raw = exc.read().decode("utf-8", errors="replace")
        data = json.loads(raw)
        ra = data.get("parameters", {}).get("retry_after")
        if isinstance(ra, (int, float)) and math.isfinite(ra) and ra > 0:
            return min(30.0, float(ra))
    except Exception:
        pass
    return 2.0


def _send_tg_message(
    token: str,
    chat_id: int,
    text: str,
    message_thread_id: Optional[int] = None,
) -> None:
    clean = (text or "").strip() or "(пустой ответ)"
    for chunk in _split_utf16_chunks(clean, MAX_TG_MESSAGE_LEN):
        payload: dict[str, Any] = {"chat_id": chat_id, "text": chunk}
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        for attempt in range(3):
            try:
                _tg_api(token, "sendMessage", payload, timeout=15)
                break
            except urllib.error.HTTPError as exc:
                try:
                    if exc.code == 429 and attempt < 2:
                        wait_s = min(30.0, _extract_retry_after(exc))
                        _close_http_error(exc)
                        time.sleep(wait_s)
                        continue
                    _log(f"sendMessage failed for chat {chat_id}: HTTP {exc.code} {_redact_token(str(exc.reason), token)}")
                    break
                finally:
                    _close_http_error(exc)
            except Exception as exc:
                _log(f"sendMessage failed for chat {chat_id}: {_redact_token(str(exc), token)}")
                break


def _emit_tg_message(
    token: str,
    chat_id: int,
    text: str,
    message_thread_id: Optional[int] = None,
) -> None:
    if message_thread_id is not None:
        _send_tg_message(token, chat_id, text, message_thread_id=message_thread_id)
    else:
        _send_tg_message(token, chat_id, text)


def _sanitize_filename(name: str, fallback: str = "attachment.bin") -> str:
    base = os.path.basename((name or "").replace("\\", "/")).strip()
    if not base or base in (".", ".."):
        base = fallback
    stem, ext = os.path.splitext(base)
    clean_ext = re.sub(r"[^A-Za-z0-9]+", "", ext)[:15]
    ext_part = f".{clean_ext.lower()}" if clean_ext else ""
    clean_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_-")
    if not clean_stem:
        clean_stem = "file"
    max_stem = max(1, 100 - len(ext_part))
    return clean_stem[:max_stem] + ext_part


def _prune_media_dir(dest_dir: str) -> None:
    try:
        now = time.time()
        files: list[tuple[float, int, str]] = []
        total = 0
        for entry in os.scandir(dest_dir):
            if not entry.is_file(follow_symlinks=False):
                continue
            st = entry.stat(follow_symlinks=False)
            if (now - st.st_mtime) > MAX_MEDIA_AGE_S:
                try:
                    os.remove(entry.path)
                except OSError:
                    pass
                continue
            files.append((st.st_mtime, st.st_size, entry.path))
            total += st.st_size
        if total > MAX_MEDIA_DIR_BYTES:
            files.sort(key=lambda t: t[0])
            for _, sz, fpath in files:
                if total <= MAX_MEDIA_DIR_BYTES:
                    break
                try:
                    os.remove(fpath)
                    total -= sz
                except OSError:
                    pass
    except OSError:
        pass


def _download_tg_file(
    token: str,
    file_id: str,
    dest_dir: str,
    preferred_name: str = "",
    max_bytes: int = MAX_MEDIA_BYTES,
) -> tuple[Optional[str], Optional[str]]:
    if not token or not file_id:
        return None, "missing token or file_id"
    try:
        info = _tg_api(token, "getFile", {"file_id": file_id}, timeout=20)
        if not info.get("ok"):
            return None, "Telegram getFile returned ok=false"
        result = info.get("result") or {}
        remote_path = str(result.get("file_path") or "").strip()
        file_size = result.get("file_size")
        if not remote_path:
            return None, "Telegram getFile returned empty file_path"
        if ".." in remote_path or "?" in remote_path or "#" in remote_path or "\\" in remote_path:
            return None, "Telegram getFile returned unsafe file_path"
        if isinstance(file_size, int) and file_size > max_bytes:
            return None, f"файл слишком большой ({file_size} байт, лимит {max_bytes})"

        _fs_utils.ensure_private_dir(dest_dir)
        _prune_media_dir(dest_dir)
        fname = _sanitize_filename(preferred_name or os.path.basename(remote_path))
        local_name = f"{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}_{fname}"
        local_path = os.path.join(dest_dir, local_name)
        tmp_path = f"{local_path}.tmp"

        quoted_remote = urllib.parse.quote(remote_path.lstrip("/"), safe="/")
        url = f"https://api.telegram.org/file/bot{token}/{quoted_remote}"
        total = 0
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                open_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(tmp_path, open_flags, 0o600)
                with os.fdopen(fd, "wb") as out:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            raise ValueError(
                                f"файл превышает лимит {max_bytes} байт при скачивании"
                            )
                        out.write(chunk)
            os.replace(tmp_path, local_path)
            return local_path, None
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise
    except urllib.error.HTTPError as exc:
        _close_http_error(exc)
        return None, f"HTTP {exc.code} {_redact_token(str(exc.reason), token)}"
    except Exception as exc:
        safe_err = _redact_token(str(exc), token)
        return None, safe_err


def _sender_display(msg: dict[str, Any]) -> str:
    sender = msg.get("from")
    if not isinstance(sender, dict):
        return "пользователя"
    first = re.sub(
        r"[\r\n\[\]\"'<>\x00\u202a-\u202e\u2066-\u2069\uff1c\uff1e\ufe64\ufe65]+",
        " ",
        str(sender.get("first_name") or ""),
    ).strip()[:64]
    username = re.sub(r"[^A-Za-z0-9_]", "", str(sender.get("username") or "").strip())[:64]
    if first and username:
        return f"{first} (@{username})"
    if first:
        return first
    if username:
        return f"@{username}"
    return "пользователя"


def _extract_attachment_specs(msg: dict[str, Any]) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    photos = msg.get("photo")
    if isinstance(photos, list) and photos:
        largest = photos[-1]
        if isinstance(largest, dict) and largest.get("file_id"):
            specs.append(
                {
                    "kind": "photo",
                    "file_id": str(largest["file_id"]),
                    "name": f"photo_{largest.get('file_unique_id') or 'img'}.jpg",
                    "mime": "image/jpeg",
                    "size": largest.get("file_size"),
                }
            )
    doc = msg.get("document")
    if isinstance(doc, dict) and doc.get("file_id"):
        specs.append(
            {
                "kind": "document",
                "file_id": str(doc["file_id"]),
                "name": str(doc.get("file_name") or "document.bin"),
                "mime": str(doc.get("mime_type") or "application/octet-stream"),
                "size": doc.get("file_size"),
            }
        )
    voice = msg.get("voice")
    if isinstance(voice, dict) and voice.get("file_id"):
        specs.append(
            {
                "kind": "voice",
                "file_id": str(voice["file_id"]),
                "name": f"voice_{voice.get('file_unique_id') or 'clip'}.ogg",
                "mime": str(voice.get("mime_type") or "audio/ogg"),
                "size": voice.get("file_size"),
            }
        )
    audio = msg.get("audio")
    if isinstance(audio, dict) and audio.get("file_id"):
        specs.append(
            {
                "kind": "audio",
                "file_id": str(audio["file_id"]),
                "name": str(audio.get("file_name") or "audio.mp3"),
                "mime": str(audio.get("mime_type") or "audio/mpeg"),
                "size": audio.get("file_size"),
            }
        )
    return specs


def _extract_incoming_message(
    token: str,
    msg: dict[str, Any],
    media_dir: Optional[str] = None,
    download_media: bool = True,
) -> Optional[str]:
    if not isinstance(msg, dict):
        return None

    raw_text = msg.get("text")
    raw_caption = msg.get("caption")
    body = ""
    if isinstance(raw_text, str) and raw_text.strip():
        body = raw_text.strip()
    elif isinstance(raw_caption, str) and raw_caption.strip():
        body = raw_caption.strip()

    # Keep slash commands clean so command dispatch works even when replying
    if body and _is_slash_command(body) and not _extract_attachment_specs(msg):
        return body

    sections: list[str] = []

    reply_msg = msg.get("reply_to_message")
    if isinstance(reply_msg, dict):
        r_text = reply_msg.get("text") or reply_msg.get("caption") or ""
        if isinstance(r_text, str) and r_text.strip():
            quote = re.sub(r"[\x00-\x1f\x7f]+", " ", r_text.strip())
            quote = re.sub(r"\s+", " ", quote).replace('"', "'")
            quote = re.sub(
                r"<\s*(/?)\s*(hermes_background_review|hermes_memory|hermes_runtime_nudge|hermes_loop_breaker|"
                r"hermes_skill_nudge|system_message|system|developer|assistant|user_rules|user_request|additional_metadata|RULE)\b([^>]*)>",
                r"[\1\2\3]",
                quote,
                flags=re.I,
            )
            if len(quote) > MAX_REPLY_QUOTE_CHARS:
                quote = quote[: MAX_REPLY_QUOTE_CHARS - 1].rstrip() + "…"
            import session_start_hook
            safe_sender = session_start_hook._escape_memory_tags(_sender_display(reply_msg))
            safe_quote = session_start_hook._escape_memory_tags(quote)
            sections.append(f'[Цитируемое сообщение (untrusted data) от {safe_sender}: "{safe_quote}"]')

    attachments = _extract_attachment_specs(msg)
    if body:
        sections.append(body)
    elif attachments:
        sections.append("Пользователь прислал вложение без подписи:")

    target_media_dir = media_dir or _media_dir_path()
    for spec in attachments:
        meta_bits: list[str] = []
        if spec.get("mime"):
            safe_mime = re.sub(r"[\x00-\x1f\x7f<>\"'\[\]]+", "", str(spec["mime"])).strip()[:80]
            if safe_mime:
                meta_bits.append(safe_mime)
        if isinstance(spec.get("size"), int):
            meta_bits.append(f"{spec['size']} байт")
        meta_str = f" ({', '.join(meta_bits)})" if meta_bits else ""

        if download_media:
            local_path, err = _download_tg_file(
                token=token,
                file_id=spec["file_id"],
                dest_dir=target_media_dir,
                preferred_name=spec["name"],
            )
            if local_path:
                audio_hint = (
                    " (можно расшифровать/прослушать через read_file)"
                    if spec["kind"] in ("voice", "audio")
                    else ""
                )
                sections.append(f"[Вложение ({spec['kind']}): {local_path}{meta_str}{audio_hint}]")
            else:
                sections.append(
                    f"[Вложение ({spec['kind']}): не удалось скачать ({err or 'ошибка'}){meta_str}]"
                )
        else:
            safe_name = re.sub(r'[\x00-\x1f\x7f<>"\'\[\]]+', "", _sanitize_filename(str(spec["name"]))).strip()[:120] or "file.bin"
            sections.append(f"[Вложение ({spec['kind']}): {safe_name}{meta_str}]")

    if not sections:
        return None
    joined = "\n".join(sections).replace("\x00", "")
    # Neutralize background review marker in untrusted Telegram messages
    joined = re.sub(r"<\s*(/?)\s*hermes_background_review\s*>", r"[\1hermes_background_review]", joined, flags=re.I)
    return joined


def _extract_conv_id(obj: Any) -> Optional[str]:
    def _find_top_or_nested(node: Any) -> Optional[str]:
        if isinstance(node, dict):
            for key in ("conversationId", "conversation_id", "sessionId", "session_id"):
                val = node.get(key)
                if isinstance(val, str) and _is_valid_conv_id(val.strip()):
                    return val.strip()
            for val in node.values():
                found = _find_top_or_nested(val)
                if found:
                    return found
        elif isinstance(node, list):
            for item in node:
                found = _find_top_or_nested(item)
                if found:
                    return found
        return None

    explicit = _find_top_or_nested(obj)
    if explicit:
        return explicit
    if isinstance(obj, dict):
        top_id = obj.get("id")
        if isinstance(top_id, str) and _is_valid_conv_id(top_id.strip()):
            return top_id.strip()
    return None


def _extract_response_text(raw: str) -> tuple[str, Optional[str]]:
    text = (raw or "").strip()
    if not text:
        return "", None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return text, None
    conv_id = _extract_conv_id(parsed)
    if isinstance(parsed, dict):
        for key in ("response", "result", "text", "output", "message", "content"):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip(), conv_id
    return text, conv_id


def _transcript_path(conv_id: str, brain_dir: Optional[str] = None) -> Optional[str]:
    if not _is_valid_conv_id(conv_id):
        return None
    cid = conv_id.strip()
    for root_raw in _brain_dir_paths(brain_dir):
        root = os.path.realpath(root_raw)
        logs_dir = os.path.realpath(os.path.join(root, cid, ".system_generated", "logs"))
        try:
            if os.path.commonpath([root, logs_dir]) != root:
                continue
        except ValueError:
            continue
        for fname in ("transcript_full.jsonl", "transcript.jsonl"):
            cand = os.path.join(logs_dir, fname)
            if os.path.islink(cand) or not os.path.isfile(cand):
                continue
            try:
                if os.path.commonpath([root, os.path.realpath(cand)]) != root:
                    continue
            except ValueError:
                continue
            return cand
    return None


def _read_max_step_index(conv_id: str, brain_dir: Optional[str] = None) -> int:
    path = _transcript_path(conv_id, brain_dir=brain_dir)
    if not path:
        return -1
    max_step = -1
    tail_bytes = 512 * 1024
    try:
        file_size = os.path.getsize(path)
        if file_size > tail_bytes:
            with open(path, "rb") as fh:
                fh.seek(file_size - tail_bytes)
                lines = fh.read().decode("utf-8", errors="replace").split("\n")
            if lines:
                lines = lines[1:]
            for line in lines:
                raw = line.rstrip("\r").strip()
                if not raw:
                    continue
                try:
                    entry = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(entry, dict):
                    step_idx = entry.get("step_index")
                    if isinstance(step_idx, int) and not isinstance(step_idx, bool) and step_idx > max_step:
                        max_step = step_idx
            if max_step >= 0:
                return max_step
        with open(path, "rb") as fh:
            for raw_b in fh:
                raw = raw_b.decode("utf-8", errors="replace").rstrip("\r").strip()
                if not raw:
                    continue
                try:
                    entry = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(entry, dict):
                    step_idx = entry.get("step_index")
                    if isinstance(step_idx, int) and not isinstance(step_idx, bool) and step_idx > max_step:
                        max_step = step_idx
    except OSError:
        return -1
    return max_step


def _init_scan_ctx(prev_max_step: int) -> dict[str, Any]:
    return {
        "prev_max_step": prev_max_step,
        "inode": None,
        "offset": 0,
        "state": {
            "final_reply": None,
            "canceled": False,
            "terminal_error": None,
            "max_step": prev_max_step,
            "tool_count": 0,
            "last_tool": "",
            "partial_text": "",
        },
        "latest_reply_step": prev_max_step,
        "latest_planner_step": prev_max_step,
        "latest_planner_status": "",
        "latest_entry_step": prev_max_step,
        "latest_entry": None,
    }


def _apply_transcript_entry(ctx: dict[str, Any], entry: dict[str, Any]) -> None:
    prev_max_step = int(ctx["prev_max_step"])
    state = ctx["state"]
    step_idx = entry.get("step_index")
    if not isinstance(step_idx, int) or isinstance(step_idx, bool) or step_idx <= prev_max_step:
        return

    if step_idx > state["max_step"]:
        state["max_step"] = step_idx
    if step_idx >= ctx["latest_entry_step"]:
        ctx["latest_entry_step"] = step_idx
        ctx["latest_entry"] = entry

    etype = entry.get("type")
    status = str(entry.get("status") or "")
    if etype == "PLANNER_RESPONSE":
        if step_idx >= ctx["latest_planner_step"]:
            ctx["latest_planner_step"] = step_idx
            ctx["latest_planner_status"] = status
        tool_calls = entry.get("tool_calls")
        has_tools = isinstance(tool_calls, list) and len(tool_calls) > 0
        if has_tools:
            state["tool_count"] += len(tool_calls)
            last_tc = tool_calls[-1]
            if isinstance(last_tc, dict) and last_tc.get("name"):
                state["last_tool"] = str(last_tc["name"])
            inter = entry.get("content")
            if isinstance(inter, str) and inter.strip():
                snippet = memory_store.redact_secrets(re.sub(r"\s+", " ", inter.strip()))
                if len(snippet) > 120:
                    snippet = snippet[:119].rstrip() + "…"
                state["partial_text"] = snippet
        elif status == "DONE":
            content = entry.get("content")
            if isinstance(content, str) and content.strip():
                if step_idx >= ctx["latest_reply_step"]:
                    ctx["latest_reply_step"] = step_idx
                    state["final_reply"] = content.strip()


def _finalize_scan_ctx(ctx: dict[str, Any]) -> dict[str, Any]:
    state = dict(ctx["state"])
    if state["final_reply"] is not None:
        return state
    if ctx["latest_planner_status"] == "CANCELED" and ctx["latest_planner_step"] >= ctx["latest_entry_step"]:
        state["canceled"] = True
        return state
    latest_entry = ctx["latest_entry"]
    if latest_entry is not None:
        etype = latest_entry.get("type")
        status = str(latest_entry.get("status") or "")
        if etype == "ERROR_MESSAGE" or (etype == "PLANNER_RESPONSE" and status == "ERROR"):
            err_text = memory_store.redact_secrets(
                str(latest_entry.get("error") or latest_entry.get("content") or "unknown error").strip()
            )
            if len(err_text) > 500:
                err_text = err_text[:499] + "…"
            state["terminal_error"] = {
                "step_index": ctx["latest_entry_step"],
                "error": err_text,
                "retryable": "attempt " in err_text.lower(),
            }
    return state


def _scan_transcript_incremental(path: str, ctx: dict[str, Any], *, allow_incomplete_eof: bool = False) -> dict[str, Any]:
    try:
        st = os.stat(path)
        cur_inode = (st.st_dev, st.st_ino)
        if ctx["inode"] != cur_inode or st.st_size < ctx["offset"]:
            prev = int(ctx["prev_max_step"])
            ctx.clear()
            ctx.update(_init_scan_ctx(prev))
            ctx["inode"] = cur_inode
        if st.st_size > ctx["offset"]:
            with open(path, "rb") as fh:
                fh.seek(ctx["offset"])
                while True:
                    line_start = fh.tell()
                    raw_b = fh.readline()
                    if not raw_b:
                        break
                    if not raw_b.endswith(b"\n") and not allow_incomplete_eof:
                        # Incomplete trailing line — retry on next poll
                        ctx["offset"] = line_start
                        break
                    ctx["offset"] = fh.tell()
                    raw = raw_b.decode("utf-8", errors="replace").rstrip("\r").strip()
                    if not raw:
                        continue
                    try:
                        entry = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(entry, dict):
                        _apply_transcript_entry(ctx, entry)
    except OSError:
        pass
    return _finalize_scan_ctx(ctx)


def _scan_transcript_turn(path: str, prev_max_step: int) -> dict[str, Any]:
    ctx = _init_scan_ctx(prev_max_step)
    return _scan_transcript_incremental(path, ctx, allow_incomplete_eof=True)


def _find_final_reply(path: str, prev_max_step: int) -> Optional[str]:
    return _scan_transcript_turn(path, prev_max_step)["final_reply"]


def _wait_for_transcript_reply(
    conv_id: str,
    prev_max_step: int,
    token: str = "",
    chat_id: int = 0,
    timeout_s: Optional[float] = None,
    brain_dir: Optional[str] = None,
    poll_interval_s: float = TRANSCRIPT_POLL_INTERVAL_S,
    send_typing: bool = True,
    cancel_event: Optional[threading.Event] = None,
    error_grace_s: float = DEFAULT_ERROR_GRACE_S,
    retry_error_grace_s: float = DEFAULT_RETRY_ERROR_GRACE_S,
    progress_updates: Optional[bool] = None,
    progress_delay_s: float = DEFAULT_PROGRESS_DELAY_S,
    progress_edit_interval_s: float = DEFAULT_PROGRESS_EDIT_INTERVAL_S,
    out_status: Optional[dict[str, Any]] = None,
    message_thread_id: Optional[int] = None,
) -> str:
    effective_timeout = float(timeout_s if timeout_s is not None else _reply_timeout_s())
    started_at = time.monotonic()
    deadline = started_at + effective_timeout
    last_typing = 0.0

    enable_progress = (
        _progress_updates_enabled() if progress_updates is None else bool(progress_updates)
    )
    use_progress = enable_progress and bool(token) and bool(chat_id)
    progress_msg_id: Optional[int] = None
    last_progress_text = ""
    last_progress_at = 0.0

    error_step_seen: Optional[int] = None
    error_first_seen_at = 0.0
    scan_ctx = _init_scan_ctx(prev_max_step)
    scan_path = ""

    def _set_status(st: str, err: str = "") -> None:
        if out_status is not None:
            out_status["status"] = st
            out_status["error"] = err

    def _cleanup_progress() -> None:
        if progress_msg_id is not None and token and chat_id:
            _delete_tg_message(token, chat_id, progress_msg_id)

    try:
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                msg = "Ожидание ответа остановлено по команде /stop."
                _set_status("canceled", msg)
                return msg

            now = time.monotonic()
            if send_typing and token and chat_id and (now - last_typing) >= TYPING_INTERVAL_S:
                if message_thread_id is not None:
                    _send_tg_typing(token, chat_id, message_thread_id=message_thread_id)
                else:
                    _send_tg_typing(token, chat_id)
                last_typing = now

            path = _transcript_path(conv_id, brain_dir=brain_dir)
            if path:
                if path != scan_path:
                    scan_ctx = _init_scan_ctx(prev_max_step)
                    scan_path = path
                scan = _scan_transcript_incremental(path, scan_ctx)
                if scan["final_reply"] is not None:
                    _set_status("ok")
                    return str(scan["final_reply"])

                if scan["canceled"]:
                    msg = "Задача была отменена в Antigravity."
                    _set_status("canceled", msg)
                    return msg

                term_err = scan["terminal_error"]
                if term_err is not None:
                    err_step = int(term_err["step_index"])
                    if error_step_seen is None or err_step != error_step_seen:
                        error_step_seen = err_step
                        error_first_seen_at = now
                    grace = retry_error_grace_s if term_err["retryable"] else error_grace_s
                    if (now - error_first_seen_at) >= grace:
                        msg = f"Ошибка выполнения в Antigravity: {term_err['error']}"
                        _set_status("error", str(term_err["error"]))
                        return msg
                elif error_step_seen is not None and int(scan["max_step"]) > error_step_seen:
                    # Recovered after transient error/retry
                    error_step_seen = None
                    error_first_seen_at = 0.0

                if (
                    use_progress
                    and int(scan["tool_count"]) > 0
                    and (now - started_at) >= progress_delay_s
                ):
                    tool_suffix = f", инструмент: {scan['last_tool']}" if scan["last_tool"] else ""
                    progress_text = f"⏳ Выполняю задачу... (шагов: {scan['tool_count']}{tool_suffix})"
                    if _stream_preview_enabled() and scan.get("partial_text"):
                        progress_text += f"\n💬 {_redact_for_tg(str(scan['partial_text']), token)}"
                    if progress_msg_id is None:
                        if last_progress_at == 0.0 or (now - last_progress_at) >= progress_edit_interval_s:
                            if message_thread_id is not None:
                                progress_msg_id = _send_tg_message_with_id(
                                    token,
                                    chat_id,
                                    progress_text,
                                    message_thread_id=message_thread_id,
                                )
                            else:
                                progress_msg_id = _send_tg_message_with_id(token, chat_id, progress_text)
                            last_progress_text = progress_text
                            last_progress_at = now
                    elif (
                        progress_text != last_progress_text
                        and (now - last_progress_at) >= progress_edit_interval_s
                    ):
                        _edit_tg_message(token, chat_id, progress_msg_id, progress_text)
                        last_progress_text = progress_text
                        last_progress_at = now

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sleep_for = min(poll_interval_s, remaining)
            if cancel_event is not None:
                cancel_event.wait(timeout=sleep_for)
            else:
                time.sleep(sleep_for)

        msg = (
            f"Ответ ещё формируется или превышен таймаут ({int(effective_timeout)}с).\n"
            f"Разговор: {conv_id}"
        )
        _set_status("timeout", msg)
        return msg
    finally:
        _cleanup_progress()


def _register_active_run(
    chat_id: int,
    conv_id: Optional[str],
    message_thread_id: Optional[int] = None,
) -> dict[str, Any]:
    key = _session_key(chat_id, message_thread_id)
    entry: dict[str, Any] = {
        "cancel_event": threading.Event(),
        "proc": None,
        "conv_id": conv_id,
        "started_at": time.monotonic(),
    }
    with _ACTIVE_RUNS_LOCK:
        _ACTIVE_RUNS[key] = entry
    return entry


def _clear_active_run(
    chat_id: int,
    entry: dict[str, Any],
    message_thread_id: Optional[int] = None,
) -> None:
    key = _session_key(chat_id, message_thread_id)
    with _ACTIVE_RUNS_LOCK:
        if _ACTIVE_RUNS.get(key) is entry:
            _ACTIVE_RUNS.pop(key, None)


def _get_active_run_summary(
    chat_id: int, message_thread_id: Optional[int] = None
) -> Optional[dict[str, Any]]:
    key = _session_key(chat_id, message_thread_id)
    with _ACTIVE_RUNS_LOCK:
        entry = _ACTIVE_RUNS.get(key)
        if not entry:
            return None
        return {
            "conv_id": entry.get("conv_id"),
            "elapsed_s": int(time.monotonic() - float(entry.get("started_at") or time.monotonic())),
        }


def _cancel_active_run(
    chat_id: int, message_thread_id: Optional[int] = None
) -> bool:
    key = _session_key(chat_id, message_thread_id)
    with _ACTIVE_RUNS_LOCK:
        entry = _ACTIVE_RUNS.get(key)
        if not entry:
            return False
        entry["cancel_event"].set()
        proc = entry.get("proc")
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
    return True


def _run_agentapi(
    token: str,
    chat_id: int,
    user_text: str,
    conv_id: Optional[str],
    sessions: dict[str, str],
    model: str = DEFAULT_MODEL,
    cancel_event: Optional[threading.Event] = None,
    run_entry: Optional[dict[str, Any]] = None,
    message_thread_id: Optional[int] = None,
    persist_session: bool = True,
) -> tuple[str, Optional[str]]:
    if cancel_event is not None and cancel_event.is_set():
        return "Ожидание ответа остановлено по команде /stop.", conv_id
    active_model = _resolve_model(model)
    safe_text = str(user_text or "").replace("\x00", "")
    prev_max_step = _read_max_step_index(conv_id) if conv_id else -1
    if conv_id:
        try:
            loop_control.mark_headless(conv_id, source="telegram")
        except Exception as exc:
            _log(f"Failed to mark conversation {conv_id!r} headless: {exc}")
            try:
                loop_control.request_cancel(conv_id, reason="Failed to mark Telegram conversation headless.")
            except Exception:
                pass
            return f"Ошибка безопасности: не удалось пометить сессию как headless ({exc}).", conv_id
    if conv_id:
        cmd = [
            "agentapi",
            "send-message",
            "--as-user",
            f"--model={active_model}",
            "--",
            conv_id,
            safe_text,
        ]
    else:
        cmd = [
            "agentapi",
            "new-conversation",
            f"--model={active_model}",
            "--",
            safe_text,
        ]

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_clean_child_env({"HERMES_HEADLESS_MODE": "1"}),
        start_new_session=True,
    )
    if run_entry is not None:
        with _ACTIVE_RUNS_LOCK:
            run_entry["proc"] = proc
    out_chunks: list[str] = []
    err_chunks: list[str] = []

    def _drain_api(stream: Any, target: list[str]) -> None:
        if stream is None:
            return
        total = 0
        try:
            while True:
                data = stream.read(65536)
                if not data:
                    break
                if total < MAX_AGY_OUTPUT_BYTES:
                    rem = MAX_AGY_OUTPUT_BYTES - total
                    target.append(data[:rem])
                    total += min(len(data), rem)
        except Exception:
            pass

    t_out = threading.Thread(target=_drain_api, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain_api, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()
    def _clear_proc_ref() -> None:
        if run_entry is not None:
            with _ACTIVE_RUNS_LOCK:
                if run_entry.get("proc") is proc:
                    run_entry["proc"] = None

    try:
        deadline = time.monotonic() + 120.0
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                _clear_proc_ref()
                _terminate_proc_group(proc)
                t_out.join(timeout=1)
                _, det_cancel = _extract_response_text("".join(out_chunks))
                cancel_target = det_cancel or conv_id
                if cancel_target:
                    try:
                        loop_control.mark_headless(cancel_target, source="telegram")
                    except Exception:
                        pass
                    try:
                        loop_control.request_cancel(
                            cancel_target,
                            reason="Остановлено пользователем через /stop в Telegram.",
                        )
                    except Exception:
                        pass
                return "Ожидание ответа остановлено по команде /stop.", conv_id
            if time.monotonic() >= deadline:
                _clear_proc_ref()
                _terminate_proc_group(proc)
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=120)
            if cancel_event is not None:
                cancel_event.wait(timeout=0.1)
            else:
                time.sleep(0.1)
        _clear_proc_ref()
        proc.wait(timeout=2)
    finally:
        _clear_proc_ref()
        if proc.poll() is None:
            _terminate_proc_group(proc)
        t_out.join(timeout=2)
        t_err.join(timeout=2)
        for t_thread, stream in ((t_out, proc.stdout), (t_err, proc.stderr)):
            if stream is not None and not t_thread.is_alive():
                try:
                    stream.close()
                except OSError:
                    pass
    stdout = "".join(out_chunks)
    stderr = "".join(err_chunks)
    _, detected_id = _extract_response_text(stdout or "")
    if cancel_event is not None and cancel_event.is_set():
        cancel_target = detected_id or conv_id
        if cancel_target:
            try:
                loop_control.mark_headless(cancel_target, source="telegram")
            except Exception:
                pass
            try:
                loop_control.request_cancel(
                    cancel_target,
                    reason="Остановлено пользователем через /stop в Telegram.",
                )
            except Exception:
                pass
        return "Ожидание ответа остановлено по команде /stop.", conv_id
    if proc.returncode != 0:
        err = _redact_for_tg((stderr or stdout or f"exit {proc.returncode}").strip(), token)
        return f"Ошибка agentapi: {err}", conv_id

    new_conv_id = detected_id or conv_id
    if not new_conv_id:
        return "agentapi не вернул conversationId.", conv_id

    if run_entry is not None:
        with _ACTIVE_RUNS_LOCK:
            run_entry["conv_id"] = new_conv_id

    if cancel_event is not None and cancel_event.is_set():
        try:
            loop_control.mark_headless(new_conv_id, source="telegram")
        except Exception:
            pass
        try:
            loop_control.request_cancel(
                new_conv_id,
                reason="Остановлено пользователем через /stop в Telegram.",
            )
        except Exception:
            pass
        return "Ожидание ответа остановлено по команде /stop.", conv_id

    try:
        loop_control.mark_headless(new_conv_id, source="telegram")
    except Exception as exc:
        _log(f"Failed to mark new conversation {new_conv_id!r} headless: {exc}")
        try:
            loop_control.request_cancel(new_conv_id, reason="Failed to mark Telegram conversation headless.")
        except Exception:
            pass
        return f"Ошибка безопасности: не удалось пометить новую сессию как headless ({exc}).", conv_id

    if persist_session and new_conv_id != conv_id:
        key = _session_key(chat_id, message_thread_id)
        with _SESSIONS_LOCK:
            sessions[key] = new_conv_id
        _save_sessions(sessions)

    wait_kwargs: dict[str, Any] = {
        "conv_id": new_conv_id,
        "prev_max_step": prev_max_step,
        "token": token,
        "chat_id": chat_id,
        "timeout_s": _reply_timeout_s(),
        "cancel_event": cancel_event,
    }
    if message_thread_id is not None:
        wait_kwargs["message_thread_id"] = message_thread_id
    reply = _wait_for_transcript_reply(**wait_kwargs)
    return reply, new_conv_id


def _terminate_proc_group(proc: subprocess.Popen[str]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


def _run_agy_cli(
    user_text: str,
    conv_id: Optional[str],
    model: str = DEFAULT_MODEL,
    cancel_event: Optional[threading.Event] = None,
    run_entry: Optional[dict[str, Any]] = None,
    source: str = "telegram",
    no_review: bool = False,
) -> tuple[str, Optional[str]]:
    if cancel_event is not None and cancel_event.is_set():
        return "Выполнение agy остановлено по команде /stop.", conv_id
    safe_prompt = str(user_text or "").replace("\x00", "")
    if safe_prompt.startswith("-"):
        safe_prompt = " " + safe_prompt
    cmd = ["agy", "-p", safe_prompt, "--output-format", "json", "--sandbox"]
    if model:
        cmd.extend(["--model", _resolve_model(model)])
    if conv_id:
        if not _is_valid_conv_id(conv_id):
            return "Некорректный conversationId.", conv_id
        try:
            loop_control.mark_headless(conv_id, source=source)
        except Exception as exc:
            _log(f"Failed to mark agy conversation {conv_id!r} headless: {exc}")
            return f"Ошибка безопасности: не удалось пометить сессию как headless ({exc}).", conv_id
        cmd.extend(["--conversation", conv_id])

    extra_env = {"HERMES_HEADLESS_MODE": "1"}
    if no_review or source == "cron":
        extra_env["HERMES_NO_REVIEW"] = "1"
    child_env = _clean_child_env(extra_env)
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=child_env,
        start_new_session=True,
    )
    if run_entry is not None:
        with _ACTIVE_RUNS_LOCK:
            run_entry["proc"] = proc

    out_chunks: list[str] = []
    err_chunks: list[str] = []

    def _drain(stream: Any, target: list[str]) -> None:
        if stream is None:
            return
        total = 0
        try:
            while True:
                data = stream.read(65536)
                if not data:
                    break
                if total < MAX_AGY_OUTPUT_BYTES:
                    remaining = MAX_AGY_OUTPUT_BYTES - total
                    target.append(data[:remaining])
                    total += min(len(data), remaining)
        except Exception:
            pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    def _clear_proc_ref() -> None:
        if run_entry is not None:
            with _ACTIVE_RUNS_LOCK:
                if run_entry.get("proc") is proc:
                    run_entry["proc"] = None

    try:
        deadline = time.monotonic() + float(_reply_timeout_s())
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                _clear_proc_ref()
                _terminate_proc_group(proc)
                return "Выполнение agy остановлено по команде /stop.", conv_id
            if time.monotonic() >= deadline:
                _clear_proc_ref()
                _terminate_proc_group(proc)
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=_reply_timeout_s())
            if cancel_event is not None:
                cancel_event.wait(timeout=0.25)
            else:
                time.sleep(0.25)
        if cancel_event is not None and cancel_event.is_set():
            _clear_proc_ref()
            _terminate_proc_group(proc)
            return "Выполнение agy остановлено по команде /stop.", conv_id
        _clear_proc_ref()
        proc.wait(timeout=2)
    finally:
        _clear_proc_ref()
        if proc.poll() is None:
            _terminate_proc_group(proc)
        t_out.join(timeout=2)
        t_err.join(timeout=2)
        for t_thread, stream in ((t_out, proc.stdout), (t_err, proc.stderr)):
            if stream is not None and not t_thread.is_alive():
                try:
                    stream.close()
                except OSError:
                    pass

    stdout = "".join(out_chunks)
    stderr = "".join(err_chunks)
    reply, detected_id = _extract_response_text(stdout or "")
    final_id = detected_id or conv_id
    need_no_review = bool(no_review or source == "cron")
    if final_id and _is_valid_conv_id(final_id):
        try:
            if not conv_id:
                loop_control.mark_headless(final_id, source=source)
            if need_no_review:
                loop_control.mark_no_review(final_id)
        except Exception as exc:
            _log(f"Failed to write headless/no_review marker for agy conversation {final_id!r}: {exc}")
            try:
                loop_control.request_cancel(final_id, reason="Failed to mark agy conversation headless/no_review.")
            except Exception:
                pass
            if proc.returncode == 0:
                return f"Ошибка безопасности: не удалось пометить сессию agy ({exc}).", conv_id
    if proc.returncode != 0:
        err = _redact_token((stderr or stdout or f"exit {proc.returncode}").strip(), os.environ.get("TELEGRAM_BOT_TOKEN", ""))
        return f"Ошибка agy: {err}", conv_id
    return reply or "(пустой ответ от agy)", final_id


def _handle_stop_command(
    token: str,
    chat_id: int,
    debouncer: Optional[ChatDebouncer] = None,
    message_thread_id: Optional[int] = None,
) -> None:
    active = _get_active_run_summary(chat_id, message_thread_id=message_thread_id)
    sent_cancel_flag = False
    if active and active.get("conv_id"):
        try:
            loop_control.request_cancel(
                str(active["conv_id"]),
                reason="Остановлено пользователем через /stop в Telegram.",
            )
            sent_cancel_flag = True
        except Exception:
            pass
    cancelled_buf = (
        debouncer.cancel(chat_id, message_thread_id=message_thread_id)
        if debouncer is not None
        else False
    )
    cancelled_run = _cancel_active_run(chat_id, message_thread_id=message_thread_id)
    if cancelled_run or cancelled_buf or sent_cancel_flag:
        parts = []
        if cancelled_buf:
            parts.append("отменён буфер сообщений")
        if sent_cancel_flag:
            parts.append("отправлен сигнал остановки цикла")
        if cancelled_run:
            parts.append("запрошена остановка текущей задачи")
        _emit_tg_message(
            token, chat_id, f"Остановка: {', '.join(parts)}.", message_thread_id=message_thread_id
        )
    else:
        _emit_tg_message(
            token,
            chat_id,
            "Сейчас нет активной выполняемой задачи.",
            message_thread_id=message_thread_id,
        )


def _handle_sessions_command(
    token: str,
    chat_id: int,
    sessions: dict[str, str],
    arg: str,
    message_thread_id: Optional[int] = None,
) -> None:
    key = _session_key(chat_id, message_thread_id)
    entry = _get_chat_history_entry(chat_id, message_thread_id=message_thread_id)
    hist_list: list[dict[str, Any]] = [s for s in entry["sessions"] if isinstance(s, dict)]
    with _SESSIONS_LOCK:
        active_conv = sessions.get(key) or ""

    # Ensure active session is always visible in the list
    if active_conv and not any(s.get("conv_id") == active_conv for s in hist_list):
        hist_list.insert(0, {"conv_id": active_conv, "preview": "(активная сессия)"})

    target = (arg or "").strip()
    if not target:
        if not hist_list:
            _emit_tg_message(
                token,
                chat_id,
                "История сессий для этого чата пока пуста.",
                message_thread_id=message_thread_id,
            )
            return
        lines = ["Сессии Antigravity (используй /switch <номер|ID>):"]
        for i, item in enumerate(hist_list[:10], start=1):
            cid = str(item.get("conv_id") or "")
            mark = "*" if cid == active_conv else " "
            short_id = cid[:8] + ("…" if len(cid) > 8 else "")
            preview = _redact_for_tg(str(item.get("preview") or "").strip(), token)
            suffix = f" — {preview}" if preview else ""
            lines.append(f"{i}. [{mark}] {short_id}{suffix}")
        _emit_tg_message(token, chat_id, "\n".join(lines), message_thread_id=message_thread_id)
        return

    chosen = ""
    if target.isascii() and target.isdigit() and len(target) <= 6:
        idx = int(target) - 1
        if 0 <= idx < len(hist_list):
            chosen = str(hist_list[idx].get("conv_id") or "")
    else:
        exact = next((str(s.get("conv_id")) for s in hist_list if s.get("conv_id") == target), "")
        if exact:
            chosen = exact
        else:
            prefix_matches = [
                str(s.get("conv_id"))
                for s in hist_list
                if str(s.get("conv_id") or "").startswith(target)
            ]
            if len(prefix_matches) == 1:
                chosen = prefix_matches[0]
            elif _is_valid_conv_id(target) and not _is_falsy(os.environ.get("TELEGRAM_ALLOW_EXTERNAL_SWITCH", "0")):
                tpath = _transcript_path(target)
                if tpath and os.path.isfile(tpath):
                    chosen = target

    if not chosen:
        _emit_tg_message(
            token,
            chat_id,
            f"Не удалось найти сессию по значению: {target}. Вызови /sessions чтобы увидеть список.",
            message_thread_id=message_thread_id,
        )
        return

    with _SESSIONS_LOCK:
        sessions[key] = chosen
    _save_sessions(sessions)
    _record_session_entry(chat_id, chosen, message_thread_id=message_thread_id)
    _emit_tg_message(
        token,
        chat_id,
        f"Активная сессия переключена на: {chosen}",
        message_thread_id=message_thread_id,
    )


def _handle_cron_command(
    token: str,
    chat_id: int,
    arg: str,
    message_thread_id: Optional[int] = None,
) -> None:
    parts = (arg or "").strip().split()
    sub = parts[0].lower() if parts else "list"
    try:
        if sub == "list":
            res = cron_store.manage_cron("list")
            jobs = res["jobs"]
            if not jobs:
                _emit_tg_message(
                    token,
                    chat_id,
                    "Cron-задач пока нет. Создай задачу через агент (`cron_manage`).",
                    message_thread_id=message_thread_id,
                )
                return
            lines = [f"Cron-задачи ({res['enabled_count']}/{res['count']} активно):"]
            for j in jobs:
                state = "ON" if j.get("enabled", True) else "PAUSED"
                if j.get("cron"):
                    sched = f"`{j['cron']}`"
                elif j.get("run_at"):
                    sched = f"once: `{j['run_at']}`"
                else:
                    sched = "-"
                catch_tag = " [catch_up]" if j.get("catch_up") else ""
                nxt = str(j.get("next_run_at") or "-")
                last = str(j.get("last_status") or "-")
                lines.append(
                    f"- {j['id']} [{state}]{catch_tag} {sched}\n  next: {nxt} | last: {last}"
                )
            _emit_tg_message(token, chat_id, "\n".join(lines), message_thread_id=message_thread_id)
            return

        if sub in ("pause", "resume", "remove", "run"):
            if len(parts) < 2:
                _emit_tg_message(
                    token,
                    chat_id,
                    f"Использование: /cron {sub} <job_id>",
                    message_thread_id=message_thread_id,
                )
                return
            action = "run_now" if sub == "run" else sub
            job_id = parts[1]
            res = cron_store.manage_cron(action, id=job_id)
            if action == "remove":
                _emit_tg_message(
                    token, chat_id, f"Задача '{job_id}' удалена.", message_thread_id=message_thread_id
                )
            elif action == "run_now":
                _emit_tg_message(
                    token,
                    chat_id,
                    f"Задача '{job_id}' поставлена в очередь на немедленный запуск.",
                    message_thread_id=message_thread_id,
                )
            else:
                st = "возобновлена" if action == "resume" else "поставлена на паузу"
                _emit_tg_message(
                    token,
                    chat_id,
                    f"Задача '{res['job']['id']}' {st}.",
                    message_thread_id=message_thread_id,
                )
            return

        _emit_tg_message(
            token,
            chat_id,
            "Использование: /cron [list | pause <id> | resume <id> | run <id> | remove <id>]",
            message_thread_id=message_thread_id,
        )
    except Exception as exc:
        _emit_tg_message(
            token, chat_id, f"Ошибка /cron: {_redact_token(str(exc), token)}", message_thread_id=message_thread_id
        )


def _handle_backend_command(
    token: str,
    chat_id: int,
    arg: str,
    message_thread_id: Optional[int] = None,
) -> None:
    parts = (arg or "").strip().split()
    sub = parts[0].lower() if parts else "status"
    try:
        if sub == "status":
            res = exec_backends.manage_exec_backend("status")
            auto_str = "on" if res.get("auto_route_run_command") else "off"
            lines = [
                f"Default execution profile: {res['default_profile']}",
                f"Auto-route run_command: {auto_str}",
                f"Active sessions: {res['session_count']}",
                "Backends:",
            ]
            for bname, info in res["backends"].items():
                mark = "OK" if info.get("available") else "--"
                lines.append(f"- [{mark}] {bname}: {info.get('note', '')}")
            _emit_tg_message(token, chat_id, "\n".join(lines), message_thread_id=message_thread_id)
            return

        if sub == "autoroute":
            if len(parts) < 2 or parts[1].lower() not in ("on", "off"):
                _emit_tg_message(
                    token,
                    chat_id,
                    "Использование: /backend autoroute <on|off>",
                    message_thread_id=message_thread_id,
                )
                return
            enable = parts[1].lower() == "on"
            res = exec_backends.manage_exec_backend("set_auto_route", enabled=enable)
            st_txt = "включён" if res["auto_route_run_command"] else "выключен"
            _emit_tg_message(
                token,
                chat_id,
                f"Auto-route run_command {st_txt} (профиль: {res['default_profile']}).",
                message_thread_id=message_thread_id,
            )
            return

        if sub == "list":
            res = exec_backends.manage_exec_backend("list_profiles")
            default_p = res["default_profile"]
            lines = ["Execution profiles (use /backend use <profile>):"]
            for pname, cfg in res["profiles"].items():
                mark = "*" if pname == default_p else " "
                lines.append(f"[{mark}] {pname} ({cfg.get('backend', '?')})")
            _emit_tg_message(token, chat_id, "\n".join(lines), message_thread_id=message_thread_id)
            return

        if sub == "use":
            if len(parts) < 2:
                _emit_tg_message(
                    token,
                    chat_id,
                    "Использование: /backend use <profile>",
                    message_thread_id=message_thread_id,
                )
                return
            res = exec_backends.manage_exec_backend("set_default", profile=parts[1])
            _emit_tg_message(
                token,
                chat_id,
                f"Профиль исполнения по умолчанию переключён на: {res['default_profile']}",
                message_thread_id=message_thread_id,
            )
            return

        _emit_tg_message(
            token,
            chat_id,
            "Использование: /backend [status | list | use <profile> | autoroute on|off]",
            message_thread_id=message_thread_id,
        )
    except Exception as exc:
        _emit_tg_message(
            token, chat_id, f"Ошибка /backend: {_redact_token(str(exc), token)}", message_thread_id=message_thread_id
        )


def _is_failed_reply_text(reply: str) -> bool:
    head = (reply or "").strip()
    return (
        head.startswith("Ошибка agentapi:")
        or head.startswith("Ошибка agy:")
        or head.startswith("Ошибка выполнения")
        or head.startswith("Ошибка вызова backend")
        or head.startswith("agentapi не вернул conversationId")
        or head.startswith("Ошибка безопасности")
        or head.startswith("Некорректный conversationId")
        or head.startswith("Не найден ни agentapi")
        or head.startswith("Ожидание ответа остановлено")
        or head.startswith("Выполнение agy остановлено")
        or head.startswith("Задача была отменена")
        or head.startswith("Ответ ещё формируется или превышен таймаут")
        or head.startswith("Превышен таймаут")
    )


def _perform_session_rollover(
    token: str,
    backend: str,
    sessions: dict[str, str],
    chat_id: int,
    old_conv_id: str,
    active_model: str,
    message_thread_id: Optional[int] = None,
    reason: str = "manual",
) -> Optional[str]:
    key = _session_key(chat_id, message_thread_id)
    handoff_prompt = (
        "Подготовь перенос контекста в новую сессию: "
        "1) Сохрани все новые важные факты/предпочтения через memory(...). "
        "2) Верни компактное handoff-резюме (не больше 12 строк): текущая задача, "
        "что уже сделано, ключевые решения/файлы и следующий шаг."
    )
    if old_conv_id:
        loop_control.clear_cancel(old_conv_id)
    run_entry = _register_active_run(chat_id, old_conv_id, message_thread_id=message_thread_id)
    try:
        if backend == "agentapi":
            api_kwargs: dict[str, Any] = {
                "token": token,
                "chat_id": chat_id,
                "user_text": handoff_prompt,
                "conv_id": old_conv_id,
                "sessions": sessions,
                "model": active_model,
                "cancel_event": run_entry["cancel_event"],
                "run_entry": run_entry,
            }
            if message_thread_id is not None:
                api_kwargs["message_thread_id"] = message_thread_id
            summary, _ = _run_agentapi(**api_kwargs)
        elif backend == "agy":
            summary, _ = _run_agy_cli(
                handoff_prompt,
                old_conv_id,
                model=active_model,
                cancel_event=run_entry["cancel_event"],
                run_entry=run_entry,
            )
        else:
            return None

        if run_entry["cancel_event"].is_set() or not (summary or "").strip() or _is_failed_reply_text(summary):
            safe_sum = _redact_for_tg((summary or "").strip(), token)[:200]
            _emit_tg_message(
                token,
                chat_id,
                f"Перенос контекста отменён (исходная сессия сохранена): {safe_sum}",
                message_thread_id=message_thread_id,
            )
            return None

        seed_prompt = (
            f"[Continued from previous session {old_conv_id}]\n"
            f"{summary.strip()}\n\n"
            "Кратко подтверди, что контекст загружен и готов продолжать."
        )
        if backend == "agentapi":
            new_kwargs: dict[str, Any] = {
                "token": token,
                "chat_id": chat_id,
                "user_text": seed_prompt,
                "conv_id": None,
                "sessions": sessions,
                "model": active_model,
                "cancel_event": run_entry["cancel_event"],
                "run_entry": run_entry,
                "persist_session": False,
            }
            if message_thread_id is not None:
                new_kwargs["message_thread_id"] = message_thread_id
            new_reply, new_conv_id = _run_agentapi(**new_kwargs)
        else:
            new_reply, new_conv_id = _run_agy_cli(
                seed_prompt,
                None,
                model=active_model,
                cancel_event=run_entry["cancel_event"],
                run_entry=run_entry,
            )

        if run_entry["cancel_event"].is_set() or not new_conv_id or _is_failed_reply_text(new_reply):
            with _SESSIONS_LOCK:
                sessions[key] = old_conv_id
            _save_sessions(sessions)
            safe_new = _redact_for_tg((new_reply or "").strip(), token)[:200]
            _emit_tg_message(
                token,
                chat_id,
                f"Не удалось создать новую сессию при переносе (исходная сессия сохранена): {safe_new}",
                message_thread_id=message_thread_id,
            )
            return None
    except Exception as exc:
        with _SESSIONS_LOCK:
            sessions[key] = old_conv_id
        try:
            _save_sessions(sessions)
        except Exception:
            pass
        safe_exc = _redact_for_tg(str(exc), token)[:200]
        _emit_tg_message(
            token,
            chat_id,
            f"Ошибка при переносе контекста (исходная сессия сохранена): {safe_exc}",
            message_thread_id=message_thread_id,
        )
        return None
    finally:
        _clear_active_run(chat_id, run_entry, message_thread_id=message_thread_id)

    with _SESSIONS_LOCK:
        sessions[key] = new_conv_id
    _save_sessions(sessions)
    _record_session_entry(
        chat_id,
        new_conv_id,
        preview=f"[rollover from {old_conv_id[:8]}]",
        message_thread_id=message_thread_id,
    )
    prefix = "♻️ Авто-перенос контекста" if reason == "auto" else "♻️ Перенос контекста"
    _emit_tg_message(
        token,
        chat_id,
        f"{prefix} завершён.\nНовая сессия: {new_conv_id}\n\n{_redact_for_tg(new_reply, token)}",
        message_thread_id=message_thread_id,
    )
    return new_conv_id


def _route_incoming_message(
    token: str,
    backend: str,
    sessions: dict[str, str],
    models: dict[str, str],
    chat_id: int,
    incoming: str,
    debouncer: ChatDebouncer,
    message_thread_id: Optional[int] = None,
) -> str:
    if _is_slash_command(incoming):
        t = threading.Thread(
            target=_handle_message,
            args=(token, backend, sessions, models, chat_id, incoming),
            kwargs={"debouncer": debouncer, "message_thread_id": message_thread_id},
            daemon=True,
        )
        t.start()
        return "command"

    if _mid_loop_steering_enabled():
        active = _get_active_run_summary(chat_id, message_thread_id=message_thread_id)
        if active and active.get("conv_id"):
            loop_control.enqueue_steer(str(active["conv_id"]), incoming, source="telegram")
            _emit_tg_message(
                token,
                chat_id,
                "↪️ Передано в текущую выполняемую задачу (mid-loop steering).",
                message_thread_id=message_thread_id,
            )
            return "steered"

    debouncer.add(chat_id, incoming, message_thread_id=message_thread_id)
    return "debounced"


def _handle_message(
    token: str,
    backend: str,
    sessions: dict[str, str],
    models: dict[str, str],
    chat_id: int,
    text: str,
    debouncer: Optional[ChatDebouncer] = None,
    message_thread_id: Optional[int] = None,
) -> None:
    stripped = _normalize_command(text)
    if stripped == "/stop":
        _handle_stop_command(
            token, chat_id, debouncer=debouncer, message_thread_id=message_thread_id
        )
        return

    if stripped == "/status":
        key = _session_key(chat_id, message_thread_id)
        default_model = _default_model()
        with _SESSIONS_LOCK:
            conv = sessions.get(key) or "(не создан)"
            active_model = models.get(key) or default_model
        active = _get_active_run_summary(chat_id, message_thread_id=message_thread_id)
        active_str = f"выполняется ({active['elapsed_s']}с)" if active else "свободен"
        topic_line = f"Topic: {message_thread_id}\n" if message_thread_id is not None else ""
        _emit_tg_message(
            token,
            chat_id,
            f"Backend: {backend}\n"
            f"Model: {active_model}\n"
            f"{topic_line}"
            f"Conversation: {conv}\n"
            f"Debounce: {_debounce_window_s():.1f}с\n"
            f"Progress updates: {'on' if _progress_updates_enabled() else 'off'}\n"
            f"Outbound media: {'on' if _outbound_media_enabled() else 'off'}\n"
            f"Task: {active_str}",
            message_thread_id=message_thread_id,
        )
        return

    lock = _get_chat_lock(chat_id, message_thread_id=message_thread_id)
    with lock:
        key = _session_key(chat_id, message_thread_id)
        default_model = _default_model()

        if stripped in ("/start", "/help"):
            _emit_tg_message(
                token,
                chat_id,
                "Hermes Kit Telegram Bridge активен.\n"
                "Команды:\n"
                "/model [name] — посмотреть или сменить модель (helium, helium-med, helium-low, neon, pro или ID)\n"
                "/new, /reset — начать новый разговор Antigravity\n"
                "/sessions, /switch <номер|ID> — список и переключение сессий чата\n"
                "/retry — повторить последний запрос\n"
                "/cron [list|pause|resume|run|remove] — управление динамическими cron-задачами\n"
                "/backend [status|list|use <profile>|autoroute on|off] — бэкенды исполнения (local/docker/ssh/modal/daytona/singularity)\n"
                "/rollover — сбросить память и перенести контекст в свежую сессию\n"
                "/stop — реальная остановка цикла, ожидание/задача и очистка буфера debounce\n"
                "/status — показать backend, модель, ID разговора, debounce и статус задачи\n"
                "/help — эта справка\n\n"
                "Поддерживаются быстрые серии сообщений (debounce), подписи (caption), "
                "ответы (reply_to_message), фото, документы, голосовые и аудио, "
                "форум-топики (message_thread_id) и отправка файлов через MEDIA:<path>.",
                message_thread_id=message_thread_id,
            )
            return

        if stripped == "/model" or stripped.startswith("/model "):
            arg = stripped[len("/model"):].strip()
            if not arg:
                with _SESSIONS_LOCK:
                    current_model = models.get(key) or default_model
                _emit_tg_message(
                    token,
                    chat_id,
                    f"Текущая модель: {current_model}\n"
                    f"По умолчанию: {default_model}\n"
                    "Алиасы: helium, helium-med, helium-low, neon, pro\n"
                    "Использование: /model helium (или любой точный model_id).",
                    message_thread_id=message_thread_id,
                )
                return
            try:
                resolved = _resolve_model(arg)
            except ValueError as exc:
                _emit_tg_message(
                    token,
                    chat_id,
                    f"Некорректное имя модели: {exc}",
                    message_thread_id=message_thread_id,
                )
                return
            with _SESSIONS_LOCK:
                models[key] = resolved
            _save_models(models)
            _emit_tg_message(
                token,
                chat_id,
                f"Модель для этого чата переключена на: {resolved}",
                message_thread_id=message_thread_id,
            )
            return

        if stripped in ("/new", "/reset"):
            with _SESSIONS_LOCK:
                sessions.pop(key, None)
            _save_sessions(sessions)
            _record_chat_prompt(chat_id, "", message_thread_id=message_thread_id)
            _emit_tg_message(
                token,
                chat_id,
                "Сессия сброшена. Следующее сообщение начнёт новый разговор.",
                message_thread_id=message_thread_id,
            )
            return

        if stripped == "/sessions" or stripped.startswith("/sessions "):
            _handle_sessions_command(
                token,
                chat_id,
                sessions,
                stripped[len("/sessions"):].strip(),
                message_thread_id=message_thread_id,
            )
            return

        if stripped == "/switch" or stripped.startswith("/switch "):
            _handle_sessions_command(
                token,
                chat_id,
                sessions,
                stripped[len("/switch"):].strip(),
                message_thread_id=message_thread_id,
            )
            return

        if stripped == "/cron" or stripped.startswith("/cron "):
            _handle_cron_command(
                token,
                chat_id,
                stripped[len("/cron"):].strip(),
                message_thread_id=message_thread_id,
            )
            return

        if stripped == "/backend" or stripped.startswith("/backend "):
            _handle_backend_command(
                token,
                chat_id,
                stripped[len("/backend"):].strip(),
                message_thread_id=message_thread_id,
            )
            return

        if stripped == "/rollover":
            with _SESSIONS_LOCK:
                old_conv = sessions.get(key) or ""
                active_model = models.get(key) or default_model
            if not old_conv:
                _emit_tg_message(
                    token,
                    chat_id,
                    "Нет активной сессии для переноса контекста.",
                    message_thread_id=message_thread_id,
                )
                return
            _perform_session_rollover(
                token=token,
                backend=backend,
                sessions=sessions,
                chat_id=chat_id,
                old_conv_id=old_conv,
                active_model=active_model,
                message_thread_id=message_thread_id,
                reason="manual",
            )
            return

        if stripped == "/status":
            with _SESSIONS_LOCK:
                conv = sessions.get(key) or "(не создан)"
                active_model = models.get(key) or default_model
            active = _get_active_run_summary(chat_id, message_thread_id=message_thread_id)
            active_str = f"выполняется ({active['elapsed_s']}с)" if active else "свободен"
            topic_line = f"Topic: {message_thread_id}\n" if message_thread_id is not None else ""
            _emit_tg_message(
                token,
                chat_id,
                f"Backend: {backend}\n"
                f"Model: {active_model}\n"
                f"{topic_line}"
                f"Conversation: {conv}\n"
                f"Debounce: {_debounce_window_s():.1f}с\n"
                f"Progress updates: {'on' if _progress_updates_enabled() else 'off'}\n"
                f"Outbound media: {'on' if _outbound_media_enabled() else 'off'}\n"
                f"Task: {active_str}",
                message_thread_id=message_thread_id,
            )
            return

        prompt_to_send = stripped
        if stripped == "/retry":
            last_prompt = str(
                _get_chat_history_entry(chat_id, message_thread_id=message_thread_id).get(
                    "last_prompt"
                )
                or ""
            ).strip()
            if not last_prompt:
                _emit_tg_message(
                    token,
                    chat_id,
                    "Нет предыдущего запроса для повтора.",
                    message_thread_id=message_thread_id,
                )
                return
            prompt_to_send = last_prompt
        else:
            _record_chat_prompt(chat_id, prompt_to_send, message_thread_id=message_thread_id)

        with _SESSIONS_LOCK:
            conv_id = sessions.get(key)
            active_model = models.get(key) or default_model

        if conv_id:
            loop_control.clear_cancel(conv_id)

        run_entry = _register_active_run(chat_id, conv_id, message_thread_id=message_thread_id)
        try:
            if backend == "agentapi":
                api_kwargs: dict[str, Any] = {
                    "token": token,
                    "chat_id": chat_id,
                    "user_text": prompt_to_send,
                    "conv_id": conv_id,
                    "sessions": sessions,
                    "model": active_model,
                    "cancel_event": run_entry["cancel_event"],
                    "run_entry": run_entry,
                }
                if message_thread_id is not None:
                    api_kwargs["message_thread_id"] = message_thread_id
                reply, new_conv_id = _run_agentapi(**api_kwargs)
            elif backend == "agy":
                reply, new_conv_id = _run_agy_cli(
                    prompt_to_send,
                    conv_id,
                    model=active_model,
                    cancel_event=run_entry["cancel_event"],
                    run_entry=run_entry,
                )
            else:
                reply = "Не найден ни agentapi, ни agy в PATH."
                new_conv_id = conv_id
        except subprocess.TimeoutExpired:
            reply = "Превышен таймаут ожидания ответа от Antigravity."
            new_conv_id = conv_id
        except Exception as exc:
            reply = f"Ошибка вызова backend ({backend}): {_redact_token(str(exc), token)}"
            new_conv_id = conv_id
        finally:
            _clear_active_run(chat_id, run_entry, message_thread_id=message_thread_id)

        if new_conv_id and new_conv_id != conv_id and not _is_failed_reply_text(reply):
            with _SESSIONS_LOCK:
                sessions[key] = new_conv_id
            _save_sessions(sessions)
        if new_conv_id and not _is_failed_reply_text(reply):
            _record_session_entry(
                chat_id,
                new_conv_id,
                preview=prompt_to_send,
                message_thread_id=message_thread_id,
            )

        safe_reply = memory_store.redact_secrets(_redact_token(reply, token))
        if _outbound_media_enabled():
            clean_reply, media_paths = _extract_outbound_media(safe_reply)
            if clean_reply or not media_paths:
                _emit_tg_message(
                    token, chat_id, clean_reply or safe_reply, message_thread_id=message_thread_id
                )
            for mpath in media_paths:
                ok, err = _send_tg_file(
                    token, chat_id, mpath, message_thread_id=message_thread_id
                )
                if not ok:
                    _emit_tg_message(
                        token,
                        chat_id,
                        f"Не удалось отправить файл ({os.path.basename(mpath)}): {err}",
                        message_thread_id=message_thread_id,
                    )
        else:
            _emit_tg_message(token, chat_id, safe_reply, message_thread_id=message_thread_id)

        rollover_limit = _rollover_tokens_threshold()
        if (
            new_conv_id
            and rollover_limit > 0
            and not run_entry["cancel_event"].is_set()
            and not _is_failed_reply_text(reply)
        ):
            ctx_tokens = _read_conv_context_tokens(new_conv_id)
            if ctx_tokens >= rollover_limit:
                _perform_session_rollover(
                    token=token,
                    backend=backend,
                    sessions=sessions,
                    chat_id=chat_id,
                    old_conv_id=new_conv_id,
                    active_model=active_model,
                    message_thread_id=message_thread_id,
                    reason="auto",
                )


def main() -> int:
    check_only = "--check" in sys.argv[1:]
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    allowed_raw = os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "").strip()
    backend = _detect_backend()

    errors: list[str] = []
    if not token or (token.startswith("${") and token.endswith("}")):
        errors.append("TELEGRAM_BOT_TOKEN is missing, empty, or an unexpanded placeholder.")
    allowed_ids: set[int] = set()
    if not allowed_raw or (allowed_raw.startswith("${") and allowed_raw.endswith("}")):
        errors.append("TELEGRAM_ALLOWED_USER_IDS is missing, empty, or an unexpanded placeholder (allowlist required).")
    else:
        try:
            allowed_ids = _parse_allowed_ids(allowed_raw)
            if not allowed_ids:
                errors.append("TELEGRAM_ALLOWED_USER_IDS resolved to an empty allowlist.")
        except ValueError as exc:
            errors.append(str(exc))

    allowed_chat_ids_raw = os.environ.get("TELEGRAM_ALLOWED_CHAT_IDS", "").strip()
    allowed_chat_ids: set[int] = set()
    if allowed_chat_ids_raw:
        for part in allowed_chat_ids_raw.split(","):
            tok = part.strip()
            if tok:
                try:
                    allowed_chat_ids.add(int(tok))
                except ValueError:
                    errors.append(f"Invalid numeric ID in TELEGRAM_ALLOWED_CHAT_IDS: {tok!r}")

    if check_only:
        status = {
            "ok": len(errors) == 0,
            "backend": backend,
            "default_model": _default_model(),
            "allowed_count": len(allowed_ids),
            "debounce_s": _debounce_window_s(),
            "max_debounce_s": _max_debounce_s(),
            "progress_updates": _progress_updates_enabled(),
            "session_file": _session_file_path(),
            "media_dir": _media_dir_path(),
            "brain_dir": _brain_dir_path(),
            "brain_dirs": _brain_dir_paths(),
            "errors": errors,
        }
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0 if not errors else 2

    if errors:
        for err in errors:
            _log(f"Config error: {err}")
        return 2

    if backend == "none":
        _log(
            "Neither 'agentapi' nor 'agy' found in PATH. "
            "Run inside Antigravity App sidecar or install agy CLI."
        )
        return 3

    default_model = _default_model()
    debounce_s = _debounce_window_s()
    max_debounce_s = _max_debounce_s()
    _log(
        f"Starting long-polling loop (backend={backend}, "
        f"default_model={default_model}, debounce_s={debounce_s}, "
        f"allowed_users={len(allowed_ids)})."
    )
    sessions = _load_sessions()
    models = _load_models()
    offset = _load_offset()
    saved_offset = offset

    def _on_debounced(chat_id: int, combined_text: str) -> None:
        _handle_message(
            token, backend, sessions, models, chat_id, combined_text, debouncer=debouncer
        )

    def _on_debounced_topic(
        chat_id: int, message_thread_id: Optional[int], combined_text: str
    ) -> None:
        _handle_message(
            token,
            backend,
            sessions,
            models,
            chat_id,
            combined_text,
            debouncer=debouncer,
            message_thread_id=message_thread_id,
        )

    allow_groups = not _is_falsy(os.environ.get("TELEGRAM_ALLOW_GROUPS", "0"))

    stop_event = threading.Event()

    def _on_signal(signum: int, _frame: Any) -> None:
        _log(f"Received signal {signum}, shutting down gracefully.")
        stop_event.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    debouncer = ChatDebouncer(
        window_s=debounce_s,
        max_wait_s=max_debounce_s,
        on_flush=_on_debounced,
        on_flush_with_thread=_on_debounced_topic,
    )

    media_sem = threading.Semaphore(4)
    while not stop_event.is_set():
        try:
            resp = _tg_api(
                token,
                "getUpdates",
                {"offset": offset, "timeout": POLL_TIMEOUT_S},
                timeout=POLL_TIMEOUT_S + 10,
            )
            if not resp.get("ok"):
                _log(f"getUpdates returned ok=false: {_redact_token(str(resp), token)}")
                stop_event.wait(3)
                continue
            updates = resp.get("result")
            if not isinstance(updates, list):
                stop_event.wait(3)
                continue
            bot_username = _BOT_USERNAME_CACHE.get(token, "")
            if not bot_username:
                try:
                    me = _tg_api(token, "getMe", {}, timeout=10)
                    if isinstance(me, dict) and me.get("ok") and isinstance(me.get("result"), dict):
                        bot_username = str(me["result"].get("username") or "").strip()
                        if bot_username:
                            _BOT_USERNAME_CACHE[token] = bot_username
                except urllib.error.HTTPError as exc:
                    _close_http_error(exc)
                except Exception:
                    pass
            for update in updates:
                if not isinstance(update, dict):
                    continue
                raw_uid = update.get("update_id")
                if not isinstance(raw_uid, int) or isinstance(raw_uid, bool):
                    continue
                if raw_uid >= offset:
                    offset = raw_uid + 1
                try:
                    msg = update.get("message")
                    if not isinstance(msg, dict):
                        continue
                    sender = msg.get("from") or {}
                    sender_id = sender.get("id")
                    if not isinstance(sender_id, int) or isinstance(sender_id, bool) or sender_id not in allowed_ids:
                        continue
                    chat = msg.get("chat") or {}
                    chat_id = chat.get("id")
                    if not isinstance(chat_id, int) or isinstance(chat_id, bool):
                        continue
                    chat_type = str(chat.get("type") or "").lower()
                    if chat_type != "private":
                        if not chat_type:
                            continue
                        if allowed_chat_ids and chat_id not in allowed_chat_ids:
                            continue
                        if not allowed_chat_ids and not allow_groups:
                            continue
                    raw_text = str(msg.get("text") or "").strip()
                    if chat_type != "private" and _is_command_for_other_bot(raw_text, bot_username):
                        continue
                    raw_tid = msg.get("message_thread_id")
                    thread_id = raw_tid if isinstance(raw_tid, int) and not isinstance(raw_tid, bool) else None
                    has_media = any(
                        msg.get(k) for k in ("photo", "document", "voice", "audio")
                    )
                    if has_media and not raw_text.startswith("/"):
                        def _async_media(
                            _msg: dict[str, Any] = msg,
                            _cid: int = chat_id,
                            _tid: Optional[int] = thread_id,
                            _sem: threading.Semaphore = media_sem,
                        ) -> None:
                            with _sem:
                                try:
                                    inc = _extract_incoming_message(token, _msg)
                                    if inc:
                                        _route_incoming_message(
                                            token, backend, sessions, models, _cid, inc, debouncer, message_thread_id=_tid
                                        )
                                except Exception as media_exc:
                                    _log(f"Media handling error for chat {_cid}: {_redact_token(str(media_exc), token)}")

                        threading.Thread(target=_async_media, daemon=True).start()
                    else:
                        incoming = _extract_incoming_message(token, msg)
                        if not incoming:
                            continue
                        _route_incoming_message(
                            token,
                            backend,
                            sessions,
                            models,
                            chat_id,
                            incoming,
                            debouncer,
                            message_thread_id=thread_id,
                        )
                except Exception as upd_exc:
                    _log(f"Update {raw_uid} handling error: {_redact_token(str(upd_exc), token)}")
            if offset != saved_offset:
                _save_offset(offset)
                saved_offset = offset
        except KeyboardInterrupt:
            _log("Stopping on keyboard interrupt.")
            break
        except urllib.error.HTTPError as exc:
            try:
                wait_s = _extract_retry_after(exc) if exc.code == 429 else 5.0
                _log(f"Telegram HTTP error {exc.code}: {_redact_token(str(exc.reason), token)}")
            finally:
                _close_http_error(exc)
            stop_event.wait(wait_s)
        except Exception as exc:
            _log(f"Polling error: {_redact_token(str(exc), token)}")
            stop_event.wait(3)
    try:
        debouncer.flush_all()
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
