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

import memory_store  # noqa: E402

DEFAULT_GLOBAL_SKILLS_DIR = os.path.expanduser("~/.gemini/config/skills")
DEFAULT_META_PATH = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/skills_meta.json"
)
ARCHIVE_DIR_NAME = ".archive"
DEFAULT_STALE_DAYS = 14
DEFAULT_ARCHIVE_DAYS = 30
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
        return os.path.join(ws, ".agents", "skills")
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
        resolved = os.path.abspath(os.path.expanduser(skills_dir))
        if resolved != os.path.abspath(DEFAULT_GLOBAL_SKILLS_DIR):
            return os.path.join(resolved, ".hermes_skills_meta.json")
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


def _resolve_inside_dir(base_dir: str, rel_path: str) -> str:
    real_base = os.path.realpath(base_dir)
    candidate = os.path.realpath(os.path.join(real_base, rel_path))
    if candidate == real_base or not candidate.startswith(real_base + os.sep):
        raise ValueError(f"Resolved path escapes skill directory: {rel_path!r}")
    return candidate


def _parse_frontmatter(content: str) -> tuple[dict[str, str], str, str]:
    """Return (fields, raw_frontmatter, body) from SKILL.md markdown."""
    text = (content or "").replace("\r\n", "\n")
    if not text.startswith("---\n"):
        raise ValueError("SKILL.md must start with YAML frontmatter ('---').")
    end_idx = text.find("\n---", 4)
    if end_idx == -1:
        raise ValueError("SKILL.md frontmatter is missing closing '---'.")
    fm_block = text[4:end_idx]
    after = text[end_idx + 4 :]
    if after.startswith("\n"):
        after = after[1:]
    fields: dict[str, str] = {}
    lines = fm_block.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        match = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        if not match:
            i += 1
            continue
        key = match.group(1).strip()
        val = match.group(2).strip()
        if val in (">-", ">", "|-", "|"):
            block_lines: list[str] = []
            i += 1
            while i < len(lines):
                nxt = lines[i]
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
        if (val.startswith('"') and val.endswith('"')) or (
            val.startswith("'") and val.endswith("'")
        ):
            val = val[1:-1]
        fields[key] = val.strip()
        i += 1
    return fields, fm_block, after


def _validate_skill_markdown(name: str, content: str) -> dict[str, str]:
    text = (content or "").strip()
    if not text:
        raise ValueError("SKILL.md content must not be empty.")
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
    text = content.replace("\r\n", "\n")
    end_idx = text.find("\n---", 4)
    if not text.startswith("---\n") or end_idx == -1:
        raise ValueError("SKILL.md is missing valid YAML frontmatter.")
    fm_lines = text[4:end_idx].split("\n")
    rest = text[end_idx:]
    new_fm_lines: list[str] = []
    i = 0
    replaced = False
    while i < len(fm_lines):
        line = fm_lines[i]
        if re.match(r"^description\s*:", line):
            new_fm_lines.append(f"description: {_yaml_escape_scalar(clean_desc)}")
            replaced = True
            val = line.split(":", 1)[1].strip()
            i += 1
            if val in (">-", ">", "|-", "|"):
                while i < len(fm_lines) and (
                    fm_lines[i].startswith(" ")
                    or fm_lines[i].startswith("\t")
                    or not fm_lines[i].strip()
                ):
                    i += 1
            continue
        new_fm_lines.append(line)
        i += 1
    if not replaced:
        new_fm_lines.append(f"description: {_yaml_escape_scalar(clean_desc)}")
    return "---\n" + "\n".join(new_fm_lines) + rest


def _load_meta(meta_path: str) -> dict[str, Any]:
    if not os.path.isfile(meta_path):
        return {}
    try:
        with open(meta_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_meta(meta_path: str, meta: dict[str, Any]) -> None:
    parent = os.path.dirname(meta_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{meta_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=2)
    os.replace(tmp_path, meta_path)


def _atomic_write_text(path: str, text: str) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp_path, path)


def _meta_key(skills_root: str, name: str) -> str:
    return f"{skills_root}::{name}"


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
    for name in sorted(os.listdir(root)):
        if name.startswith("."):
            continue
        skill_dir = os.path.join(root, name)
        skill_md = os.path.join(skill_dir, "SKILL.md")
        if not os.path.isdir(skill_dir) or not os.path.isfile(skill_md):
            continue
        description = ""
        try:
            with open(skill_md, "r", encoding="utf-8", errors="replace") as fh:
                raw = fh.read()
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
    now = _now_dt()
    now_iso = now.isoformat()
    meta = _load_meta(mpath)

    if act == "list":
        active_items = _scan_skills_dir(
            skills_root, meta, skills_root, False, safe_stale, safe_archive, now
        )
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
        if not dry_run and candidates:
            os.makedirs(archive_root, exist_ok=True)
            for cname in candidates:
                src = os.path.join(skills_root, cname)
                dst = os.path.join(archive_root, cname)
                if os.path.exists(dst):
                    shutil.rmtree(dst)
                shutil.move(src, dst)
                entry = _get_entry(meta, skills_root, cname)
                entry["archived_at"] = now_iso
                _set_entry(meta, skills_root, cname, entry)
                archived_now.append(cname)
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
        fields = _validate_skill_markdown(safe_name, final_content)
        _atomic_write_text(skill_md, final_content)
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
            with open(abs_file, "r", encoding="utf-8", errors="replace") as fh:
                raw_file = fh.read()
            entry = _get_entry(meta, skills_root, safe_name)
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
                "use_count": entry["use_count"],
                "content": raw_file,
            }
        with open(target_md, "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
        sibling_files: list[str] = []
        for root, dirs, files in os.walk(target_dir):
            dirs[:] = [d for d in sorted(dirs) if not d.startswith(".")]
            for fn in sorted(files):
                rel = os.path.relpath(os.path.join(root, fn), target_dir)
                if rel != "SKILL.md":
                    sibling_files.append(rel)
        entry = _get_entry(meta, skills_root, safe_name)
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
            "use_count": entry["use_count"],
            "files": sibling_files,
            "content": raw,
        }

    if act == "patch":
        if not os.path.isfile(skill_md):
            raise ValueError(f"Active skill {safe_name!r} not found at {skill_md}.")
        with open(skill_md, "r", encoding="utf-8", errors="replace") as fh:
            current = fh.read()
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

        fields = _validate_skill_markdown(safe_name, updated)
        _atomic_write_text(skill_md, updated)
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
        os.makedirs(archive_root, exist_ok=True)
        if os.path.exists(archived_dir):
            shutil.rmtree(archived_dir)
        shutil.move(skill_dir, archived_dir)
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
        if os.path.exists(skill_dir):
            shutil.rmtree(skill_dir)
        os.makedirs(skills_root, exist_ok=True)
        shutil.move(archived_dir, skill_dir)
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
        memory_store._validate_safe_memory_text(file_content)
        abs_file = _resolve_inside_dir(skill_dir, rel_file)
        existed = os.path.exists(abs_file)
        _atomic_write_text(abs_file, file_content)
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
    deleted_from = ""
    if os.path.isdir(skill_dir):
        shutil.rmtree(skill_dir)
        deleted_from = skill_dir
    elif os.path.isdir(archived_dir):
        shutil.rmtree(archived_dir)
        deleted_from = archived_dir
    if not deleted_from:
        return {"ok": True, "action": "delete", "name": safe_name, "deleted": False}
    _remove_entry(meta, skills_root, safe_name)
    _save_meta(mpath, meta)
    return {
        "ok": True,
        "action": "delete",
        "name": safe_name,
        "deleted": True,
        "deleted_path": deleted_from,
    }
