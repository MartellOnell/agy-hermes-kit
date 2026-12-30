#!/usr/bin/env python3
"""Pure-stdlib dynamic cron scheduler daemon for Hermes Kit.

One-time approved sidecar that polls `cron_jobs.json` (managed dynamically via
the `cron_manage` MCP tool or `/cron` Telegram command) and executes due jobs
through unmodified `agentapi` or `agy -p --output-format json --sandbox`.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import threading
import time
from typing import Any, Optional

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import cron_store  # noqa: E402
import memory_store  # noqa: E402
import review_queue  # noqa: E402
import skill_store  # noqa: E402
import telegram_bridge  # noqa: E402

DEFAULT_POLL_INTERVAL_S = 20.0
MIN_POLL_INTERVAL_S = 1.0
DEFAULT_REVIEW_MODEL = "gemini-helium-high"
_RUNNING_LOCK = threading.Lock()
_RUNNING_JOBS: set[str] = set()


def _is_falsy(val: str) -> bool:
    return (val or "").strip().lower() in ("0", "false", "no", "off")


def _review_model() -> str:
    raw = os.environ.get("HERMES_REVIEW_MODEL", DEFAULT_REVIEW_MODEL).strip() or DEFAULT_REVIEW_MODEL
    return telegram_bridge._resolve_model(raw)


def _wait_for_completion_enabled() -> bool:
    return not _is_falsy(os.environ.get("HERMES_CRON_WAIT_FOR_COMPLETION", "1"))


def _log(msg: str) -> None:
    sys.stderr.write(f"[hermes-cron-daemon] {msg}\n")
    sys.stderr.flush()


def _poll_interval_s() -> float:
    raw = os.environ.get("HERMES_CRON_POLL_S", "").strip()
    if raw:
        try:
            return max(MIN_POLL_INTERVAL_S, float(raw))
        except ValueError:
            pass
    return DEFAULT_POLL_INTERVAL_S


def _resolve_notify_chat_id(job: dict[str, Any]) -> Optional[int]:
    raw = str(job.get("notify_telegram_chat_id") or "").strip()
    if not raw:
        raw = os.environ.get("TELEGRAM_DEFAULT_CHAT_ID", "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _execute_job(
    job: dict[str, Any],
    slot: str,
    backend: str,
    jobs_path: Optional[str] = None,
) -> dict[str, Any]:
    job_id = str(job.get("id") or "")
    job_name = str(job.get("name") or job_id)
    prompt = str(job.get("prompt") or "").strip()
    model = telegram_bridge._resolve_model(
        str(job.get("model") or "") or telegram_bridge._default_model()
    )
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    notify_chat = _resolve_notify_chat_id(job)

    with _RUNNING_LOCK:
        if job_id in _RUNNING_JOBS:
            return {"job_id": job_id, "status": "skipped_running"}
        _RUNNING_JOBS.add(job_id)

    conv_id = ""
    reply = ""
    status = "ok"
    err_msg = ""

    try:
        if backend == "agentapi":
            cmd = [
                "agentapi",
                "new-conversation",
                f"--model={model}",
                "--",
                prompt,
            ]
            res = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if res.returncode != 0:
                status = "error"
                err_msg = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
            else:
                _, detected = telegram_bridge._extract_response_text(res.stdout)
                conv_id = detected or ""
                should_wait = _wait_for_completion_enabled() or bool(tg_token and notify_chat)
                if should_wait and conv_id:
                    wait_meta: dict[str, Any] = {}
                    reply = telegram_bridge._wait_for_transcript_reply(
                        conv_id=conv_id,
                        prev_max_step=-1,
                        timeout_s=telegram_bridge._reply_timeout_s(),
                        send_typing=False,
                        progress_updates=False,
                        out_status=wait_meta,
                    )
                    wait_status = str(wait_meta.get("status") or "")
                    if wait_status in ("error", "canceled", "timeout"):
                        status = "error"
                        err_msg = str(wait_meta.get("error") or reply)
        elif backend == "agy":
            reply, detected = telegram_bridge._run_agy_cli(
                prompt, conv_id=None, model=model
            )
            conv_id = detected or ""
            if reply.startswith("Ошибка agy:"):
                status = "error"
                err_msg = reply
        else:
            status = "error"
            err_msg = "Neither 'agentapi' nor 'agy' found in PATH."

        if tg_token and notify_chat:
            if status == "ok" and reply:
                telegram_bridge._send_tg_message(tg_token, notify_chat, f"⏰ [{job_name}]\n\n{reply}")
            elif status == "error":
                safe_err = telegram_bridge._redact_token(err_msg, tg_token)
                telegram_bridge._send_tg_message(tg_token, notify_chat, f"⏰ [{job_name}] ошибка:\n{safe_err}")
    except Exception as exc:
        status = "error"
        err_msg = telegram_bridge._redact_token(str(exc), tg_token)
        _log(f"Job {job_id!r} failed: {err_msg}")
    finally:
        safe_err = telegram_bridge._redact_token(err_msg, tg_token)
        cron_store.record_job_result(
            job_id=job_id,
            slot=slot,
            status=status,
            conv_id=conv_id,
            error=safe_err,
            reply_preview=reply,
            jobs_path=jobs_path,
        )
        with _RUNNING_LOCK:
            _RUNNING_JOBS.discard(job_id)

    return {
        "job_id": job_id,
        "slot": slot,
        "status": status,
        "conv_id": conv_id,
        "error": err_msg,
    }


def _execute_background_review(
    item: dict[str, Any],
    backend: str,
    queue_path: Optional[str] = None,
) -> dict[str, Any]:
    review_id = str(item.get("id") or "")
    model = _review_model()
    conv_id = ""
    status = "done"
    err_msg = ""

    try:
        user_stats = memory_store.curated_memory_stats("user")
        mem_stats = memory_store.curated_memory_stats("memory")
        skills_list = skill_store.manage_skill("list").get("skills", [])
        prompt = review_queue.build_review_prompt(item, user_stats, mem_stats, skills_list)

        if backend == "agentapi":
            cmd = [
                "agentapi",
                "new-conversation",
                f"--model={model}",
                "--title=Hermes Background Review",
                "--",
                prompt,
            ]
            res = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if res.returncode != 0:
                status = "error"
                err_msg = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
            else:
                _, detected = telegram_bridge._extract_response_text(res.stdout)
                conv_id = detected or ""
                if conv_id:
                    wait_meta: dict[str, Any] = {}
                    reply = telegram_bridge._wait_for_transcript_reply(
                        conv_id=conv_id,
                        prev_max_step=-1,
                        timeout_s=telegram_bridge._reply_timeout_s(),
                        send_typing=False,
                        progress_updates=False,
                        out_status=wait_meta,
                    )
                    wait_status = str(wait_meta.get("status") or "")
                    if wait_status in ("error", "canceled", "timeout"):
                        status = "error"
                        err_msg = str(wait_meta.get("error") or reply)
        elif backend == "agy":
            reply, detected = telegram_bridge._run_agy_cli(
                prompt, conv_id=None, model=model
            )
            conv_id = detected or ""
            if reply.startswith("Ошибка agy:"):
                status = "error"
                err_msg = reply
        else:
            status = "error"
            err_msg = "Neither 'agentapi' nor 'agy' found in PATH."
    except Exception as exc:
        status = "error"
        err_msg = str(exc)
        _log(f"Background review {review_id!r} failed: {err_msg}")
    finally:
        review_queue.complete_review(
            review_id=review_id,
            status=status,
            review_conv_id=conv_id,
            error=err_msg,
            queue_path=queue_path,
        )

    return {
        "review_id": review_id,
        "status": status,
        "conv_id": conv_id,
        "error": err_msg,
    }


def _derive_companion_paths(
    jobs_path: Optional[str],
    queue_path: Optional[str],
    heartbeat_path: Optional[str],
) -> tuple[Optional[str], Optional[str]]:
    if jobs_path:
        base_dir = os.path.dirname(os.path.abspath(os.path.expanduser(jobs_path)))
        eff_q = queue_path or os.path.join(base_dir, "review_queue.json")
        eff_hb = heartbeat_path or os.path.join(base_dir, "cron_daemon_heartbeat.json")
        return eff_q, eff_hb
    return queue_path, heartbeat_path


def run_tick(
    backend: str,
    now: Optional[dt.datetime] = None,
    jobs_path: Optional[str] = None,
    wait: bool = False,
    queue_path: Optional[str] = None,
    heartbeat_path: Optional[str] = None,
    process_reviews: bool = True,
) -> list[dict[str, Any]]:
    eff_queue, eff_hb = _derive_companion_paths(jobs_path, queue_path, heartbeat_path)
    review_queue.write_daemon_heartbeat(
        pid=os.getpid(),
        backend=backend,
        poll_interval_s=_poll_interval_s(),
        heartbeat_path=eff_hb,
    )

    results: list[dict[str, Any]] = []
    due = cron_store.get_due_jobs(now=now, jobs_path=jobs_path)
    if due:
        if wait:
            results.extend(
                _execute_job(job, slot, backend, jobs_path=jobs_path) for job, slot, _ in due
            )
        else:
            for job, slot, _ in due:
                t = threading.Thread(
                    target=_execute_job,
                    args=(job, slot, backend),
                    kwargs={"jobs_path": jobs_path},
                    daemon=True,
                )
                t.start()
                results.append(
                    {"job_id": str(job.get("id") or ""), "slot": slot, "status": "started"}
                )

    if process_reviews:
        claimed = review_queue.claim_pending_reviews(limit=2, queue_path=eff_queue)
        if claimed:
            if wait:
                results.extend(
                    _execute_background_review(item, backend, queue_path=eff_queue)
                    for item in claimed
                )
            else:
                for item in claimed:
                    t = threading.Thread(
                        target=_execute_background_review,
                        args=(item, backend),
                        kwargs={"queue_path": eff_queue},
                        daemon=True,
                    )
                    t.start()
                    results.append(
                        {"review_id": str(item.get("id") or ""), "status": "started"}
                    )

    return results


def main() -> int:
    args = sys.argv[1:]
    check_only = "--check" in args
    once = "--once" in args
    backend = telegram_bridge._detect_backend()
    jobs_path = cron_store.get_cron_jobs_path()
    listing = cron_store.manage_cron("list", jobs_path=jobs_path)
    tg_configured = bool(
        os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        and os.environ.get("TELEGRAM_DEFAULT_CHAT_ID", "").strip()
    )

    if check_only:
        pending_reviews = len(review_queue.list_reviews(status="pending"))
        status = {
            "ok": backend != "none",
            "backend": backend,
            "default_model": telegram_bridge._default_model(),
            "review_model": _review_model(),
            "jobs_file": jobs_path,
            "poll_interval_s": _poll_interval_s(),
            "job_count": listing["count"],
            "enabled_count": listing["enabled_count"],
            "pending_background_reviews": pending_reviews,
            "telegram_notify_configured": tg_configured,
        }
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0 if backend != "none" else 3

    if backend == "none":
        _log("Neither 'agentapi' nor 'agy' found in PATH.")
        return 3

    if once:
        results = run_tick(backend=backend, jobs_path=jobs_path, wait=True)
        print(json.dumps({"ok": True, "executed": results}, ensure_ascii=False, indent=2))
        return 0

    interval = _poll_interval_s()
    _log(
        f"Starting cron daemon (backend={backend}, jobs_file={jobs_path}, "
        f"poll_s={interval}, default_model={telegram_bridge._default_model()})."
    )
    while True:
        try:
            run_tick(backend=backend, jobs_path=jobs_path, wait=False)
            time.sleep(interval)
        except KeyboardInterrupt:
            _log("Stopping on keyboard interrupt.")
            return 0
        except Exception as exc:
            _log(f"Scheduler loop error: {exc}")
            time.sleep(interval)


if __name__ == "__main__":
    raise SystemExit(main())
