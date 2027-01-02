#!/usr/bin/env python3
"""Shared pure-stdlib atomic file I/O, cross-process locking, and HMAC helpers.

Used across AGY Hermes Kit modules to enforce private permissions (0o700/0o600),
re-entrant per-thread + cross-process advisory locks (`fcntl.flock`), unique
fsync'd temp files for atomic writes, and authenticated precheck signatures.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import hmac
import json
import os
import secrets
import stat
import tempfile
import threading
import time
from typing import Any, Iterator, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

DEFAULT_PLUGIN_DATA_DIR = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit"
)
DEFAULT_PRECHECK_KEY_FILE = os.path.join(DEFAULT_PLUGIN_DATA_DIR, ".precheck_key")
DEFAULT_APP_BRAIN_DIR = os.path.expanduser("~/.gemini/antigravity/brain")
DEFAULT_CLI_BRAIN_DIR = os.path.expanduser("~/.gemini/antigravity-cli/brain")
DEFAULT_IDE_BRAIN_DIR = os.path.expanduser("~/.gemini/antigravity-ide/brain")
DEFAULT_BRAIN_DIRS: tuple[str, ...] = (
    DEFAULT_APP_BRAIN_DIR,
    DEFAULT_CLI_BRAIN_DIR,
    DEFAULT_IDE_BRAIN_DIR,
)

# Single canonical set of protected Hermes environment variables shared by
# safety_gate.py, exec_backends.py, and telegram_bridge.py.
PROTECTED_HERMES_ENV_NAMES = frozenset({
    "HERMES_DISABLE_SAFETY_GATE",
    "HERMES_EXEC_ALLOW_UNSAFE",
    "HERMES_EXEC_ALLOW_UNHARDENED",
    "HERMES_HEADLESS_SAFETY_POLICY",
    "HERMES_PRECHECK_SECRET",
    "HERMES_EXEC_ALLOW_SENSITIVE_UPLOAD",
    "HERMES_EXEC_ALLOW_SENSITIVE_DOWNLOAD",
    "HERMES_BACKENDS_FILE",
    "HERMES_LOOP_CONTROL_DIR",
    "HERMES_AUTO_ROUTE_BACKEND",
    "HERMES_HOOK_STATE_FILE",
    "HERMES_CRON_JOBS_FILE",
    "HERMES_REVIEW_QUEUE_FILE",
    "HERMES_SKILLS_DIR",
    "HERMES_SKILLS_META_FILE",
    "HERMES_MEMORY_DB",
    "HERMES_MEMORIES_DIR",
    "HERMES_DAEMON_HEARTBEAT_FILE",
    "HERMES_ALLOW_HEADLESS_SKILL_SCRIPTS",
    "HERMES_NO_REVIEW",
    "HERMES_DISABLE_NUDGES",
    "HERMES_STUCK_LOOP_THRESHOLD",
    "HERMES_SSH_CONTROL_DIR",
    "HERMES_EXEC_SESSION_TTL_S",
    "HERMES_EXEC_MAX_TRANSFER_BYTES",
    "HERMES_HEADLESS_MODE",
    "HERMES_BRAIN_DIR",
    "HERMES_BRAIN_DIRS",
    "HERMES_LOCAL_SAFETY_GATE",
    "HERMES_AG_CONFIG_FILE",
    "HERMES_AG_PROJECTS_DIR",
    "HERMES_AGY_CLI_SETTINGS_FILE",
    "HERMES_AG_SURFACE",
})

_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.RLock] = {}
_THREAD_LOCAL = threading.local()


def ensure_private_dir(path: str) -> str:
    """Create directory with 0o700 permissions, refusing symlinks and foreign owners."""
    target = os.path.abspath(os.path.expanduser(path))
    if os.path.islink(target):
        raise OSError(f"Refusing to use symlink as private directory: {target}")
    os.makedirs(target, mode=0o700, exist_ok=True)
    st = os.lstat(target)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise OSError(f"Refusing to use non-directory as private directory: {target}")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise OSError(f"Refusing to use directory not owned by current user: {target}")
    try:
        os.chmod(target, 0o700)
    except OSError:
        pass
    return target


def _get_thread_rlock(lock_path: str) -> threading.RLock:
    with _LOCKS_GUARD:
        lock = _PATH_LOCKS.get(lock_path)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[lock_path] = lock
        return lock


@contextlib.contextmanager
def file_lock(path: str, *, private_dir: bool = True) -> Iterator[None]:
    """Re-entrant (per-thread) + cross-process exclusive lock for `path`."""
    expanded = os.path.abspath(os.path.expanduser(path))
    parent_dir = os.path.dirname(expanded) or "."
    base_name = os.path.basename(expanded)
    real_parent = os.path.realpath(parent_dir)
    if os.path.islink(expanded):
        raise OSError(f"Refusing to lock symlink target: {expanded}")
    lock_path = os.path.join(real_parent, f"{base_name}.lock")
    if real_parent:
        if private_dir:
            ensure_private_dir(real_parent)
        else:
            os.makedirs(real_parent, exist_ok=True)

    rlock = _get_thread_rlock(lock_path)
    depths: dict[str, int] = getattr(_THREAD_LOCAL, "depths", None)
    if depths is None:
        depths = {}
        _THREAD_LOCAL.depths = depths

    with rlock:
        depth = depths.get(lock_path, 0)
        if depth > 0:
            depths[lock_path] = depth + 1
            try:
                yield
            finally:
                depths[lock_path] = depth
            return

        fd: int | None = None
        locked = False
        try:
            if fcntl is not None:
                open_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(lock_path, open_flags, 0o600)
                st = os.fstat(fd)
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    raise OSError(f"Refusing to lock non-regular file: {lock_path}")
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    pass
                fcntl.flock(fd, fcntl.LOCK_EX)
                locked = True
            depths[lock_path] = 1
            yield
        finally:
            depths[lock_path] = 0
            if fd is not None:
                if locked and fcntl is not None:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                try:
                    os.close(fd)
                except OSError:
                    pass


def read_regular_file_bounded(path: str, max_bytes: int) -> bytes:
    """Safely open a non-symlink regular file without blocking and read <= max_bytes."""
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, open_flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"Refused symlinked file: {path!r}") from exc
        raise
    try:
        st = os.fstat(fd)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Refused non-regular file: {path!r}")
        if st.st_size > max_bytes:
            raise ValueError(f"File exceeds max size limit ({max_bytes} bytes): {path!r}")
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"File exceeds max size limit ({max_bytes} bytes): {path!r}")
    return data


def atomic_write_text(
    path: str,
    text: str,
    mode: int | None = 0o600,
    *,
    private_dir: bool = True,
) -> None:
    """Atomically write UTF-8 text via unique fsync'd temp file with mode."""
    abs_path = os.path.abspath(os.path.expanduser(path))
    parent = os.path.dirname(abs_path)
    if parent:
        if private_dir:
            ensure_private_dir(parent)
        else:
            os.makedirs(parent, exist_ok=True)
    effective_mode = mode
    if effective_mode is None:
        try:
            effective_mode = os.stat(abs_path).st_mode & 0o777
        except OSError:
            effective_mode = 0o644
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=parent or ".",
            prefix=".tmp.",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            try:
                os.chmod(tmp_path, effective_mode)
            except OSError:
                pass
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, abs_path)
        tmp_path = ""
        try:
            os.chmod(abs_path, effective_mode)
        except OSError:
            pass
    finally:
        if tmp_path:
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def atomic_write_json(path: str, payload: Any, mode: int = 0o600) -> None:
    """Atomically serialize JSON payload with private file permissions."""
    rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    atomic_write_text(path, rendered, mode=mode)


def _get_precheck_key() -> bytes:
    env_secret = os.environ.get("HERMES_PRECHECK_SECRET", "").strip()
    if env_secret:
        return env_secret.encode("utf-8")
    key_path = os.path.abspath(os.path.expanduser(DEFAULT_PRECHECK_KEY_FILE))
    with file_lock(key_path):
        if os.path.isfile(key_path):
            with open(key_path, "r", encoding="utf-8") as fh:
                raw = fh.read().strip()
            if raw:
                if len(raw) == 64:
                    try:
                        return bytes.fromhex(raw)
                    except ValueError:
                        return raw.encode("utf-8")
                return raw.encode("utf-8")
        key_bytes = secrets.token_bytes(32)
        atomic_write_text(key_path, key_bytes.hex(), mode=0o600)
        return key_bytes


DEFAULT_PRECHECK_NONCES_FILE = os.path.join(DEFAULT_PLUGIN_DATA_DIR, ".precheck_nonces.json")


def _record_and_consume_nonce(nonce: str, ts: int, max_age_s: float) -> bool:
    """Return True if nonce has not been used yet; record it with pruning (fail closed)."""
    nonce_path = os.path.abspath(os.path.expanduser(DEFAULT_PRECHECK_NONCES_FILE))
    now = time.time()
    cutoff = now - max(float(max_age_s), 60.0) - 10.0
    with file_lock(nonce_path):
        seen: dict[str, float] = {}
        if os.path.isfile(nonce_path):
            try:
                if os.path.getsize(nonce_path) > 0:
                    with open(nonce_path, "r", encoding="utf-8") as fh:
                        raw = json.load(fh)
                    if not isinstance(raw, dict):
                        return False
                    for k, v in raw.items():
                        try:
                            fv = float(v)
                        except (TypeError, ValueError):
                            continue
                        if fv >= cutoff:
                            seen[str(k)] = fv
            except Exception:
                return False
        if nonce in seen:
            return False
        if len(seen) >= 4096:
            return False
        seen[nonce] = float(ts)
        atomic_write_json(nonce_path, seen, mode=0o600)
        return True


def precheck_hmac_sign(
    profile: str,
    session_id: str,
    b64_cmd: str,
    *,
    conv_id: str = "",
    workdir: str = "",
    state_file: str = "",
    timeout_s: int = 0,
    issued_at: int | None = None,
    nonce: str | None = None,
) -> str:
    """Return timestamped, nonce-bound HMAC-SHA256 signature (`<ts>.<nonce>.<hex>`)."""
    key = _get_precheck_key()
    ts = int(time.time()) if issued_at is None else int(issued_at)
    eff_nonce = secrets.token_hex(8) if nonce is None else str(nonce)
    msg = (
        f"{ts}\x00{eff_nonce}\x00{profile}\x00{session_id}\x00{conv_id}\x00{workdir}\x00"
        f"{state_file}\x00{int(timeout_s)}\x00{b64_cmd}"
    ).encode("utf-8")
    digest = hmac.new(key, msg, hashlib.sha256).hexdigest()
    return f"{ts}.{eff_nonce}.{digest}" if eff_nonce else f"{ts}.{digest}"


def precheck_hmac_verify(
    profile: str,
    session_id: str,
    b64_cmd: str,
    sig: str,
    *,
    conv_id: str = "",
    workdir: str = "",
    state_file: str = "",
    timeout_s: int = 0,
    max_age_s: float = 60.0,
    consume_nonce: bool = False,
) -> bool:
    """Verify timestamped HMAC-SHA256 signature (`<ts>.<nonce>.<hex>` or legacy `<ts>.<hex>`)."""
    if not sig or not isinstance(sig, str):
        return False
    raw = sig.strip()
    parts = raw.split(".")
    if len(parts) == 3:
        ts_str, nonce, hex_part = parts
        if not nonce or not nonce.isascii() or not all(c in "0123456789abcdefABCDEF" for c in nonce):
            return False
    elif len(parts) == 2 and not consume_nonce:
        ts_str, hex_part = parts
        nonce = ""
    else:
        return False
    if not ts_str.isascii() or not hex_part.isascii():
        return False
    try:
        ts = int(ts_str)
    except ValueError:
        return False
    age = time.time() - ts
    if age < -5.0 or age > float(max_age_s):
        return False
    expected = precheck_hmac_sign(
        profile,
        session_id,
        b64_cmd,
        conv_id=conv_id,
        workdir=workdir,
        state_file=state_file,
        timeout_s=timeout_s,
        issued_at=ts,
        nonce=nonce,
    )
    candidate = f"{ts}.{nonce}.{hex_part.lower()}" if nonce else f"{ts}.{hex_part.lower()}"
    if not hmac.compare_digest(expected.encode("utf-8"), candidate.encode("utf-8")):
        return False
    if consume_nonce:
        if not nonce:
            return False
        return _record_and_consume_nonce(nonce, ts, max_age_s)
    return True


def _dedupe_dirs(paths: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        expanded = os.path.expanduser(raw)
        key = os.path.abspath(expanded)
        if key in seen:
            continue
        seen.add(key)
        result.append(expanded)
    return result


def resolve_brain_dirs(
    brain_dir: Optional[str] = None,
    *,
    default_dirs: Optional[tuple[str, ...]] = None,
    default_single: Optional[str] = None,
    expected_default_single: Optional[str] = None,
) -> list[str]:
    """Resolve Antigravity brain directories preserving priority order."""
    if brain_dir and str(brain_dir).strip():
        return [os.path.expanduser(str(brain_dir))]
    env_dirs = os.environ.get("HERMES_BRAIN_DIRS", "").strip()
    if env_dirs:
        parts = [seg.strip() for seg in env_dirs.split(os.pathsep) if seg.strip()]
        if parts:
            return _dedupe_dirs(parts)
    env_dir = os.environ.get("HERMES_BRAIN_DIR", "").strip()
    if env_dir:
        return [os.path.expanduser(env_dir)]
    if (
        default_single is not None
        and expected_default_single is not None
        and default_single != expected_default_single
    ):
        return [os.path.expanduser(default_single)]
    base = default_dirs if default_dirs is not None else DEFAULT_BRAIN_DIRS
    return _dedupe_dirs(list(base))
