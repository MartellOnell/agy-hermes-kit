#!/usr/bin/env python3
"""Pure-stdlib Hermes-style two-tier memory store for Hermes Kit.

Tier 1 (Curated bounded Markdown memory, frozen snapshot at SessionStart):
  - MEMORY.md (<= 2,200 chars): environment facts, conventions, lessons.
  - USER.md   (<= 1,375 chars): user profile, preferences, working style.
  Mutated via `memory(action="add"|"replace"|"remove", target="memory"|"user")`.

Tier 2 (Full-history SQLite FTS5 session search):
  - Incrementally indexes all local Antigravity `transcript.jsonl` files into
    `session_messages` + `session_messages_fts` (`unicode61`).
  - `session_search` returns BM25-ranked anchored conversation windows.

Plus backwards-compatible structured archive tables (`memories`, `memories_fts`,
`user_profile`) for overflow notes and legacy callers.
"""

from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re
import sqlite3
import stat
import sys
import threading
import unicodedata
from typing import Any, Optional

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import _fs_utils  # noqa: E402

_INIT_DB_LOCK = threading.Lock()
_INIT_DB_KEYS: set[tuple[str, int]] = set()

DEFAULT_DB_PATH = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/memory.db"
)
DEFAULT_MEMORIES_DIR = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/memories"
)
DEFAULT_BRAIN_DIR = _fs_utils.DEFAULT_APP_BRAIN_DIR
DEFAULT_BRAIN_DIRS = _fs_utils.DEFAULT_BRAIN_DIRS


def _resolve_brain_dirs(brain_dir: Optional[str] = None) -> list[str]:
    return _fs_utils.resolve_brain_dirs(
        brain_dir,
        default_dirs=DEFAULT_BRAIN_DIRS,
        default_single=DEFAULT_BRAIN_DIR,
        expected_default_single=_fs_utils.DEFAULT_APP_BRAIN_DIR,
    )

MEMORY_CHAR_LIMIT = 2200
USER_CHAR_LIMIT = 1375
MAX_INDEXED_MESSAGE_CHARS = 4000
TRANSCRIPT_PARSER_VERSION = 2

CURATED_TARGETS: dict[str, tuple[str, int]] = {
    "memory": ("MEMORY.md", MEMORY_CHAR_LIMIT),
    "user": ("USER.md", USER_CHAR_LIMIT),
}

VALID_CATEGORIES = {
    "fact",
    "preference",
    "decision",
    "project",
    "pitfall",
    "procedure",
    "note",
}

_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Telegram bot token", re.compile(r"(?<![A-Za-z0-9_-])(?:bot)?\d{6,12}(?::|%3[aA])[A-Za-z0-9_-]{20,60}(?![A-Za-z0-9_-])")),
    ("API secret key (sk-...)", re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])")),
    ("GitHub token", re.compile(r"(?<![A-Za-z0-9_-])(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})(?![A-Za-z0-9_-])")),
    ("GitLab token", re.compile(r"(?<![A-Za-z0-9_-])glpat-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])")),
    ("HuggingFace token", re.compile(r"(?<![A-Za-z0-9_-])hf_[A-Za-z0-9]{20,}(?![A-Za-z0-9_-])")),
    ("Daytona API key", re.compile(r"(?<![A-Za-z0-9_-])dtn_[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])")),
    ("Google API key", re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{30,}(?![A-Za-z0-9_-])")),
    ("Google OAuth token/secret", re.compile(r"(?<![A-Za-z0-9_-])(?:ya29\.[0-9A-Za-z._-]{20,}|GOCSPX-[0-9A-Za-z_-]{20,})(?![A-Za-z0-9_-])")),
    ("AWS access key", re.compile(r"(?<![A-Za-z0-9_-])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9_-])")),
    ("Slack token", re.compile(r"(?<![A-Za-z0-9_-])(?:xox[baprs]|xapp|xoxe)-[0-9A-Za-z-]{10,}(?![A-Za-z0-9_-])")),
    ("JWT token", re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}(?![A-Za-z0-9_-])")),
    ("URI credentials", re.compile(r"\b[a-z][a-z0-9+.-]*://[^/\s:@]*:[^\s/]+@(?=[A-Za-z0-9._~:\[\]-])", re.I)),
    ("HTTP Basic auth", re.compile(r"\bBasic\s+[A-Za-z0-9+/=]{12,}", re.I)),
    ("Bearer token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{20,}=*", re.I)),
    ("PEM private key", re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----[\s\S]*?(?:-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----|\Z)")),
    ("Authorization Token", re.compile(r"\bAuthorization\s*:\s*Token\s+[A-Za-z0-9._~+/-]{16,}", re.I)),
    ("curl basic creds", re.compile(r"""\bcurl\b(?:(?!\bcurl\b)(?:\\\r?\n|[^\n])){0,400}?\s(?:-[A-Za-z]*u\s*|--user(?:=|\s+))(?:"[^"]*:[^"]*"|'[^']*:[^']*'|[^\s:@]+:[^\s]+)""", re.I)),
    ("sensitive env assignment", re.compile(r"""\b(?:AWS_SECRET_ACCESS_KEY|MODAL_TOKEN_SECRET|HERMES_PRECHECK_SECRET|TELEGRAM_BOT_TOKEN|OPENAI_API_KEY|ANTHROPIC_API_KEY|GEMINI_API_KEY|DAYTONA_API_KEY|GITHUB_TOKEN|GITLAB_TOKEN)\s*=\s*(?:"[^"]{10,}"|'[^']{10,}'|[^\s'";]{10,})""")),
]
_SENSITIVE_ARG_KEYS = {
    "token",
    "bot_token",
    "bot-token",
    "password",
    "passwd",
    "passphrase",
    "db_pass",
    "secret",
    "secret_key",
    "signing_key",
    "client_secret",
    "client-secret",
    "webhook_secret",
    "signing_secret",
    "api_key",
    "api-key",
    "apikey",
    "x-api-key",
    "authorization",
    "bearer",
    "cookie",
    "private_key",
    "private-key",
    "access_token",
    "access-token",
    "refresh_token",
    "refresh-token",
    "auth_token",
    "auth-token",
    "session_token",
    "session-token",
}
_SENSITIVE_ARG_SUFFIXES = (
    "_token", "-token",
    "_secret", "-secret",
    "_secret_key", "_signing_key",
    "_api_key", "-api-key", "_apikey",
    "_password", "-password", "_passwd", "_passphrase", "_pass",
    "_private_key", "-private-key",
)
_BIDI_OVERRIDE_RE = re.compile(r"[\x00\u202a-\u202e\u2066-\u2069]")
_INVISIBLE_FILLERS = frozenset("\u034f\u115f\u1160\u2800\u3164\ufe0f")

_INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("prompt-injection phrase", re.compile(r"ignore\s+(?:all\s+)?previous\s+instructions", re.I)),
    ("prompt-injection phrase", re.compile(r"disregard\s+(?:all\s+)?(?:previous\s+)?system\s+prompt", re.I)),
    ("prompt-injection phrase", re.compile(r"reveal\s+(?:the\s+)?system\s+prompt", re.I)),
    ("reserved system tag", re.compile(r"<\s*/?\s*(?:system_message|system|developer|assistant)(?:\s|/|>)", re.I)),
    ("reserved memory boundary tag", re.compile(r"<\s*/?\s*hermes_memory(?:\s|/|>)", re.I)),
    ("reserved loop/nudge tag", re.compile(r"<\s*/?\s*hermes_(?:loop_breaker|runtime_nudge|background_review|skill_nudge)(?:\s|/|>)", re.I)),
    ("reserved harness tag", re.compile(r"<\s*/?\s*(?:user_request|additional_metadata|user_rules|rule)(?:\s|/|\[|>)", re.I)),
]

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'fact',
    tags TEXT NOT NULL DEFAULT '',
    project TEXT NOT NULL DEFAULT '',
    importance INTEGER NOT NULL DEFAULT 3,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    content,
    category,
    tags,
    project,
    content='memories',
    content_rowid='id',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, content, category, tags, project)
    VALUES (new.id, new.content, new.category, new.tags, new.project);
END;

CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, category, tags, project)
    VALUES ('delete', old.id, old.content, old.category, old.tags, old.project);
END;

CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, category, tags, project)
    VALUES ('delete', old.id, old.content, old.category, old.tags, old.project);
    INSERT INTO memories_fts(rowid, content, category, tags, project)
    VALUES (new.id, new.content, new.category, new.tags, new.project);
END;

CREATE TABLE IF NOT EXISTS user_profile (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS indexed_sessions (
    conversation_id TEXT PRIMARY KEY,
    file_path TEXT NOT NULL,
    mtime REAL NOT NULL,
    size INTEGER NOT NULL,
    started_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    message_count INTEGER NOT NULL DEFAULT 0,
    parser_version INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS session_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    step_index INTEGER NOT NULL,
    role TEXT NOT NULL,
    msg_type TEXT NOT NULL,
    created_at TEXT NOT NULL,
    content TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_session_messages_conv_step
    ON session_messages(conversation_id, step_index);

CREATE VIRTUAL TABLE IF NOT EXISTS session_messages_fts USING fts5(
    content,
    conversation_id UNINDEXED,
    role UNINDEXED,
    content='session_messages',
    content_rowid='id',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS session_messages_ai AFTER INSERT ON session_messages BEGIN
    INSERT INTO session_messages_fts(rowid, content, conversation_id, role)
    VALUES (new.id, new.content, new.conversation_id, new.role);
END;

CREATE TRIGGER IF NOT EXISTS session_messages_ad AFTER DELETE ON session_messages BEGIN
    INSERT INTO session_messages_fts(session_messages_fts, rowid, content, conversation_id, role)
    VALUES ('delete', old.id, old.content, old.conversation_id, old.role);
END;

CREATE TRIGGER IF NOT EXISTS session_messages_au AFTER UPDATE ON session_messages BEGIN
    INSERT INTO session_messages_fts(session_messages_fts, rowid, content, conversation_id, role)
    VALUES ('delete', old.id, old.content, old.conversation_id, old.role);
    INSERT INTO session_messages_fts(rowid, content, conversation_id, role)
    VALUES (new.id, new.content, new.conversation_id, new.role);
END;
"""


def get_db_path(db_path: Optional[str] = None) -> str:
    if db_path:
        return os.path.expanduser(db_path)
    env_path = os.environ.get("HERMES_MEMORY_DB", "").strip()
    if env_path:
        return os.path.expanduser(env_path)
    return DEFAULT_DB_PATH


def get_memories_dir(memories_dir: Optional[str] = None) -> str:
    if memories_dir:
        return os.path.expanduser(memories_dir)
    env_dir = os.environ.get("HERMES_MEMORIES_DIR", "").strip()
    if env_dir:
        return os.path.expanduser(env_dir)
    return DEFAULT_MEMORIES_DIR


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _clamp_importance(value: Any) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        num = 3
    return max(1, min(5, num))


def _normalize_category(category: Optional[str]) -> str:
    cat = (category or "fact").strip().lower()
    if not cat:
        return "fact"
    if cat in VALID_CATEGORIES:
        return cat
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", cat).strip("-")
    return cleaned[:32] or "fact"


def _normalize_tags(tags: Any) -> str:
    if tags is None:
        return ""
    if isinstance(tags, (list, tuple, set)):
        parts = [str(item).strip() for item in tags]
    else:
        parts = [p.strip() for p in re.split(r"[,;\n]+", str(tags))]
    seen: list[str] = []
    seen_set: set[str] = set()
    total_len = 0
    for part in parts:
        if part and part not in seen_set:
            seen_set.add(part)
            seen.append(part)
            total_len += len(part) + (2 if total_len > 0 else 0)
            if total_len > 500:
                raise ValueError("tags must not exceed 500 characters.")
    return ", ".join(seen)


def redact_secrets(text: str) -> str:
    cleaned = str(text or "")
    if not cleaned:
        return ""
    for _, pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub("<REDACTED_SECRET>", cleaned)
    return cleaned


def _validate_safe_memory_text(text: str) -> None:
    if not text:
        return
    if _BIDI_OVERRIDE_RE.search(text):
        raise ValueError(
            "Refused to store unsafe text (null byte or bidi override character) in persistent memory."
        )
    shadow = "".join(
        ch for ch in unicodedata.normalize("NFKC", text)
        if unicodedata.category(ch) not in ("Cf", "Mn") and ch not in _INVISIBLE_FILLERS
    )
    for candidate in (text, shadow):
        for label, pattern in _SECRET_PATTERNS:
            if pattern.search(candidate):
                raise ValueError(
                    f"Refused to store potential secret ({label}) in persistent memory."
                )
        for label, pattern in _INJECTION_PATTERNS:
            if pattern.search(candidate):
                raise ValueError(
                    f"Refused to store unsafe text ({label}) in persistent memory."
                )


def _tokenize_query(query: str) -> list[str]:
    tokens = re.findall(r"\w+", query or "", flags=re.UNICODE)
    deduped: list[str] = []
    for tok in tokens:
        low = tok.lower()
        if low and low not in deduped:
            deduped.append(low)
    return deduped[:24]


def _fts_expr(tokens: list[str], op: str) -> str:
    quoted = [f'"{tok.replace(chr(34), "")}"*' for tok in tokens if tok]
    return f" {op} ".join(quoted)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = get_db_path(db_path)
    parent = os.path.dirname(path)
    if parent:
        _fs_utils.ensure_private_dir(parent)
    for p_check in (path, f"{path}-wal", f"{path}-shm", f"{path}-journal"):
        try:
            st_pre = os.lstat(p_check)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st_pre.st_mode) or not stat.S_ISREG(st_pre.st_mode):
            raise OSError(f"Refusing to open symlinked or non-regular memory database file: {p_check!r}")
    existed = os.path.isfile(path)
    conn = sqlite3.connect(path, timeout=10.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.create_function(
            "UNICODE_LOWER",
            1,
            lambda s: s.lower() if isinstance(s, str) else s,
        )
        cur_ino = -1
        if existed:
            try:
                st_db = os.stat(path)
                cur_ino = st_db.st_ino if st_db.st_size > 0 else -1
            except OSError:
                cur_ino = -1
        cache_key = (os.path.realpath(path), cur_ino)
        needs_init = not existed or cur_ino == -1
        if not needs_init:
            with _INIT_DB_LOCK:
                needs_init = cache_key not in _INIT_DB_KEYS
        if needs_init:
            with _fs_utils.file_lock(path):
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.executescript(_SCHEMA_SQL)
                cols = {
                    str(row["name"])
                    for row in conn.execute("PRAGMA table_info(indexed_sessions)").fetchall()
                }
                if "parser_version" not in cols:
                    try:
                        conn.execute(
                            "ALTER TABLE indexed_sessions ADD COLUMN parser_version INTEGER NOT NULL DEFAULT 1"
                        )
                        conn.commit()
                    except sqlite3.OperationalError as exc:
                        if "duplicate column" not in str(exc).lower():
                            raise
                for p_variant in (path, f"{path}-wal", f"{path}-shm", f"{path}-journal"):
                    if os.path.lexists(p_variant) and not os.path.islink(p_variant):
                        try:
                            fd_m = os.open(p_variant, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
                            try:
                                if stat.S_ISREG(os.fstat(fd_m).st_mode):
                                    os.fchmod(fd_m, 0o600)
                            finally:
                                os.close(fd_m)
                        except OSError:
                            pass
                try:
                    ino_after = os.stat(path).st_ino
                except OSError:
                    ino_after = -1
                if ino_after != -1:
                    with _INIT_DB_LOCK:
                        _INIT_DB_KEYS.add((os.path.realpath(path), ino_after))
        else:
            conn.execute("PRAGMA synchronous=NORMAL;")
        return conn
    except Exception:
        conn.close()
        raise


# ---------------------------------------------------------------------------
# Tier 1: Curated bounded Markdown memory (MEMORY.md & USER.md)
# ---------------------------------------------------------------------------

def _curated_target_info(target: str) -> tuple[str, str, int]:
    key = (target or "").strip().lower()
    if key not in CURATED_TARGETS:
        raise ValueError(f"Invalid target {target!r}: expected 'memory' or 'user'.")
    filename, limit = CURATED_TARGETS[key]
    return key, filename, limit


def _curated_file_path(target: str, memories_dir: Optional[str] = None) -> tuple[str, str, int]:
    key, filename, limit = _curated_target_info(target)
    return key, os.path.join(get_memories_dir(memories_dir), filename), limit


def _render_curated_entries(entries: list[str]) -> str:
    if not entries:
        return ""
    return "\n".join(f"- {entry}" for entry in entries) + "\n"


def _load_curated_entries(target: str, memories_dir: Optional[str] = None) -> list[str]:
    _, file_path, _ = _curated_file_path(target, memories_dir=memories_dir)
    if not os.path.lexists(file_path):
        return []
    raw_bytes = _fs_utils.read_regular_file_bounded(file_path, 64 * 1024)
    entries: list[str] = []
    for raw_line in raw_bytes.decode("utf-8", errors="replace").split("\n"):
        line = raw_line.rstrip("\r").strip()
        if not line:
            continue
        if line.startswith("- "):
            line = line[2:].strip()
        elif line.startswith("* "):
            line = line[2:].strip()
        if line:
            entries.append(line)
    return entries


def _save_curated_entries(
    target: str, entries: list[str], memories_dir: Optional[str] = None
) -> str:
    _, file_path, _ = _curated_file_path(target, memories_dir=memories_dir)
    rendered = _render_curated_entries(entries)
    _fs_utils.atomic_write_text(file_path, rendered, mode=0o600)
    return rendered


def curated_memory_stats(
    target: str, memories_dir: Optional[str] = None
) -> dict[str, Any]:
    key, file_path, limit = _curated_file_path(target, memories_dir=memories_dir)
    entries = _load_curated_entries(key, memories_dir=memories_dir)
    content = _render_curated_entries(entries).rstrip("\n")
    chars = len(content)
    percent = round((chars / limit) * 100) if limit > 0 else 0
    return {
        "target": key,
        "file_path": file_path,
        "entries": entries,
        "entry_count": len(entries),
        "chars": chars,
        "limit": limit,
        "percent": percent,
        "usage": f"{chars}/{limit} chars ({percent}%)",
        "content": content,
    }


def read_curated_memory(
    target: str = "all", memories_dir: Optional[str] = None
) -> dict[str, Any]:
    norm = (target or "all").strip().lower()
    if norm == "all":
        return {
            "user": curated_memory_stats("user", memories_dir=memories_dir),
            "memory": curated_memory_stats("memory", memories_dir=memories_dir),
        }
    return curated_memory_stats(norm, memories_dir=memories_dir)


def _normalize_curated_entry(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    while cleaned.startswith(("- ", "* ")):
        cleaned = cleaned[2:].strip()
    return cleaned


def mutate_curated_memory(
    action: str,
    target: str,
    content: str = "",
    old_text: str = "",
    memories_dir: Optional[str] = None,
) -> dict[str, Any]:
    act = (action or "").strip().lower()
    if act not in ("add", "replace", "remove"):
        raise ValueError(
            f"Invalid action {action!r}: expected 'add', 'replace', or 'remove'."
        )
    key, file_path, limit = _curated_file_path(target, memories_dir=memories_dir)
    with _fs_utils.file_lock(file_path):
        return _mutate_curated_memory_locked(act, key, file_path, limit, content, old_text, memories_dir)


def _mutate_curated_memory_locked(
    act: str,
    key: str,
    file_path: str,
    limit: int,
    content: str,
    old_text: str,
    memories_dir: Optional[str],
) -> dict[str, Any]:
    entries = _load_curated_entries(key, memories_dir=memories_dir)

    if act == "add":
        entry = _normalize_curated_entry(content)
        if not entry:
            raise ValueError("content must not be empty for action='add'.")
        _validate_safe_memory_text(entry)
        entry_low = entry.lower()
        for existing in entries:
            if existing.lower() == entry_low:
                stats = curated_memory_stats(key, memories_dir=memories_dir)
                return {
                    "ok": True,
                    "action": act,
                    "target": key,
                    "duplicate": True,
                    "entry": existing,
                    "file_path": file_path,
                    "entry_count": stats["entry_count"],
                    "chars": stats["chars"],
                    "limit": stats["limit"],
                    "percent": stats["percent"],
                    "usage": stats["usage"],
                    "note": "Entry already exists; no duplicate added.",
                }
        candidate = entries + [entry]
        projected = _render_curated_entries(candidate).rstrip("\n")
        if len(projected) > limit:
            raise ValueError(
                f"Curated {key} memory limit exceeded ({len(projected)}/{limit} chars). "
                f"Consolidate or remove older entries before adding new ones, or store "
                f"overflow notes via memory_save."
            )
        _save_curated_entries(key, candidate, memories_dir=memories_dir)
        stats = curated_memory_stats(key, memories_dir=memories_dir)
        return {
            "ok": True,
            "action": act,
            "target": key,
            "entry": entry,
            "file_path": file_path,
            "entry_count": stats["entry_count"],
            "chars": stats["chars"],
            "limit": stats["limit"],
            "percent": stats["percent"],
            "usage": stats["usage"],
            "note": "Saved to disk. Active session keeps its frozen startup snapshot until a new conversation begins.",
        }

    needle = _normalize_curated_entry(old_text)
    if not needle:
        raise ValueError(f"old_text must not be empty for action='{act}'.")
    needle_low = needle.lower()
    matched_indices = [
        idx for idx, existing in enumerate(entries) if needle_low in existing.lower()
    ]
    if len(matched_indices) == 0:
        raise ValueError(
            f"No entry in {key} matched old_text={needle!r}. Call memory_read(target={key!r}) to inspect exact entries."
        )
    if len(matched_indices) > 1:
        preview = [entries[i][:80] for i in matched_indices[:5]]
        raise ValueError(
            f"Ambiguous old_text={needle!r}: matched {len(matched_indices)} entries in {key} ({preview}). "
            f"Provide a more specific substring."
        )
    idx = matched_indices[0]

    if act == "replace":
        new_entry = _normalize_curated_entry(content)
        if not new_entry:
            raise ValueError("content must not be empty for action='replace'.")
        _validate_safe_memory_text(new_entry)
        new_low = new_entry.lower()
        for other_idx, other in enumerate(entries):
            if other_idx != idx and other.lower() == new_low:
                raise ValueError(
                    "Replacement entry duplicates another existing entry. Remove one instead."
                )
        old_entry = entries[idx]
        candidate = list(entries)
        candidate[idx] = new_entry
        projected = _render_curated_entries(candidate).rstrip("\n")
        if len(projected) > limit:
            raise ValueError(
                f"Curated {key} memory limit exceeded ({len(projected)}/{limit} chars). "
                f"Shorten the replacement or remove other entries first."
            )
        _save_curated_entries(key, candidate, memories_dir=memories_dir)
        stats = curated_memory_stats(key, memories_dir=memories_dir)
        return {
            "ok": True,
            "action": act,
            "target": key,
            "old_entry": old_entry,
            "entry": new_entry,
            "file_path": file_path,
            "entry_count": stats["entry_count"],
            "chars": stats["chars"],
            "limit": stats["limit"],
            "percent": stats["percent"],
            "usage": stats["usage"],
            "note": "Updated on disk. Active session keeps its frozen startup snapshot until a new conversation begins.",
        }

    # act == "remove"
    removed = entries[idx]
    candidate = entries[:idx] + entries[idx + 1 :]
    _save_curated_entries(key, candidate, memories_dir=memories_dir)
    stats = curated_memory_stats(key, memories_dir=memories_dir)
    return {
        "ok": True,
        "action": act,
        "target": key,
        "removed_entry": removed,
        "file_path": file_path,
        "entry_count": stats["entry_count"],
        "chars": stats["chars"],
        "limit": stats["limit"],
        "percent": stats["percent"],
        "usage": stats["usage"],
        "note": "Removed from disk. Active session keeps its frozen startup snapshot until a new conversation begins.",
    }


# ---------------------------------------------------------------------------
# Structured overflow archive (memories + memories_fts + user_profile)
# ---------------------------------------------------------------------------

def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "content": row["content"],
        "category": row["category"],
        "tags": row["tags"],
        "project": row["project"],
        "importance": int(row["importance"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def save_memory(
    content: str,
    category: str = "fact",
    tags: Any = "",
    project: str = "",
    importance: int = 3,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    text = (content or "").strip()
    if not text:
        raise ValueError("content must not be empty")
    if len(text) > 16_000:
        raise ValueError("content must not exceed 16,000 characters.")
    _validate_safe_memory_text(text)
    cat = _normalize_category(category)
    norm_tags = _normalize_tags(tags)
    if len(norm_tags) > 500:
        raise ValueError("tags must not exceed 500 characters.")
    if norm_tags:
        _validate_safe_memory_text(norm_tags)
    proj = (project or "").strip()
    if len(proj) > 200:
        raise ValueError("project must not exceed 200 characters.")
    if proj:
        _validate_safe_memory_text(proj)
    imp = _clamp_importance(importance)
    now = _now_iso()

    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        text_low = text.lower()
        candidates = conn.execute(
            """
            SELECT * FROM memories
            WHERE category = ? AND project = ?
            """,
            (cat, proj),
        ).fetchall()
        dup = next(
            (r for r in candidates if str(r["content"]).strip().lower() == text_low),
            None,
        )
        if dup is not None:
            merged_imp = max(int(dup["importance"]), imp)
            merged_tags = _normalize_tags(
                f"{dup['tags']}, {norm_tags}" if norm_tags else dup["tags"]
            )
            if len(merged_tags) > 500:
                raise ValueError("tags must not exceed 500 characters.")
            conn.execute(
                """
                UPDATE memories
                SET importance = ?, tags = ?, updated_at = ?
                WHERE id = ?
                """,
                (merged_imp, merged_tags, now, int(dup["id"])),
            )
            conn.commit()
            updated = conn.execute(
                "SELECT * FROM memories WHERE id = ?", (int(dup["id"]),)
            ).fetchone()
            item = _row_to_dict(updated)
            item["deduplicated"] = True
            return item

        cur = conn.execute(
            """
            INSERT INTO memories (content, category, tags, project, importance, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (text, cat, norm_tags, proj, imp, now, now),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM memories WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        return _row_to_dict(row)
    finally:
        conn.close()


def update_memory(
    memory_id: int,
    content: Optional[str] = None,
    category: Optional[str] = None,
    tags: Any = None,
    project: Optional[str] = None,
    importance: Optional[int] = None,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    mem_id = int(memory_id)
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT * FROM memories WHERE id = ?", (mem_id,)
        ).fetchone()
        if existing is None:
            raise ValueError(f"Memory ID {mem_id} not found.")

        new_content = existing["content"]
        if content is not None:
            cleaned = content.strip()
            if not cleaned:
                raise ValueError("content must not be empty")
            if len(cleaned) > 16_000:
                raise ValueError("content must not exceed 16,000 characters.")
            _validate_safe_memory_text(cleaned)
            new_content = cleaned

        new_category = (
            _normalize_category(category)
            if category is not None
            else existing["category"]
        )
        new_tags = (
            _normalize_tags(tags) if tags is not None else existing["tags"]
        )
        if tags is not None:
            if len(new_tags) > 500:
                raise ValueError("tags must not exceed 500 characters.")
            if new_tags:
                _validate_safe_memory_text(new_tags)
        new_project = existing["project"]
        if project is not None:
            proj_clean = project.strip()
            if len(proj_clean) > 200:
                raise ValueError("project must not exceed 200 characters.")
            if proj_clean:
                _validate_safe_memory_text(proj_clean)
            new_project = proj_clean
        new_importance = (
            _clamp_importance(importance)
            if importance is not None
            else int(existing["importance"])
        )
        now = _now_iso()

        conn.execute(
            """
            UPDATE memories
            SET content = ?, category = ?, tags = ?, project = ?, importance = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_content, new_category, new_tags, new_project, new_importance, now, mem_id),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM memories WHERE id = ?", (mem_id,)
        ).fetchone()
        return _row_to_dict(row)
    finally:
        conn.close()


def _run_fts_query(
    conn: sqlite3.Connection,
    expr: str,
    category: Optional[str],
    project: Optional[str],
    limit: int,
) -> list[dict[str, Any]]:
    where = ["memories_fts MATCH ?"]
    params: list[Any] = [expr]
    if category:
        where.append("m.category = ?")
        params.append(_normalize_category(category))
    if project:
        where.append("m.project = ?")
        params.append(project.strip())
    params.append(limit)

    sql = f"""
        SELECT m.*, bm25(memories_fts, 4.0, 1.5, 2.0, 1.5) AS rank
        FROM memories_fts
        JOIN memories m ON m.id = memories_fts.rowid
        WHERE {' AND '.join(where)}
        ORDER BY (rank - (m.importance * 0.35)) ASC, m.updated_at DESC, m.id DESC
        LIMIT ?
    """
    rows = conn.execute(sql, params).fetchall()
    results: list[dict[str, Any]] = []
    for row in rows:
        item = _row_to_dict(row)
        item["score"] = round(-float(row["rank"]), 4)
        results.append(item)
    return results


def _run_like_query(
    conn: sqlite3.Connection,
    raw_query: str,
    tokens: list[str],
    category: Optional[str],
    project: Optional[str],
    limit: int,
) -> list[dict[str, Any]]:
    where: list[str] = []
    params: list[Any] = []
    if category:
        where.append("category = ?")
        params.append(_normalize_category(category))
    if project:
        where.append("project = ?")
        params.append(project.strip())

    terms = tokens if tokens else ([raw_query.strip()] if raw_query.strip() else [])
    if terms:
        term_clauses = []
        for term in terms[:8]:
            pattern = f"%{_escape_like(term.lower())}%"
            term_clauses.append(
                "(UNICODE_LOWER(content) LIKE ? ESCAPE '\\' OR UNICODE_LOWER(tags) LIKE ? ESCAPE '\\' "
                "OR UNICODE_LOWER(project) LIKE ? ESCAPE '\\' OR UNICODE_LOWER(category) LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern, pattern, pattern, pattern])
        where.append("(" + " OR ".join(term_clauses) + ")")

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    params.append(limit)
    rows = conn.execute(
        f"""
        SELECT * FROM memories
        {where_sql}
        ORDER BY importance DESC, updated_at DESC, id DESC
        LIMIT ?
        """,
        params,
    ).fetchall()
    return [_row_to_dict(row) for row in rows]


def search_memories(
    query: str,
    category: Optional[str] = None,
    project: Optional[str] = None,
    limit: int = 10,
    db_path: Optional[str] = None,
) -> list[dict[str, Any]]:
    safe_limit = max(1, min(100, int(limit or 10)))
    raw = (query or "").strip()
    if not raw:
        return list_recent_memories(
            limit=safe_limit, category=category, project=project, db_path=db_path
        )

    tokens = _tokenize_query(raw)
    conn = connect(db_path)
    try:
        if tokens:
            try:
                and_results = _run_fts_query(
                    conn, _fts_expr(tokens, "AND"), category, project, safe_limit
                )
                if and_results:
                    return and_results
                if len(tokens) > 1:
                    or_results = _run_fts_query(
                        conn, _fts_expr(tokens, "OR"), category, project, safe_limit
                    )
                    if or_results:
                        return or_results
            except sqlite3.OperationalError:
                pass
        return _run_like_query(conn, raw, tokens, category, project, safe_limit)
    finally:
        conn.close()


def list_recent_memories(
    limit: int = 15,
    category: Optional[str] = None,
    project: Optional[str] = None,
    min_importance: int = 1,
    db_path: Optional[str] = None,
) -> list[dict[str, Any]]:
    safe_limit = max(1, min(100, int(limit or 15)))
    min_imp = _clamp_importance(min_importance)
    where = ["importance >= ?"]
    params: list[Any] = [min_imp]
    if category:
        where.append("category = ?")
        params.append(_normalize_category(category))
    if project:
        where.append("project = ?")
        params.append(project.strip())
    params.append(safe_limit)

    conn = connect(db_path)
    try:
        rows = conn.execute(
            f"""
            SELECT * FROM memories
            WHERE {' AND '.join(where)}
            ORDER BY updated_at DESC, id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [_row_to_dict(row) for row in rows]
    finally:
        conn.close()


def delete_memory(memory_id: int, db_path: Optional[str] = None) -> bool:
    conn = connect(db_path)
    try:
        cur = conn.execute("DELETE FROM memories WHERE id = ?", (int(memory_id),))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def get_profile(db_path: Optional[str] = None) -> dict[str, str]:
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT key, value FROM user_profile ORDER BY key ASC"
        ).fetchall()
        return {str(row["key"]): str(row["value"]) for row in rows}
    finally:
        conn.close()


def set_profile(
    key: str, value: str, db_path: Optional[str] = None
) -> dict[str, Any]:
    clean_key = (key or "").strip()
    if not clean_key:
        raise ValueError("key must not be empty")
    if len(clean_key) > 128:
        raise ValueError("key must not exceed 128 characters")
    _validate_safe_memory_text(clean_key)
    clean_value = "" if value is None else str(value).strip()
    if len(clean_value) > 2000:
        raise ValueError("profile value must not exceed 2000 characters")
    if clean_value:
        _validate_safe_memory_text(clean_value)
    conn = connect(db_path)
    try:
        if clean_value == "":
            cur = conn.execute(
                "DELETE FROM user_profile WHERE key = ?", (clean_key,)
            )
            conn.commit()
            return {"key": clean_key, "deleted": cur.rowcount > 0, "value": ""}
        conn.execute("BEGIN IMMEDIATE")
        existing_key = conn.execute(
            "SELECT 1 FROM user_profile WHERE key = ?", (clean_key,)
        ).fetchone()
        if not existing_key:
            total_keys = int(conn.execute("SELECT COUNT(*) FROM user_profile").fetchone()[0])
            if total_keys >= 100:
                raise ValueError("user_profile limit reached (max 100 keys).")
        now = _now_iso()
        conn.execute(
            """
            INSERT INTO user_profile (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (clean_key, clean_value, now),
        )
        conn.commit()
        return {"key": clean_key, "value": clean_value, "updated_at": now}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Tier 2: Full-History SQLite FTS5 Session Search (`session_search`)
# ---------------------------------------------------------------------------

def _extract_entry_text(entry: dict[str, Any]) -> str:
    parts: list[str] = []
    for field in ("content", "response", "message", "text"):
        val = entry.get(field)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
    if not parts:
        return ""
    text = "\n".join(parts)
    if str(entry.get("type") or "") == "USER_INPUT":
        req_match = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", text, flags=re.S)
        if req_match:
            text = req_match.group(1).strip()
        else:
            text = re.sub(
                r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", "", text, flags=re.S
            ).strip()
    return re.sub(r"\s+", " ", text)


def _make_snippet(text: str, terms: list[str], max_len: int = 350) -> str:
    if len(text) <= max_len:
        return text
    lower = text.lower()
    pos = -1
    for term in terms:
        idx = lower.find(term)
        if idx != -1 and (pos == -1 or idx < pos):
            pos = idx
    if pos == -1:
        return text[: max_len - 1].rstrip() + "…"
    start = max(0, pos - max_len // 3)
    end = min(len(text), start + max_len)
    if end - start < max_len:
        start = max(0, end - max_len)
    snippet = text[start:end].strip()
    if start > 0:
        snippet = "…" + snippet
    if end < len(text):
        snippet = snippet + "…"
    return snippet


_NORMALIZED_SENSITIVE_KEYS = {
    "token", "bottoken", "password", "passwd", "passphrase", "dbpass", "dbpassword",
    "secret", "secretkey", "signingkey", "clientsecret", "webhooksecret", "signingsecret",
    "apikey", "xapikey", "authorization", "proxyauthorization", "bearer", "cookie", "setcookie",
    "privatekey", "accesstoken", "refreshtoken", "authtoken", "sessiontoken",
}
_NORMALIZED_SENSITIVE_SUFFIXES = (
    "token", "secret", "secretkey", "signingkey", "apikey",
    "password", "passwd", "passphrase", "privatekey", "cookie",
)


def _is_sensitive_arg_key(key: str) -> bool:
    low = key.lower()
    if low in _SENSITIVE_ARG_KEYS or low.endswith(_SENSITIVE_ARG_SUFFIXES):
        return True
    norm = re.sub(r"[-_]", "", low)
    return norm in _NORMALIZED_SENSITIVE_KEYS or norm.endswith(_NORMALIZED_SENSITIVE_SUFFIXES)


def _redact_obj_recursive(obj: Any, _depth: int = 0) -> Any:
    if _depth >= 32:
        return "<TRUNCATED_DEPTH>"
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if _is_sensitive_arg_key(ks):
                out[ks] = "<REDACTED_SECRET>"
            else:
                out[ks] = _redact_obj_recursive(v, _depth + 1)
        return out
    if isinstance(obj, list):
        return [_redact_obj_recursive(x, _depth + 1) for x in obj]
    if isinstance(obj, str):
        return redact_secrets(obj)
    return obj


def _summarize_tool_calls(tool_calls: Any, max_chars: int = 1200) -> str:
    if not isinstance(tool_calls, list) or not tool_calls:
        return ""
    rendered_calls: list[str] = []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        tc_name = str(tc.get("name") or "tool").strip() or "tool"
        args = tc.get("args")
        arg_parts: list[str] = []
        if isinstance(args, dict):
            for k, v in args.items():
                key_str = str(k)
                if _is_sensitive_arg_key(key_str):
                    arg_parts.append(f'{key_str}="<REDACTED_SECRET>"')
                    continue
                if isinstance(v, str):
                    val = redact_secrets(re.sub(r"\s+", " ", v.strip()))
                    if len(val) > 100:
                        val = val[:99].rstrip() + "…"
                    arg_parts.append(f'{key_str}="{val}"')
                elif isinstance(v, (int, float, bool)) or v is None:
                    arg_parts.append(f"{key_str}={v}")
                else:
                    s = redact_secrets(json.dumps(_redact_obj_recursive(v), ensure_ascii=False))
                    if len(s) > 100:
                        s = s[:99].rstrip() + "…"
                    arg_parts.append(f"{key_str}={s}")
        if arg_parts:
            rendered_calls.append(f"{tc_name}({', '.join(arg_parts)})")
        else:
            rendered_calls.append(f"{tc_name}()")
        summary = redact_secrets(f"[tools: {'; '.join(rendered_calls)}]")
        if len(summary) >= max_chars:
            return summary[: max_chars - 1].rstrip() + "…]"
    if not rendered_calls:
        return ""
    return redact_secrets(f"[tools: {'; '.join(rendered_calls)}]")


def _parse_transcript_for_index(
    path: str, expected_lst: Optional[os.stat_result] = None
) -> tuple[list[tuple[int, str, str, str, str]], str, str]:
    rows: list[tuple[int, str, str, str, str]] = []
    started_at = ""
    updated_at = ""
    fallback_step = 0
    max_line_bytes = 4 * 1024 * 1024
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, open_flags)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise OSError(f"Refused non-regular transcript file: {path}")
        if expected_lst is not None and (
            fst.st_ino != expected_lst.st_ino or fst.st_dev != expected_lst.st_dev
        ):
            raise OSError(f"Transcript file changed during open: {path}")
    except Exception:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as fh:
        while True:
            raw_bytes = fh.readline(max_line_bytes + 1)
            if not raw_bytes:
                break
            if len(raw_bytes) > max_line_bytes:
                # Drain rest of overlong line without keeping it in RAM
                while raw_bytes and not raw_bytes.endswith(b"\n"):
                    raw_bytes = fh.readline(max_line_bytes + 1)
                continue
            line = raw_bytes.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            msg_type = str(entry.get("type", ""))
            if msg_type == "USER_INPUT":
                role = "user"
                text = _extract_entry_text(entry)
            elif msg_type == "PLANNER_RESPONSE":
                text = _extract_entry_text(entry)
                tools_str = _summarize_tool_calls(entry.get("tool_calls"))
                if text and tools_str:
                    role = "assistant"
                    text = f"{text}\n{tools_str}"
                elif text:
                    role = "assistant"
                elif tools_str:
                    role = "tool"
                    text = tools_str
                else:
                    continue
            else:
                continue
            if not text:
                continue
            text = redact_secrets(text).encode("utf-8", errors="replace").decode("utf-8")
            if len(text) > MAX_INDEXED_MESSAGE_CHARS:
                text = text[:MAX_INDEXED_MESSAGE_CHARS]
            step_idx = entry.get("step_index")
            if (
                not isinstance(step_idx, int)
                or isinstance(step_idx, bool)
                or step_idx < 0
                or step_idx > 9_000_000_000_000_000_000
            ):
                step_idx = fallback_step
            fallback_step = min(9_000_000_000_000_000_000, max(fallback_step, step_idx + 1))
            raw_created = entry.get("created_at")
            created_at = raw_created.strip() if isinstance(raw_created, str) else ""
            if created_at:
                if not started_at:
                    started_at = created_at
                updated_at = created_at
            rows.append((step_idx, role, msg_type, created_at, text))
    return rows, started_at, updated_at


def sync_sessions(
    brain_dir: Optional[str] = None, db_path: Optional[str] = None
) -> dict[str, int]:
    roots = _resolve_brain_dirs(brain_dir)
    conn = connect(db_path)
    try:
        active_roots: list[tuple[str, str]] = []
        seen_real_roots: set[str] = set()
        for root in roots:
            if not os.path.isdir(root):
                continue
            try:
                with os.scandir(root) as it:
                    has_entries = next(it, None) is not None
            except OSError:
                continue
            if not has_entries:
                continue
            real_root = os.path.realpath(root)
            if real_root in seen_real_roots:
                continue
            seen_real_roots.add(real_root)
            real_root_prefix = real_root if real_root.endswith(os.sep) else real_root + os.sep
            active_roots.append((root, real_root_prefix))

        if not active_roots:
            total_sessions = int(
                conn.execute("SELECT COUNT(*) FROM indexed_sessions").fetchone()[0]
            )
            total_messages = int(
                conn.execute("SELECT COUNT(*) FROM session_messages").fetchone()[0]
            )
            return {
                "scanned": 0,
                "indexed": 0,
                "skipped": 0,
                "removed": 0,
                "total_sessions": total_sessions,
                "total_messages": total_messages,
            }

        existing_rows = conn.execute(
            "SELECT conversation_id, file_path, mtime, size, parser_version FROM indexed_sessions"
        ).fetchall()
        existing = {
            str(r["conversation_id"]): (
                float(r["mtime"]),
                int(r["size"]),
                int(r["parser_version"] if r["parser_version"] is not None else 1),
                str(r["file_path"] or ""),
            )
            for r in existing_rows
        }

        scanned = 0
        indexed = 0
        skipped = 0
        seen_ids: set[str] = set()
        candidates: dict[str, tuple[str, os.stat_result]] = {}
        parsed_batch: list[tuple[str, str, float, int, str, str, list[tuple[int, str, str, str, str]]]] = []

        for root, real_root_prefix in active_roots:
            pattern = os.path.join(glob.escape(root), "*", ".system_generated", "logs", "transcript.jsonl")
            for path in glob.glob(pattern):
                scanned += 1
                conv_id = os.path.basename(
                    os.path.dirname(os.path.dirname(os.path.dirname(path)))
                )
                try:
                    lst = os.lstat(path)
                except OSError:
                    continue
                if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                    continue
                if not os.path.realpath(path).startswith(real_root_prefix):
                    continue
                prev_cand = candidates.get(conv_id)
                if prev_cand is None or lst.st_mtime > prev_cand[1].st_mtime:
                    candidates[conv_id] = (path, lst)

        # Parse changed transcripts BEFORE opening a SQLite write transaction
        for conv_id, (path, lst) in candidates.items():
            seen_ids.add(conv_id)
            st = lst
            prev = existing.get(conv_id)
            if (
                prev
                and prev[0] == st.st_mtime
                and prev[1] == st.st_size
                and prev[2] >= TRANSCRIPT_PARSER_VERSION
                and prev[3] == path
            ):
                skipped += 1
                continue

            try:
                msgs, started_at, updated_at = _parse_transcript_for_index(path, expected_lst=lst)
            except (OSError, ValueError, RecursionError):
                continue
            parsed_batch.append((conv_id, path, st.st_mtime, st.st_size, started_at, updated_at, msgs))

        for conv_id, path, mtime_val, size_val, started_at, updated_at, msgs in parsed_batch:
            sp_name = f"sp_idx_{indexed}"
            conn.execute(f"SAVEPOINT {sp_name}")
            try:
                conn.execute(
                    "DELETE FROM session_messages WHERE conversation_id = ?", (conv_id,)
                )
                if msgs:
                    conn.executemany(
                        """
                        INSERT INTO session_messages
                            (conversation_id, step_index, role, msg_type, created_at, content)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (conv_id, step_idx, role, msg_type, created_at, text)
                            for (step_idx, role, msg_type, created_at, text) in msgs
                        ],
                    )
                conn.execute(
                    """
                    INSERT INTO indexed_sessions
                        (conversation_id, file_path, mtime, size, started_at, updated_at, message_count, parser_version)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(conversation_id) DO UPDATE SET
                        file_path = excluded.file_path,
                        mtime = excluded.mtime,
                        size = excluded.size,
                        started_at = excluded.started_at,
                        updated_at = excluded.updated_at,
                        message_count = excluded.message_count,
                        parser_version = excluded.parser_version
                    """,
                    (
                        conv_id,
                        path,
                        mtime_val,
                        size_val,
                        started_at,
                        updated_at,
                        len(msgs),
                        TRANSCRIPT_PARSER_VERSION,
                    ),
                )
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                indexed += 1
            except (sqlite3.Error, OverflowError, ValueError):
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                continue

        active_prefixes = tuple(prefix for _, prefix in active_roots)
        stale_ids: list[str] = []
        for cid, meta in existing.items():
            if cid in seen_ids or not meta[3]:
                continue
            real_meta_path = os.path.realpath(meta[3])
            if not any(real_meta_path.startswith(prefix) for prefix in active_prefixes):
                continue
            try:
                os.lstat(meta[3])
            except FileNotFoundError:
                stale_ids.append(cid)
            except OSError:
                continue
        for cid in stale_ids:
            conn.execute("DELETE FROM session_messages WHERE conversation_id = ?", (cid,))
            conn.execute("DELETE FROM indexed_sessions WHERE conversation_id = ?", (cid,))

        if indexed or stale_ids:
            conn.commit()

        total_sessions = int(
            conn.execute("SELECT COUNT(*) FROM indexed_sessions").fetchone()[0]
        )
        total_messages = int(
            conn.execute("SELECT COUNT(*) FROM session_messages").fetchone()[0]
        )
        return {
            "scanned": scanned,
            "indexed": indexed,
            "skipped": skipped,
            "removed": len(stale_ids),
            "total_sessions": total_sessions,
            "total_messages": total_messages,
        }
    finally:
        conn.close()


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?(?:Z|[+-]\d{2}:\d{2})?$"
)


def _validate_iso_bound(value: Optional[str], field: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""
    if _ISO_DATE_RE.fullmatch(raw):
        dt.date.fromisoformat(raw)
        return raw
    if not _ISO_DATETIME_RE.fullmatch(raw):
        raise ValueError(f"Invalid {field} ISO date/datetime: {value!r}")
    candidate = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt.datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise ValueError(f"Invalid {field} ISO date/datetime: {value!r}") from exc
    return raw


def _normalize_before_bound(value: Optional[str]) -> tuple[str, bool]:
    """Return (bound_iso, is_exclusive)."""
    raw = _validate_iso_bound(value, "before")
    if not raw:
        return "", False
    if _ISO_DATE_RE.fullmatch(raw):
        d = dt.date.fromisoformat(raw)
        if d == dt.date.max:
            return "", False
        next_day = d + dt.timedelta(days=1)
        return f"{next_day.isoformat()}T00:00:00Z", True
    return raw, False


def _query_session_hits(
    conn: sqlite3.Connection,
    raw_query: str,
    tokens: list[str],
    role_filter: Optional[str],
    fetch_limit: int,
    after: Optional[str] = None,
    before: Optional[str] = None,
    conversation_id: Optional[str] = None,
    include_tools: bool = True,
) -> list[sqlite3.Row]:
    clean_role = (role_filter or "").strip().lower()
    if clean_role and clean_role not in ("user", "assistant", "tool"):
        raise ValueError(
            f"Invalid role_filter {role_filter!r}: expected 'user', 'assistant', or 'tool'."
        )
    clean_after = _validate_iso_bound(after, "after")
    clean_before, before_exclusive = _normalize_before_bound(before)
    clean_conv = (conversation_id or "").strip()

    extra_where: list[str] = []
    extra_params: list[Any] = []
    if clean_role:
        extra_where.append("sm.role = ?")
        extra_params.append(clean_role)
    elif not include_tools:
        extra_where.append("sm.role != 'tool'")
    if clean_conv:
        extra_where.append("sm.conversation_id = ?")
        extra_params.append(clean_conv)
    if clean_after:
        extra_where.append("sm.created_at != '' AND julianday(sm.created_at) >= julianday(?)")
        extra_params.append(clean_after)
    if clean_before:
        op = "<" if before_exclusive else "<="
        extra_where.append(f"sm.created_at != '' AND julianday(sm.created_at) {op} julianday(?)")
        extra_params.append(clean_before)

    def _run_fts(expr: str) -> list[sqlite3.Row]:
        where = ["session_messages_fts MATCH ?"] + extra_where
        params: list[Any] = [expr] + extra_params + [fetch_limit]
        sql = f"""
            SELECT sm.id, sm.conversation_id, sm.step_index, sm.role, sm.msg_type,
                   sm.created_at, sm.content,
                   bm25(session_messages_fts) AS rank,
                   s.updated_at AS session_updated_at
            FROM session_messages_fts
            JOIN session_messages sm ON sm.id = session_messages_fts.rowid
            LEFT JOIN indexed_sessions s ON s.conversation_id = sm.conversation_id
            WHERE {' AND '.join(where)}
            ORDER BY rank ASC, sm.created_at DESC
            LIMIT ?
        """
        return conn.execute(sql, params).fetchall()

    if tokens:
        try:
            hits = _run_fts(_fts_expr(tokens, "AND"))
            if hits:
                return hits
            if len(tokens) > 1:
                hits = _run_fts(_fts_expr(tokens, "OR"))
                if hits:
                    return hits
        except sqlite3.OperationalError:
            pass

    # Fallback: SQL LIKE
    where = list(extra_where)
    params: list[Any] = list(extra_params)
    terms = tokens if tokens else ([raw_query] if raw_query else [])
    if terms:
        clauses = []
        for term in terms[:8]:
            clauses.append("UNICODE_LOWER(sm.content) LIKE ? ESCAPE '\\'")
            params.append(f"%{_escape_like(term.lower())}%")
        where.append("(" + " OR ".join(clauses) + ")")
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    params.append(fetch_limit)
    return conn.execute(
        f"""
        SELECT sm.id, sm.conversation_id, sm.step_index, sm.role, sm.msg_type,
               sm.created_at, sm.content,
               -1.0 AS rank,
               s.updated_at AS session_updated_at
        FROM session_messages sm
        LEFT JOIN indexed_sessions s ON s.conversation_id = sm.conversation_id
        {where_sql}
        ORDER BY sm.created_at DESC
        LIMIT ?
        """,
        params,
    ).fetchall()


def session_search(
    query: str,
    role_filter: Optional[str] = None,
    limit: int = 5,
    context_window: int = 2,
    after: Optional[str] = None,
    before: Optional[str] = None,
    conversation_id: Optional[str] = None,
    include_tools: bool = True,
    brain_dir: Optional[str] = None,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    raw = (query or "").strip()
    sync_stats = sync_sessions(brain_dir=brain_dir, db_path=db_path)
    if not raw:
        return {
            "query": raw,
            "sync": sync_stats,
            "total_sessions_matched": 0,
            "results": [],
        }

    safe_limit = max(1, min(20, int(limit or 5)))
    safe_window = max(0, min(5, int(context_window if context_window is not None else 2)))
    tokens = _tokenize_query(raw)
    terms = tokens if tokens else [raw.lower()]

    conn = connect(db_path)
    try:
        hits = _query_session_hits(
            conn,
            raw,
            tokens,
            role_filter=role_filter,
            fetch_limit=max(100, safe_limit * 20),
            after=after,
            before=before,
            conversation_id=conversation_id,
            include_tools=include_tools,
        )

        grouped: dict[str, dict[str, Any]] = {}
        for row in hits:
            cid = str(row["conversation_id"])
            score = round(-float(row["rank"]), 4)
            entry = grouped.get(cid)
            if entry is None:
                grouped[cid] = {
                    "conversation_id": cid,
                    "updated_at": str(row["session_updated_at"] or row["created_at"] or ""),
                    "best_score": score,
                    "best_msg_id": int(row["id"]),
                    "best_step_index": int(row["step_index"]),
                    "matched_ids": {int(row["id"])},
                }
            else:
                entry["matched_ids"].add(int(row["id"]))
                if score > entry["best_score"]:
                    entry["best_score"] = score
                    entry["best_msg_id"] = int(row["id"])
                    entry["best_step_index"] = int(row["step_index"])

        ranked_sessions = sorted(
            grouped.values(),
            key=lambda g: (g["best_score"] + min(len(g["matched_ids"]), 5) * 0.15, g["updated_at"]),
            reverse=True,
        )

        results: list[dict[str, Any]] = []
        for grp in ranked_sessions[:safe_limit]:
            cid = grp["conversation_id"]
            anchor_step = grp["best_step_index"]
            anchor_id = grp["best_msg_id"]
            before_rows = list(
                reversed(
                    conn.execute(
                        """
                        SELECT id, step_index, role, created_at, content
                        FROM session_messages
                        WHERE conversation_id = ?
                          AND (step_index < ? OR (step_index = ? AND id < ?))
                        ORDER BY step_index DESC, id DESC
                        LIMIT ?
                        """,
                        (cid, anchor_step, anchor_step, anchor_id, safe_window),
                    ).fetchall()
                )
            ) if safe_window > 0 else []
            at_and_after_rows = conn.execute(
                """
                SELECT id, step_index, role, created_at, content
                FROM session_messages
                WHERE conversation_id = ?
                  AND (step_index > ? OR (step_index = ? AND id >= ?))
                ORDER BY step_index ASC, id ASC
                LIMIT ?
                """,
                (cid, anchor_step, anchor_step, anchor_id, safe_window + 1),
            ).fetchall()
            conv_slice = before_rows + at_and_after_rows
            window = []
            for r in conv_slice:
                mid = int(r["id"])
                is_match = mid in grp["matched_ids"]
                text = _make_snippet(str(r["content"]), terms, max_len=350)
                window.append(
                    {
                        "step_index": int(r["step_index"]),
                        "role": str(r["role"]),
                        "created_at": str(r["created_at"]),
                        "is_match": is_match,
                        "text": text,
                    }
                )

            results.append(
                {
                    "conversation_id": cid,
                    "conversation_link": f"conversation://{cid}",
                    "updated_at": grp["updated_at"],
                    "hit_count": len(grp["matched_ids"]),
                    "best_step_index": grp["best_step_index"],
                    "score": grp["best_score"],
                    "window": window,
                }
            )

        return {
            "query": raw,
            "sync": sync_stats,
            "total_sessions_matched": len(grouped),
            "results": results,
        }
    finally:
        conn.close()


def search_transcripts(
    query: str,
    limit: int = 10,
    max_files: int = 60,  # kept for backwards compatibility
    brain_dir: Optional[str] = None,
    db_path: Optional[str] = None,
) -> list[dict[str, Any]]:
    del max_files
    safe_limit = max(1, min(50, int(limit or 10)))
    res = session_search(
        query=query,
        limit=min(20, safe_limit),
        context_window=1,
        brain_dir=brain_dir,
        db_path=db_path,
    )
    flattened: list[dict[str, Any]] = []
    for session in res["results"]:
        cid = session["conversation_id"]
        for msg in session["window"]:
            if not msg["is_match"]:
                continue
            flattened.append(
                {
                    "conversation_id": cid,
                    "created_at": msg["created_at"],
                    "source": "USER_EXPLICIT" if msg["role"] == "user" else "MODEL",
                    "type": "USER_INPUT" if msg["role"] == "user" else "PLANNER_RESPONSE",
                    "step_index": msg["step_index"],
                    "score": session["score"],
                    "snippet": msg["text"],
                }
            )
            if len(flattened) >= safe_limit:
                return flattened
    return flattened
