#!/usr/bin/env python3
"""Pure-stdlib file-based IPC for external Antigravity Agent Loop control.

Enables Hermes-style mid-loop steering and real cancellation from external
controllers (e.g. `telegram_bridge.py`) into `PreInvocation` / `PostInvocation`
hooks with zero external dependencies and strict atomic writes:
  - `steer/<safe_conv_id>.json`  — queued mid-loop user steering messages
  - `cancel/<safe_conv_id>.json` — pending `/stop` termination flag
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import threading
import time
import uuid
from typing import Any, Optional

DEFAULT_LOOP_CONTROL_DIR = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/loop_control"
)
MAX_STEER_QUEUE = 20
DEFAULT_CANCEL_MAX_AGE_S = 300.0
_LOCK = threading.Lock()


def get_control_dir(control_dir: Optional[str] = None) -> str:
    if control_dir:
        return os.path.abspath(os.path.expanduser(control_dir))
    env_dir = os.environ.get("HERMES_LOOP_CONTROL_DIR", "").strip()
    if env_dir:
        return os.path.abspath(os.path.expanduser(env_dir))
    return os.path.abspath(DEFAULT_LOOP_CONTROL_DIR)


def _safe_id(conv_id: str) -> str:
    raw = str(conv_id or "default").strip() or "default"
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", raw)[:120] or "default"


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _steer_path(conv_id: str, control_dir: Optional[str] = None) -> str:
    return os.path.join(get_control_dir(control_dir), "steer", f"{_safe_id(conv_id)}.json")


def _cancel_path(conv_id: str, control_dir: Optional[str] = None) -> str:
    return os.path.join(get_control_dir(control_dir), "cancel", f"{_safe_id(conv_id)}.json")


def _atomic_write_json(path: str, payload: Any) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def enqueue_steer(
    conv_id: str,
    text: str,
    source: str = "telegram",
    control_dir: Optional[str] = None,
) -> dict[str, Any]:
    cleaned = str(text or "").strip()
    if not cleaned:
        raise ValueError("Steering message text must not be empty.")
    path = _steer_path(conv_id, control_dir=control_dir)
    entry: dict[str, Any] = {
        "id": uuid.uuid4().hex[:10],
        "text": cleaned,
        "source": str(source or "telegram"),
        "created_at": _now_iso(),
    }
    with _LOCK:
        items: list[dict[str, Any]] = []
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, list):
                    items = [x for x in data if isinstance(x, dict)]
            except Exception:
                items = []
        items.append(entry)
        if len(items) > MAX_STEER_QUEUE:
            items = items[-MAX_STEER_QUEUE:]
        _atomic_write_json(path, items)
    return entry


def pop_steer_messages(
    conv_id: str,
    control_dir: Optional[str] = None,
) -> list[dict[str, Any]]:
    path = _steer_path(conv_id, control_dir=control_dir)
    with _LOCK:
        if not os.path.isfile(path):
            return []
        claim = f"{path}.{os.getpid()}.{threading.get_ident()}.claim"
        try:
            os.replace(path, claim)
        except OSError:
            return []
        try:
            with open(claim, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, list):
                return [x for x in data if isinstance(x, dict) and str(x.get("text") or "").strip()]
            return []
        except Exception:
            return []
        finally:
            try:
                os.remove(claim)
            except OSError:
                pass


def request_cancel(
    conv_id: str,
    reason: str = "Stopped via /stop.",
    control_dir: Optional[str] = None,
) -> dict[str, Any]:
    path = _cancel_path(conv_id, control_dir=control_dir)
    payload: dict[str, Any] = {
        "reason": str(reason or "Stopped via /stop.").strip(),
        "created_at": _now_iso(),
        "epoch": time.time(),
    }
    with _LOCK:
        _atomic_write_json(path, payload)
    return payload


def consume_cancel(
    conv_id: str,
    max_age_s: float = DEFAULT_CANCEL_MAX_AGE_S,
    control_dir: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    path = _cancel_path(conv_id, control_dir=control_dir)
    with _LOCK:
        if not os.path.isfile(path):
            return None
        claim = f"{path}.{os.getpid()}.{threading.get_ident()}.claim"
        try:
            os.replace(path, claim)
        except OSError:
            return None
        try:
            with open(claim, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                return None
            epoch = float(data.get("epoch") or 0.0)
            if epoch > 0.0 and (time.time() - epoch) <= float(max_age_s):
                return data
            return None
        except Exception:
            return None
        finally:
            try:
                os.remove(claim)
            except OSError:
                pass


def clear_cancel(
    conv_id: str,
    control_dir: Optional[str] = None,
) -> None:
    path = _cancel_path(conv_id, control_dir=control_dir)
    with _LOCK:
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass
