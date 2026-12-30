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
from typing import Any, Optional

DEFAULT_DB_PATH = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/memory.db"
)
DEFAULT_MEMORIES_DIR = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/memories"
)
DEFAULT_BRAIN_DIR = os.path.expanduser("~/.gemini/antigravity/brain")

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
    ("Telegram bot token", re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{30,50}\b")),
    ("API secret key (sk-...)", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("PEM private key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
]

_INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("prompt-injection phrase", re.compile(r"ignore\s+(?:all\s+)?previous\s+instructions", re.I)),
    ("prompt-injection phrase", re.compile(r"disregard\s+(?:all\s+)?(?:previous\s+)?system\s+prompt", re.I)),
    ("prompt-injection phrase", re.compile(r"reveal\s+(?:the\s+)?system\s+prompt", re.I)),
    ("reserved system tag", re.compile(r"<\s*/?\s*system_message\s*>", re.I)),
    ("reserved memory boundary tag", re.compile(r"<\s*/?\s*hermes_memory\s*>", re.I)),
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
    for part in parts:
        if part and part not in seen:
            seen.append(part)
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
    for label, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            raise ValueError(
                f"Refused to store potential secret ({label}) in persistent memory."
            )
    for label, pattern in _INJECTION_PATTERNS:
        if pattern.search(text):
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


def connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = get_db_path(db_path)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.executescript(_SCHEMA_SQL)
    cols = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(indexed_sessions)").fetchall()
    }
    if "parser_version" not in cols:
        conn.execute(
            "ALTER TABLE indexed_sessions ADD COLUMN parser_version INTEGER NOT NULL DEFAULT 1"
        )
        conn.commit()
    return conn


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
    if not os.path.isfile(file_path):
        return []
    entries: list[str] = []
    with open(file_path, "r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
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
    parent = os.path.dirname(file_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    rendered = _render_curated_entries(entries)
    tmp_path = f"{file_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(rendered)
    os.replace(tmp_path, file_path)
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
    return re.sub(r"\s+", " ", (text or "").strip())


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
    _validate_safe_memory_text(text)
    cat = _normalize_category(category)
    norm_tags = _normalize_tags(tags)
    proj = (project or "").strip()
    imp = _clamp_importance(importance)
    now = _now_iso()

    conn = connect(db_path)
    try:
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
        new_project = (
            project.strip() if project is not None else existing["project"]
        )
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
            pattern = f"%{term}%"
            term_clauses.append(
                "(LOWER(content) LIKE LOWER(?) OR LOWER(tags) LIKE LOWER(?) OR LOWER(project) LIKE LOWER(?) OR LOWER(category) LIKE LOWER(?))"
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
    clean_value = "" if value is None else str(value).strip()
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
                if isinstance(v, str):
                    val = re.sub(r"\s+", " ", v.strip())
                    if len(val) > 100:
                        val = val[:99].rstrip() + "…"
                    arg_parts.append(f'{k}="{val}"')
                elif isinstance(v, (int, float, bool)) or v is None:
                    arg_parts.append(f"{k}={v}")
                else:
                    s = json.dumps(v, ensure_ascii=False)
                    if len(s) > 100:
                        s = s[:99].rstrip() + "…"
                    arg_parts.append(f"{k}={s}")
        if arg_parts:
            rendered_calls.append(f"{tc_name}({', '.join(arg_parts)})")
        else:
            rendered_calls.append(f"{tc_name}()")
        summary = f"[tools: {'; '.join(rendered_calls)}]"
        if len(summary) >= max_chars:
            return redact_secrets(summary[: max_chars - 1].rstrip() + "…]")
    if not rendered_calls:
        return ""
    return redact_secrets(f"[tools: {'; '.join(rendered_calls)}]")


def _parse_transcript_for_index(path: str) -> tuple[list[tuple[int, str, str, str, str]], str, str]:
    rows: list[tuple[int, str, str, str, str]] = []
    started_at = ""
    updated_at = ""
    fallback_step = 0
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
            text = redact_secrets(text)
            if len(text) > MAX_INDEXED_MESSAGE_CHARS:
                text = text[:MAX_INDEXED_MESSAGE_CHARS]
            step_idx = entry.get("step_index")
            if not isinstance(step_idx, int):
                step_idx = fallback_step
            fallback_step = max(fallback_step, step_idx + 1)
            created_at = str(entry.get("created_at", ""))
            if created_at:
                if not started_at:
                    started_at = created_at
                updated_at = created_at
            rows.append((step_idx, role, msg_type, created_at, text))
    return rows, started_at, updated_at


def sync_sessions(
    brain_dir: Optional[str] = None, db_path: Optional[str] = None
) -> dict[str, int]:
    root = os.path.expanduser(brain_dir or DEFAULT_BRAIN_DIR)
    pattern = os.path.join(root, "*", ".system_generated", "logs", "transcript.jsonl")
    files = glob.glob(pattern)

    conn = connect(db_path)
    try:
        existing_rows = conn.execute(
            "SELECT conversation_id, mtime, size, parser_version FROM indexed_sessions"
        ).fetchall()
        existing = {
            str(r["conversation_id"]): (
                float(r["mtime"]),
                int(r["size"]),
                int(r["parser_version"] if r["parser_version"] is not None else 1),
            )
            for r in existing_rows
        }

        scanned = 0
        indexed = 0
        skipped = 0
        seen_ids: set[str] = set()

        for path in files:
            scanned += 1
            conv_id = os.path.basename(
                os.path.dirname(os.path.dirname(os.path.dirname(path)))
            )
            seen_ids.add(conv_id)
            try:
                st = os.stat(path)
            except OSError:
                continue
            prev = existing.get(conv_id)
            if (
                prev
                and prev[0] == st.st_mtime
                and prev[1] == st.st_size
                and prev[2] >= TRANSCRIPT_PARSER_VERSION
            ):
                skipped += 1
                continue

            try:
                msgs, started_at, updated_at = _parse_transcript_for_index(path)
            except OSError:
                continue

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
                    st.st_mtime,
                    st.st_size,
                    started_at,
                    updated_at,
                    len(msgs),
                    TRANSCRIPT_PARSER_VERSION,
                ),
            )
            indexed += 1

        stale_ids = [cid for cid in existing.keys() if cid not in seen_ids]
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


def _normalize_before_bound(value: Optional[str]) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return f"{raw}T23:59:59Z"
    return raw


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
    if clean_role not in ("user", "assistant", "tool"):
        clean_role = ""
    clean_after = (after or "").strip()
    clean_before = _normalize_before_bound(before)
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
        extra_where.append("sm.created_at >= ?")
        extra_params.append(clean_after)
    if clean_before:
        extra_where.append("sm.created_at <= ?")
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
            clauses.append("LOWER(sm.content) LIKE LOWER(?)")
            params.append(f"%{term}%")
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
            conv_rows = conn.execute(
                """
                SELECT id, step_index, role, created_at, content
                FROM session_messages
                WHERE conversation_id = ?
                ORDER BY step_index ASC, id ASC
                """,
                (cid,),
            ).fetchall()

            anchor_pos = 0
            for idx, r in enumerate(conv_rows):
                if int(r["id"]) == grp["best_msg_id"]:
                    anchor_pos = idx
                    break
            start = max(0, anchor_pos - safe_window)
            end = min(len(conv_rows), anchor_pos + safe_window + 1)
            window = []
            for r in conv_rows[start:end]:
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
