#!/usr/bin/env python3
"""Pure-stdlib dynamic cron job store and POSIX cron matcher for Hermes Kit.

Stores user-defined recurring jobs in `cron_jobs.json` so a single approved
`hermes-cron-daemon` sidecar can execute dynamic jobs created/paused/removed
via the `cron_manage` MCP tool or `/cron` Telegram command.
"""

from __future__ import annotations

import calendar
import datetime as dt
import json
import os
import re
import sys
import threading
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import memory_store  # noqa: E402

DEFAULT_CRON_JOBS_FILE = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/cron_jobs.json"
)
VALID_ACTIONS = {"list", "add", "update", "pause", "resume", "remove", "run_now"}
SHORTHANDS: dict[str, str] = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
}
_STORE_LOCK = threading.Lock()


def get_cron_jobs_path(jobs_path: Optional[str] = None) -> str:
    if jobs_path:
        return os.path.abspath(os.path.expanduser(jobs_path))
    env_path = os.environ.get("HERMES_CRON_JOBS_FILE", "").strip()
    if env_path:
        return os.path.abspath(os.path.expanduser(env_path))
    return os.path.abspath(DEFAULT_CRON_JOBS_FILE)


def _now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def _now_iso() -> str:
    return _now_utc().isoformat()


def _validate_slug(raw: str) -> str:
    clean = (raw or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", clean):
        raise ValueError(
            f"Invalid job id {raw!r}: use lowercase letters, digits, '-' or '_' (max 64 chars)."
        )
    return clean


def _slugify_name(name: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", (name or "").strip().lower()).strip("-_")
    slug = re.sub(r"-{2,}", "-", slug)
    if not slug:
        slug = f"job-{int(_now_utc().timestamp())}"
    return slug[:64]


def _parse_tz(tz_name: str) -> dt.tzinfo:
    clean = (tz_name or "UTC").strip()
    upper = clean.upper()
    if upper in ("UTC", "Z", "GMT"):
        return dt.timezone.utc
    offset_match = re.fullmatch(r"(?:UTC|GMT)?([+-])(\d{1,2})(?::?(\d{2}))?", clean, re.I)
    if offset_match:
        sign = 1 if offset_match.group(1) == "+" else -1
        hours = int(offset_match.group(2))
        minutes = int(offset_match.group(3) or "0")
        if hours > 23 or minutes > 59:
            raise ValueError(f"Invalid timezone offset: {tz_name!r}")
        return dt.timezone(dt.timedelta(hours=sign * hours, minutes=sign * minutes))
    try:
        return ZoneInfo(clean)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Unknown timezone {tz_name!r}: {exc}") from exc


def _parse_field(field: str, min_val: int, max_val: int, is_dow: bool = False) -> tuple[set[int], bool]:
    raw = (field or "").strip()
    if not raw:
        raise ValueError("Empty cron field.")
    if raw == "*":
        values = set(range(min_val, 7 if is_dow else max_val + 1))
        return values, True

    values: set[int] = set()
    for part in raw.split(","):
        token = part.strip()
        if not token:
            raise ValueError(f"Invalid cron field segment in {field!r}.")
        step = 1
        if "/" in token:
            base, step_str = token.split("/", 1)
            if not step_str.isdigit() or int(step_str) <= 0:
                raise ValueError(f"Invalid cron step {step_str!r} in {field!r}.")
            step = int(step_str)
        else:
            base = token

        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            s_str, e_str = base.split("-", 1)
            if not s_str.isdigit() or not e_str.isdigit():
                raise ValueError(f"Invalid cron range {base!r} in {field!r}.")
            start, end = int(s_str), int(e_str)
        else:
            if not base.isdigit():
                raise ValueError(f"Invalid cron value {base!r} in {field!r}.")
            start = end = int(base)

        if start < min_val or end > max_val or start > end:
            raise ValueError(
                f"Cron value {base!r} out of range [{min_val}..{max_val}] in {field!r}."
            )
        for v in range(start, end + 1, step):
            if is_dow and v == 7:
                values.add(0)
            else:
                values.add(v)

    if not values:
        raise ValueError(f"Cron field {field!r} resolved to an empty set.")
    return values, False


def parse_cron_expr(expr: str) -> dict[str, Any]:
    raw = (expr or "").strip()
    if not raw:
        raise ValueError("Cron expression must not be empty.")

    tz_name = "UTC"
    body = raw
    if body.startswith("CRON_TZ="):
        parts = body.split(None, 1)
        if len(parts) < 2:
            raise ValueError(f"Invalid CRON_TZ expression {expr!r}: missing schedule.")
        tz_name = parts[0].split("=", 1)[1].strip() or "UTC"
        body = parts[1].strip()

    tzinfo = _parse_tz(tz_name)
    lower = body.lower()
    if lower in SHORTHANDS:
        body = SHORTHANDS[lower]

    fields = body.split()
    if len(fields) != 5:
        raise ValueError(
            f"Invalid cron expression {expr!r}: expected 5 fields (minute hour dom month dow)."
        )

    minutes, _ = _parse_field(fields[0], 0, 59)
    hours, _ = _parse_field(fields[1], 0, 23)
    doms, dom_star = _parse_field(fields[2], 1, 31)
    months, _ = _parse_field(fields[3], 1, 12)
    dows, dow_star = _parse_field(fields[4], 0, 7, is_dow=True)

    return {
        "expr": raw,
        "tz_name": tz_name,
        "tzinfo": tzinfo,
        "minutes": minutes,
        "hours": hours,
        "doms": doms,
        "dom_star": dom_star,
        "months": months,
        "dows": dows,
        "dow_star": dow_star,
    }


def _to_tz(when: dt.datetime, tzinfo: dt.tzinfo) -> dt.datetime:
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return when.astimezone(tzinfo)


def _day_matches(spec: dict[str, Any], year: int, month: int, day: int) -> bool:
    dom_ok = day in spec["doms"]
    # Python weekday(): Mon=0..Sun=6 -> POSIX dow: Sun=0, Mon=1..Sat=6
    posix_dow = (dt.date(year, month, day).weekday() + 1) % 7
    dow_ok = posix_dow in spec["dows"]
    if not spec["dom_star"] and not spec["dow_star"]:
        return dom_ok or dow_ok
    return dom_ok and dow_ok


def cron_matches(expr: str, when: dt.datetime) -> bool:
    spec = parse_cron_expr(expr)
    local = _to_tz(when, spec["tzinfo"])
    if local.month not in spec["months"]:
        return False
    if not _day_matches(spec, local.year, local.month, local.day):
        return False
    return local.hour in spec["hours"] and local.minute in spec["minutes"]


def minute_slot(expr: str, when: dt.datetime) -> str:
    spec = parse_cron_expr(expr)
    local = _to_tz(when, spec["tzinfo"])
    return local.strftime("%Y-%m-%dT%H:%M")


def next_run_time(expr: str, after: Optional[dt.datetime] = None) -> Optional[dt.datetime]:
    spec = parse_cron_expr(expr)
    tzinfo = spec["tzinfo"]
    base = _to_tz(after or _now_utc(), tzinfo)
    # Advance strictly to the next full minute
    candidate = base.replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
    max_year = candidate.year + 4
    min_hour = min(spec["hours"])
    min_minute = min(spec["minutes"])

    while candidate.year <= max_year:
        if candidate.month not in spec["months"]:
            if candidate.month == 12:
                candidate = dt.datetime(candidate.year + 1, 1, 1, 0, 0, tzinfo=tzinfo)
            else:
                candidate = dt.datetime(candidate.year, candidate.month + 1, 1, 0, 0, tzinfo=tzinfo)
            continue

        if not _day_matches(spec, candidate.year, candidate.month, candidate.day):
            days_in_month = calendar.monthrange(candidate.year, candidate.month)[1]
            if candidate.day < days_in_month:
                candidate = dt.datetime(
                    candidate.year, candidate.month, candidate.day + 1, 0, 0, tzinfo=tzinfo
                )
            elif candidate.month == 12:
                candidate = dt.datetime(candidate.year + 1, 1, 1, 0, 0, tzinfo=tzinfo)
            else:
                candidate = dt.datetime(candidate.year, candidate.month + 1, 1, 0, 0, tzinfo=tzinfo)
            continue

        if candidate.hour not in spec["hours"]:
            next_hours = [h for h in spec["hours"] if h > candidate.hour]
            if next_hours:
                candidate = candidate.replace(hour=min(next_hours), minute=min_minute)
            else:
                nxt = (candidate + dt.timedelta(days=1)).replace(hour=min_hour, minute=min_minute)
                candidate = nxt
            continue

        if candidate.minute not in spec["minutes"]:
            next_mins = [m for m in spec["minutes"] if m > candidate.minute]
            if next_mins:
                candidate = candidate.replace(minute=min(next_mins))
            else:
                candidate = (candidate + dt.timedelta(hours=1)).replace(minute=min_minute)
            continue

        return candidate
    return None


def _load_jobs(path: str) -> list[dict[str, Any]]:
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("jobs"), list):
            return [j for j in data["jobs"] if isinstance(j, dict)]
        if isinstance(data, list):
            return [j for j in data if isinstance(j, dict)]
    except Exception:
        return []
    return []


def _save_jobs(path: str, jobs: list[dict[str, Any]]) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "jobs": jobs}, fh, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def _enrich_job(job: dict[str, Any], now: dt.datetime) -> dict[str, Any]:
    out = dict(job)
    if out.get("enabled", True):
        try:
            nxt = next_run_time(str(out.get("cron") or ""), after=now)
            out["next_run_at"] = nxt.isoformat() if nxt else ""
        except ValueError:
            out["next_run_at"] = ""
    else:
        out["next_run_at"] = ""
    return out


def _normalize_chat_id(val: Any) -> str:
    if val is None or val == "":
        return ""
    text = str(val).strip()
    if not text:
        return ""
    try:
        return str(int(text))
    except ValueError as exc:
        raise ValueError(
            f"Invalid notify_telegram_chat_id {val!r}: expected numeric chat ID."
        ) from exc


def manage_cron(
    action: str,
    id: str = "",  # noqa: A002
    name: str = "",
    cron: str = "",
    prompt: str = "",
    model: str = "",
    notify_telegram_chat_id: Any = None,
    enabled: Optional[bool] = None,
    jobs_path: Optional[str] = None,
) -> dict[str, Any]:
    act = (action or "").strip().lower()
    if act not in VALID_ACTIONS:
        raise ValueError(f"Invalid action {action!r}: expected one of {sorted(VALID_ACTIONS)}.")

    path = get_cron_jobs_path(jobs_path)
    now = _now_utc()
    now_iso = now.isoformat()

    with _STORE_LOCK:
        jobs = _load_jobs(path)

        if act == "list":
            enriched = [_enrich_job(j, now) for j in jobs]
            return {
                "ok": True,
                "action": "list",
                "jobs_file": path,
                "count": len(enriched),
                "enabled_count": sum(1 for j in enriched if j.get("enabled", True)),
                "jobs": enriched,
            }

        if act == "add":
            clean_name = (name or id or "").strip()
            if not clean_name:
                raise ValueError("name (or id) is required for action='add'.")
            job_id = _validate_slug(id) if (id and id.strip()) else _slugify_name(clean_name)
            if any(str(j.get("id")) == job_id for j in jobs):
                raise ValueError(f"Cron job {job_id!r} already exists. Use action='update'.")
            clean_cron = (cron or "").strip()
            parse_cron_expr(clean_cron)
            clean_prompt = (prompt or "").strip()
            if not clean_prompt:
                raise ValueError("prompt is required for action='add'.")
            memory_store._validate_safe_memory_text(clean_prompt)
            chat_id = _normalize_chat_id(notify_telegram_chat_id)
            job: dict[str, Any] = {
                "id": job_id,
                "name": clean_name,
                "cron": clean_cron,
                "prompt": clean_prompt,
                "model": (model or "").strip(),
                "notify_telegram_chat_id": chat_id,
                "enabled": True if enabled is None else bool(enabled),
                "created_at": now_iso,
                "updated_at": now_iso,
                "last_run_at": "",
                "last_slot": "",
                "last_status": "",
                "last_conv_id": "",
                "last_error": "",
                "run_count": 0,
                "run_now_requested_at": "",
            }
            jobs.append(job)
            _save_jobs(path, jobs)
            return {
                "ok": True,
                "action": "add",
                "jobs_file": path,
                "job": _enrich_job(job, now),
            }

        job_id = _validate_slug(id)
        idx = next((i for i, j in enumerate(jobs) if str(j.get("id")) == job_id), -1)
        if idx == -1:
            raise ValueError(f"Cron job {job_id!r} not found.")
        job = dict(jobs[idx])

        if act == "remove":
            jobs.pop(idx)
            _save_jobs(path, jobs)
            return {"ok": True, "action": "remove", "id": job_id, "removed": True}

        if act == "pause":
            job["enabled"] = False
            job["updated_at"] = now_iso
        elif act == "resume":
            job["enabled"] = True
            job["updated_at"] = now_iso
        elif act == "run_now":
            job["run_now_requested_at"] = now_iso
            job["updated_at"] = now_iso
        else:  # update
            if name and name.strip():
                job["name"] = name.strip()
            if cron and cron.strip():
                parse_cron_expr(cron.strip())
                job["cron"] = cron.strip()
            if prompt and prompt.strip():
                memory_store._validate_safe_memory_text(prompt.strip())
                job["prompt"] = prompt.strip()
            if model is not None:
                job["model"] = str(model).strip()
            if notify_telegram_chat_id is not None:
                job["notify_telegram_chat_id"] = _normalize_chat_id(notify_telegram_chat_id)
            if enabled is not None:
                job["enabled"] = bool(enabled)
            job["updated_at"] = now_iso

        jobs[idx] = job
        _save_jobs(path, jobs)
        return {
            "ok": True,
            "action": act,
            "jobs_file": path,
            "job": _enrich_job(job, now),
        }


def get_due_jobs(
    now: Optional[dt.datetime] = None,
    jobs_path: Optional[str] = None,
) -> list[tuple[dict[str, Any], str, bool]]:
    """Return list of `(job, slot, is_manual_run_now)` due to execute at `now`."""
    path = get_cron_jobs_path(jobs_path)
    current = now or _now_utc()
    due: list[tuple[dict[str, Any], str, bool]] = []
    with _STORE_LOCK:
        jobs = _load_jobs(path)
    for job in jobs:
        if job.get("run_now_requested_at"):
            manual_slot = f"manual:{job['run_now_requested_at']}"
            due.append((dict(job), manual_slot, True))
            continue
        if not job.get("enabled", True):
            continue
        expr = str(job.get("cron") or "").strip()
        if not expr:
            continue
        try:
            if cron_matches(expr, current):
                slot = minute_slot(expr, current)
                if slot != str(job.get("last_slot") or ""):
                    due.append((dict(job), slot, False))
        except ValueError:
            continue
    return due


def record_job_result(
    job_id: str,
    slot: str,
    status: str,
    conv_id: str = "",
    error: str = "",
    jobs_path: Optional[str] = None,
) -> None:
    path = get_cron_jobs_path(jobs_path)
    now_iso = _now_iso()
    with _STORE_LOCK:
        jobs = _load_jobs(path)
        for idx, job in enumerate(jobs):
            if str(job.get("id")) != job_id:
                continue
            updated = dict(job)
            updated["last_run_at"] = now_iso
            updated["last_status"] = str(status or "")
            updated["last_conv_id"] = str(conv_id or "")
            updated["last_error"] = str(error or "")[:500]
            updated["run_count"] = int(updated.get("run_count") or 0) + 1
            if slot.startswith("manual:"):
                updated["run_now_requested_at"] = ""
            else:
                updated["last_slot"] = slot
            updated["updated_at"] = now_iso
            jobs[idx] = updated
            _save_jobs(path, jobs)
            return
