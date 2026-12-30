#!/usr/bin/env python3
"""Opt-in, ToS-compliant Telegram Bot UI bridge for unmodified Antigravity.

Acts strictly as a third-party UI wrapper over `agentapi` (Antigravity App
sidecar) or `agy -p --output-format json --sandbox` (CLI). Does NOT extract
OAuth tokens and does NOT expose an OpenAI-compatible proxy API.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Optional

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
    "hydrogen": "gemini-4-hydrogen-tiered-high",
    "flash": "gemini-4-hydrogen-tiered-high",
    "pro": "pro",
}
MAX_TG_MESSAGE_LEN = 4000
POLL_TIMEOUT_S = 25
DEFAULT_REPLY_TIMEOUT_S = 300
TRANSCRIPT_POLL_INTERVAL_S = 1.5
TYPING_INTERVAL_S = 4.5

_SESSIONS_LOCK = threading.Lock()
_CHAT_LOCKS_GUARD = threading.Lock()
_CHAT_LOCKS: dict[int, threading.Lock] = {}


def _log(msg: str) -> None:
    sys.stderr.write(f"[hermes-telegram-bridge] {msg}\n")
    sys.stderr.flush()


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


def _resolve_model(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not cleaned:
        return DEFAULT_MODEL
    return MODEL_ALIASES.get(cleaned.lower(), cleaned)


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


def _get_chat_lock(chat_id: int) -> threading.Lock:
    with _CHAT_LOCKS_GUARD:
        lock = _CHAT_LOCKS.get(chat_id)
        if lock is None:
            lock = threading.Lock()
            _CHAT_LOCKS[chat_id] = lock
        return lock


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


def _send_tg_typing(token: str, chat_id: int) -> None:
    try:
        _tg_api(token, "sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=10)
    except Exception:
        pass


def _send_tg_message(token: str, chat_id: int, text: str) -> None:
    clean = (text or "").strip() or "(пустой ответ)"
    for idx in range(0, len(clean), MAX_TG_MESSAGE_LEN):
        chunk = clean[idx : idx + MAX_TG_MESSAGE_LEN]
        try:
            _tg_api(
                token,
                "sendMessage",
                {"chat_id": chat_id, "text": chunk},
                timeout=15,
            )
        except Exception as exc:
            _log(f"sendMessage failed for chat {chat_id}: {exc}")
            break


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


def _find_final_reply(path: str, prev_max_step: int) -> Optional[str]:
    latest_step = prev_max_step
    latest_content: Optional[str] = None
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
                if entry.get("type") != "PLANNER_RESPONSE":
                    continue
                if entry.get("status") != "DONE":
                    continue
                tool_calls = entry.get("tool_calls")
                if isinstance(tool_calls, list) and len(tool_calls) > 0:
                    continue
                content = entry.get("content")
                if isinstance(content, str) and content.strip():
                    if step_idx >= latest_step:
                        latest_step = step_idx
                        latest_content = content.strip()
    except OSError:
        return None
    return latest_content


def _wait_for_transcript_reply(
    conv_id: str,
    prev_max_step: int,
    token: str = "",
    chat_id: int = 0,
    timeout_s: Optional[float] = None,
    brain_dir: Optional[str] = None,
    poll_interval_s: float = TRANSCRIPT_POLL_INTERVAL_S,
    send_typing: bool = True,
) -> str:
    effective_timeout = float(timeout_s if timeout_s is not None else _reply_timeout_s())
    deadline = time.monotonic() + effective_timeout
    last_typing = 0.0

    while time.monotonic() < deadline:
        now = time.monotonic()
        if send_typing and token and chat_id and (now - last_typing) >= TYPING_INTERVAL_S:
            _send_tg_typing(token, chat_id)
            last_typing = now

        path = _transcript_path(conv_id, brain_dir=brain_dir)
        if path:
            reply = _find_final_reply(path, prev_max_step)
            if reply is not None:
                return reply

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll_interval_s, remaining))

    return (
        f"Ответ ещё формируется или превышен таймаут ({int(effective_timeout)}с).\n"
        f"Разговор: {conv_id}"
    )


def _run_agentapi(
    token: str,
    chat_id: int,
    user_text: str,
    conv_id: Optional[str],
    sessions: dict[str, str],
    model: str = DEFAULT_MODEL,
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

    if new_conv_id != conv_id:
        with _SESSIONS_LOCK:
            sessions[str(chat_id)] = new_conv_id
        _save_sessions(sessions)

    reply = _wait_for_transcript_reply(
        conv_id=new_conv_id,
        prev_max_step=prev_max_step,
        token=token,
        chat_id=chat_id,
        timeout_s=_reply_timeout_s(),
    )
    return reply, new_conv_id


def _run_agy_cli(
    user_text: str,
    conv_id: Optional[str],
    model: str = DEFAULT_MODEL,
) -> tuple[str, Optional[str]]:
    cmd = ["agy", "-p", user_text, "--output-format", "json", "--sandbox"]
    if model:
        cmd.extend(["--model", _resolve_model(model)])
    if conv_id:
        cmd.extend(["--conversation", conv_id])
    res = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
        return f"Ошибка agy: {err}", conv_id

    reply, detected_id = _extract_response_text(res.stdout)
    return reply or "(пустой ответ от agy)", detected_id or conv_id


def _handle_message(
    token: str,
    backend: str,
    sessions: dict[str, str],
    models: dict[str, str],
    chat_id: int,
    text: str,
) -> None:
    lock = _get_chat_lock(chat_id)
    with lock:
        key = str(chat_id)
        stripped = text.strip()
        default_model = _default_model()

        if stripped in ("/start", "/help"):
            _send_tg_message(
                token,
                chat_id,
                "Hermes Kit Telegram Bridge активен.\n"
                "Команды:\n"
                "/model [name] — посмотреть или сменить модель (helium, helium-med, neon, hydrogen, pro или ID)\n"
                "/new — начать новый разговор Antigravity\n"
                "/status — показать активный backend, модель и ID разговора\n"
                "/help — эта справка\n\n"
                "Любое другое сообщение отправляется в Antigravity как задача.",
            )
            return

        if stripped == "/model" or stripped.startswith("/model "):
            arg = stripped[len("/model"):].strip()
            if not arg:
                with _SESSIONS_LOCK:
                    current_model = models.get(key) or default_model
                _send_tg_message(
                    token,
                    chat_id,
                    f"Текущая модель: {current_model}\n"
                    f"По умолчанию: {default_model}\n"
                    "Алиасы: helium, helium-med, helium-low, neon, hydrogen, flash, pro\n"
                    "Использование: /model helium (или любой точный model_id).",
                )
                return
            resolved = _resolve_model(arg)
            with _SESSIONS_LOCK:
                models[key] = resolved
            _save_models(models)
            _send_tg_message(
                token,
                chat_id,
                f"Модель для этого чата переключена на: {resolved}",
            )
            return

        if stripped == "/new":
            with _SESSIONS_LOCK:
                sessions.pop(key, None)
            _save_sessions(sessions)
            _send_tg_message(
                token,
                chat_id,
                "Сессия сброшена. Следующее сообщение начнёт новый разговор.",
            )
            return

        if stripped == "/status":
            with _SESSIONS_LOCK:
                conv = sessions.get(key) or "(не создан)"
                active_model = models.get(key) or default_model
            _send_tg_message(
                token,
                chat_id,
                f"Backend: {backend}\nModel: {active_model}\nConversation: {conv}",
            )
            return

        with _SESSIONS_LOCK:
            conv_id = sessions.get(key)
            active_model = models.get(key) or default_model

        try:
            if backend == "agentapi":
                reply, new_conv_id = _run_agentapi(
                    token=token,
                    chat_id=chat_id,
                    user_text=stripped,
                    conv_id=conv_id,
                    sessions=sessions,
                    model=active_model,
                )
            elif backend == "agy":
                reply, new_conv_id = _run_agy_cli(
                    stripped,
                    conv_id,
                    model=active_model,
                )
            else:
                reply = "Не найден ни agentapi, ни agy в PATH."
                new_conv_id = conv_id
        except subprocess.TimeoutExpired:
            reply = "Превышен таймаут ожидания ответа от Antigravity."
            new_conv_id = conv_id
        except Exception as exc:
            reply = f"Ошибка вызова backend ({backend}): {exc}"
            new_conv_id = conv_id

        if new_conv_id and new_conv_id != conv_id:
            with _SESSIONS_LOCK:
                sessions[key] = new_conv_id
            _save_sessions(sessions)

        _send_tg_message(token, chat_id, reply)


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
            "session_file": _session_file_path(),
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
    _log(
        f"Starting long-polling loop (backend={backend}, "
        f"default_model={default_model}, allowed_users={len(allowed_ids)})."
    )
    sessions = _load_sessions()
    models = _load_models()
    offset = 0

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
                text = msg.get("text")
                chat = msg.get("chat") or {}
                chat_id = chat.get("id")
                if isinstance(text, str) and text.strip() and isinstance(chat_id, int):
                    t = threading.Thread(
                        target=_handle_message,
                        args=(token, backend, sessions, models, chat_id, text),
                        daemon=True,
                    )
                    t.start()
        except KeyboardInterrupt:
            _log("Stopping on keyboard interrupt.")
            return 0
        except urllib.error.HTTPError as exc:
            _log(f"Telegram HTTP error {exc.code}: {exc.reason}")
            time.sleep(5)
        except Exception as exc:
            _log(f"Polling error: {exc}")
            time.sleep(3)


if __name__ == "__main__":
    raise SystemExit(main())
