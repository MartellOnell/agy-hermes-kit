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
import shutil
import sys
import uuid
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import _fs_utils  # noqa: E402
import memory_store  # noqa: E402

_VALID_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
MAX_PROMPT_CHARS = 16_000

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


def _parse_iso_utc(value: str) -> Optional[dt.datetime]:
    raw = (value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except (ValueError, OverflowError):
        return None


def _parse_run_at(value: str, now: dt.datetime) -> str:
    raw = (value or "").strip()
    if not raw:
        raise ValueError("run_at must not be empty.")
    rel = re.fullmatch(r"\+([0-9]+)\s*([mhd])", raw, flags=re.I | re.ASCII)
    if rel:
        amount = int(rel.group(1))
        if amount <= 0:
            raise ValueError(f"Invalid relative run_at {value!r}: duration must be > 0.")
        unit = rel.group(2).lower()
        try:
            if unit == "m":
                target = now + dt.timedelta(minutes=amount)
            elif unit == "h":
                target = now + dt.timedelta(hours=amount)
            else:
                target = now + dt.timedelta(days=amount)
        except OverflowError as exc:
            raise ValueError(f"Relative run_at duration too large: {value!r}") from exc
        return target.astimezone(dt.timezone.utc).replace(microsecond=0).isoformat()
    parsed = _parse_iso_utc(raw)
    if parsed is None:
        raise ValueError(
            f"Invalid run_at {value!r}: expected ISO-8601 datetime or relative duration (+30m, +2h, +1d)."
        )
    return parsed.replace(microsecond=0).isoformat()


def _clamp_catch_up_window(val: Any) -> int:
    if val is None or val == "":
        return 60
    if isinstance(val, bool):
        raise ValueError(f"Invalid catch_up_window_m {val!r}: expected integer minutes.")
    try:
        num = int(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid catch_up_window_m {val!r}: expected integer minutes.") from exc
    return max(1, min(1440, num))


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
        slug = f"job-{int(_now_utc().timestamp())}-{uuid.uuid4().hex[:4]}"
    return slug[:64]


def _parse_tz(tz_name: str) -> dt.tzinfo:
    clean = (tz_name or "UTC").strip()
    upper = clean.upper()
    if upper in ("UTC", "Z", "GMT"):
        return dt.timezone.utc
    offset_match = re.fullmatch(r"(?:UTC|GMT)?([+-])([0-9]{1,2})(?::?([0-9]{2}))?", clean, re.I | re.ASCII)
    if offset_match:
        sign = 1 if offset_match.group(1) == "+" else -1
        hours = int(offset_match.group(2))
        minutes = int(offset_match.group(3) or "0")
        if hours > 23 or minutes > 59:
            raise ValueError(f"Invalid timezone offset: {tz_name!r}")
        return dt.timezone(dt.timedelta(hours=sign * hours, minutes=sign * minutes))
    try:
        return ZoneInfo(clean)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Unknown timezone {tz_name!r}: {exc}") from exc


def _is_ascii_digits(s: str) -> bool:
    return bool(s) and s.isascii() and s.isdigit()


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
            if not _is_ascii_digits(step_str) or int(step_str) <= 0:
                raise ValueError(f"Invalid cron step {step_str!r} in {field!r}.")
            step = int(step_str)
        else:
            base = token

        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            s_str, e_str = base.split("-", 1)
            if not _is_ascii_digits(s_str) or not _is_ascii_digits(e_str):
                raise ValueError(f"Invalid cron range {base!r} in {field!r}.")
            start, end = int(s_str), int(e_str)
        else:
            if not _is_ascii_digits(base):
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
    return local.strftime("%Y-%m-%dT%H:%M%z")


def next_run_time(expr: str, after: Optional[dt.datetime] = None) -> Optional[dt.datetime]:
    spec = parse_cron_expr(expr)
    tzinfo = spec["tzinfo"]
    base_utc = (after or _now_utc())
    if base_utc.tzinfo is None:
        base_utc = base_utc.replace(tzinfo=dt.timezone.utc)
    else:
        base_utc = base_utc.astimezone(dt.timezone.utc)
    # Advance strictly in UTC so DST fall-back hours are not skipped
    utc_cand = base_utc.replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
    max_year = utc_cand.astimezone(tzinfo).year + 4

    while utc_cand.astimezone(tzinfo).year <= max_year:
        local = utc_cand.astimezone(tzinfo)
        if local.month not in spec["months"]:
            next_month = 1 if local.month == 12 else local.month + 1
            next_year = local.year + (1 if local.month == 12 else 0)
            utc_cand = dt.datetime(next_year, next_month, 1, 0, 0, tzinfo=tzinfo).astimezone(dt.timezone.utc)
            continue

        if not _day_matches(spec, local.year, local.month, local.day):
            days_in_month = calendar.monthrange(local.year, local.month)[1]
            if local.day < days_in_month:
                nxt_local = dt.datetime(local.year, local.month, local.day + 1, 0, 0, tzinfo=tzinfo)
            elif local.month == 12:
                nxt_local = dt.datetime(local.year + 1, 1, 1, 0, 0, tzinfo=tzinfo)
            else:
                nxt_local = dt.datetime(local.year, local.month + 1, 1, 0, 0, tzinfo=tzinfo)
            nxt_utc = nxt_local.astimezone(dt.timezone.utc)
            utc_cand = nxt_utc if nxt_utc > utc_cand else (utc_cand + dt.timedelta(hours=1))
            continue

        if local.hour not in spec["hours"]:
            utc_cand = utc_cand + dt.timedelta(minutes=(60 - local.minute))
            continue

        if local.minute not in spec["minutes"]:
            utc_cand = utc_cand + dt.timedelta(minutes=1)
            continue

        return local
    return None


def _backup_corrupt_jobs(path: str) -> None:
    try:
        if os.path.isfile(path) and not os.path.islink(path) and os.path.getsize(path) > 0:
            ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            bak = f"{path}.corrupt.{ts}.{uuid.uuid4().hex[:4]}.bak"
            shutil.copy2(path, bak)
            sys.stderr.write(f"[hermes-cron-store] Backed up corrupt jobs file to {bak}\n")
    except OSError:
        pass


def _load_jobs(path: str, *, backup_corrupt: bool = False) -> list[dict[str, Any]]:
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("jobs"), list):
            return [j for j in data["jobs"] if isinstance(j, dict)]
        if isinstance(data, list):
            return [j for j in data if isinstance(j, dict)]
        if backup_corrupt:
            _backup_corrupt_jobs(path)
        return []
    except (json.JSONDecodeError, UnicodeDecodeError):
        if backup_corrupt:
            _backup_corrupt_jobs(path)
        return []
    except FileNotFoundError:
        return []
    except OSError:
        if backup_corrupt:
            raise
        return []


def _save_jobs(path: str, jobs: list[dict[str, Any]]) -> None:
    _fs_utils.atomic_write_json(path, {"version": 1, "jobs": jobs}, mode=0o600)


def _enrich_job(job: dict[str, Any], now: dt.datetime) -> dict[str, Any]:
    out = dict(job)
    out.setdefault("run_at", "")
    out.setdefault("one_shot", False)
    out.setdefault("delete_after_run", False)
    out.setdefault("catch_up", False)
    out.setdefault("catch_up_window_m", 60)
    out.setdefault("last_reply_preview", "")
    if not out.get("enabled", True):
        out["next_run_at"] = ""
    else:
        cand_ra = ""
        cand_ra_dt: Optional[dt.datetime] = None
        if out.get("run_at") and str(out.get("last_once_slot") or out.get("last_slot") or "") != f"once:{out['run_at']}":
            cand_ra = str(out["run_at"])
            cand_ra_dt = _parse_iso_utc(cand_ra)
        cand_cron = ""
        cand_cron_dt: Optional[dt.datetime] = None
        if out.get("cron"):
            try:
                nxt = next_run_time(str(out.get("cron") or ""), after=now)
                if nxt:
                    cand_cron = nxt.isoformat()
                    cand_cron_dt = nxt.astimezone(dt.timezone.utc)
            except ValueError:
                pass
        if cand_ra and cand_cron:
            if cand_ra_dt is not None and cand_cron_dt is not None and cand_cron_dt < cand_ra_dt:
                out["next_run_at"] = cand_cron
            else:
                out["next_run_at"] = cand_ra
        else:
            out["next_run_at"] = cand_ra or cand_cron
    return out


def _normalize_chat_id(val: Any) -> str:
    if val is None or val == "":
        return ""
    if isinstance(val, bool):
        raise ValueError(f"Invalid notify_telegram_chat_id {val!r}: expected numeric chat ID.")
    text = str(val).strip()
    if not text:
        return ""
    try:
        num = int(text)
    except ValueError as exc:
        raise ValueError(
            f"Invalid notify_telegram_chat_id {val!r}: expected numeric chat ID."
        ) from exc
    if num == 0:
        raise ValueError("Invalid notify_telegram_chat_id: must be non-zero.")
    return str(num)


def manage_cron(
    action: str,
    id: str = "",  # noqa: A002
    name: str = "",
    cron: Optional[str] = None,
    prompt: str = "",
    model: Optional[str] = None,
    notify_telegram_chat_id: Any = None,
    enabled: Optional[bool] = None,
    run_at: Optional[str] = None,
    one_shot: Optional[bool] = None,
    delete_after_run: Optional[bool] = None,
    catch_up: Optional[bool] = None,
    catch_up_window_m: Optional[int] = None,
    jobs_path: Optional[str] = None,
) -> dict[str, Any]:
    act = (action or "").strip().lower()
    if act not in VALID_ACTIONS:
        raise ValueError(f"Invalid action {action!r}: expected one of {sorted(VALID_ACTIONS)}.")

    path = get_cron_jobs_path(jobs_path)
    now = _now_utc()
    now_iso = now.isoformat()

    with _fs_utils.file_lock(path):
        jobs = _load_jobs(path, backup_corrupt=(act != "list"))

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
            if len(clean_name) > 200:
                raise ValueError("name must not exceed 200 characters.")
            memory_store._validate_safe_memory_text(clean_name)
            job_id = _validate_slug(id) if (id and id.strip()) else _slugify_name(clean_name)
            if any(str(j.get("id")) == job_id for j in jobs):
                raise ValueError(f"Cron job {job_id!r} already exists. Use action='update'.")
            clean_cron = (cron or "").strip()
            clean_run_at = ""
            if run_at is not None and str(run_at).strip():
                clean_run_at = _parse_run_at(str(run_at).strip(), now)
            if not clean_cron and not clean_run_at:
                raise ValueError("Either 'cron' or 'run_at' is required for action='add'.")
            if clean_cron:
                parse_cron_expr(clean_cron)
            clean_prompt = (prompt or "").strip()
            if not clean_prompt:
                raise ValueError("prompt is required for action='add'.")
            if len(clean_prompt) > MAX_PROMPT_CHARS:
                raise ValueError(f"prompt must not exceed {MAX_PROMPT_CHARS} characters.")
            memory_store._validate_safe_memory_text(clean_prompt)
            clean_model = (model or "").strip()
            if clean_model and not _VALID_MODEL_RE.fullmatch(clean_model):
                raise ValueError(f"Invalid model identifier: {clean_model!r}")
            chat_id = _normalize_chat_id(notify_telegram_chat_id)
            is_one_shot = (bool(clean_run_at) and not bool(clean_cron)) if one_shot is None else bool(one_shot)
            job: dict[str, Any] = {
                "id": job_id,
                "name": clean_name,
                "cron": clean_cron,
                "run_at": clean_run_at,
                "one_shot": is_one_shot,
                "delete_after_run": bool(delete_after_run) if delete_after_run is not None else False,
                "catch_up": bool(catch_up) if catch_up is not None else False,
                "catch_up_window_m": _clamp_catch_up_window(catch_up_window_m),
                "prompt": clean_prompt,
                "model": clean_model,
                "notify_telegram_chat_id": chat_id,
                "enabled": True if enabled is None else bool(enabled),
                "created_at": now_iso,
                "updated_at": now_iso,
                "last_run_at": "",
                "last_slot": "",
                "last_once_slot": "",
                "last_status": "",
                "last_conv_id": "",
                "last_error": "",
                "last_reply_preview": "",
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
            if not str(job.get("cron") or "").strip() and not str(job.get("run_at") or "").strip():
                raise ValueError("Cron job must keep at least one of 'cron' or 'run_at'.")
            job["updated_at"] = now_iso
        elif act == "resume":
            job["enabled"] = True
            if not str(job.get("cron") or "").strip() and not str(job.get("run_at") or "").strip():
                raise ValueError("Cron job must keep at least one of 'cron' or 'run_at'.")
            job["updated_at"] = now_iso
        elif act == "run_now":
            job["run_now_requested_at"] = now_iso
            if not str(job.get("cron") or "").strip() and not str(job.get("run_at") or "").strip():
                raise ValueError("Cron job must keep at least one of 'cron' or 'run_at'.")
            job["updated_at"] = now_iso
        else:  # update
            if name and name.strip():
                n_clean = name.strip()
                if len(n_clean) > 200:
                    raise ValueError("name must not exceed 200 characters.")
                memory_store._validate_safe_memory_text(n_clean)
                job["name"] = n_clean
            if cron is not None:
                c_clean = str(cron).strip()
                if c_clean:
                    parse_cron_expr(c_clean)
                job["cron"] = c_clean
            if prompt and prompt.strip():
                p_clean = prompt.strip()
                if len(p_clean) > MAX_PROMPT_CHARS:
                    raise ValueError(f"prompt must not exceed {MAX_PROMPT_CHARS} characters.")
                memory_store._validate_safe_memory_text(p_clean)
                job["prompt"] = p_clean
            if model is not None:
                clean_model = str(model).strip()
                if clean_model and not _VALID_MODEL_RE.fullmatch(clean_model):
                    raise ValueError(f"Invalid model identifier: {clean_model!r}")
                job["model"] = clean_model
            if notify_telegram_chat_id is not None:
                job["notify_telegram_chat_id"] = _normalize_chat_id(notify_telegram_chat_id)
            if enabled is not None:
                job["enabled"] = bool(enabled)
            if run_at is not None:
                stripped_ra = str(run_at).strip()
                new_ra = _parse_run_at(stripped_ra, now) if stripped_ra else ""
                if new_ra != str(job.get("run_at") or ""):
                    job["last_once_slot"] = ""
                    if str(job.get("last_slot") or "").startswith("once:"):
                        job["last_slot"] = ""
                job["run_at"] = new_ra
            if one_shot is not None:
                job["one_shot"] = bool(one_shot)
            if delete_after_run is not None:
                job["delete_after_run"] = bool(delete_after_run)
            if catch_up is not None:
                job["catch_up"] = bool(catch_up)
            if catch_up_window_m is not None:
                job["catch_up_window_m"] = _clamp_catch_up_window(catch_up_window_m)
            if not str(job.get("cron") or "").strip() and not str(job.get("run_at") or "").strip():
                raise ValueError("Cron job must keep at least one of 'cron' or 'run_at'.")
            job["updated_at"] = now_iso

        jobs[idx] = job
        _save_jobs(path, jobs)
        return {
            "ok": True,
            "action": act,
            "jobs_file": path,
            "job": _enrich_job(job, now),
        }


def _latest_missed_slot(job: dict[str, Any], expr: str, current: dt.datetime) -> Optional[str]:
    window_m = _clamp_catch_up_window(job.get("catch_up_window_m"))
    since = current - dt.timedelta(minutes=window_m)
    ref_dt = _parse_iso_utc(str(job.get("last_scheduled_run_at") or job.get("last_run_at") or "")) or _parse_iso_utc(
        str(job.get("created_at") or "")
    )
    if ref_dt is not None and ref_dt > since:
        since = ref_dt
    candidate = next_run_time(expr, after=since)
    latest: Optional[dt.datetime] = None
    steps = 0
    max_steps = max(200, window_m + 5)
    while candidate is not None and candidate <= current and steps < max_steps:
        latest = candidate
        candidate = next_run_time(expr, after=candidate)
        steps += 1
    if latest is None:
        return None
    return minute_slot(expr, latest)


def get_due_jobs(
    now: Optional[dt.datetime] = None,
    jobs_path: Optional[str] = None,
) -> list[tuple[dict[str, Any], str, bool]]:
    """Return list of `(job, slot, is_manual_run_now)` due to execute at `now`."""
    path = get_cron_jobs_path(jobs_path)
    current = now or _now_utc()
    if current.tzinfo is None:
        current = current.replace(tzinfo=dt.timezone.utc)
    else:
        current = current.astimezone(dt.timezone.utc)
    due: list[tuple[dict[str, Any], str, bool]] = []
    with _fs_utils.file_lock(path):
        jobs = _load_jobs(path, backup_corrupt=False)
    for job in jobs:
        if job.get("run_now_requested_at"):
            manual_slot = f"manual:{job['run_now_requested_at']}"
            due.append((dict(job), manual_slot, True))
            continue
        if not job.get("enabled", True):
            continue
        run_at = str(job.get("run_at") or "").strip()
        if run_at:
            target_dt = _parse_iso_utc(run_at)
            if target_dt is not None and current >= target_dt:
                slot = f"once:{run_at}"
                prev_once = str(job.get("last_once_slot") or "")
                prev_slot = str(job.get("last_slot") or "")
                if slot != prev_once and slot != prev_slot:
                    due.append((dict(job), slot, False))
                    continue
        expr = str(job.get("cron") or "").strip()
        if not expr:
            continue
        # Avoid firing cron in the completion minute of a run_at slot
        prev_once = str(job.get("last_once_slot") or "")
        if prev_once.startswith("once:"):
            last_sched_dt = _parse_iso_utc(str(job.get("last_scheduled_run_at") or ""))
            if last_sched_dt is not None:
                ref_min = (last_sched_dt.year, last_sched_dt.month, last_sched_dt.day, last_sched_dt.hour, last_sched_dt.minute)
                cur_min = (current.year, current.month, current.day, current.hour, current.minute)
                if cur_min == ref_min and str(job.get("last_slot") or "") == prev_once:
                    continue
        try:
            if cron_matches(expr, current):
                slot = minute_slot(expr, current)
                if slot != str(job.get("last_slot") or ""):
                    due.append((dict(job), slot, False))
            elif job.get("catch_up"):
                missed_slot = _latest_missed_slot(job, expr, current)
                if missed_slot and missed_slot != str(job.get("last_slot") or ""):
                    due.append((dict(job), missed_slot, False))
        except ValueError:
            continue
    return due


def record_job_result(
    job_id: str,
    slot: str,
    status: str,
    conv_id: str = "",
    error: str = "",
    reply_preview: str = "",
    jobs_path: Optional[str] = None,
) -> None:
    path = get_cron_jobs_path(jobs_path)
    now_iso = _now_iso()
    with _fs_utils.file_lock(path):
        jobs = _load_jobs(path, backup_corrupt=False)
        for idx, job in enumerate(jobs):
            if str(job.get("id")) != job_id:
                continue
            is_manual = slot.startswith("manual:")
            is_error = str(status or "").strip().lower() == "error"
            if not is_manual and not is_error and job.get("one_shot") and job.get("delete_after_run"):
                jobs.pop(idx)
                _save_jobs(path, jobs)
                return
            updated = dict(job)
            updated["last_run_at"] = now_iso
            updated["last_status"] = str(status or "")
            updated["last_conv_id"] = str(conv_id or "")
            updated["last_error"] = memory_store.redact_secrets(str(error or ""))[:500]
            updated["last_reply_preview"] = memory_store.redact_secrets(str(reply_preview or ""))[:300]
            updated["run_count"] = int(updated.get("run_count") or 0) + 1
            if is_manual:
                if f"manual:{updated.get('run_now_requested_at') or ''}" == slot:
                    updated["run_now_requested_at"] = ""
            else:
                updated["last_scheduled_run_at"] = now_iso
                if slot.startswith("once:"):
                    updated["last_once_slot"] = slot
                updated["last_slot"] = slot
                if updated.get("one_shot"):
                    updated["enabled"] = False
            updated["updated_at"] = now_iso
            jobs[idx] = updated
            _save_jobs(path, jobs)
            return
