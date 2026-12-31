#!/usr/bin/env python3
"""Pure-stdlib dynamic cron scheduler daemon for Hermes Kit.

One-time approved sidecar that polls `cron_jobs.json` (managed dynamically via
the `cron_manage` MCP tool or `/cron` Telegram command) and executes due jobs
through unmodified `agentapi` or `agy -p --output-format json --sandbox`.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Optional

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import cron_store  # noqa: E402
import exec_backends  # noqa: E402
import loop_control  # noqa: E402
import memory_store  # noqa: E402
import review_queue  # noqa: E402
import skill_store  # noqa: E402
import telegram_bridge  # noqa: E402

DEFAULT_POLL_INTERVAL_S = 20.0
MIN_POLL_INTERVAL_S = 1.0
DEFAULT_REVIEW_MODEL = "gemini-helium-high"
MAX_CONCURRENT_JOBS = 4
MAX_CONCURRENT_REVIEWS = 2
_RUNNING_LOCK = threading.Lock()
_RUNNING_JOBS: set[str] = set()
_JOB_SEMAPHORE = threading.Semaphore(MAX_CONCURRENT_JOBS)
_CLEANUP_LOCK = threading.Lock()
_CLEANUP_RUNNING = False


def _is_unexpanded_env(val: str) -> bool:
    s = (val or "").strip()
    return s.startswith("${") and s.endswith("}")


def _clean_env_val(name: str) -> str:
    val = os.environ.get(name, "").strip()
    return "" if _is_unexpanded_env(val) else val


def _redact_all(text: str, tg_token: str = "") -> str:
    clean = telegram_bridge._redact_token(str(text or ""), tg_token)
    return memory_store.redact_secrets(clean)


def _is_falsy(val: str) -> bool:
    return (val or "").strip().lower() in ("0", "false", "no", "off")


def _review_model() -> str:
    raw = _clean_env_val("HERMES_REVIEW_MODEL") or DEFAULT_REVIEW_MODEL
    return telegram_bridge._resolve_model(raw)


def _wait_for_completion_enabled() -> bool:
    return not _is_falsy(os.environ.get("HERMES_CRON_WAIT_FOR_COMPLETION", "1"))


def _log(msg: str) -> None:
    try:
        sys.stderr.write(f"[hermes-cron-daemon] {msg}\n")
        sys.stderr.flush()
    except OSError:
        pass


def _poll_interval_s() -> float:
    raw = os.environ.get("HERMES_CRON_POLL_S", "").strip()
    if raw:
        try:
            val = float(raw)
            if math.isfinite(val):
                return max(MIN_POLL_INTERVAL_S, val)
        except ValueError:
            pass
    return DEFAULT_POLL_INTERVAL_S


def _allowed_notify_chat_ids() -> set[int]:
    allowed: set[int] = set()
    for env_name in ("TELEGRAM_DEFAULT_CHAT_ID", "TELEGRAM_ALLOWED_USER_IDS", "TELEGRAM_ALLOWED_CHAT_IDS"):
        raw = _clean_env_val(env_name)
        if not raw:
            continue
        for part in raw.split(","):
            tok = part.strip()
            if not tok:
                continue
            try:
                num = int(tok)
                if env_name == "TELEGRAM_ALLOWED_USER_IDS":
                    if num > 0:
                        allowed.add(num)
                elif num != 0:
                    allowed.add(num)
            except ValueError:
                continue
    return allowed


def _resolve_notify_chat_id(job: dict[str, Any]) -> Optional[int]:
    raw = str(job.get("notify_telegram_chat_id") or "").strip()
    if not raw:
        raw = _clean_env_val("TELEGRAM_DEFAULT_CHAT_ID")
    if not raw:
        return None
    try:
        target = int(raw)
    except ValueError:
        return None
    if target == 0:
        return None
    allowed = _allowed_notify_chat_ids()
    if target not in allowed:
        _log(
            f"Refusing Telegram notification to unallowlisted chat_id={target} "
            f"for job {str(job.get('id') or '')!r}."
        )
        return None
    return target


def _execute_job(
    job: dict[str, Any],
    slot: str,
    backend: str,
    jobs_path: Optional[str] = None,
    _pre_reserved: bool = False,
) -> dict[str, Any]:
    job_id = str(job.get("id") or "")
    job_name = str(job.get("name") or job_id)
    prompt = str(job.get("prompt") or "").replace("\x00", "").strip()
    tg_token = _clean_env_val("TELEGRAM_BOT_TOKEN")

    if not _pre_reserved:
        with _RUNNING_LOCK:
            if job_id in _RUNNING_JOBS:
                return {"job_id": job_id, "status": "skipped_running"}
            _RUNNING_JOBS.add(job_id)

    try:
        notify_chat = _resolve_notify_chat_id(job)
    except Exception:
        with _RUNNING_LOCK:
            _RUNNING_JOBS.discard(job_id)
        raise

    conv_id = ""
    reply = ""
    status = "ok"
    err_msg = ""

    acquired = _JOB_SEMAPHORE.acquire(blocking=True, timeout=60)
    if not acquired:
        with _RUNNING_LOCK:
            _RUNNING_JOBS.discard(job_id)
        try:
            _log(f"Deferring job {job_id!r} (slot={slot}): concurrency limit ({MAX_CONCURRENT_JOBS}) busy.")
        except OSError:
            pass
        return {"job_id": job_id, "slot": slot, "status": "deferred"}

    try:
        model = telegram_bridge._resolve_model(
            str(job.get("model") or "") or telegram_bridge._default_model()
        )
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
                encoding="utf-8",
                errors="replace",
                env=telegram_bridge._clean_child_env({"HERMES_HEADLESS_MODE": "1"}),
                timeout=120,
            )
            if res.returncode != 0:
                status = "error"
                err_msg = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
            else:
                _, detected = telegram_bridge._extract_response_text(res.stdout)
                conv_id = detected or ""
                if not conv_id:
                    status = "error"
                    err_msg = "agentapi new-conversation returned no valid conversationId."
                else:
                    try:
                        loop_control.mark_headless(conv_id, source="cron")
                        loop_control.mark_no_review(conv_id)
                    except Exception as marker_exc:
                        _log(f"Failed to write headless/no_review markers for job {job_id!r} ({conv_id}): {_redact_all(str(marker_exc), tg_token)}")
                        try:
                            loop_control.request_cancel(conv_id, reason="Failed to mark cron conversation headless.")
                        except Exception:
                            pass
                        status = "error"
                        err_msg = f"Failed to mark cron conversation headless: {_redact_all(str(marker_exc), tg_token)}"
                    if status == "ok":
                        should_wait = _wait_for_completion_enabled() or bool(tg_token and notify_chat)
                        if should_wait:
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
                prompt, conv_id=None, model=model, source="cron", no_review=True
            )
            conv_id = detected or ""
            if conv_id:
                try:
                    loop_control.mark_no_review(conv_id)
                except Exception as marker_exc:
                    safe_mexc = _redact_all(str(marker_exc), tg_token)
                    _log(f"Failed to write no_review marker for agy job {job_id!r} ({conv_id}): {safe_mexc}")
                    try:
                        loop_control.request_cancel(conv_id, reason="Failed to mark agy cron conversation no_review.")
                    except Exception:
                        pass
                    status = "error"
                    err_msg = f"Failed to mark agy cron conversation no_review: {safe_mexc}"
            if status == "ok" and telegram_bridge._is_failed_reply_text(reply):
                status = "error"
                err_msg = reply
        else:
            status = "error"
            err_msg = "Neither 'agentapi' nor 'agy' found in PATH."

        if tg_token and notify_chat:
            safe_job_name = _redact_all(job_name, tg_token)
            if status == "ok" and reply:
                safe_reply = _redact_all(reply, tg_token)
                telegram_bridge._send_tg_message(tg_token, notify_chat, f"⏰ [{safe_job_name}]\n\n{safe_reply}")
            elif status == "error":
                safe_err = _redact_all(err_msg, tg_token)
                telegram_bridge._send_tg_message(tg_token, notify_chat, f"⏰ [{safe_job_name}] ошибка:\n{safe_err}")
    except Exception as exc:
        status = "error"
        err_msg = _redact_all(str(exc), tg_token)
        _log(f"Job {job_id!r} failed: {err_msg}")
    finally:
        _JOB_SEMAPHORE.release()
        try:
            safe_err = _redact_all(err_msg, tg_token)
            safe_preview = _redact_all(reply, tg_token)
            cron_store.record_job_result(
                job_id=job_id,
                slot=slot,
                status=status,
                conv_id=conv_id,
                error=safe_err,
                reply_preview=safe_preview,
                jobs_path=jobs_path,
            )
        finally:
            with _RUNNING_LOCK:
                _RUNNING_JOBS.discard(job_id)

    return {
        "job_id": job_id,
        "slot": slot,
        "status": status,
        "conv_id": conv_id,
        "error": _redact_all(err_msg, tg_token),
    }


def _execute_background_review(
    item: dict[str, Any],
    backend: str,
    queue_path: Optional[str] = None,
) -> dict[str, Any]:
    review_id = str(item.get("id") or "")
    tg_token = _clean_env_val("TELEGRAM_BOT_TOKEN")
    conv_id = ""
    status = "done"
    err_msg = ""

    try:
        model = _review_model()
        user_stats = memory_store.curated_memory_stats("user")
        mem_stats = memory_store.curated_memory_stats("memory")
        skills_list = skill_store.manage_skill("list").get("skills", [])
        prompt = review_queue.build_review_prompt(item, user_stats, mem_stats, skills_list).replace("\x00", "")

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
                encoding="utf-8",
                errors="replace",
                env=telegram_bridge._clean_child_env({"HERMES_HEADLESS_MODE": "1"}),
                timeout=120,
            )
            if res.returncode != 0:
                status = "error"
                err_msg = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
            else:
                _, detected = telegram_bridge._extract_response_text(res.stdout)
                conv_id = detected or ""
                if not conv_id:
                    status = "error"
                    err_msg = "agentapi new-conversation returned no valid conversationId."
                else:
                    try:
                        loop_control.mark_headless(conv_id, source="cron")
                        loop_control.mark_background_review(conv_id)
                    except Exception as marker_exc:
                        safe_mexc = _redact_all(str(marker_exc), tg_token)
                        _log(f"Failed to write headless/review markers for review {review_id!r} ({conv_id}): {safe_mexc}")
                        try:
                            loop_control.request_cancel(conv_id, reason="Failed to mark background review headless.")
                        except Exception:
                            pass
                        status = "error"
                        err_msg = f"Failed to mark background review headless: {safe_mexc}"
                    if status == "done":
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
                prompt, conv_id=None, model=model, source="cron", no_review=True
            )
            conv_id = detected or ""
            if conv_id:
                try:
                    loop_control.mark_background_review(conv_id)
                    loop_control.mark_no_review(conv_id)
                except Exception as marker_exc:
                    safe_mexc = _redact_all(str(marker_exc), tg_token)
                    _log(f"Failed to write review markers for agy review {review_id!r} ({conv_id}): {safe_mexc}")
                    try:
                        loop_control.request_cancel(conv_id, reason="Failed to mark agy background review.")
                    except Exception:
                        pass
                    status = "error"
                    err_msg = f"Failed to mark agy background review: {safe_mexc}"
            if status == "done" and telegram_bridge._is_failed_reply_text(reply):
                status = "error"
                err_msg = reply
        else:
            status = "error"
            err_msg = "Neither 'agentapi' nor 'agy' found in PATH."
    except Exception as exc:
        status = "error"
        err_msg = _redact_all(str(exc), tg_token)
        _log(f"Background review {review_id!r} failed: {err_msg}")
    finally:
        safe_err = _redact_all(err_msg, tg_token)
        review_queue.complete_review(
            review_id=review_id,
            status=status,
            review_conv_id=conv_id,
            error=safe_err,
            queue_path=queue_path,
        )

    return {
        "review_id": review_id,
        "status": status,
        "conv_id": conv_id,
        "error": _redact_all(err_msg, tg_token),
    }


def _derive_companion_paths(
    jobs_path: Optional[str],
    queue_path: Optional[str],
    heartbeat_path: Optional[str],
    backends_path: Optional[str] = None,
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    if jobs_path:
        base_dir = os.path.dirname(os.path.abspath(os.path.expanduser(jobs_path)))
        eff_q = queue_path or (
            None if os.environ.get("HERMES_REVIEW_QUEUE_FILE", "").strip()
            else os.path.join(base_dir, "review_queue.json")
        )
        eff_hb = heartbeat_path or (
            None if os.environ.get("HERMES_DAEMON_HEARTBEAT_FILE", "").strip()
            else os.path.join(base_dir, "cron_daemon_heartbeat.json")
        )
        eff_be = backends_path or (
            None if os.environ.get("HERMES_BACKENDS_FILE", "").strip()
            else os.path.join(base_dir, "exec_backends.json")
        )
        return eff_q, eff_hb, eff_be
    return queue_path, heartbeat_path, backends_path


def run_tick(
    backend: str,
    now: Optional[dt.datetime] = None,
    jobs_path: Optional[str] = None,
    wait: bool = False,
    queue_path: Optional[str] = None,
    heartbeat_path: Optional[str] = None,
    process_reviews: bool = True,
    backends_path: Optional[str] = None,
) -> list[dict[str, Any]]:
    eff_queue, eff_hb, eff_backends = _derive_companion_paths(
        jobs_path, queue_path, heartbeat_path, backends_path=backends_path
    )
    review_queue.write_daemon_heartbeat(
        pid=os.getpid(),
        backend=backend,
        poll_interval_s=_poll_interval_s(),
        heartbeat_path=eff_hb,
    )

    try:
        resolved_backends = exec_backends.get_backends_path(eff_backends)
        if os.path.isfile(resolved_backends):
            if wait:
                exec_backends.cleanup_idle_sessions(state_path=resolved_backends)
            else:
                global _CLEANUP_RUNNING
                with _CLEANUP_LOCK:
                    should_spawn = not _CLEANUP_RUNNING
                    if should_spawn:
                        _CLEANUP_RUNNING = True
                if should_spawn:
                    def _bg_cleanup() -> None:
                        global _CLEANUP_RUNNING
                        try:
                            exec_backends.cleanup_idle_sessions(state_path=resolved_backends)
                        except Exception as exc:
                            _log(f"Idle backend cleanup skipped: {_redact_all(str(exc), _clean_env_val('TELEGRAM_BOT_TOKEN'))}")
                        finally:
                            with _CLEANUP_LOCK:
                                _CLEANUP_RUNNING = False
                    try:
                        threading.Thread(target=_bg_cleanup, daemon=True).start()
                    except Exception as exc:
                        with _CLEANUP_LOCK:
                            _CLEANUP_RUNNING = False
                        _log(f"Idle backend cleanup thread failed to start: {_redact_all(str(exc), _clean_env_val('TELEGRAM_BOT_TOKEN'))}")
    except Exception as exc:
        _log(f"Idle backend cleanup skipped: {_redact_all(str(exc), _clean_env_val('TELEGRAM_BOT_TOKEN'))}")

    results: list[dict[str, Any]] = []
    due = cron_store.get_due_jobs(now=now, jobs_path=jobs_path)
    if due:
        if wait:
            results.extend(
                _execute_job(job, slot, backend, jobs_path=jobs_path) for job, slot, _ in due
            )
        else:
            for job, slot, _ in due:
                jid = str(job.get("id") or "")
                with _RUNNING_LOCK:
                    if jid in _RUNNING_JOBS or len(_RUNNING_JOBS) >= MAX_CONCURRENT_JOBS * 2:
                        continue
                    _RUNNING_JOBS.add(jid)
                try:
                    t = threading.Thread(
                        target=_execute_job,
                        args=(job, slot, backend),
                        kwargs={"jobs_path": jobs_path, "_pre_reserved": True},
                        daemon=True,
                    )
                    t.start()
                    results.append(
                        {"job_id": jid, "slot": slot, "status": "started"}
                    )
                except Exception as exc:
                    with _RUNNING_LOCK:
                        _RUNNING_JOBS.discard(jid)
                    _log(f"Job {jid!r} thread failed to start: {_redact_all(str(exc), _clean_env_val('TELEGRAM_BOT_TOKEN'))}")

    if process_reviews:
        claimed = review_queue.claim_pending_reviews(
            limit=2, queue_path=eff_queue, max_running=MAX_CONCURRENT_REVIEWS
        )
        if claimed:
            if wait:
                results.extend(
                    _execute_background_review(item, backend, queue_path=eff_queue)
                    for item in claimed
                )
            else:
                for idx_c, item in enumerate(claimed):
                    try:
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
                    except Exception as exc:
                        try:
                            safe_exc = _redact_all(str(exc), _clean_env_val("TELEGRAM_BOT_TOKEN"))
                        except Exception:
                            safe_exc = "thread start failed"
                        for rem in claimed[idx_c:]:
                            try:
                                review_queue.complete_review(
                                    review_id=str(rem.get("id") or ""),
                                    status="error",
                                    error=f"Thread failed to start: {safe_exc}",
                                    queue_path=eff_queue,
                                )
                            except Exception:
                                pass
                        _log(f"Background review thread failed to start: {safe_exc}")
                        break

    return results


def main() -> int:
    args = sys.argv[1:]
    check_only = "--check" in args
    once = "--once" in args
    backend = telegram_bridge._detect_backend()
    jobs_path = cron_store.get_cron_jobs_path()
    listing = cron_store.manage_cron("list", jobs_path=jobs_path)
    tg_configured = bool(
        _clean_env_val("TELEGRAM_BOT_TOKEN")
        and _clean_env_val("TELEGRAM_DEFAULT_CHAT_ID")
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
        results = run_tick(backend=backend, jobs_path=None, wait=True)
        print(json.dumps({"ok": True, "executed": results}, ensure_ascii=False, indent=2))
        return 0

    stop_event = threading.Event()

    def _handle_stop(signum: int, _frame: Any) -> None:
        _log(f"Received signal {signum}; shutting down gracefully.")
        stop_event.set()

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_stop)
            except (OSError, ValueError):
                pass

    interval = _poll_interval_s()
    _log(
        f"Starting cron daemon (backend={backend}, jobs_file={jobs_path}, "
        f"poll_s={interval}, default_model={telegram_bridge._default_model()})."
    )
    while not stop_event.is_set():
        try:
            run_tick(backend=backend, jobs_path=None, wait=False)
            stop_event.wait(interval)
        except KeyboardInterrupt:
            _log("Stopping on keyboard interrupt.")
            return 0
        except Exception as exc:
            _log(f"Scheduler loop error: {_redact_all(str(exc), _clean_env_val('TELEGRAM_BOT_TOKEN'))}")
            stop_event.wait(interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
