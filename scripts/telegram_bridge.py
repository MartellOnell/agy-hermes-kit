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
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable, Optional

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import cron_store  # noqa: E402
import exec_backends  # noqa: E402
import loop_control  # noqa: E402

DEFAULT_SESSION_FILE = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/telegram_sessions.json"
)
DEFAULT_BRAIN_DIR = os.path.expanduser("~/.gemini/antigravity/brain")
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
MAX_MEDIA_BYTES = 20 * 1024 * 1024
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

_SENSITIVE_PATH_SEGMENTS = {".ssh", ".aws", ".gnupg", ".kube"}
_SENSITIVE_BASENAMES = {".env", "config.json", "id_rsa", "id_ed25519"}
_SENSITIVE_EXTENSIONS = {".pem", ".key", ".p12", ".pfx"}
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
            return max(minimum, float(raw))
        except ValueError:
            pass
    return default


def _redact_token(text: str, token: str) -> str:
    clean = str(text or "")
    if token:
        clean = clean.replace(token, "<REDACTED>")
    return clean


def _parse_allowed_ids(raw: str) -> set[int]:
    allowed: set[int] = set()
    for part in (raw or "").split(","):
        token = part.strip()
        if not token:
            continue
        try:
            allowed.add(int(token))
        except ValueError:
            raise ValueError(
                f"Invalid numeric user ID in TELEGRAM_ALLOWED_USER_IDS: {token!r}"
            )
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
    return MODEL_ALIASES.get(lowered, cleaned)


def _default_model() -> str:
    env_model = os.environ.get("ANTIGRAVITY_MODEL", "").strip()
    return _resolve_model(env_model) if env_model else DEFAULT_MODEL


def _brain_dir_path(override: Optional[str] = None) -> str:
    if override:
        return os.path.expanduser(override)
    env_dir = os.environ.get("HERMES_BRAIN_DIR", "").strip()
    if env_dir:
        return os.path.expanduser(env_dir)
    return DEFAULT_BRAIN_DIR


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
            offset = max(0, file_size - 131_072)
            fh.seek(offset)
            chunk = fh.read()
        lines = chunk.decode("utf-8", errors="replace").splitlines()
        if offset > 0 and lines:
            lines = lines[1:]
        for line in reversed(lines):
            raw = line.strip()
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
    if not stripped.startswith("/"):
        return stripped
    parts = stripped.split(None, 1)
    cmd = parts[0].split("@", 1)[0].lower()
    if len(parts) == 1:
        return cmd
    return f"{cmd} {parts[1]}"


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
                }
                self._buffers[key] = entry
            else:
                entry["parts"].append(cleaned)
                old_timer = entry.get("timer")
                if old_timer is not None:
                    old_timer.cancel()

            elapsed = now - float(entry["first_at"])
            remaining_max = max(0.0, self.max_wait_s - elapsed)
            delay = min(self.window_s, remaining_max)
            timer = threading.Timer(delay, self._flush_key, args=(key,))
            timer.daemon = True
            entry["timer"] = timer
            timer.start()

    def _flush_key(self, key: str) -> None:
        with self._lock:
            entry = self._buffers.pop(key, None)
        if not entry:
            return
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
    with _SESSIONS_LOCK:
        path = _session_file_path()
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_path = f"{path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(sessions, fh, indent=2, ensure_ascii=False)
        os.replace(tmp_path, path)


def _load_models() -> dict[str, str]:
    with _SESSIONS_LOCK:
        path = _models_file_path()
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
    with _SESSIONS_LOCK:
        path = _models_file_path()
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_path = f"{path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(models, fh, indent=2, ensure_ascii=False)
        os.replace(tmp_path, path)


def _load_history() -> dict[str, dict[str, Any]]:
    with _SESSIONS_LOCK:
        path = _history_file_path()
        if not os.path.exists(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
                if isinstance(data, dict):
                    return {
                        str(k): v
                        for k, v in data.items()
                        if isinstance(v, dict)
                    }
        except Exception as exc:
            _log(f"Failed to load history file {path}: {exc}")
        return {}


def _save_history(history: dict[str, dict[str, Any]]) -> None:
    with _SESSIONS_LOCK:
        path = _history_file_path()
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_path = f"{path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(history, fh, indent=2, ensure_ascii=False)
        os.replace(tmp_path, path)


def _load_offset() -> int:
    with _SESSIONS_LOCK:
        path = _offset_file_path()
        if not os.path.exists(path):
            return 0
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                val = data.get("offset", 0)
                if isinstance(val, int) and val >= 0:
                    return val
        except Exception as exc:
            _log(f"Failed to load offset file {path}: {exc}")
        return 0


def _save_offset(offset: int) -> None:
    with _SESSIONS_LOCK:
        path = _offset_file_path()
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_path = f"{path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump({"offset": int(max(0, offset))}, fh)
        os.replace(tmp_path, path)


def _record_chat_prompt(
    chat_id: int, prompt: str, message_thread_id: Optional[int] = None
) -> None:
    key = _session_key(chat_id, message_thread_id)
    history = _load_history()
    entry = history.get(key) or {"sessions": [], "last_prompt": ""}
    entry["last_prompt"] = (prompt or "").strip()
    history[key] = entry
    _save_history(history)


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
    clean_preview = re.sub(r"\s+", " ", (preview or "").strip())[:80]
    history = _load_history()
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
    _save_history(history)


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
    filename = os.path.basename(file_path)
    guessed_mime, _ = mimetypes.guess_type(filename)
    mime = guessed_mime or "application/octet-stream"
    with open(file_path, "rb") as fh:
        file_bytes = fh.read()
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


def _is_safe_outbound_file(file_path: str) -> tuple[bool, str]:
    raw = os.path.expanduser((file_path or "").strip())
    if not raw:
        return False, "пустой путь к файлу"
    abs_path = os.path.abspath(raw)
    if not os.path.isfile(abs_path):
        return False, f"файл не найден: {file_path}"
    segments = {seg.lower() for seg in abs_path.replace("\\", "/").split("/") if seg}
    if segments & _SENSITIVE_PATH_SEGMENTS:
        return False, "отказ: путь находится в защищённой директории"
    base = os.path.basename(abs_path).lower()
    if base in _SENSITIVE_BASENAMES or base.startswith(".env."):
        return False, "отказ: потенциально чувствительный файл"
    _, ext = os.path.splitext(base)
    if ext in _SENSITIVE_EXTENSIONS:
        return False, "отказ: файл ключа/сертификата запрещён к отправке"
    try:
        size = os.path.getsize(abs_path)
    except OSError as exc:
        return False, str(exc)
    if size > MAX_MEDIA_BYTES:
        return False, f"файл превышает лимит {MAX_MEDIA_BYTES} байт"
    return True, abs_path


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
        fields["caption"] = caption.strip()[:1024]
    try:
        resp = _tg_api_multipart(token, method, fields, field, abs_path, timeout=60)
        if not resp.get("ok"):
            return False, f"Telegram {method} returned ok=false"
        return True, None
    except Exception as exc:
        safe_err = _redact_token(str(exc), token)
        _log(f"{method} failed for chat {chat_id}: {safe_err}")
        return False, safe_err


def _extract_outbound_media(reply_text: str) -> tuple[str, list[str]]:
    if not reply_text:
        return "", []
    kept: list[str] = []
    media_paths: list[str] = []
    for line in reply_text.splitlines():
        match = _OUTBOUND_MEDIA_RE.match(line.strip())
        if match:
            raw_path = (match.group(1) or match.group(2) or "").strip()
            raw_path = raw_path.strip("`\"'")
            if raw_path:
                media_paths.append(os.path.expanduser(raw_path))
                continue
        kept.append(line)
    cleaned = "\n".join(kept).strip()
    return cleaned, media_paths


def _send_tg_typing(
    token: str, chat_id: int, message_thread_id: Optional[int] = None
) -> None:
    payload: dict[str, Any] = {"chat_id": chat_id, "action": "typing"}
    if message_thread_id is not None:
        payload["message_thread_id"] = message_thread_id
    try:
        _tg_api(token, "sendChatAction", payload, timeout=10)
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
        "text": (text or "").strip()[:MAX_TG_MESSAGE_LEN],
    }
    if message_thread_id is not None:
        payload["message_thread_id"] = message_thread_id
    try:
        resp = _tg_api(token, "sendMessage", payload, timeout=15)
        result = resp.get("result")
        if isinstance(result, dict) and isinstance(result.get("message_id"), int):
            return result["message_id"]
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
                "text": (text or "").strip()[:MAX_TG_MESSAGE_LEN],
            },
            timeout=10,
        )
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
    except Exception:
        pass


def _send_tg_message(
    token: str,
    chat_id: int,
    text: str,
    message_thread_id: Optional[int] = None,
) -> None:
    clean = (text or "").strip() or "(пустой ответ)"
    for idx in range(0, len(clean), MAX_TG_MESSAGE_LEN):
        chunk = clean[idx : idx + MAX_TG_MESSAGE_LEN]
        payload: dict[str, Any] = {"chat_id": chat_id, "text": chunk}
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        try:
            _tg_api(token, "sendMessage", payload, timeout=15)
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
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > 100:
        stem, ext = os.path.splitext(cleaned)
        cleaned = stem[: 100 - len(ext)] + ext
    return cleaned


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
        if isinstance(file_size, int) and file_size > max_bytes:
            return None, f"файл слишком большой ({file_size} байт, лимит {max_bytes})"

        os.makedirs(dest_dir, exist_ok=True)
        fname = _sanitize_filename(preferred_name or os.path.basename(remote_path))
        local_name = f"{int(time.time() * 1000)}_{fname}"
        local_path = os.path.join(dest_dir, local_name)
        tmp_path = f"{local_path}.tmp"

        url = f"https://api.telegram.org/file/bot{token}/{remote_path.lstrip('/')}"
        total = 0
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                with open(tmp_path, "wb") as out:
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
    except Exception as exc:
        safe_err = _redact_token(str(exc), token)
        return None, safe_err


def _sender_display(msg: dict[str, Any]) -> str:
    sender = msg.get("from")
    if not isinstance(sender, dict):
        return "пользователя"
    first = str(sender.get("first_name") or "").strip()
    username = str(sender.get("username") or "").strip()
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
            quote = re.sub(r"\s+", " ", r_text.strip())
            if len(quote) > MAX_REPLY_QUOTE_CHARS:
                quote = quote[: MAX_REPLY_QUOTE_CHARS - 1].rstrip() + "…"
            sections.append(f'[В ответ на сообщение от {_sender_display(reply_msg)}: "{quote}"]')

    attachments = _extract_attachment_specs(msg)
    if body:
        sections.append(body)
    elif attachments:
        sections.append("Пользователь прислал вложение без подписи:")

    target_media_dir = media_dir or _media_dir_path()
    for spec in attachments:
        meta_bits: list[str] = []
        if spec.get("mime"):
            meta_bits.append(str(spec["mime"]))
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
            sections.append(f"[Вложение ({spec['kind']}): {spec['name']}{meta_str}]")

    if not sections:
        return None
    return "\n".join(sections)


def _extract_conv_id(obj: Any) -> Optional[str]:
    if isinstance(obj, dict):
        for key in ("conversationId", "conversation_id", "sessionId", "session_id", "id"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for val in obj.values():
            found = _extract_conv_id(val)
            if found:
                return found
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
    logs_dir = os.path.join(_brain_dir_path(brain_dir), conv_id, ".system_generated", "logs")
    full_path = os.path.join(logs_dir, "transcript_full.jsonl")
    if os.path.isfile(full_path):
        return full_path
    compact_path = os.path.join(logs_dir, "transcript.jsonl")
    if os.path.isfile(compact_path):
        return compact_path
    return None


def _read_max_step_index(conv_id: str, brain_dir: Optional[str] = None) -> int:
    path = _transcript_path(conv_id, brain_dir=brain_dir)
    if not path:
        return -1
    max_step = -1
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(entry, dict):
                    step_idx = entry.get("step_index")
                    if isinstance(step_idx, int) and step_idx > max_step:
                        max_step = step_idx
    except OSError:
        return -1
    return max_step


def _scan_transcript_turn(path: str, prev_max_step: int) -> dict[str, Any]:
    state: dict[str, Any] = {
        "final_reply": None,
        "canceled": False,
        "terminal_error": None,
        "max_step": prev_max_step,
        "tool_count": 0,
        "last_tool": "",
        "partial_text": "",
    }
    latest_reply_step = prev_max_step
    latest_planner_step = prev_max_step
    latest_planner_status = ""
    latest_entry_step = prev_max_step
    latest_entry: Optional[dict[str, Any]] = None

    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                step_idx = entry.get("step_index")
                if not isinstance(step_idx, int) or step_idx <= prev_max_step:
                    continue

                if step_idx > state["max_step"]:
                    state["max_step"] = step_idx
                if step_idx >= latest_entry_step:
                    latest_entry_step = step_idx
                    latest_entry = entry

                etype = entry.get("type")
                status = str(entry.get("status") or "")
                if etype == "PLANNER_RESPONSE":
                    if step_idx >= latest_planner_step:
                        latest_planner_step = step_idx
                        latest_planner_status = status
                    tool_calls = entry.get("tool_calls")
                    has_tools = isinstance(tool_calls, list) and len(tool_calls) > 0
                    if has_tools:
                        state["tool_count"] += len(tool_calls)
                        last_tc = tool_calls[-1]
                        if isinstance(last_tc, dict) and last_tc.get("name"):
                            state["last_tool"] = str(last_tc["name"])
                        inter = entry.get("content")
                        if isinstance(inter, str) and inter.strip():
                            snippet = re.sub(r"\s+", " ", inter.strip())
                            if len(snippet) > 120:
                                snippet = snippet[:119].rstrip() + "…"
                            state["partial_text"] = snippet
                    elif status == "DONE":
                        content = entry.get("content")
                        if isinstance(content, str) and content.strip():
                            if step_idx >= latest_reply_step:
                                latest_reply_step = step_idx
                                state["final_reply"] = content.strip()
    except OSError:
        return state

    if state["final_reply"] is not None:
        return state

    if latest_planner_status == "CANCELED" and latest_planner_step >= latest_entry_step:
        state["canceled"] = True
        return state

    if latest_entry is not None:
        etype = latest_entry.get("type")
        status = str(latest_entry.get("status") or "")
        if etype == "ERROR_MESSAGE" or (etype == "PLANNER_RESPONSE" and status == "ERROR"):
            err_text = str(latest_entry.get("error") or latest_entry.get("content") or "unknown error").strip()
            if len(err_text) > 500:
                err_text = err_text[:499] + "…"
            state["terminal_error"] = {
                "step_index": latest_entry_step,
                "error": err_text,
                "retryable": "attempt " in err_text.lower(),
            }
    return state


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
                scan = _scan_transcript_turn(path, prev_max_step)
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
                        progress_text += f"\n💬 {scan['partial_text']}"
                    if progress_msg_id is None:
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
) -> tuple[str, Optional[str]]:
    active_model = _resolve_model(model)
    prev_max_step = _read_max_step_index(conv_id) if conv_id else -1
    if conv_id:
        cmd = [
            "agentapi",
            "send-message",
            "--as-user",
            f"--model={active_model}",
            "--",
            conv_id,
            user_text,
        ]
    else:
        cmd = [
            "agentapi",
            "new-conversation",
            f"--model={active_model}",
            "--",
            user_text,
        ]

    res = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
        return f"Ошибка agentapi: {err}", conv_id

    _, detected_id = _extract_response_text(res.stdout)
    new_conv_id = detected_id or conv_id
    if not new_conv_id:
        return "agentapi не вернул conversationId.", conv_id

    if run_entry is not None:
        run_entry["conv_id"] = new_conv_id

    if new_conv_id != conv_id:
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


def _run_agy_cli(
    user_text: str,
    conv_id: Optional[str],
    model: str = DEFAULT_MODEL,
    cancel_event: Optional[threading.Event] = None,
    run_entry: Optional[dict[str, Any]] = None,
) -> tuple[str, Optional[str]]:
    cmd = ["agy", "-p", user_text, "--output-format", "json", "--sandbox"]
    if model:
        cmd.extend(["--model", _resolve_model(model)])
    if conv_id:
        cmd.extend(["--conversation", conv_id])

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if run_entry is not None:
        run_entry["proc"] = proc

    deadline = time.monotonic() + float(_reply_timeout_s())
    while proc.poll() is None:
        if cancel_event is not None and cancel_event.is_set():
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            return "Выполнение agy остановлено по команде /stop.", conv_id
        if time.monotonic() >= deadline:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=_reply_timeout_s())
        if cancel_event is not None:
            cancel_event.wait(timeout=0.25)
        else:
            time.sleep(0.25)

    stdout, stderr = proc.communicate()
    if proc.returncode != 0:
        err = (stderr or stdout or f"exit {proc.returncode}").strip()
        return f"Ошибка agy: {err}", conv_id

    reply, detected_id = _extract_response_text(stdout or "")
    return reply or "(пустой ответ от agy)", detected_id or conv_id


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
            preview = str(item.get("preview") or "").strip()
            suffix = f" — {preview}" if preview else ""
            lines.append(f"{i}. [{mark}] {short_id}{suffix}")
        _emit_tg_message(token, chat_id, "\n".join(lines), message_thread_id=message_thread_id)
        return

    chosen = ""
    if target.isdigit():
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
            elif len(target) >= 8:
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
            token, chat_id, f"Ошибка /cron: {exc}", message_thread_id=message_thread_id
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
            token, chat_id, f"Ошибка /backend: {exc}", message_thread_id=message_thread_id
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
    if backend == "agentapi":
        api_kwargs: dict[str, Any] = {
            "token": token,
            "chat_id": chat_id,
            "user_text": handoff_prompt,
            "conv_id": old_conv_id,
            "sessions": sessions,
            "model": active_model,
        }
        if message_thread_id is not None:
            api_kwargs["message_thread_id"] = message_thread_id
        summary, _ = _run_agentapi(**api_kwargs)
    elif backend == "agy":
        summary, _ = _run_agy_cli(handoff_prompt, old_conv_id, model=active_model)
    else:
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
        }
        if message_thread_id is not None:
            new_kwargs["message_thread_id"] = message_thread_id
        new_reply, new_conv_id = _run_agentapi(**new_kwargs)
    else:
        new_reply, new_conv_id = _run_agy_cli(seed_prompt, None, model=active_model)

    if not new_conv_id:
        return None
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
        f"{prefix} завершён.\nНовая сессия: {new_conv_id}\n\n{new_reply}",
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
            resolved = _resolve_model(arg)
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

        if new_conv_id and new_conv_id != conv_id:
            with _SESSIONS_LOCK:
                sessions[key] = new_conv_id
            _save_sessions(sessions)
        if new_conv_id:
            _record_session_entry(
                chat_id,
                new_conv_id,
                preview=prompt_to_send,
                message_thread_id=message_thread_id,
            )

        if _outbound_media_enabled():
            clean_reply, media_paths = _extract_outbound_media(reply)
            if clean_reply or not media_paths:
                _emit_tg_message(
                    token, chat_id, clean_reply or reply, message_thread_id=message_thread_id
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
            _emit_tg_message(token, chat_id, reply, message_thread_id=message_thread_id)

        rollover_limit = _rollover_tokens_threshold()
        if new_conv_id and rollover_limit > 0:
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
    if not token:
        errors.append("TELEGRAM_BOT_TOKEN is missing or empty.")
    allowed_ids: set[int] = set()
    if not allowed_raw:
        errors.append("TELEGRAM_ALLOWED_USER_IDS is missing or empty (allowlist required).")
    else:
        try:
            allowed_ids = _parse_allowed_ids(allowed_raw)
            if not allowed_ids:
                errors.append("TELEGRAM_ALLOWED_USER_IDS resolved to an empty allowlist.")
        except ValueError as exc:
            errors.append(str(exc))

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

    debouncer = ChatDebouncer(
        window_s=debounce_s,
        max_wait_s=max_debounce_s,
        on_flush=_on_debounced,
        on_flush_with_thread=_on_debounced_topic,
    )

    while True:
        try:
            resp = _tg_api(
                token,
                "getUpdates",
                {"offset": offset, "timeout": POLL_TIMEOUT_S},
                timeout=POLL_TIMEOUT_S + 10,
            )
            if not resp.get("ok"):
                _log(f"getUpdates returned ok=false: {resp}")
                time.sleep(3)
                continue
            for update in resp.get("result", []):
                update_id = int(update.get("update_id", 0))
                if update_id >= offset:
                    offset = update_id + 1
                msg = update.get("message")
                if not isinstance(msg, dict):
                    continue
                sender = msg.get("from") or {}
                sender_id = sender.get("id")
                if sender_id not in allowed_ids:
                    continue
                chat = msg.get("chat") or {}
                chat_id = chat.get("id")
                if not isinstance(chat_id, int):
                    continue
                raw_tid = msg.get("message_thread_id")
                thread_id = raw_tid if isinstance(raw_tid, int) and not isinstance(raw_tid, bool) else None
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
            if offset != saved_offset:
                _save_offset(offset)
                saved_offset = offset
        except KeyboardInterrupt:
            _log("Stopping on keyboard interrupt.")
            debouncer.flush_all()
            return 0
        except urllib.error.HTTPError as exc:
            _log(f"Telegram HTTP error {exc.code}: {exc.reason}")
            time.sleep(5)
        except Exception as exc:
            _log(f"Polling error: {_redact_token(str(exc), token)}")
            time.sleep(3)


if __name__ == "__main__":
    raise SystemExit(main())
