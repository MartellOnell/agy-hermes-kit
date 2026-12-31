#!/usr/bin/env python3
"""Pure-stdlib file-based IPC for external Antigravity Agent Loop control.

Enables Hermes-style mid-loop steering and real cancellation from external
controllers (e.g. `telegram_bridge.py`) into `PreInvocation` / `PostInvocation`
hooks with zero external dependencies and strict atomic writes:
  - `steer/<safe_conv_id>.json`    — queued mid-loop user steering messages
  - `cancel/<safe_conv_id>.json`   — pending `/stop` termination flag
  - `headless/<safe_conv_id>.json` — marks conversations driven headlessly (Telegram/cron)
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import re
import sys
import threading
import time
import uuid
from typing import Any, Optional

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import _fs_utils  # noqa: E402

DEFAULT_LOOP_CONTROL_DIR = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/loop_control"
)
MAX_STEER_QUEUE = 20
DEFAULT_CANCEL_MAX_AGE_S = 300.0
DEFAULT_HEADLESS_TTL_S = 86400.0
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
    prefix = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw)[:96].strip("._-") or "default"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}_{digest}"


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _steer_path(conv_id: str, control_dir: Optional[str] = None) -> str:
    return os.path.join(get_control_dir(control_dir), "steer", f"{_safe_id(conv_id)}.json")


def _cancel_path(conv_id: str, control_dir: Optional[str] = None) -> str:
    return os.path.join(get_control_dir(control_dir), "cancel", f"{_safe_id(conv_id)}.json")


def _headless_path(conv_id: str, control_dir: Optional[str] = None) -> str:
    return os.path.join(get_control_dir(control_dir), "headless", f"{_safe_id(conv_id)}.json")


def _atomic_write_json(path: str, payload: Any) -> None:
    _fs_utils.atomic_write_json(path, payload, mode=0o600)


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
    with _fs_utils.file_lock(path):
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
    with _fs_utils.file_lock(path):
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


def clear_steer(
    conv_id: str,
    control_dir: Optional[str] = None,
) -> None:
    path = _steer_path(conv_id, control_dir=control_dir)
    with _fs_utils.file_lock(path):
        try:
            if os.path.isfile(path):
                os.remove(path)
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
    with _fs_utils.file_lock(path):
        _atomic_write_json(path, payload)
    return payload


def consume_cancel(
    conv_id: str,
    max_age_s: float = DEFAULT_CANCEL_MAX_AGE_S,
    control_dir: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    path = _cancel_path(conv_id, control_dir=control_dir)
    with _fs_utils.file_lock(path):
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
                return {"reason": "Stopped via /stop (corrupt cancel marker)."}
            raw_epoch = data.get("epoch")
            if raw_epoch is None or isinstance(raw_epoch, bool) or raw_epoch == "":
                return {"reason": "Stopped via /stop (corrupt cancel marker)."}
            epoch = float(raw_epoch)
            if not math.isfinite(epoch):
                return {"reason": "Stopped via /stop (corrupt cancel marker)."}
            if epoch > 0.0 and (time.time() - epoch) <= float(max_age_s):
                return data
            return None
        except Exception:
            sys.stderr.write(f"[hermes-loop-control] Corrupt cancel marker for {conv_id!r}; treating as cancel.\n")
            return {"reason": "Stopped via /stop (corrupt cancel marker)."}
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
    with _fs_utils.file_lock(path):
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass


def mark_headless(
    conv_id: str,
    source: str = "telegram",
    ttl_s: float = DEFAULT_HEADLESS_TTL_S,
    control_dir: Optional[str] = None,
) -> dict[str, Any]:
    path = _headless_path(conv_id, control_dir=control_dir)
    payload: dict[str, Any] = {
        "source": str(source or "telegram").strip() or "telegram",
        "created_at": _now_iso(),
        "epoch": time.time(),
        "ttl_s": float(ttl_s),
    }
    with _fs_utils.file_lock(path):
        _atomic_write_json(path, payload)
    return payload


def is_headless(
    conv_id: str,
    control_dir: Optional[str] = None,
) -> bool:
    if os.environ.get("HERMES_HEADLESS_MODE", "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    path = _headless_path(conv_id, control_dir=control_dir)
    with _fs_utils.file_lock(path):
        if not os.path.isfile(path):
            return False
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                return True
            raw_epoch = data.get("epoch")
            if raw_epoch is None or isinstance(raw_epoch, bool):
                return True
            epoch = float(raw_epoch)
            raw_ttl = data.get("ttl_s")
            if isinstance(raw_ttl, bool):
                return True
            ttl_s = DEFAULT_HEADLESS_TTL_S if raw_ttl is None else float(raw_ttl)
            if not math.isfinite(epoch) or not math.isfinite(ttl_s):
                return True
            if epoch > 0.0 and (time.time() - epoch) <= ttl_s:
                return True
        except Exception:
            return True
        try:
            os.remove(path)
        except OSError:
            pass
    return False


def _review_path(conv_id: str, control_dir: Optional[str] = None) -> str:
    return os.path.join(get_control_dir(control_dir), "review", f"{_safe_id(conv_id)}.json")


def mark_background_review(
    conv_id: str,
    ttl_s: float = DEFAULT_HEADLESS_TTL_S,
    control_dir: Optional[str] = None,
) -> dict[str, Any]:
    path = _review_path(conv_id, control_dir=control_dir)
    payload: dict[str, Any] = {
        "created_at": _now_iso(),
        "epoch": time.time(),
        "ttl_s": float(ttl_s),
    }
    with _fs_utils.file_lock(path):
        _atomic_write_json(path, payload)
    return payload


def _check_non_headless_marker(path: str) -> bool:
    with _fs_utils.file_lock(path):
        if not os.path.isfile(path):
            return False
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                return False
            raw_epoch = data.get("epoch")
            if raw_epoch is None or isinstance(raw_epoch, bool):
                return False
            epoch = float(raw_epoch)
            raw_ttl = data.get("ttl_s")
            if isinstance(raw_ttl, bool):
                return False
            ttl_s = DEFAULT_HEADLESS_TTL_S if raw_ttl is None else float(raw_ttl)
            if not math.isfinite(epoch) or not math.isfinite(ttl_s):
                return False
            if epoch > 0.0 and (time.time() - epoch) <= ttl_s:
                return True
        except Exception:
            return False
        try:
            os.remove(path)
        except OSError:
            pass
    return False


def is_background_review(
    conv_id: str,
    control_dir: Optional[str] = None,
) -> bool:
    return _check_non_headless_marker(_review_path(conv_id, control_dir=control_dir))


def _no_review_path(conv_id: str, control_dir: Optional[str] = None) -> str:
    return os.path.join(get_control_dir(control_dir), "no_review", f"{_safe_id(conv_id)}.json")


def mark_no_review(
    conv_id: str,
    ttl_s: float = DEFAULT_HEADLESS_TTL_S,
    control_dir: Optional[str] = None,
) -> dict[str, Any]:
    path = _no_review_path(conv_id, control_dir=control_dir)
    payload: dict[str, Any] = {
        "created_at": _now_iso(),
        "epoch": time.time(),
        "ttl_s": float(ttl_s),
    }
    with _fs_utils.file_lock(path):
        _atomic_write_json(path, payload)
    return payload


def is_no_review(
    conv_id: str,
    control_dir: Optional[str] = None,
) -> bool:
    return _check_non_headless_marker(_no_review_path(conv_id, control_dir=control_dir))


def has_any_active_headless(control_dir: Optional[str] = None) -> bool:
    """Return True if any unexpired (or corrupt) headless marker exists."""
    if os.environ.get("HERMES_HEADLESS_MODE", "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    hl_dir = os.path.join(get_control_dir(control_dir), "headless")
    if not os.path.isdir(hl_dir):
        return False
    try:
        names = [n for n in os.listdir(hl_dir) if n.endswith(".json")]
    except OSError:
        return True
    now = time.time()
    for name in names:
        path = os.path.join(hl_dir, name)
        try:
            with _fs_utils.file_lock(path):
                if not os.path.isfile(path):
                    continue
                try:
                    with open(path, "r", encoding="utf-8") as fh:
                        data = json.load(fh)
                    if not isinstance(data, dict):
                        return True
                    raw_epoch = data.get("epoch")
                    if raw_epoch is None or isinstance(raw_epoch, bool):
                        return True
                    epoch = float(raw_epoch)
                    raw_ttl = data.get("ttl_s")
                    if isinstance(raw_ttl, bool):
                        return True
                    ttl_s = DEFAULT_HEADLESS_TTL_S if raw_ttl is None else float(raw_ttl)
                    if not math.isfinite(epoch) or not math.isfinite(ttl_s):
                        return True
                    if epoch > 0.0 and (now - epoch) <= ttl_s:
                        return True
                except Exception:
                    return True
                try:
                    os.remove(path)
                except OSError:
                    pass
        except OSError:
            return True
    return False


def clear_headless(
    conv_id: str,
    control_dir: Optional[str] = None,
) -> None:
    path = _headless_path(conv_id, control_dir=control_dir)
    with _fs_utils.file_lock(path):
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass
