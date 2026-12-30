#!/usr/bin/env python3
"""Pure-stdlib Hermes-style 6 execution backends for AGY Hermes Kit.

Supports executing commands and transferring files across:
  1. `local`       — host shell execution (always available)
  2. `docker`      — hardened persistent/ephemeral containers (--cap-drop=ALL, etc.)
  3. `ssh`         — remote servers with SSH ControlMaster multiplexing
  4. `modal`       — serverless GPU/CPU cloud sandboxes (via optional Modal SDK subprocess)
  5. `daytona`     — cloud developer sandboxes (via stdlib REST/Toolbox API or optional SDK)
  6. `singularity` — Apptainer/Singularity HPC containers

Zero third-party imports in this module. Never stores raw API keys, tokens, or
private keys in `exec_backends.json` — only env var names (`api_key_env`) and
key file paths (`identity_file`).
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import importlib.util
import json
import mimetypes
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Optional

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import memory_store  # noqa: E402

VALID_BACKENDS = {"local", "docker", "ssh", "modal", "daytona", "singularity"}
VALID_ACTIONS = {
    "status",
    "list_profiles",
    "configure",
    "remove_profile",
    "set_default",
    "set_auto_route",
    "start",
    "run",
    "upload",
    "download",
    "stop",
    "list_sessions",
}
DEFAULT_BACKENDS_FILE = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/exec_backends.json"
)
DEFAULT_SSH_CONTROL_DIR = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/ssh_ctrl"
)
MAX_OUTPUT_CHARS = 32_768
DEFAULT_TIMEOUT_S = 120
MAX_TIMEOUT_S = 1800

_SENSITIVE_PATH_SEGMENTS = {".ssh", ".aws", ".gnupg", ".kube"}
_SENSITIVE_BASENAMES = {".env", "config.json", "id_rsa", "id_ed25519"}
_SENSITIVE_EXTENSIONS = {".pem", ".key", ".p12", ".pfx"}
_STATE_LOCK = threading.Lock()
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

_MODAL_HELPER_SCRIPT = r"""
import json, sys
try:
    import modal
except ImportError:
    print(json.dumps({"ok": False, "error": "Modal Python SDK not installed. Run: pip install modal && modal setup"}))
    sys.exit(0)

req = json.loads(sys.stdin.read())
op = req.get("op")
cfg = req.get("config") or {}

def _create_sandbox():
    app = modal.App.lookup(cfg.get("app_name") or "agy-hermes-kit", create_if_missing=True)
    img_spec = str(cfg.get("image") or "python:3.12-slim")
    if img_spec.startswith("debian"):
        image = modal.Image.debian_slim()
    else:
        image = modal.Image.from_registry(img_spec)
    kwargs = {
        "app": app,
        "image": image,
        "timeout": int(cfg.get("timeout") or 600),
    }
    if cfg.get("idle_timeout"):
        kwargs["idle_timeout"] = int(cfg["idle_timeout"])
    if cfg.get("gpu"):
        kwargs["gpu"] = cfg["gpu"]
    if cfg.get("cpu") is not None:
        kwargs["cpu"] = cfg["cpu"]
    if cfg.get("memory") is not None:
        kwargs["memory"] = int(cfg["memory"])
    return modal.Sandbox.create(**kwargs)

try:
    if op == "start":
        sb = _create_sandbox()
        print(json.dumps({"ok": True, "handle": sb.object_id}))
    elif op == "run":
        handle = req.get("handle") or ""
        ephemeral = not handle
        sb = _create_sandbox() if ephemeral else modal.Sandbox.from_id(handle)
        try:
            cmd = req.get("command") or ""
            workdir = req.get("workdir") or cfg.get("workdir") or ""
            env_map = req.get("env") or {}
            parts = []
            for k, v in env_map.items():
                parts.append(f"export {k}=" + repr(str(v)))
            if workdir:
                parts.append("cd " + repr(workdir))
            parts.append(cmd)
            full_cmd = " && ".join(parts) if len(parts) > 1 else cmd
            proc = sb.exec("sh", "-lc", full_cmd, timeout=int(req.get("timeout_s") or 120))
            stdout = proc.stdout.read()
            stderr = proc.stderr.read()
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", errors="replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", errors="replace")
            proc.wait()
            print(json.dumps({
                "ok": proc.returncode == 0,
                "exit_code": int(proc.returncode or 0),
                "stdout": stdout,
                "stderr": stderr,
                "handle": sb.object_id if not ephemeral else "",
            }))
        finally:
            if ephemeral:
                try:
                    sb.terminate()
                except Exception:
                    pass
    elif op == "upload":
        sb = modal.Sandbox.from_id(req["handle"])
        with open(req["local_path"], "rb") as src, sb.open(req["remote_path"], "wb") as dst:
            dst.write(src.read())
        print(json.dumps({"ok": True, "remote_path": req["remote_path"]}))
    elif op == "download":
        sb = modal.Sandbox.from_id(req["handle"])
        with sb.open(req["remote_path"], "rb") as src, open(req["local_path"], "wb") as dst:
            dst.write(src.read())
        print(json.dumps({"ok": True, "local_path": req["local_path"]}))
    elif op == "stop":
        sb = modal.Sandbox.from_id(req["handle"])
        sb.terminate()
        print(json.dumps({"ok": True, "stopped": True}))
    else:
        print(json.dumps({"ok": False, "error": f"Unknown modal op: {op}"}))
except Exception as exc:
    print(json.dumps({"ok": False, "error": str(exc)}))
"""

_DAYTONA_HELPER_SCRIPT = r"""
import json, os, sys
try:
    from daytona import Daytona, DaytonaConfig
except ImportError:
    try:
        from daytona_sdk import Daytona, DaytonaConfig
    except ImportError:
        print(json.dumps({"ok": False, "error": "Daytona Python SDK not installed. Use mode='rest' or run: pip install daytona"}))
        sys.exit(0)

req = json.loads(sys.stdin.read())
op = req.get("op")
cfg = req.get("config") or {}
api_key_env = cfg.get("api_key_env") or "DAYTONA_API_KEY"
api_key = os.environ.get(api_key_env, "").strip()
api_url = (cfg.get("api_url") or os.environ.get("DAYTONA_API_URL") or "https://app.daytona.io/api").strip()
if not api_key:
    print(json.dumps({"ok": False, "error": f"Environment variable {api_key_env} is not set."}))
    sys.exit(0)

try:
    client = Daytona(DaytonaConfig(api_key=api_key, api_url=api_url))
    if op == "start":
        params = {}
        if cfg.get("image"):
            params["image"] = cfg["image"]
        if cfg.get("snapshot"):
            params["snapshot"] = cfg["snapshot"]
        if cfg.get("target"):
            params["target"] = cfg["target"]
        sb = client.create(params or None)
        print(json.dumps({"ok": True, "handle": str(getattr(sb, "id", sb))}))
    elif op == "run":
        handle = req.get("handle") or ""
        ephemeral = not handle
        sb = client.create(None) if ephemeral else client.get(handle)
        try:
            res = sb.process.exec(req.get("command") or "", cwd=req.get("workdir") or cfg.get("workdir") or None, timeout=int(req.get("timeout_s") or 120))
            exit_code = int(getattr(res, "exit_code", 0) or 0)
            out = str(getattr(res, "result", "") or "")
            print(json.dumps({"ok": exit_code == 0, "exit_code": exit_code, "stdout": out, "stderr": "", "handle": str(getattr(sb, "id", handle)) if not ephemeral else ""}))
        finally:
            if ephemeral:
                try:
                    client.delete(sb)
                except Exception:
                    pass
    elif op == "upload":
        sb = client.get(req["handle"])
        with open(req["local_path"], "rb") as fh:
            sb.fs.upload_file(fh.read(), req["remote_path"])
        print(json.dumps({"ok": True, "remote_path": req["remote_path"]}))
    elif op == "download":
        sb = client.get(req["handle"])
        data = sb.fs.download_file(req["remote_path"])
        with open(req["local_path"], "wb") as fh:
            fh.write(data)
        print(json.dumps({"ok": True, "local_path": req["local_path"]}))
    elif op == "stop":
        sb = client.get(req["handle"])
        client.delete(sb)
        print(json.dumps({"ok": True, "stopped": True}))
    else:
        print(json.dumps({"ok": False, "error": f"Unknown daytona op: {op}"}))
except Exception as exc:
    print(json.dumps({"ok": False, "error": str(exc)}))
"""


def get_backends_path(state_path: Optional[str] = None) -> str:
    if state_path:
        return os.path.abspath(os.path.expanduser(state_path))
    env_path = os.environ.get("HERMES_BACKENDS_FILE", "").strip()
    if env_path:
        return os.path.abspath(os.path.expanduser(env_path))
    return os.path.abspath(DEFAULT_BACKENDS_FILE)


def get_ssh_control_dir() -> str:
    env_dir = os.environ.get("HERMES_SSH_CONTROL_DIR", "").strip()
    return os.path.abspath(os.path.expanduser(env_dir or DEFAULT_SSH_CONTROL_DIR))


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _is_truthy(val: str) -> bool:
    return (val or "").strip().lower() in ("1", "true", "yes", "on")


def _validate_slug(raw: str, label: str = "profile") -> str:
    clean = (raw or "").strip().lower()
    if not _SLUG_RE.fullmatch(clean):
        raise ValueError(
            f"Invalid {label} {raw!r}: use lowercase letters, digits, '-' or '_' (max 64 chars)."
        )
    return clean


def _clamp_timeout(timeout_s: Any) -> int:
    if timeout_s is None or timeout_s == "":
        return DEFAULT_TIMEOUT_S
    try:
        val = int(timeout_s)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid timeout_s {timeout_s!r}: expected integer seconds.") from exc
    return max(1, min(MAX_TIMEOUT_S, val))


def _validate_env_dict(env: Any) -> dict[str, str]:
    if not env:
        return {}
    if not isinstance(env, dict):
        raise ValueError("env must be an object mapping variable names to string values.")
    out: dict[str, str] = {}
    for k, v in env.items():
        key = str(k).strip()
        if not _ENV_KEY_RE.fullmatch(key):
            raise ValueError(f"Invalid env variable name: {k!r}")
        out[key] = "" if v is None else str(v)
    return out


def _truncate_and_redact(text: str, max_chars: int = MAX_OUTPUT_CHARS) -> tuple[str, bool]:
    cleaned = memory_store.redact_secrets(str(text or ""))
    if len(cleaned) > max_chars:
        return cleaned[:max_chars], True
    return cleaned, False


def _check_safe_upload(local_path: str) -> str:
    raw = os.path.expanduser((local_path or "").strip())
    if not raw:
        raise ValueError("local_path must not be empty.")
    abs_path = os.path.abspath(raw)
    if not os.path.isfile(abs_path):
        raise ValueError(f"Local file not found: {local_path}")
    if _is_truthy(os.environ.get("HERMES_EXEC_ALLOW_SENSITIVE_UPLOAD", "0")):
        return abs_path
    segments = {seg.lower() for seg in abs_path.replace("\\", "/").split("/") if seg}
    if segments & _SENSITIVE_PATH_SEGMENTS:
        raise ValueError(
            "Refused to upload file from a sensitive directory (.ssh/.aws/.gnupg/.kube)."
        )
    base = os.path.basename(abs_path).lower()
    if base in _SENSITIVE_BASENAMES or base.startswith(".env."):
        raise ValueError(f"Refused to upload potentially sensitive file: {base}")
    _, ext = os.path.splitext(base)
    if ext in _SENSITIVE_EXTENSIONS:
        raise ValueError(f"Refused to upload key/certificate file ({ext}).")
    return abs_path


def _default_state() -> dict[str, Any]:
    return {
        "version": 1,
        "default_profile": "local",
        "auto_route_run_command": False,
        "profiles": {
            "local": {
                "backend": "local",
                "workdir": "",
                "shell": "/bin/sh",
            }
        },
        "sessions": {},
    }


def _load_state(path: str) -> dict[str, Any]:
    state = _default_state()
    if not os.path.isfile(path):
        return state
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return state
        profiles = data.get("profiles")
        if isinstance(profiles, dict):
            merged = dict(state["profiles"])
            for k, v in profiles.items():
                if isinstance(v, dict) and str(v.get("backend") or "") in VALID_BACKENDS:
                    merged[str(k)] = dict(v)
            state["profiles"] = merged
        default_prof = str(data.get("default_profile") or "local").strip()
        state["default_profile"] = default_prof if default_prof in state["profiles"] else "local"
        state["auto_route_run_command"] = bool(data.get("auto_route_run_command", False))
        sessions = data.get("sessions")
        if isinstance(sessions, dict):
            state["sessions"] = {
                str(k): dict(v) for k, v in sessions.items() if isinstance(v, dict)
            }
    except Exception:
        return state
    return state


def get_auto_route_target(state_path: Optional[str] = None) -> Optional[str]:
    path = get_backends_path(state_path)
    with _STATE_LOCK:
        state = _load_state(path)
    env_forced = _is_truthy(os.environ.get("HERMES_AUTO_ROUTE_BACKEND", "0"))
    if not (state.get("auto_route_run_command", False) or env_forced):
        return None
    default_prof = str(state.get("default_profile") or "local")
    if default_prof == "local" or default_prof not in state["profiles"]:
        return None
    return default_prof


def _save_state(path: str, state: dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def _ensure_str_list(value: Any, field: str) -> list[str]:
    if value is None or value == "":
        return []
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list of strings.")
    return [str(x).strip() for x in value if str(x).strip()]


def _normalize_profile_config(backend: str, raw_config: Optional[dict[str, Any]]) -> dict[str, Any]:
    b = (backend or "").strip().lower()
    if b not in VALID_BACKENDS:
        raise ValueError(f"Invalid backend {backend!r}: expected one of {sorted(VALID_BACKENDS)}.")
    cfg = dict(raw_config or {})
    if not isinstance(cfg, dict):
        raise ValueError("config must be a JSON object.")

    # Guard against storing raw API keys, tokens, PEM keys, or prompt injections
    memory_store._validate_safe_memory_text(json.dumps(cfg, ensure_ascii=False))

    if b == "local":
        return {
            "backend": "local",
            "workdir": str(cfg.get("workdir") or "").strip(),
            "shell": str(cfg.get("shell") or "/bin/sh").strip() or "/bin/sh",
        }

    if b == "docker":
        return {
            "backend": "docker",
            "image": str(cfg.get("image") or "python:3.12-slim").strip() or "python:3.12-slim",
            "workdir": str(cfg.get("workdir") or "/workspace").strip() or "/workspace",
            "hardened": True if cfg.get("hardened") is None else bool(cfg.get("hardened")),
            "pids_limit": int(cfg.get("pids_limit") if cfg.get("pids_limit") is not None else 256),
            "memory": str(cfg.get("memory") if cfg.get("memory") is not None else "1g").strip(),
            "cpus": str(cfg.get("cpus") if cfg.get("cpus") is not None else "2").strip(),
            "network": str(cfg.get("network") or "bridge").strip() or "bridge",
            "volumes": _ensure_str_list(cfg.get("volumes"), "volumes"),
            "persistent": True if cfg.get("persistent") is None else bool(cfg.get("persistent")),
            "extra_args": _ensure_str_list(cfg.get("extra_args"), "extra_args"),
        }

    if b == "ssh":
        host = str(cfg.get("host") or "").strip()
        if not host:
            raise ValueError("SSH backend requires a non-empty 'host'.")
        port = int(cfg.get("port") if cfg.get("port") is not None else 22)
        if port < 1 or port > 65535:
            raise ValueError(f"Invalid SSH port: {port}")
        identity = str(cfg.get("identity_file") or "").strip()
        if identity:
            identity = os.path.expanduser(identity)
        return {
            "backend": "ssh",
            "host": host,
            "user": str(cfg.get("user") or "").strip(),
            "port": port,
            "identity_file": identity,
            "workdir": str(cfg.get("workdir") or "").strip(),
            "control_persist_s": int(
                cfg.get("control_persist_s") if cfg.get("control_persist_s") is not None else 300
            ),
            "connect_timeout_s": int(
                cfg.get("connect_timeout_s") if cfg.get("connect_timeout_s") is not None else 15
            ),
            "strict_host_key_checking": str(
                cfg.get("strict_host_key_checking") or "accept-new"
            ).strip(),
            "extra_args": _ensure_str_list(cfg.get("extra_args"), "extra_args"),
        }

    if b == "modal":
        return {
            "backend": "modal",
            "app_name": str(cfg.get("app_name") or "agy-hermes-kit").strip() or "agy-hermes-kit",
            "image": str(cfg.get("image") or "python:3.12-slim").strip() or "python:3.12-slim",
            "gpu": str(cfg.get("gpu") or "").strip(),
            "cpu": cfg.get("cpu"),
            "memory": int(cfg["memory"]) if cfg.get("memory") is not None else None,
            "timeout": int(cfg.get("timeout") if cfg.get("timeout") is not None else 600),
            "idle_timeout": int(
                cfg.get("idle_timeout") if cfg.get("idle_timeout") is not None else 180
            ),
            "workdir": str(cfg.get("workdir") or "/workspace").strip() or "/workspace",
            "python_bin": str(cfg.get("python_bin") or sys.executable).strip() or sys.executable,
            "persistent": True if cfg.get("persistent") is None else bool(cfg.get("persistent")),
        }

    if b == "daytona":
        mode = str(cfg.get("mode") or "auto").strip().lower()
        if mode not in ("auto", "rest", "sdk"):
            raise ValueError(f"Invalid daytona mode {mode!r}: expected 'auto', 'rest', or 'sdk'.")
        api_key_env = str(cfg.get("api_key_env") or "DAYTONA_API_KEY").strip()
        if not _ENV_KEY_RE.fullmatch(api_key_env):
            raise ValueError(f"Invalid api_key_env name: {api_key_env!r}")
        return {
            "backend": "daytona",
            "api_url": str(cfg.get("api_url") or "").strip().rstrip("/"),
            "toolbox_url": str(cfg.get("toolbox_url") or "").strip().rstrip("/"),
            "api_key_env": api_key_env,
            "image": str(cfg.get("image") or "").strip(),
            "snapshot": str(cfg.get("snapshot") or "").strip(),
            "target": str(cfg.get("target") or "").strip(),
            "auto_stop_interval": int(
                cfg.get("auto_stop_interval") if cfg.get("auto_stop_interval") is not None else 15
            ),
            "workdir": str(cfg.get("workdir") or "/workspace").strip() or "/workspace",
            "python_bin": str(cfg.get("python_bin") or sys.executable).strip() or sys.executable,
            "mode": mode,
            "persistent": True if cfg.get("persistent") is None else bool(cfg.get("persistent")),
        }

    # singularity
    image = str(cfg.get("image") or "").strip()
    if not image:
        raise ValueError("Singularity/Apptainer backend requires a non-empty 'image' (.sif path or docker:// URI).")
    binary = str(cfg.get("binary") or "auto").strip() or "auto"
    return {
        "backend": "singularity",
        "image": image,
        "binary": binary,
        "workdir": str(cfg.get("workdir") or "").strip(),
        "binds": _ensure_str_list(cfg.get("binds"), "binds"),
        "gpu": bool(cfg.get("gpu", False)),
        "containall": True if cfg.get("containall") is None else bool(cfg.get("containall")),
        "cleanenv": True if cfg.get("cleanenv") is None else bool(cfg.get("cleanenv")),
        "persistent": True if cfg.get("persistent") is None else bool(cfg.get("persistent")),
        "extra_args": _ensure_str_list(cfg.get("extra_args"), "extra_args"),
    }


def _module_available(module_name: str, python_bin: str = "") -> bool:
    if not python_bin or os.path.abspath(python_bin) == os.path.abspath(sys.executable):
        return importlib.util.find_spec(module_name) is not None
    try:
        res = subprocess.run(
            [python_bin, "-c", f"import importlib.util, sys; sys.exit(0 if importlib.util.find_spec({module_name!r}) else 1)"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
        )
        return res.returncode == 0
    except Exception:
        return False


def _resolve_singularity_bin(pref: str = "auto") -> Optional[str]:
    if pref and pref != "auto":
        return shutil.which(pref)
    return shutil.which("apptainer") or shutil.which("singularity")


def probe_backends() -> dict[str, dict[str, Any]]:
    docker_bin = shutil.which("docker")
    ssh_bin = shutil.which("ssh")
    scp_bin = shutil.which("scp")
    modal_cli = shutil.which("modal")
    modal_sdk = _module_available("modal")
    daytona_cli = shutil.which("daytona")
    daytona_sdk = _module_available("daytona") or _module_available("daytona_sdk")
    daytona_key = bool(os.environ.get("DAYTONA_API_KEY", "").strip())
    sing_bin = _resolve_singularity_bin("auto")

    return {
        "local": {
            "available": True,
            "binary": "/bin/sh",
            "note": "Host shell execution (zero extra setup).",
        },
        "docker": {
            "available": bool(docker_bin),
            "binary": docker_bin or "",
            "note": "Hardened container sandbox (--cap-drop=ALL, no-new-privileges, pids/mem/cpu limits)."
            if docker_bin
            else "Install Docker Desktop / docker CLI.",
        },
        "ssh": {
            "available": bool(ssh_bin and scp_bin),
            "binary": ssh_bin or "",
            "scp": scp_bin or "",
            "note": "Remote server execution with SSH ControlMaster multiplexing."
            if (ssh_bin and scp_bin)
            else "Install OpenSSH client (ssh & scp).",
        },
        "modal": {
            "available": bool(modal_cli or modal_sdk),
            "cli": modal_cli or "",
            "sdk_installed": modal_sdk,
            "note": "Serverless GPU/CPU sandboxes (requires `modal` Python SDK + auth)."
            if (modal_cli or modal_sdk)
            else "Install with: pip install modal && modal setup",
        },
        "daytona": {
            "available": bool(daytona_sdk or daytona_key),
            "cli": daytona_cli or "",
            "sdk_installed": daytona_sdk,
            "api_key_set": daytona_key,
            "note": "Cloud sandbox via Daytona REST/Toolbox API or SDK."
            if (daytona_sdk or daytona_key)
            else "Set DAYTONA_API_KEY (or install `daytona` SDK).",
        },
        "singularity": {
            "available": bool(sing_bin),
            "binary": sing_bin or "",
            "note": "Apptainer/Singularity HPC container backend."
            if sing_bin
            else "Install apptainer or singularity.",
        },
    }


def _result_payload(
    backend: str,
    profile: str,
    session_id: str,
    exit_code: int,
    stdout: str,
    stderr: str,
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    out_text, out_trunc = _truncate_and_redact(stdout)
    err_text, err_trunc = _truncate_and_redact(stderr)
    payload: dict[str, Any] = {
        "ok": exit_code == 0,
        "backend": backend,
        "profile": profile,
        "session_id": session_id,
        "exit_code": int(exit_code),
        "stdout": out_text,
        "stderr": err_text,
        "truncated": bool(out_trunc or err_trunc),
    }
    if extra:
        payload.update(extra)
    return payload


def _wrap_shell_command(command: str, workdir: str, env_map: dict[str, str]) -> str:
    parts: list[str] = []
    for k, v in env_map.items():
        parts.append(f"export {k}={shlex.quote(v)}")
    if workdir:
        parts.append(f"cd {shlex.quote(workdir)}")
    parts.append(command)
    if len(parts) == 1:
        return command
    return " && ".join(parts)


# ---------------------------------------------------------------------------
# Backend Drivers
# ---------------------------------------------------------------------------

def _docker_hardening_args(cfg: dict[str, Any]) -> list[str]:
    if not cfg.get("hardened", True):
        return []
    args = [
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
    ]
    if cfg.get("pids_limit"):
        args.append(f"--pids-limit={int(cfg['pids_limit'])}")
    if cfg.get("memory"):
        args.append(f"--memory={cfg['memory']}")
    if cfg.get("cpus"):
        args.append(f"--cpus={cfg['cpus']}")
    return args


def _docker_start(cfg: dict[str, Any], session_id: str, timeout_s: int) -> str:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise ValueError("Docker CLI not found in PATH.")
    container_name = f"hermes-sb-{session_id}"
    cmd = [
        docker_bin,
        "run",
        "-d",
        "--name",
        container_name,
        "--network",
        str(cfg.get("network") or "bridge"),
    ]
    cmd.extend(_docker_hardening_args(cfg))
    for vol in cfg.get("volumes") or []:
        cmd.extend(["-v", vol])
    if cfg.get("workdir"):
        cmd.extend(["-w", str(cfg["workdir"])])
    cmd.extend(cfg.get("extra_args") or [])
    cmd.extend(
        [
            str(cfg["image"]),
            "sh",
            "-c",
            "trap 'exit 0' TERM INT; while :; do sleep 3600; done",
        ]
    )
    res = subprocess.run(
        cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout_s
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
        raise RuntimeError(f"docker run failed: {memory_store.redact_secrets(err)}")
    return container_name


def _docker_run(
    cfg: dict[str, Any],
    handle: str,
    command: str,
    workdir: str,
    env_map: dict[str, str],
    timeout_s: int,
) -> tuple[int, str, str]:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise ValueError("Docker CLI not found in PATH.")
    eff_workdir = workdir or str(cfg.get("workdir") or "")
    if handle:
        cmd = [docker_bin, "exec"]
        if eff_workdir:
            cmd.extend(["-w", eff_workdir])
        for k, v in env_map.items():
            cmd.extend(["-e", f"{k}={v}"])
        cmd.extend([handle, "sh", "-lc", command])
    else:
        cmd = [docker_bin, "run", "--rm", "--network", str(cfg.get("network") or "bridge")]
        cmd.extend(_docker_hardening_args(cfg))
        for vol in cfg.get("volumes") or []:
            cmd.extend(["-v", vol])
        if eff_workdir:
            cmd.extend(["-w", eff_workdir])
        for k, v in env_map.items():
            cmd.extend(["-e", f"{k}={v}"])
        cmd.extend(cfg.get("extra_args") or [])
        cmd.extend([str(cfg["image"]), "sh", "-lc", command])
    res = subprocess.run(
        cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout_s
    )
    return res.returncode, res.stdout or "", res.stderr or ""


def _docker_cp(src: str, dst: str, timeout_s: int) -> None:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise ValueError("Docker CLI not found in PATH.")
    res = subprocess.run(
        [docker_bin, "cp", src, dst],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )
    if res.returncode != 0:
        raise RuntimeError(f"docker cp failed: {(res.stderr or res.stdout).strip()}")


def _docker_stop(handle: str, timeout_s: int) -> None:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise ValueError("Docker CLI not found in PATH.")
    subprocess.run(
        [docker_bin, "rm", "-f", handle],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=min(30, timeout_s),
    )


def _ssh_target(cfg: dict[str, Any]) -> str:
    user = str(cfg.get("user") or "").strip()
    host = str(cfg["host"]).strip()
    return f"{user}@{host}" if user else host


def _ssh_base_args(cfg: dict[str, Any], ctrl_path: str) -> list[str]:
    ssh_bin = shutil.which("ssh")
    if not ssh_bin:
        raise ValueError("ssh CLI not found in PATH.")
    args = [
        ssh_bin,
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={int(cfg.get('connect_timeout_s') or 15)}",
        "-o",
        f"StrictHostKeyChecking={cfg.get('strict_host_key_checking') or 'accept-new'}",
        "-o",
        "ControlMaster=auto",
        "-o",
        f"ControlPath={ctrl_path}",
        "-o",
        f"ControlPersist={int(cfg.get('control_persist_s') or 300)}",
        "-p",
        str(int(cfg.get("port") or 22)),
    ]
    if cfg.get("identity_file"):
        args.extend(["-i", str(cfg["identity_file"])])
    args.extend(cfg.get("extra_args") or [])
    return args


def _ssh_control_socket(session_id: str) -> str:
    ctrl_dir = get_ssh_control_dir()
    os.makedirs(ctrl_dir, mode=0o700, exist_ok=True)
    return os.path.join(ctrl_dir, f"{session_id}.sock")


def _ssh_start(cfg: dict[str, Any], session_id: str, timeout_s: int) -> str:
    ctrl_path = _ssh_control_socket(session_id)
    cmd = _ssh_base_args(cfg, ctrl_path) + [_ssh_target(cfg), "true"]
    res = subprocess.run(
        cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout_s
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"ssh ControlMaster failed: {memory_store.redact_secrets((res.stderr or res.stdout).strip())}"
        )
    return ctrl_path


def _ssh_run(
    cfg: dict[str, Any],
    ctrl_path: str,
    command: str,
    workdir: str,
    env_map: dict[str, str],
    timeout_s: int,
) -> tuple[int, str, str]:
    eff_workdir = workdir or str(cfg.get("workdir") or "")
    wrapped = _wrap_shell_command(command, eff_workdir, env_map)
    cmd = _ssh_base_args(cfg, ctrl_path) + [_ssh_target(cfg), wrapped]
    res = subprocess.run(
        cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout_s
    )
    return res.returncode, res.stdout or "", res.stderr or ""


def _scp_transfer(
    cfg: dict[str, Any],
    ctrl_path: str,
    local_path: str,
    remote_path: str,
    direction: str,
    timeout_s: int,
) -> None:
    scp_bin = shutil.which("scp")
    if not scp_bin:
        raise ValueError("scp CLI not found in PATH.")
    target = _ssh_target(cfg)
    cmd = [
        scp_bin,
        "-P",
        str(int(cfg.get("port") or 22)),
        "-o",
        "BatchMode=yes",
        "-o",
        f"StrictHostKeyChecking={cfg.get('strict_host_key_checking') or 'accept-new'}",
        "-o",
        f"ControlPath={ctrl_path}",
    ]
    if cfg.get("identity_file"):
        cmd.extend(["-i", str(cfg["identity_file"])])
    if direction == "upload":
        cmd.extend([local_path, f"{target}:{remote_path}"])
    else:
        os.makedirs(os.path.dirname(os.path.abspath(local_path)) or ".", exist_ok=True)
        cmd.extend([f"{target}:{remote_path}", local_path])
    res = subprocess.run(
        cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout_s
    )
    if res.returncode != 0:
        raise RuntimeError(f"scp {direction} failed: {(res.stderr or res.stdout).strip()}")


def _ssh_stop(cfg: dict[str, Any], ctrl_path: str, timeout_s: int) -> None:
    ssh_bin = shutil.which("ssh")
    if not ssh_bin:
        return
    subprocess.run(
        [ssh_bin, "-O", "exit", "-o", f"ControlPath={ctrl_path}", _ssh_target(cfg)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=min(15, timeout_s),
    )


def _run_python_helper(
    python_bin: str, script: str, payload: dict[str, Any], timeout_s: int
) -> dict[str, Any]:
    res = subprocess.run(
        [python_bin, "-c", script],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        timeout=timeout_s + 30,
    )
    raw = (res.stdout or "").strip()
    if raw:
        try:
            last_line = raw.splitlines()[-1]
            data = json.loads(last_line)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass
    err = (res.stderr or raw or f"helper exited with code {res.returncode}").strip()
    return {"ok": False, "error": memory_store.redact_secrets(err)}


def _daytona_api_key(cfg: dict[str, Any]) -> str:
    env_name = str(cfg.get("api_key_env") or "DAYTONA_API_KEY")
    key = os.environ.get(env_name, "").strip()
    if not key:
        raise ValueError(
            f"Daytona API key env var {env_name!r} is not set. Export it in your environment."
        )
    return key


def _daytona_api_url(cfg: dict[str, Any]) -> str:
    return (
        str(cfg.get("api_url") or "").strip()
        or os.environ.get("DAYTONA_API_URL", "").strip()
        or "https://app.daytona.io/api"
    ).rstrip("/")


def _daytona_toolbox_url(cfg: dict[str, Any], sandbox_id: str, stored_toolbox: str = "") -> str:
    if stored_toolbox:
        return stored_toolbox.rstrip("/")
    if cfg.get("toolbox_url"):
        return str(cfg["toolbox_url"]).rstrip("/")
    env_tb = os.environ.get("DAYTONA_TOOLBOX_URL", "").strip()
    if env_tb:
        return env_tb.rstrip("/")
    api_url = _daytona_api_url(cfg)
    if sandbox_id:
        return f"{api_url}/toolbox/{sandbox_id}"
    return f"{api_url}/toolbox"


def _daytona_http_json(
    method: str,
    url: str,
    api_key: str,
    body: Optional[dict[str, Any]] = None,
    timeout_s: int = 60,
) -> dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }
    data_bytes = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data_bytes = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        raw = resp.read().decode("utf-8", errors="replace").strip()
        if not raw:
            return {}
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"result": parsed}


def _daytona_http_multipart(
    url: str,
    api_key: str,
    file_path: str,
    timeout_s: int = 60,
) -> dict[str, Any]:
    boundary = f"----HermesDaytona{uuid.uuid4().hex}"
    filename = os.path.basename(file_path)
    mime, _ = mimetypes.guess_type(filename)
    mime = mime or "application/octet-stream"
    with open(file_path, "rb") as fh:
        content = fh.read()
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        raw = resp.read().decode("utf-8", errors="replace").strip()
        return json.loads(raw) if raw else {}


def _daytona_use_sdk(cfg: dict[str, Any]) -> bool:
    mode = str(cfg.get("mode") or "auto")
    if mode == "sdk":
        return True
    if mode == "rest":
        return False
    py_bin = str(cfg.get("python_bin") or sys.executable)
    return _module_available("daytona", py_bin) or _module_available("daytona_sdk", py_bin)


def _daytona_rest_start(cfg: dict[str, Any], timeout_s: int) -> tuple[str, str]:
    api_key = _daytona_api_key(cfg)
    api_url = _daytona_api_url(cfg)
    payload: dict[str, Any] = {}
    if cfg.get("image"):
        payload["image"] = cfg["image"]
    if cfg.get("snapshot"):
        payload["snapshot"] = cfg["snapshot"]
    if cfg.get("target"):
        payload["target"] = cfg["target"]
    if cfg.get("auto_stop_interval") is not None:
        payload["autoStopInterval"] = int(cfg["auto_stop_interval"])
    resp = _daytona_http_json("POST", f"{api_url}/sandbox", api_key, body=payload, timeout_s=timeout_s)
    sb_id = str(resp.get("id") or resp.get("sandboxId") or "").strip()
    if not sb_id:
        raise RuntimeError(f"Daytona sandbox creation returned no ID: {resp}")
    toolbox_url = str(resp.get("toolboxUrl") or resp.get("toolbox_url") or "").strip().rstrip("/")
    return sb_id, toolbox_url


def _daytona_rest_run(
    cfg: dict[str, Any],
    sandbox_id: str,
    toolbox_url: str,
    command: str,
    workdir: str,
    timeout_s: int,
) -> tuple[int, str, str]:
    api_key = _daytona_api_key(cfg)
    tb = _daytona_toolbox_url(cfg, sandbox_id, toolbox_url)
    payload: dict[str, Any] = {"command": command, "timeout": timeout_s}
    eff_workdir = workdir or str(cfg.get("workdir") or "")
    if eff_workdir:
        payload["cwd"] = eff_workdir
    resp = _daytona_http_json(
        "POST", f"{tb}/process/execute", api_key, body=payload, timeout_s=timeout_s + 15
    )
    exit_code = int(resp.get("exitCode", resp.get("exit_code", 0)) or 0)
    stdout = str(resp.get("stdout") or resp.get("result") or "")
    stderr = str(resp.get("stderr") or "")
    return exit_code, stdout, stderr


def _daytona_rest_stop(cfg: dict[str, Any], sandbox_id: str, timeout_s: int) -> None:
    api_key = _daytona_api_key(cfg)
    api_url = _daytona_api_url(cfg)
    _daytona_http_json("DELETE", f"{api_url}/sandbox/{urllib.parse.quote(sandbox_id)}", api_key, timeout_s=timeout_s)


def _singularity_flags(cfg: dict[str, Any], include_instance_opts: bool = True) -> list[str]:
    flags: list[str] = []
    if include_instance_opts:
        if cfg.get("containall", True):
            flags.append("--containall")
        if cfg.get("cleanenv", True):
            flags.append("--cleanenv")
        if cfg.get("gpu", False):
            flags.append("--nv")
        for bind in cfg.get("binds") or []:
            flags.extend(["-B", bind])
    if cfg.get("workdir"):
        flags.extend(["--pwd", str(cfg["workdir"])])
    if include_instance_opts:
        flags.extend(cfg.get("extra_args") or [])
    return flags


def _singularity_start(cfg: dict[str, Any], session_id: str, timeout_s: int) -> str:
    sing_bin = _resolve_singularity_bin(str(cfg.get("binary") or "auto"))
    if not sing_bin:
        raise ValueError("Neither 'apptainer' nor 'singularity' found in PATH.")
    inst_name = f"hermes_{session_id.replace('-', '_')}"
    cmd = [sing_bin, "instance", "start"]
    cmd.extend(_singularity_flags(cfg, include_instance_opts=True))
    cmd.extend([str(cfg["image"]), inst_name])
    res = subprocess.run(
        cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout_s
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"singularity instance start failed: {(res.stderr or res.stdout).strip()}"
        )
    return inst_name


def _singularity_run(
    cfg: dict[str, Any],
    inst_name: str,
    command: str,
    workdir: str,
    env_map: dict[str, str],
    timeout_s: int,
) -> tuple[int, str, str]:
    sing_bin = _resolve_singularity_bin(str(cfg.get("binary") or "auto"))
    if not sing_bin:
        raise ValueError("Neither 'apptainer' nor 'singularity' found in PATH.")
    cmd = [sing_bin, "exec"]
    if inst_name:
        if workdir or cfg.get("workdir"):
            cmd.extend(["--pwd", workdir or str(cfg["workdir"])])
        for k, v in env_map.items():
            cmd.extend(["--env", f"{k}={v}"])
        cmd.extend([f"instance://{inst_name}", "/bin/sh", "-lc", command])
    else:
        cmd.extend(_singularity_flags(cfg, include_instance_opts=True))
        if workdir:
            cmd.extend(["--pwd", workdir])
        for k, v in env_map.items():
            cmd.extend(["--env", f"{k}={v}"])
        cmd.extend([str(cfg["image"]), "/bin/sh", "-lc", command])
    res = subprocess.run(
        cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout_s
    )
    return res.returncode, res.stdout or "", res.stderr or ""


def _singularity_stop(cfg: dict[str, Any], inst_name: str, timeout_s: int) -> None:
    sing_bin = _resolve_singularity_bin(str(cfg.get("binary") or "auto"))
    if not sing_bin:
        return
    subprocess.run(
        [sing_bin, "instance", "stop", inst_name],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=min(30, timeout_s),
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _resolve_profile(
    state: dict[str, Any], profile: str = "", backend: str = ""
) -> tuple[str, dict[str, Any]]:
    profiles = state["profiles"]
    if profile and profile.strip():
        name = _validate_slug(profile, "profile")
        if name not in profiles:
            raise ValueError(
                f"Profile {name!r} not found. Configured profiles: {sorted(profiles.keys())}."
            )
        return name, dict(profiles[name])
    if backend and backend.strip():
        b = backend.strip().lower()
        if b not in VALID_BACKENDS:
            raise ValueError(f"Invalid backend {backend!r}: expected one of {sorted(VALID_BACKENDS)}.")
        for pname, pcfg in profiles.items():
            if pcfg.get("backend") == b:
                return pname, dict(pcfg)
        if b == "local":
            return "local", dict(profiles["local"])
        raise ValueError(
            f"No profile configured for backend {b!r}. Call exec_backend(action='configure', profile='{b}', backend='{b}', config={{...}})."
        )
    default_name = str(state.get("default_profile") or "local")
    if default_name not in profiles:
        default_name = "local"
    return default_name, dict(profiles[default_name])


def manage_exec_backend(
    action: str,
    profile: str = "",
    backend: str = "",
    config: Optional[dict[str, Any]] = None,
    command: str = "",
    session_id: str = "",
    workdir: str = "",
    env: Optional[dict[str, str]] = None,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    persistent: Optional[bool] = None,
    local_path: str = "",
    remote_path: str = "",
    set_default: bool = False,
    all_sessions: bool = False,
    enabled: Optional[bool] = None,
    state_path: Optional[str] = None,
) -> dict[str, Any]:
    act = (action or "").strip().lower()
    if act not in VALID_ACTIONS:
        raise ValueError(f"Invalid action {action!r}: expected one of {sorted(VALID_ACTIONS)}.")

    path = get_backends_path(state_path)
    safe_timeout = _clamp_timeout(timeout_s)
    env_map = _validate_env_dict(env)

    with _STATE_LOCK:
        state = _load_state(path)

    if act == "status":
        return {
            "ok": True,
            "action": "status",
            "state_file": path,
            "default_profile": state["default_profile"],
            "auto_route_run_command": bool(state.get("auto_route_run_command", False)),
            "backends": probe_backends(),
            "profiles": state["profiles"],
            "session_count": len(state["sessions"]),
            "sessions": state["sessions"],
        }

    if act == "list_profiles":
        return {
            "ok": True,
            "action": "list_profiles",
            "state_file": path,
            "default_profile": state["default_profile"],
            "auto_route_run_command": bool(state.get("auto_route_run_command", False)),
            "profiles": state["profiles"],
        }

    if act == "list_sessions":
        return {
            "ok": True,
            "action": "list_sessions",
            "count": len(state["sessions"]),
            "sessions": state["sessions"],
        }

    if act == "configure":
        pname = _validate_slug(profile or backend, "profile")
        if pname == "local" and (backend and backend.strip().lower() != "local"):
            raise ValueError("Built-in profile 'local' must use backend='local'.")
        eff_backend = (backend or pname).strip().lower()
        normalized = _normalize_profile_config(eff_backend, config)
        with _STATE_LOCK:
            state = _load_state(path)
            state["profiles"][pname] = normalized
            if set_default:
                state["default_profile"] = pname
            _save_state(path, state)
        return {
            "ok": True,
            "action": "configure",
            "profile": pname,
            "default_profile": state["default_profile"],
            "config": normalized,
        }

    if act == "remove_profile":
        pname = _validate_slug(profile, "profile")
        if pname == "local":
            raise ValueError("Cannot remove the built-in 'local' profile.")
        with _STATE_LOCK:
            state = _load_state(path)
            if pname not in state["profiles"]:
                raise ValueError(f"Profile {pname!r} not found.")
            state["profiles"].pop(pname)
            if state["default_profile"] == pname:
                state["default_profile"] = "local"
            _save_state(path, state)
        return {
            "ok": True,
            "action": "remove_profile",
            "removed": pname,
            "default_profile": state["default_profile"],
        }

    if act == "set_default":
        pname = _validate_slug(profile, "profile")
        with _STATE_LOCK:
            state = _load_state(path)
            if pname not in state["profiles"]:
                raise ValueError(
                    f"Profile {pname!r} not found. Configured: {sorted(state['profiles'].keys())}."
                )
            state["default_profile"] = pname
            _save_state(path, state)
        return {
            "ok": True,
            "action": "set_default",
            "default_profile": pname,
        }

    if act == "set_auto_route":
        new_val = True if enabled is None else bool(enabled)
        with _STATE_LOCK:
            state = _load_state(path)
            if profile and profile.strip():
                pname = _validate_slug(profile, "profile")
                if pname not in state["profiles"]:
                    raise ValueError(
                        f"Profile {pname!r} not found. Configured: {sorted(state['profiles'].keys())}."
                    )
                state["default_profile"] = pname
            state["auto_route_run_command"] = new_val
            _save_state(path, state)
        return {
            "ok": True,
            "action": "set_auto_route",
            "auto_route_run_command": bool(state["auto_route_run_command"]),
            "default_profile": state["default_profile"],
        }

    if act == "stop":
        with _STATE_LOCK:
            state = _load_state(path)
        targets: list[tuple[str, dict[str, Any]]] = []
        if all_sessions:
            targets = list(state["sessions"].items())
        elif session_id:
            sid = session_id.strip()
            if sid in state["sessions"]:
                targets = [(sid, state["sessions"][sid])]
        else:
            raise ValueError("Provide 'session_id' or set all_sessions=true for action='stop'.")

        stopped: list[str] = []
        errors: list[dict[str, str]] = []
        for sid, sess in targets:
            b = str(sess.get("backend") or "")
            handle = str(sess.get("handle") or "")
            pcfg = state["profiles"].get(str(sess.get("profile") or ""), {})
            try:
                if b == "docker" and handle:
                    _docker_stop(handle, safe_timeout)
                elif b == "ssh" and handle:
                    _ssh_stop(pcfg, handle, safe_timeout)
                elif b == "modal" and handle:
                    _run_python_helper(
                        str(pcfg.get("python_bin") or sys.executable),
                        _MODAL_HELPER_SCRIPT,
                        {"op": "stop", "config": pcfg, "handle": handle},
                        safe_timeout,
                    )
                elif b == "daytona" and handle:
                    if _daytona_use_sdk(pcfg):
                        _run_python_helper(
                            str(pcfg.get("python_bin") or sys.executable),
                            _DAYTONA_HELPER_SCRIPT,
                            {"op": "stop", "config": pcfg, "handle": handle},
                            safe_timeout,
                        )
                    else:
                        _daytona_rest_stop(pcfg, handle, safe_timeout)
                elif b == "singularity" and handle:
                    _singularity_stop(pcfg, handle, safe_timeout)
                stopped.append(sid)
            except Exception as exc:
                errors.append({"session_id": sid, "error": memory_store.redact_secrets(str(exc))})

        with _STATE_LOCK:
            state = _load_state(path)
            for sid in stopped:
                state["sessions"].pop(sid, None)
            _save_state(path, state)
        return {"ok": len(errors) == 0, "action": "stop", "stopped": stopped, "errors": errors}

    # Actions requiring a resolved profile
    with _STATE_LOCK:
        state = _load_state(path)
        if session_id and session_id.strip() in state["sessions"] and not profile and not backend:
            sess_info = state["sessions"][session_id.strip()]
            pname = str(sess_info.get("profile") or "local")
            pcfg = dict(state["profiles"].get(pname, {"backend": sess_info.get("backend", "local")}))
        else:
            pname, pcfg = _resolve_profile(state, profile=profile, backend=backend)

    btype = str(pcfg.get("backend") or "local")

    if act == "start":
        sid = _validate_slug(session_id, "session_id") if session_id.strip() else uuid.uuid4().hex[:8]
        handle = ""
        toolbox_url = ""
        if btype == "local":
            handle = "local"
        elif btype == "docker":
            handle = _docker_start(pcfg, sid, safe_timeout)
        elif btype == "ssh":
            handle = _ssh_start(pcfg, sid, safe_timeout)
        elif btype == "modal":
            res = _run_python_helper(
                str(pcfg.get("python_bin") or sys.executable),
                _MODAL_HELPER_SCRIPT,
                {"op": "start", "config": pcfg},
                safe_timeout,
            )
            if not res.get("ok"):
                raise RuntimeError(str(res.get("error") or "modal start failed"))
            handle = str(res["handle"])
        elif btype == "daytona":
            if _daytona_use_sdk(pcfg):
                res = _run_python_helper(
                    str(pcfg.get("python_bin") or sys.executable),
                    _DAYTONA_HELPER_SCRIPT,
                    {"op": "start", "config": pcfg},
                    safe_timeout,
                )
                if not res.get("ok"):
                    raise RuntimeError(str(res.get("error") or "daytona start failed"))
                handle = str(res["handle"])
            else:
                handle, toolbox_url = _daytona_rest_start(pcfg, safe_timeout)
        elif btype == "singularity":
            handle = _singularity_start(pcfg, sid, safe_timeout)

        sess_rec = {
            "session_id": sid,
            "profile": pname,
            "backend": btype,
            "handle": handle,
            "toolbox_url": toolbox_url,
            "created_at": _now_iso(),
            "last_used_at": _now_iso(),
        }
        with _STATE_LOCK:
            state = _load_state(path)
            state["sessions"][sid] = sess_rec
            _save_state(path, state)
        return {"ok": True, "action": "start", "session": sess_rec}

    if act == "run":
        cmd_str = (command or "").strip()
        if not cmd_str:
            raise ValueError("command must not be empty for action='run'.")

        sid = session_id.strip()
        sess_rec = state["sessions"].get(sid) if sid else None
        use_persistent = (
            bool(persistent)
            if persistent is not None
            else (bool(sess_rec) or bool(pcfg.get("persistent", False)))
        )

        handle = str(sess_rec.get("handle") or "") if sess_rec else ""
        toolbox_url = str(sess_rec.get("toolbox_url") or "") if sess_rec else ""

        if btype == "local":
            eff_cwd = workdir or str(pcfg.get("workdir") or "") or None
            merged_env = os.environ.copy()
            merged_env.update(env_map)
            shell_bin = str(pcfg.get("shell") or "/bin/sh")
            proc = subprocess.run(
                [shell_bin, "-lc", cmd_str],
                cwd=eff_cwd,
                env=merged_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=safe_timeout,
            )
            return _result_payload(btype, pname, sid or "local", proc.returncode, proc.stdout or "", proc.stderr or "")

        if use_persistent and not handle:
            started = manage_exec_backend(
                "start",
                profile=pname,
                session_id=sid,
                timeout_s=safe_timeout,
                state_path=path,
            )
            sess_rec = started["session"]
            sid = sess_rec["session_id"]
            handle = str(sess_rec["handle"])
            toolbox_url = str(sess_rec.get("toolbox_url") or "")

        if btype == "docker":
            rc, out, err = _docker_run(pcfg, handle, cmd_str, workdir, env_map, safe_timeout)
        elif btype == "ssh":
            ctrl = handle or _ssh_control_socket(sid or "default")
            rc, out, err = _ssh_run(pcfg, ctrl, cmd_str, workdir, env_map, safe_timeout)
        elif btype == "modal":
            res = _run_python_helper(
                str(pcfg.get("python_bin") or sys.executable),
                _MODAL_HELPER_SCRIPT,
                {
                    "op": "run",
                    "config": pcfg,
                    "handle": handle,
                    "command": cmd_str,
                    "workdir": workdir,
                    "env": env_map,
                    "timeout_s": safe_timeout,
                },
                safe_timeout,
            )
            if "exit_code" not in res and not res.get("ok"):
                return _result_payload(btype, pname, sid, 1, "", str(res.get("error") or "modal error"))
            rc = int(res.get("exit_code", 0 if res.get("ok") else 1))
            out = str(res.get("stdout") or "")
            err = str(res.get("stderr") or res.get("error") or "")
        elif btype == "daytona":
            if _daytona_use_sdk(pcfg):
                res = _run_python_helper(
                    str(pcfg.get("python_bin") or sys.executable),
                    _DAYTONA_HELPER_SCRIPT,
                    {
                        "op": "run",
                        "config": pcfg,
                        "handle": handle,
                        "command": cmd_str,
                        "workdir": workdir,
                        "timeout_s": safe_timeout,
                    },
                    safe_timeout,
                )
                if "exit_code" not in res and not res.get("ok"):
                    return _result_payload(btype, pname, sid, 1, "", str(res.get("error") or "daytona error"))
                rc = int(res.get("exit_code", 0 if res.get("ok") else 1))
                out = str(res.get("stdout") or "")
                err = str(res.get("stderr") or res.get("error") or "")
            else:
                ephemeral = not handle
                if ephemeral:
                    handle, toolbox_url = _daytona_rest_start(pcfg, safe_timeout)
                try:
                    rc, out, err = _daytona_rest_run(
                        pcfg, handle, toolbox_url, cmd_str, workdir, safe_timeout
                    )
                finally:
                    if ephemeral and handle:
                        try:
                            _daytona_rest_stop(pcfg, handle, min(30, safe_timeout))
                        except Exception:
                            pass
        elif btype == "singularity":
            rc, out, err = _singularity_run(pcfg, handle, cmd_str, workdir, env_map, safe_timeout)
        else:
            raise ValueError(f"Unsupported backend: {btype}")

        if sid and sess_rec:
            with _STATE_LOCK:
                state = _load_state(path)
                if sid in state["sessions"]:
                    state["sessions"][sid]["last_used_at"] = _now_iso()
                    _save_state(path, state)
        return _result_payload(btype, pname, sid, rc, out, err)

    # upload / download
    if not local_path or not remote_path:
        raise ValueError(f"Both local_path and remote_path are required for action='{act}'.")

    if act == "upload":
        src_local = _check_safe_upload(local_path)
        if btype == "local":
            dst = os.path.abspath(os.path.expanduser(remote_path))
            os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
            shutil.copy2(src_local, dst)
            return {"ok": True, "action": "upload", "backend": btype, "local_path": src_local, "remote_path": dst}
        sid = session_id.strip()
        sess_rec = state["sessions"].get(sid) if sid else None
        if not sess_rec:
            raise ValueError(f"Active session_id is required for {btype} upload. Call action='start' first.")
        handle = str(sess_rec["handle"])
        toolbox_url = str(sess_rec.get("toolbox_url") or "")
        if btype == "docker":
            _docker_cp(src_local, f"{handle}:{remote_path}", safe_timeout)
        elif btype == "ssh":
            _scp_transfer(pcfg, handle, src_local, remote_path, "upload", safe_timeout)
        elif btype == "modal":
            res = _run_python_helper(
                str(pcfg.get("python_bin") or sys.executable),
                _MODAL_HELPER_SCRIPT,
                {"op": "upload", "config": pcfg, "handle": handle, "local_path": src_local, "remote_path": remote_path},
                safe_timeout,
            )
            if not res.get("ok"):
                raise RuntimeError(str(res.get("error") or "modal upload failed"))
        elif btype == "daytona":
            if _daytona_use_sdk(pcfg):
                res = _run_python_helper(
                    str(pcfg.get("python_bin") or sys.executable),
                    _DAYTONA_HELPER_SCRIPT,
                    {"op": "upload", "config": pcfg, "handle": handle, "local_path": src_local, "remote_path": remote_path},
                    safe_timeout,
                )
                if not res.get("ok"):
                    raise RuntimeError(str(res.get("error") or "daytona upload failed"))
            else:
                tb = _daytona_toolbox_url(pcfg, handle, toolbox_url)
                url = f"{tb}/files/upload?path={urllib.parse.quote(remote_path)}"
                _daytona_http_multipart(url, _daytona_api_key(pcfg), src_local, timeout_s=safe_timeout)
        elif btype == "singularity":
            sing_bin = _resolve_singularity_bin(str(pcfg.get("binary") or "auto"))
            if not sing_bin:
                raise ValueError("Neither 'apptainer' nor 'singularity' found in PATH.")
            with open(src_local, "rb") as fh:
                data = fh.read()
            res = subprocess.run(
                [sing_bin, "exec", f"instance://{handle}", "/bin/sh", "-c", 'mkdir -p "$(dirname "$1")" && cat > "$1"', "_", remote_path],
                input=data,
                capture_output=True,
                timeout=safe_timeout,
            )
            if res.returncode != 0:
                raise RuntimeError(res.stderr.decode("utf-8", errors="replace").strip() or "singularity upload failed")
        return {"ok": True, "action": "upload", "backend": btype, "session_id": sid, "local_path": src_local, "remote_path": remote_path}

    # download
    dst_local = os.path.abspath(os.path.expanduser(local_path))
    if btype == "local":
        src = os.path.abspath(os.path.expanduser(remote_path))
        if not os.path.isfile(src):
            raise ValueError(f"Source file not found: {remote_path}")
        os.makedirs(os.path.dirname(dst_local) or ".", exist_ok=True)
        shutil.copy2(src, dst_local)
        return {"ok": True, "action": "download", "backend": btype, "remote_path": src, "local_path": dst_local}

    sid = session_id.strip()
    sess_rec = state["sessions"].get(sid) if sid else None
    if not sess_rec:
        raise ValueError(f"Active session_id is required for {btype} download. Call action='start' first.")
    handle = str(sess_rec["handle"])
    toolbox_url = str(sess_rec.get("toolbox_url") or "")
    os.makedirs(os.path.dirname(dst_local) or ".", exist_ok=True)
    if btype == "docker":
        _docker_cp(f"{handle}:{remote_path}", dst_local, safe_timeout)
    elif btype == "ssh":
        _scp_transfer(pcfg, handle, dst_local, remote_path, "download", safe_timeout)
    elif btype == "modal":
        res = _run_python_helper(
            str(pcfg.get("python_bin") or sys.executable),
            _MODAL_HELPER_SCRIPT,
            {"op": "download", "config": pcfg, "handle": handle, "remote_path": remote_path, "local_path": dst_local},
            safe_timeout,
        )
        if not res.get("ok"):
            raise RuntimeError(str(res.get("error") or "modal download failed"))
    elif btype == "daytona":
        if _daytona_use_sdk(pcfg):
            res = _run_python_helper(
                str(pcfg.get("python_bin") or sys.executable),
                _DAYTONA_HELPER_SCRIPT,
                {"op": "download", "config": pcfg, "handle": handle, "remote_path": remote_path, "local_path": dst_local},
                safe_timeout,
            )
            if not res.get("ok"):
                raise RuntimeError(str(res.get("error") or "daytona download failed"))
        else:
            tb = _daytona_toolbox_url(pcfg, handle, toolbox_url)
            url = f"{tb}/files/download?path={urllib.parse.quote(remote_path)}"
            req = urllib.request.Request(
                url, headers={"Authorization": f"Bearer {_daytona_api_key(pcfg)}"}
            )
            with urllib.request.urlopen(req, timeout=safe_timeout) as resp:
                with open(dst_local, "wb") as out:
                    out.write(resp.read())
    elif btype == "singularity":
        sing_bin = _resolve_singularity_bin(str(pcfg.get("binary") or "auto"))
        if not sing_bin:
            raise ValueError("Neither 'apptainer' nor 'singularity' found in PATH.")
        res = subprocess.run(
            [sing_bin, "exec", f"instance://{handle}", "/bin/cat", remote_path],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=safe_timeout,
        )
        if res.returncode != 0:
            raise RuntimeError(res.stderr.decode("utf-8", errors="replace").strip() or "singularity download failed")
        with open(dst_local, "wb") as out:
            out.write(res.stdout)
    return {"ok": True, "action": "download", "backend": btype, "session_id": sid, "remote_path": remote_path, "local_path": dst_local}


def main() -> int:
    parser = argparse.ArgumentParser(description="AGY Hermes Kit execution backends CLI")
    parser.add_argument("--status", action="store_true", help="Show backend availability and profiles.")
    parser.add_argument("--exec-profile", default="", help="Execute a base64-encoded command on the given profile.")
    parser.add_argument("--b64", default="", help="Base64 UTF-8 shell command for --exec-profile.")
    parser.add_argument("--workdir", default="", help="Optional working directory override.")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S, help="Timeout in seconds.")
    parser.add_argument("--state-file", default="", help="Optional state file path override.")
    args = parser.parse_args()

    if args.exec_profile:
        if not args.b64:
            sys.stderr.write("--b64 is required with --exec-profile\n")
            return 2
        try:
            decoded_cmd = base64.b64decode(args.b64.encode("ascii")).decode("utf-8")
            res = manage_exec_backend(
                "run",
                profile=args.exec_profile,
                command=decoded_cmd,
                workdir=args.workdir,
                timeout_s=args.timeout,
                state_path=args.state_file or None,
            )
        except Exception as exc:
            sys.stderr.write(f"[exec_backends] {memory_store.redact_secrets(str(exc))}\n")
            return 1
        if res.get("stdout"):
            sys.stdout.write(str(res["stdout"]))
            sys.stdout.flush()
        if res.get("stderr"):
            sys.stderr.write(str(res["stderr"]))
            sys.stderr.flush()
        return int(res.get("exit_code", 0 if res.get("ok") else 1))

    print(json.dumps(manage_exec_backend("status", state_path=args.state_file or None), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
