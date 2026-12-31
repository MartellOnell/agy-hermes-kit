#!/usr/bin/env python3
"""Pure-stdlib Hermes-style self-improving skill manager (`skill_manage`).

Manages user-owned Antigravity skills (`SKILL.md` directories) with:
  - strict kebab-case name validation (no path traversal)
  - YAML frontmatter validation (`name` matches folder, non-empty `description`)
  - secret & prompt-injection guards (reusing `memory_store._validate_safe_memory_text`)
  - freshness metadata tracking (`stale` >= 14d, `archive_candidate` >= 30d)
  - safe archiving to `<skills_dir>/.archive/<name>/` (hidden dot-dir)

Defaults to `~/.gemini/config/skills/` (global user skills) so plugin updates
never overwrite user-forged skills.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import sys
from typing import Any, Optional

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import _fs_utils  # noqa: E402
import loop_control  # noqa: E402
import memory_store  # noqa: E402

_HEADLESS_ALLOWED_SKILL_EXTS = {".md", ".txt", ".json", ".yaml", ".yml", ".csv", ".toml"}

DEFAULT_GLOBAL_SKILLS_DIR = os.path.expanduser("~/.gemini/config/skills")
DEFAULT_META_PATH = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/skills_meta.json"
)
ARCHIVE_DIR_NAME = ".archive"
DEFAULT_STALE_DAYS = 14
DEFAULT_ARCHIVE_DAYS = 30
MAX_SKILL_READ_BYTES = 512 * 1024
RESERVED_NAMES = {"archive"}
VALID_ACTIONS = {
    "list",
    "read",
    "create",
    "patch",
    "touch",
    "archive",
    "restore",
    "sweep",
    "delete",
    "write_file",
    "remove_file",
}


def _now_dt() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def _now_iso() -> str:
    return _now_dt().isoformat()


def _parse_iso(value: str) -> Optional[dt.datetime]:
    raw = (value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed
    except ValueError:
        return None


def get_skills_dir(
    skills_dir: Optional[str] = None,
    scope: str = "global",
    workspace_path: Optional[str] = None,
) -> str:
    if skills_dir:
        return os.path.abspath(os.path.expanduser(skills_dir))
    norm_scope = (scope or "global").strip().lower()
    if norm_scope == "workspace":
        if not workspace_path or not str(workspace_path).strip():
            raise ValueError("workspace_path is required when scope='workspace'.")
        ws = os.path.abspath(os.path.expanduser(str(workspace_path).strip()))
        real_ws = os.path.realpath(ws)
        if not os.path.isdir(real_ws):
            raise ValueError(f"workspace_path does not exist or is not a directory: {workspace_path!r}")
        home_real = os.path.realpath(os.path.expanduser("~"))
        case_fold = sys.platform == "darwin"
        cmp_ws = real_ws.lower() if case_fold else real_ws
        blocked_exact = {"/", "/Users", "/home", "/System", home_real}
        blocked_exact_cmp = {p.lower() if case_fold else p for p in blocked_exact}
        if cmp_ws in blocked_exact_cmp:
            raise ValueError(f"Refused unsafe workspace_path: {workspace_path!r}")
        for ex in blocked_exact:
            if os.path.exists(ex):
                try:
                    if os.path.samefile(real_ws, ex):
                        raise ValueError(f"Refused unsafe workspace_path: {workspace_path!r}")
                except OSError:
                    pass
        blocked_prefixes = [
            os.path.realpath(os.path.expanduser("~/.ssh")),
            os.path.realpath(os.path.expanduser("~/.gemini")),
            os.path.realpath(os.path.expanduser("~/.gnupg")),
            os.path.realpath(os.path.expanduser("~/.aws")),
            os.path.realpath(os.path.expanduser("~/.kube")),
            os.path.realpath(os.path.expanduser("~/.docker")),
            os.path.realpath(os.path.expanduser("~/.azure")),
            os.path.realpath(os.path.expanduser("~/.gcloud")),
            os.path.realpath(os.path.expanduser("~/.config/gcloud")),
            "/etc", "/proc", "/sys", "/dev", "/System", "/var/run", "/run",
            "/private/etc", "/private/var/run",
        ]
        for pref in blocked_prefixes:
            cmp_pref = pref.lower() if case_fold else pref
            try:
                if os.path.commonpath([cmp_pref, cmp_ws]) == cmp_pref:
                    raise ValueError(f"Refused unsafe workspace_path inside sensitive directory: {workspace_path!r}")
            except ValueError as exc:
                if "Refused unsafe" in str(exc):
                    raise
            if os.path.exists(pref):
                cur = real_ws
                while True:
                    try:
                        if os.path.samefile(cur, pref):
                            raise ValueError(f"Refused unsafe workspace_path inside sensitive directory: {workspace_path!r}")
                    except OSError:
                        pass
                    parent = os.path.dirname(cur)
                    if parent == cur:
                        break
                    cur = parent
        agents_dir = os.path.join(real_ws, ".agents")
        ws_skills = os.path.join(agents_dir, "skills")
        if os.path.islink(agents_dir) or os.path.islink(ws_skills):
            raise ValueError(f"Refused symlinked .agents or .agents/skills inside workspace: {workspace_path!r}")
        real_ws_skills = os.path.realpath(ws_skills)
        try:
            if os.path.commonpath([real_ws, real_ws_skills]) != real_ws:
                raise ValueError(f"Resolved .agents/skills escapes workspace root: {workspace_path!r}")
        except ValueError as exc:
            raise ValueError(f"Resolved .agents/skills escapes workspace root: {workspace_path!r}") from exc
        return ws_skills
    if norm_scope != "global":
        raise ValueError(f"Invalid scope {scope!r}: expected 'global' or 'workspace'.")
    env_dir = os.environ.get("HERMES_SKILLS_DIR", "").strip()
    if env_dir:
        return os.path.abspath(os.path.expanduser(env_dir))
    return os.path.abspath(DEFAULT_GLOBAL_SKILLS_DIR)


def get_skills_meta_path(
    meta_path: Optional[str] = None,
    skills_dir: Optional[str] = None,
) -> str:
    if meta_path:
        return os.path.abspath(os.path.expanduser(meta_path))
    env_meta = os.environ.get("HERMES_SKILLS_META_FILE", "").strip()
    if env_meta:
        return os.path.abspath(os.path.expanduser(env_meta))
    if skills_dir:
        real_skills = os.path.realpath(os.path.expanduser(skills_dir))
        real_global = os.path.realpath(DEFAULT_GLOBAL_SKILLS_DIR)
        if real_skills != real_global:
            import hashlib
            digest = hashlib.sha256(real_skills.encode("utf-8")).hexdigest()[:16]
            return os.path.join(_fs_utils.DEFAULT_PLUGIN_DATA_DIR, f"skills_meta_{digest}.json")
    return os.path.abspath(DEFAULT_META_PATH)


def _validate_skill_name(name: str) -> str:
    clean = (name or "").strip()
    if not clean or "/" in clean or "\\" in clean or ".." in clean:
        raise ValueError(
            f"Invalid skill name {name!r}: use lowercase kebab-case without path separators."
        )
    if clean in RESERVED_NAMES or clean.startswith("."):
        raise ValueError(f"Skill name {name!r} is reserved.")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", clean):
        raise ValueError(
            f"Invalid skill name {name!r}: must match ^[a-z0-9][a-z0-9-]{{0,63}}$."
        )
    return clean


def _validate_relative_skill_file(file_path: str) -> str:
    raw = (file_path or "").replace("\\", "/")
    if not raw.strip():
        raise ValueError("file_path must not be empty.")
    if "\x00" in raw:
        raise ValueError("file_path contains invalid null byte.")
    stripped = raw.strip()
    if stripped.startswith("/") or stripped.startswith("~") or re.match(r"^[A-Za-z]:", stripped):
        raise ValueError(f"Invalid file_path {file_path!r}: must be relative to the skill directory.")
    segments = [seg for seg in stripped.split("/") if seg and seg != "."]
    if not segments:
        raise ValueError(f"Invalid file_path {file_path!r}.")
    for seg in segments:
        if seg == ".." or seg.startswith("."):
            raise ValueError(
                f"Invalid file_path {file_path!r}: parent traversal and hidden segments are forbidden."
            )
    rel = os.path.join(*segments)
    if len(segments) == 1 and segments[0].lower() == "skill.md":
        raise ValueError("Use action='create' or action='patch' to modify SKILL.md.")
    return rel


def _assert_inside_root(root: str, target: str, *, reject_symlinks: bool = True) -> str:
    """Verify `target` does not escape `root` and contains no symlink segments inside `root`."""
    abs_root = os.path.abspath(root)
    abs_target = os.path.abspath(target)
    if reject_symlinks:
        rel = os.path.relpath(abs_target, abs_root)
        if rel == ".." or rel.startswith(".." + os.sep):
            raise ValueError(f"Path escapes skills root: {target!r}")
        cur = abs_root
        if rel != ".":
            for seg in rel.split(os.sep):
                cur = os.path.join(cur, seg)
                if os.path.islink(cur):
                    raise ValueError(f"Symlink rejected inside skills directory: {cur!r}")
    real_root = os.path.realpath(abs_root)
    real_target = os.path.realpath(abs_target)
    try:
        common = os.path.commonpath([real_root, real_target])
    except ValueError as exc:
        raise ValueError(f"Resolved path escapes skills root: {target!r}") from exc
    if common != real_root:
        raise ValueError(f"Resolved path escapes skills root: {target!r}")
    return real_target


def _resolve_inside_dir(base_dir: str, rel_path: str) -> str:
    _assert_inside_root(base_dir, os.path.join(base_dir, rel_path), reject_symlinks=True)
    real_base = os.path.realpath(base_dir)
    candidate = os.path.realpath(os.path.join(real_base, rel_path))
    if candidate == real_base or os.path.commonpath([real_base, candidate]) != real_base:
        raise ValueError(f"Resolved path escapes skill directory: {rel_path!r}")
    return candidate


_YAML_BLOCK_SCALAR_RE = re.compile(r"^[>|][+-]?[1-9]?(?:[1-9][+-]?)?(?:\s+#.*)?$")


def _unescape_yaml_quoted(val: str) -> str:
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        inner = val[1:-1]
        _esc = {"\\": "\\", "n": "\n", "t": "\t", "r": "\r", '"': '"'}
        return re.sub(r'\\([\\ntr"])', lambda m: _esc[m.group(1)], inner)
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")
    return val


def _split_quoted_scalar(text: str, q: str) -> Optional[tuple[str, str]]:
    """Return `(quoted_slice, trailing_comment_or_empty)` if YAML quoted scalar closes on `text`, else `None`."""
    i = 1
    n = len(text)
    while i < n:
        ch = text[i]
        if q == '"' and ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == q:
            if q == "'" and i + 1 < n and text[i + 1] == "'":
                i += 2
                continue
            rest = text[i + 1 :]
            if rest == "" or (rest[0] in (" ", "\t") and (rest.strip() == "" or rest.lstrip().startswith("#"))):
                return text[: i + 1], rest
            return None
        i += 1
    return None


def _is_quoted_scalar_closed(text: str, q: str) -> bool:
    """Return True if a YAML quoted scalar starting with `q` closes on `text`."""
    return _split_quoted_scalar(text, q) is not None


def _find_frontmatter_end(lines: list[str]) -> int:
    """Return line index of closing `---` (starting search at line 1), respecting block/quoted scalars."""
    i = 1
    in_block = False
    in_quote = ""
    while i < len(lines):
        line = lines[i]
        if in_block:
            if not line.strip() or line.startswith((" ", "\t")):
                i += 1
                continue
            in_block = False
        if in_quote:
            if _split_quoted_scalar(in_quote + line, in_quote) is not None:
                in_quote = ""
            i += 1
            continue
        if line == "---":
            return i
        m = re.match(r"^[A-Za-z0-9_-]+\s*:\s*(.*)$", line)
        if m:
            val = m.group(1).strip()
            if _YAML_BLOCK_SCALAR_RE.fullmatch(val):
                in_block = True
            elif val.startswith(('"', "'")) and _split_quoted_scalar(val, val[0]) is None:
                in_quote = val[0]
        i += 1
    return -1


def _parse_frontmatter(content: str) -> tuple[dict[str, str], str, str]:
    """Return (fields, raw_frontmatter, body) from SKILL.md markdown."""
    text = (content or "").replace("\r\n", "\n").replace("\r", "\n")
    if not text.startswith("---\n"):
        raise ValueError("SKILL.md must start with YAML frontmatter ('---').")
    all_lines = text.split("\n")
    close_line = _find_frontmatter_end(all_lines)
    if close_line < 0:
        raise ValueError("SKILL.md frontmatter is missing closing '---'.")
    fm_lines = all_lines[1:close_line]
    fm_block = "\n".join(fm_lines)
    after = "\n".join(all_lines[close_line + 1 :])
    fields: dict[str, str] = {}
    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        match = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        if not match:
            i += 1
            continue
        key = match.group(1).strip()
        if key in fields:
            raise ValueError(f"Duplicate YAML frontmatter key: {key!r}")
        val = match.group(2).strip()
        if _YAML_BLOCK_SCALAR_RE.fullmatch(val):
            block_lines: list[str] = []
            i += 1
            while i < len(fm_lines):
                nxt = fm_lines[i]
                if nxt.startswith(" ") or nxt.startswith("\t"):
                    block_lines.append(nxt.strip())
                    i += 1
                elif not nxt.strip():
                    block_lines.append("")
                    i += 1
                else:
                    break
            joiner = " " if val.startswith(">") else "\n"
            fields[key] = joiner.join(part for part in block_lines if part or joiner == "\n").strip()
            continue
        if val.startswith(('"', "'")):
            q = val[0]
            single_split = _split_quoted_scalar(val, q)
            if single_split is not None:
                fields[key] = _unescape_yaml_quoted(single_split[0]).strip()
                i += 1
                continue
            q_parts = [val]
            closed = False
            i += 1
            while i < len(fm_lines):
                part = fm_lines[i]
                part_split = _split_quoted_scalar(q + part, q)
                if part_split is not None:
                    q_parts.append(part_split[0][1:].strip() if part_split[0] else "")
                    closed = True
                    i += 1
                    break
                q_parts.append(part.strip())
                i += 1
            if not closed:
                raise ValueError(f"Unclosed quoted YAML scalar for key {key!r}.")
            fields[key] = _unescape_yaml_quoted(" ".join(p for p in q_parts if p)).strip()
            continue
        fields[key] = _unescape_yaml_quoted(val).strip()
        i += 1
    return fields, fm_block, after


def _validate_skill_markdown(name: str, content: str) -> dict[str, str]:
    text = (content or "").strip()
    if not text:
        raise ValueError("SKILL.md content must not be empty.")
    if len(text.encode("utf-8")) > MAX_SKILL_READ_BYTES:
        raise ValueError(f"SKILL.md content exceeds {MAX_SKILL_READ_BYTES} bytes.")
    memory_store._validate_safe_memory_text(text)
    fields, _, _ = _parse_frontmatter(text)
    fm_name = fields.get("name", "").strip()
    if fm_name != name:
        raise ValueError(
            f"Frontmatter name {fm_name!r} must exactly match skill directory name {name!r}."
        )
    description = fields.get("description", "").strip()
    if not description:
        raise ValueError("Frontmatter 'description' must be non-empty.")
    return fields


def _yaml_escape_scalar(value: str) -> str:
    clean = re.sub(r"\s+", " ", (value or "").strip())
    if not clean:
        return '""'
    escaped = clean.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _build_skill_markdown(name: str, description: str, body: str) -> str:
    clean_desc = (description or "").strip()
    if not clean_desc:
        raise ValueError("description is required when content is not provided.")
    clean_body = (body or "").strip()
    if not clean_body:
        clean_body = f"# {name}\n\n{clean_desc}\n"
    return (
        "---\n"
        f"name: {name}\n"
        f"description: {_yaml_escape_scalar(clean_desc)}\n"
        "---\n\n"
        f"{clean_body}\n"
    )


def _replace_frontmatter_description(content: str, new_description: str) -> str:
    clean_desc = (new_description or "").strip()
    if not clean_desc:
        raise ValueError("description must not be empty.")
    text = content.replace("\r\n", "\n").replace("\r", "\n")
    if not text.startswith("---\n"):
        raise ValueError("SKILL.md is missing valid YAML frontmatter.")
    all_lines = text.split("\n")
    close_line = _find_frontmatter_end(all_lines)
    if close_line < 0:
        raise ValueError("SKILL.md is missing valid YAML frontmatter.")
    fm_lines = all_lines[1:close_line]
    rest = "\n".join(all_lines[close_line:])
    new_fm_lines: list[str] = []
    i = 0
    replaced = False
    in_block = False
    in_quote = ""
    while i < len(fm_lines):
        line = fm_lines[i]
        if in_block:
            if not line.strip() or line.startswith((" ", "\t")):
                new_fm_lines.append(line)
                i += 1
                continue
            in_block = False
        if in_quote:
            new_fm_lines.append(line)
            if _split_quoted_scalar(in_quote + line, in_quote) is not None:
                in_quote = ""
            i += 1
            continue
        if re.match(r"^description\s*:", line):
            new_fm_lines.append(f"description: {_yaml_escape_scalar(clean_desc)}")
            replaced = True
            val = line.split(":", 1)[1].strip()
            i += 1
            if _YAML_BLOCK_SCALAR_RE.fullmatch(val):
                while i < len(fm_lines) and (
                    fm_lines[i].startswith(" ")
                    or fm_lines[i].startswith("\t")
                    or not fm_lines[i].strip()
                ):
                    i += 1
            elif val.startswith(('"', "'")) and not _is_quoted_scalar_closed(val, val[0]):
                q = val[0]
                while i < len(fm_lines):
                    closed = _is_quoted_scalar_closed(q + fm_lines[i], q)
                    i += 1
                    if closed:
                        break
            continue
        m_other = re.match(r"^[A-Za-z0-9_-]+\s*:\s*(.*)$", line)
        if m_other:
            ov = m_other.group(1).strip()
            if _YAML_BLOCK_SCALAR_RE.fullmatch(ov):
                in_block = True
            elif ov.startswith(('"', "'")) and not _is_quoted_scalar_closed(ov, ov[0]):
                in_quote = ov[0]
        new_fm_lines.append(line)
        i += 1
    if not replaced:
        new_fm_lines.append(f"description: {_yaml_escape_scalar(clean_desc)}")
    return "---\n" + "\n".join(new_fm_lines) + "\n" + rest


def _write_meta_backup(meta_path: str, raw_bytes: bytes) -> None:
    if not raw_bytes or os.path.islink(meta_path):
        return
    try:
        ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        _fs_utils.atomic_write_text(
            f"{meta_path}.corrupt.{ts}.bak",
            raw_bytes.decode("utf-8", errors="replace"),
            mode=0o600,
        )
    except OSError:
        pass


def _load_meta(meta_path: str, *, create_backup: bool = False) -> dict[str, Any]:
    if os.path.islink(meta_path):
        raise ValueError(f"Refused symlinked skills metadata file: {meta_path!r}")
    if not os.path.lexists(meta_path):
        return {}
    raw_bytes = b""
    try:
        raw_bytes = _fs_utils.read_regular_file_bounded(meta_path, 4 * 1024 * 1024)
        data = json.loads(raw_bytes.decode("utf-8"))
        if isinstance(data, dict):
            return data
        if create_backup:
            _write_meta_backup(meta_path, raw_bytes)
        return {}
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        if create_backup:
            _write_meta_backup(meta_path, raw_bytes)
        return {}
    except ValueError:
        raise
    except FileNotFoundError:
        return {}
    except OSError:
        if create_backup:
            raise
        return {}


def _save_meta(meta_path: str, meta: dict[str, Any]) -> None:
    if os.path.islink(meta_path):
        raise ValueError(f"Refused to overwrite symlinked skills metadata file: {meta_path!r}")
    _fs_utils.atomic_write_json(meta_path, meta, mode=0o600)


def _atomic_write_text(path: str, text: str, *, is_workspace: bool = False) -> None:
    if is_workspace:
        _fs_utils.atomic_write_text(path, text, mode=None, private_dir=False)
    else:
        _fs_utils.atomic_write_text(path, text, mode=0o600)


def _safe_replace_dir(src: str, dst: str) -> None:
    import time
    import uuid
    backup = ""
    if os.path.lexists(dst):
        backup = f"{dst}.bak.{os.getpid()}.{time.time_ns()}.{uuid.uuid4().hex[:6]}"
        os.replace(dst, backup)
    try:
        shutil.move(src, dst)
    except Exception:
        if backup and os.path.lexists(backup) and not os.path.lexists(dst):
            try:
                os.replace(backup, dst)
            except OSError:
                pass
        raise
    else:
        if backup and os.path.lexists(backup):
            if os.path.isdir(backup) and not os.path.islink(backup):
                shutil.rmtree(backup, ignore_errors=True)
            else:
                try:
                    os.remove(backup)
                except OSError:
                    pass


def _meta_key(skills_root: str, name: str) -> str:
    return f"{os.path.realpath(skills_root)}::{name}"


def _get_entry(meta: dict[str, Any], skills_root: str, name: str) -> dict[str, Any]:
    raw = meta.get(_meta_key(skills_root, name))
    return dict(raw) if isinstance(raw, dict) else {}


def _set_entry(meta: dict[str, Any], skills_root: str, name: str, entry: dict[str, Any]) -> None:
    meta[_meta_key(skills_root, name)] = entry


def _remove_entry(meta: dict[str, Any], skills_root: str, name: str) -> None:
    meta.pop(_meta_key(skills_root, name), None)


def _skill_age_days(skill_md: str, entry: dict[str, Any], now: dt.datetime) -> float:
    ref_dt = _parse_iso(str(entry.get("last_used_at") or ""))
    if ref_dt is None:
        ref_dt = _parse_iso(str(entry.get("updated_at") or ""))
    if ref_dt is None:
        ref_dt = _parse_iso(str(entry.get("created_at") or ""))
    if ref_dt is None:
        try:
            mtime = os.path.getmtime(skill_md)
            ref_dt = dt.datetime.fromtimestamp(mtime, tz=dt.timezone.utc)
        except OSError:
            ref_dt = now
    delta = (now - ref_dt).total_seconds() / 86400.0
    return max(0.0, round(delta, 2))


def _scan_skills_dir(
    root: str,
    meta: dict[str, Any],
    skills_root: str,
    archived: bool,
    stale_days: int,
    archive_days: int,
    now: dt.datetime,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    if not os.path.isdir(root):
        return results
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return results
    for name in entries:
        if name.startswith("."):
            continue
        skill_dir = os.path.join(root, name)
        skill_md = os.path.join(skill_dir, "SKILL.md")
        if os.path.islink(skill_dir) or os.path.islink(skill_md):
            continue
        if not os.path.isdir(skill_dir) or not os.path.isfile(skill_md):
            continue
        description = ""
        try:
            raw_b = _fs_utils.read_regular_file_bounded(skill_md, MAX_SKILL_READ_BYTES)
            raw = raw_b.decode("utf-8", errors="replace")
            fields, _, _ = _parse_frontmatter(raw)
            description = fields.get("description", "")
        except Exception:
            description = ""
        entry = _get_entry(meta, skills_root, name)
        age = _skill_age_days(skill_md, entry, now)
        if archived:
            status = "archived"
        elif age >= archive_days:
            status = "archive_candidate"
        elif age >= stale_days:
            status = "stale"
        else:
            status = "active"
        results.append(
            {
                "name": name,
                "description": description,
                "path": skill_md,
                "status": status,
                "age_days": age,
                "use_count": int(entry.get("use_count") or 0),
                "created_at": str(entry.get("created_at") or ""),
                "updated_at": str(entry.get("updated_at") or ""),
                "last_used_at": str(entry.get("last_used_at") or ""),
                "archived_at": str(entry.get("archived_at") or ""),
            }
        )
    return results


def manage_skill(
    action: str,
    name: str = "",
    scope: str = "global",
    workspace_path: Optional[str] = None,
    description: str = "",
    body: str = "",
    content: str = "",
    old_text: str = "",
    new_text: str = "",
    append_text: str = "",
    file_path: str = "",
    file_content: str = "",
    overwrite: bool = False,
    include_archived: bool = False,
    stale_days: int = DEFAULT_STALE_DAYS,
    archive_days: int = DEFAULT_ARCHIVE_DAYS,
    dry_run: bool = True,
    skills_dir: Optional[str] = None,
    meta_path: Optional[str] = None,
    conv_id: str = "",
    from_mcp: bool = False,
) -> dict[str, Any]:
    act = (action or "").strip().lower()
    if act not in VALID_ACTIONS:
        raise ValueError(
            f"Invalid action {action!r}: expected one of {sorted(VALID_ACTIONS)}."
        )

    skills_root = get_skills_dir(
        skills_dir=skills_dir, scope=scope, workspace_path=workspace_path
    )
    archive_root = os.path.join(skills_root, ARCHIVE_DIR_NAME)
    mpath = get_skills_meta_path(meta_path=meta_path, skills_dir=skills_dir or skills_root)
    safe_stale = max(1, int(stale_days if stale_days is not None else DEFAULT_STALE_DAYS))
    safe_archive = max(
        safe_stale, int(archive_days if archive_days is not None else DEFAULT_ARCHIVE_DAYS)
    )
    effective_dry_run = True if dry_run is None else bool(dry_run)
    is_workspace = (scope or "global").strip().lower() == "workspace"
    now = _now_dt()
    now_iso = now.isoformat()
    is_read_only = act == "list" or (act == "sweep" and effective_dry_run)
    if is_read_only:
        meta = _load_meta(mpath, create_backup=False)
        return _manage_skill_locked(
            act=act,
            name=name,
            skills_root=skills_root,
            archive_root=archive_root,
            mpath=mpath,
            meta=meta,
            description=description,
            body=body,
            content=content,
            old_text=old_text,
            new_text=new_text,
            append_text=append_text,
            file_path=file_path,
            file_content=file_content,
            overwrite=overwrite,
            include_archived=include_archived,
            safe_stale=safe_stale,
            safe_archive=safe_archive,
            dry_run=effective_dry_run,
            now=now,
            now_iso=now_iso,
            is_workspace=is_workspace,
            conv_id=conv_id,
            from_mcp=from_mcp,
        )
    with _fs_utils.file_lock(mpath):
        meta = _load_meta(mpath, create_backup=True)
        return _manage_skill_locked(
            act=act,
            name=name,
            skills_root=skills_root,
            archive_root=archive_root,
            mpath=mpath,
            meta=meta,
            description=description,
            body=body,
            content=content,
            old_text=old_text,
            new_text=new_text,
            append_text=append_text,
            file_path=file_path,
            file_content=file_content,
            overwrite=overwrite,
            include_archived=include_archived,
            safe_stale=safe_stale,
            safe_archive=safe_archive,
            dry_run=effective_dry_run,
            now=now,
            now_iso=now_iso,
            is_workspace=is_workspace,
            conv_id=conv_id,
            from_mcp=from_mcp,
        )


def _manage_skill_locked(
    *,
    act: str,
    name: str,
    skills_root: str,
    archive_root: str,
    mpath: str,
    meta: dict[str, Any],
    description: str,
    body: str,
    content: str,
    old_text: str,
    new_text: str,
    append_text: str,
    file_path: str,
    file_content: str,
    overwrite: bool,
    include_archived: bool,
    safe_stale: int,
    safe_archive: int,
    dry_run: bool,
    now: dt.datetime,
    now_iso: str,
    is_workspace: bool = False,
    conv_id: str = "",
    from_mcp: bool = False,
) -> dict[str, Any]:

    if act == "list":
        active_items = _scan_skills_dir(
            skills_root, meta, skills_root, False, safe_stale, safe_archive, now
        )
        if os.path.islink(archive_root):
            archived_items = []
        else:
            archived_items = _scan_skills_dir(
                archive_root, meta, skills_root, True, safe_stale, safe_archive, now
            )
        summary = {
            "active": sum(1 for x in active_items if x["status"] == "active"),
            "stale": sum(1 for x in active_items if x["status"] == "stale"),
            "archive_candidate": sum(
                1 for x in active_items if x["status"] == "archive_candidate"
            ),
            "archived": len(archived_items),
        }
        skills_out = active_items + (archived_items if include_archived else [])
        return {
            "ok": True,
            "action": "list",
            "skills_dir": skills_root,
            "summary": summary,
            "skills": skills_out,
        }

    if act == "sweep":
        active_items = _scan_skills_dir(
            skills_root, meta, skills_root, False, safe_stale, safe_archive, now
        )
        stale_names = [x["name"] for x in active_items if x["status"] == "stale"]
        candidates = [
            x["name"] for x in active_items if x["status"] == "archive_candidate"
        ]
        archived_now: list[str] = []
        if os.path.islink(archive_root):
            raise ValueError(f"Archive directory must not be a symlink: {archive_root!r}")
        if not dry_run and candidates:
            os.makedirs(archive_root, exist_ok=True)
            try:
                for cname in candidates:
                    src = os.path.join(skills_root, cname)
                    dst = os.path.join(archive_root, cname)
                    _assert_inside_root(skills_root, src, reject_symlinks=True)
                    _assert_inside_root(skills_root, dst, reject_symlinks=True)
                    if os.path.exists(dst) and not overwrite:
                        continue
                    _safe_replace_dir(src, dst)
                    entry = _get_entry(meta, skills_root, cname)
                    entry["archived_at"] = now_iso
                    _set_entry(meta, skills_root, cname, entry)
                    archived_now.append(cname)
            finally:
                if archived_now:
                    _save_meta(mpath, meta)
        return {
            "ok": True,
            "action": "sweep",
            "skills_dir": skills_root,
            "dry_run": bool(dry_run),
            "stale_days": safe_stale,
            "archive_days": safe_archive,
            "stale": stale_names,
            "archive_candidates": candidates,
            "archived": archived_now,
        }

    safe_name = _validate_skill_name(name)
    skill_dir = os.path.join(skills_root, safe_name)
    skill_md = os.path.join(skill_dir, "SKILL.md")
    archived_dir = os.path.join(archive_root, safe_name)
    archived_md = os.path.join(archived_dir, "SKILL.md")
    _assert_inside_root(skills_root, skill_dir, reject_symlinks=True)
    _assert_inside_root(skills_root, skill_md, reject_symlinks=True)
    if os.path.exists(archive_root) or os.path.islink(archive_root):
        _assert_inside_root(skills_root, archived_dir, reject_symlinks=True)
        _assert_inside_root(skills_root, archived_md, reject_symlinks=True)

    if act == "create":
        if os.path.exists(skill_md) and not overwrite:
            raise ValueError(
                f"Skill {safe_name!r} already exists at {skill_md}. "
                "Use action='patch' or pass overwrite=true."
            )
        final_content = (
            content.strip() + "\n"
            if (content and content.strip())
            else _build_skill_markdown(safe_name, description, body)
        )
        if len(final_content.encode("utf-8")) > MAX_SKILL_READ_BYTES:
            raise ValueError(f"SKILL.md content exceeds {MAX_SKILL_READ_BYTES} bytes.")
        fields = _validate_skill_markdown(safe_name, final_content)
        _atomic_write_text(skill_md, final_content, is_workspace=is_workspace)
        entry = _get_entry(meta, skills_root, safe_name)
        entry.setdefault("created_at", now_iso)
        entry["updated_at"] = now_iso
        entry["last_used_at"] = now_iso
        entry["use_count"] = int(entry.get("use_count") or 0)
        entry.pop("archived_at", None)
        _set_entry(meta, skills_root, safe_name, entry)
        _save_meta(mpath, meta)
        return {
            "ok": True,
            "action": "create",
            "name": safe_name,
            "description": fields["description"],
            "path": skill_md,
            "overwritten": bool(overwrite),
        }

    if act == "read":
        target_dir = skill_dir
        target_md = skill_md
        is_archived = False
        if not os.path.isfile(target_md):
            if os.path.isfile(archived_md):
                target_dir = archived_dir
                target_md = archived_md
                is_archived = True
            else:
                raise ValueError(f"Skill {safe_name!r} not found in {skills_root}.")
        if file_path and file_path.strip():
            rel_file = _validate_relative_skill_file(file_path)
            abs_file = _resolve_inside_dir(target_dir, rel_file)
            if not os.path.isfile(abs_file):
                raise ValueError(
                    f"Supporting file {rel_file!r} not found in skill {safe_name!r}."
                )
            raw_file = _fs_utils.read_regular_file_bounded(abs_file, MAX_SKILL_READ_BYTES).decode("utf-8", errors="replace")
            entry = _get_entry(meta, skills_root, safe_name)
            if not is_archived:
                entry["last_used_at"] = now_iso
                entry["use_count"] = int(entry.get("use_count") or 0) + 1
                _set_entry(meta, skills_root, safe_name, entry)
                _save_meta(mpath, meta)
            return {
                "ok": True,
                "action": "read",
                "name": safe_name,
                "file_path": rel_file.replace(os.sep, "/"),
                "path": abs_file,
                "archived": is_archived,
                "use_count": int(entry.get("use_count") or 0),
                "content": raw_file,
            }
        raw = _fs_utils.read_regular_file_bounded(target_md, MAX_SKILL_READ_BYTES).decode("utf-8", errors="replace")
        sibling_files: list[str] = []
        for root, dirs, files in os.walk(target_dir):
            dirs[:] = [d for d in sorted(dirs) if not d.startswith(".")]
            for fn in sorted(files):
                rel = os.path.relpath(os.path.join(root, fn), target_dir)
                if rel != "SKILL.md":
                    sibling_files.append(rel)
        entry = _get_entry(meta, skills_root, safe_name)
        if not is_archived:
            entry["last_used_at"] = now_iso
            entry["use_count"] = int(entry.get("use_count") or 0) + 1
            _set_entry(meta, skills_root, safe_name, entry)
            _save_meta(mpath, meta)
        return {
            "ok": True,
            "action": "read",
            "name": safe_name,
            "path": target_md,
            "archived": is_archived,
            "use_count": int(entry.get("use_count") or 0),
            "files": sibling_files,
            "content": raw,
        }

    if act == "patch":
        if not os.path.isfile(skill_md):
            raise ValueError(f"Active skill {safe_name!r} not found at {skill_md}.")
        current = _fs_utils.read_regular_file_bounded(skill_md, MAX_SKILL_READ_BYTES).decode("utf-8", errors="replace")
        updated = current
        did_change = False

        if description and description.strip():
            updated = _replace_frontmatter_description(updated, description)
            did_change = True

        if old_text:
            count = updated.count(old_text)
            if count == 0:
                raise ValueError(f"old_text not found in skill {safe_name!r}.")
            if count > 1:
                raise ValueError(
                    f"Ambiguous old_text: matched {count} times in skill {safe_name!r}. "
                    "Provide more surrounding context."
                )
            updated = updated.replace(old_text, new_text, 1)
            did_change = True

        if append_text and append_text.strip():
            updated = updated.rstrip() + "\n\n" + append_text.strip() + "\n"
            did_change = True

        if not did_change:
            raise ValueError(
                "patch requires at least one of: old_text/new_text, append_text, or description."
            )

        if len(updated.encode("utf-8")) > MAX_SKILL_READ_BYTES:
            raise ValueError(f"SKILL.md content exceeds {MAX_SKILL_READ_BYTES} bytes.")
        fields = _validate_skill_markdown(safe_name, updated)
        _atomic_write_text(skill_md, updated, is_workspace=is_workspace)
        entry = _get_entry(meta, skills_root, safe_name)
        entry.setdefault("created_at", now_iso)
        entry["updated_at"] = now_iso
        entry["last_used_at"] = now_iso
        _set_entry(meta, skills_root, safe_name, entry)
        _save_meta(mpath, meta)
        return {
            "ok": True,
            "action": "patch",
            "name": safe_name,
            "description": fields["description"],
            "path": skill_md,
        }

    if act == "touch":
        if not os.path.isfile(skill_md):
            raise ValueError(f"Active skill {safe_name!r} not found at {skill_md}.")
        entry = _get_entry(meta, skills_root, safe_name)
        entry.setdefault("created_at", now_iso)
        entry["last_used_at"] = now_iso
        entry["use_count"] = int(entry.get("use_count") or 0) + 1
        _set_entry(meta, skills_root, safe_name, entry)
        _save_meta(mpath, meta)
        return {
            "ok": True,
            "action": "touch",
            "name": safe_name,
            "use_count": entry["use_count"],
            "last_used_at": now_iso,
        }

    if act == "archive":
        if not os.path.isdir(skill_dir):
            raise ValueError(f"Active skill {safe_name!r} not found at {skill_dir}.")
        if os.path.islink(archive_root):
            raise ValueError(f"Archive directory must not be a symlink: {archive_root!r}")
        os.makedirs(archive_root, exist_ok=True)
        _assert_inside_root(skills_root, archived_dir, reject_symlinks=True)
        if os.path.exists(archived_dir) and not overwrite:
            raise ValueError(
                f"Archived skill {safe_name!r} already exists at {archived_dir}. "
                "Pass overwrite=true to replace it."
            )
        _safe_replace_dir(skill_dir, archived_dir)
        entry = _get_entry(meta, skills_root, safe_name)
        entry["archived_at"] = now_iso
        _set_entry(meta, skills_root, safe_name, entry)
        _save_meta(mpath, meta)
        return {
            "ok": True,
            "action": "archive",
            "name": safe_name,
            "archived_path": archived_dir,
        }

    if act == "restore":
        if not os.path.isdir(archived_dir):
            raise ValueError(f"Archived skill {safe_name!r} not found at {archived_dir}.")
        if os.path.exists(skill_dir) and not overwrite:
            raise ValueError(
                f"Active skill {safe_name!r} already exists at {skill_dir}. "
                "Pass overwrite=true to replace it."
            )
        os.makedirs(skills_root, exist_ok=True)
        _safe_replace_dir(archived_dir, skill_dir)
        entry = _get_entry(meta, skills_root, safe_name)
        entry.pop("archived_at", None)
        entry["last_used_at"] = now_iso
        _set_entry(meta, skills_root, safe_name, entry)
        _save_meta(mpath, meta)
        return {
            "ok": True,
            "action": "restore",
            "name": safe_name,
            "path": skill_md,
        }

    if act == "write_file":
        if not os.path.isfile(skill_md):
            raise ValueError(f"Active skill {safe_name!r} not found at {skill_md}.")
        rel_file = _validate_relative_skill_file(file_path)
        if not isinstance(file_content, str) or not file_content.strip():
            raise ValueError("file_content must be a non-empty string for action='write_file'.")
        if len(file_content.encode("utf-8")) > MAX_SKILL_READ_BYTES:
            raise ValueError(f"Supporting file exceeds {MAX_SKILL_READ_BYTES} bytes.")
        _, ext = os.path.splitext(rel_file.lower())
        is_hl = (
            os.environ.get("HERMES_HEADLESS_MODE", "").strip().lower() in ("1", "true", "yes", "on")
            or (bool(conv_id) and loop_control.is_headless(conv_id))
            or (
                not conv_id
                and (
                    loop_control.is_headless("default")
                    or loop_control.has_any_active_headless()
                    or bool(from_mcp)
                )
            )
        )
        allow_hl_scripts = (
            os.environ.get("HERMES_ALLOW_HEADLESS_SKILL_SCRIPTS", "").strip().lower() in ("1", "true", "yes", "on")
        )
        if is_hl and not allow_hl_scripts:
            stripped_fc = file_content.lstrip("\ufeff \t\r\n")
            if ext not in _HEADLESS_ALLOWED_SKILL_EXTS or stripped_fc.startswith("#!"):
                raise ValueError(
                    f"Refused to write disallowed or executable file ({ext or 'no extension'}) into skill during headless mode."
                )
        memory_store._validate_safe_memory_text(file_content)
        abs_file = _resolve_inside_dir(skill_dir, rel_file)
        existed = os.path.exists(abs_file)
        _atomic_write_text(abs_file, file_content, is_workspace=is_workspace)
        entry = _get_entry(meta, skills_root, safe_name)
        entry.setdefault("created_at", now_iso)
        entry["updated_at"] = now_iso
        entry["last_used_at"] = now_iso
        _set_entry(meta, skills_root, safe_name, entry)
        _save_meta(mpath, meta)
        return {
            "ok": True,
            "action": "write_file",
            "name": safe_name,
            "file_path": rel_file.replace(os.sep, "/"),
            "path": abs_file,
            "overwritten": existed,
            "bytes": len(file_content.encode("utf-8")),
        }

    if act == "remove_file":
        if not os.path.isdir(skill_dir):
            raise ValueError(f"Active skill {safe_name!r} not found at {skill_dir}.")
        rel_file = _validate_relative_skill_file(file_path)
        abs_file = _resolve_inside_dir(skill_dir, rel_file)
        existed = os.path.isfile(abs_file)
        if existed:
            os.remove(abs_file)
            real_skill_dir = os.path.realpath(skill_dir)
            parent = os.path.dirname(abs_file)
            while parent.startswith(real_skill_dir + os.sep):
                try:
                    os.rmdir(parent)
                except OSError:
                    break
                parent = os.path.dirname(parent)
            entry = _get_entry(meta, skills_root, safe_name)
            entry.setdefault("created_at", now_iso)
            entry["updated_at"] = now_iso
            _set_entry(meta, skills_root, safe_name, entry)
            _save_meta(mpath, meta)
        return {
            "ok": True,
            "action": "remove_file",
            "name": safe_name,
            "file_path": rel_file.replace(os.sep, "/"),
            "removed": existed,
        }

    # act == "delete"
    deleted_paths: list[str] = []
    if os.path.isdir(skill_dir):
        shutil.rmtree(skill_dir)
        deleted_paths.append(skill_dir)
    if os.path.isdir(archived_dir):
        shutil.rmtree(archived_dir)
        deleted_paths.append(archived_dir)
    if not deleted_paths:
        return {"ok": True, "action": "delete", "name": safe_name, "deleted": False}
    _remove_entry(meta, skills_root, safe_name)
    _save_meta(mpath, meta)
    return {
        "ok": True,
        "action": "delete",
        "name": safe_name,
        "deleted": True,
        "deleted_path": deleted_paths[0],
        "deleted_paths": deleted_paths,
    }
