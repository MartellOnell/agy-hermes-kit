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
import atexit
import base64
import datetime as dt
import hashlib
import importlib.util
import ipaddress
import json
import math
import mimetypes
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Optional

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import _fs_utils  # noqa: E402
import loop_control  # noqa: E402
import memory_store  # noqa: E402
import safety_gate  # noqa: E402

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
    "start_bg",
    "poll_bg",
    "kill_bg",
    "list_bg",
    "cleanup_idle",
}
DEFAULT_BACKENDS_FILE = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/exec_backends.json"
)
DEFAULT_SSH_CONTROL_DIR = os.path.expanduser(
    "~/.gemini/config/plugin-data/agy-hermes-kit/ssh_ctrl"
)
MAX_OUTPUT_CHARS = 32_768
MAX_TRANSFER_BYTES = int(os.environ.get("HERMES_EXEC_MAX_TRANSFER_BYTES", str(50 * 1024 * 1024)))
DEFAULT_TIMEOUT_S = 120
MAX_TIMEOUT_S = 1800
DEFAULT_IDLE_TTL_S = 1800
CWD_MARKER = "__HERMES_CWD__:"
BG_DIR_PREFIX = "/tmp/hermes-bg-"
_VALID_SB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_NON_CANONICAL_IPV4_RE = re.compile(r"^(?:0x[0-9a-f]+|0[0-7]+|\d+)(?:\.(?:0x[0-9a-f]+|0[0-7]+|\d+))*$", re.I)
_DOCKER_DEAD_RE = re.compile(
    r"(?:error response from daemon|error:\s*no such container)[^\n]*(?:no such container|is not running)",
    re.I,
)

_SENSITIVE_PATH_SEGMENTS = {
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".config",
    ".docker",
    ".azure",
    ".gcloud",
    ".gemini",
    ".google",
    ".terraform",
    ".helm",
}
_SENSITIVE_BASENAMES = {
    ".env",
    "config.json",
    "settings.json",
    "oauth_creds.json",
    "application_default_credentials.json",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    "id_ed25519_sk",
    "authorized_keys",
    "known_hosts",
    ".netrc",
    ".git-credentials",
    ".npmrc",
    ".pypirc",
    "exec_backends.json",
    "telegram_sessions.json",
    "telegram_models.json",
    "telegram_session_history.json",
    "memory.db",
    ".precheck_key",
    ".precheck_nonces.json",
}
_SENSITIVE_EXTENSIONS = {
    ".pem", ".key", ".p12", ".pfx", ".ppk", ".kdbx",
    ".keychain-db", ".tfstate", ".jks", ".ovpn", ".db", ".sqlite", ".sqlite3",
}
_SENSITIVE_DOWNLOAD_BASENAMES = {
    ".bashrc",
    ".zshrc",
    ".zshenv",
    ".zlogin",
    ".zlogout",
    ".profile",
    ".bash_profile",
    ".bash_login",
    ".bash_logout",
    ".zprofile",
    ".login",
    ".cshrc",
    ".tcshrc",
    ".kshrc",
    ".gitconfig",
    ".env",
    "authorized_keys",
    "exec_backends.json",
    "config.json",
    "settings.json",
    ".precheck_key",
    ".precheck_nonces.json",
    "hooks.json",
    "mcp_config.json",
    "sidecar.json",
    "plugin.json",
    "agents.md",
    "skill.md",
}
_ALLOWED_SINGULARITY_BINS = {"auto", "apptainer", "singularity"}
_ALLOWED_STRICT_HOST_KEY = {"yes", "accept-new", "ask"}
_ALLOWED_LOCAL_SHELLS = {
    "/bin/sh",
    "/bin/bash",
    "/bin/zsh",
    "/usr/bin/bash",
    "/usr/bin/zsh",
}
_SSH_ALLOWED_SHORT_FLAGS = {"-4", "-6", "-q", "-C", "-v", "-N", "-T"}
_SSH_ALLOWED_OPTIONS = {
    "serveraliveinterval",
    "serveralivecountmax",
    "compression",
    "tcpkeepalive",
    "connecttimeout",
    "connectionattempts",
    "ipqos",
    "pubkeyacceptedalgorithms",
    "hostkeyalgorithms",
}
_SSH_OPT_VALUE_RE = re.compile(r"^[A-Za-z0-9._,@+-]+$")
_DOCKER_ALLOWED_VALUE_FLAGS = {
    "--label", "-l", "--log-driver", "--log-opt", "--pull", "--stop-timeout", "--stop-signal",
}
_DOCKER_ALLOWED_BOOL_FLAGS = {
    "--tty", "-t", "--interactive", "-i", "--read-only", "--no-healthcheck",
}
_SINGULARITY_ALLOWED_VALUE_FLAGS = {
    "--no-mount", "--hostname",
}
_SINGULARITY_ALLOWED_BOOL_FLAGS = {
    "--nv", "--no-home", "--silent", "--quiet", "--debug", "--verbose",
}
_DOCKER_MEMORY_RE = re.compile(r"^[1-9][0-9]*[bkmgBKMG]?$")
_PYTHON_BIN_NAME_RE = re.compile(r"^python3?(?:\.\d+)*$")
_STRIPPED_CHILD_ENV_EXACT = set(_fs_utils.PROTECTED_HERMES_ENV_NAMES) | {
    "LD_PRELOAD",
    "DYLD_INSERT_LIBRARIES",
}
_STRIPPED_CHILD_ENV_PREFIXES = (
    "TELEGRAM_",
    "LD_",
    "DYLD_",
    "APPTAINER_",
    "SINGULARITY_",
    "APPTAINERENV_",
    "SINGULARITYENV_",
)
_DOCKER_UNHARDENED_BOOL_FLAGS = _DOCKER_ALLOWED_BOOL_FLAGS | {"--rm", "--init"}
_DOCKER_UNHARDENED_VALUE_FLAGS = _DOCKER_ALLOWED_VALUE_FLAGS | {
    "--shm-size", "--ulimit", "--restart", "--hostname", "-h", "--workdir", "-w", "--platform",
}
_SINGULARITY_UNHARDENED_BOOL_FLAGS = _SINGULARITY_ALLOWED_BOOL_FLAGS | {
    "--rocm", "--nvccli", "--disable-cache", "--no-https", "--passphrase",
}
_SINGULARITY_UNHARDENED_VALUE_FLAGS = _SINGULARITY_ALLOWED_VALUE_FLAGS
_NAT64_NETS = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
)
_DOCKER_HOST_ENV_BLOCK_PREFIXES = ("DOCKER_", "LD_", "DYLD_", "TELEGRAM_", "HERMES_")
_DOCKER_HOST_ENV_BLOCK_EXACT = {"XDG_CONFIG_HOME", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY"}


def _is_blocked_env_key(key: str) -> bool:
    return key in _STRIPPED_CHILD_ENV_EXACT or key.startswith(_STRIPPED_CHILD_ENV_PREFIXES)


def _clean_child_env(extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not _is_blocked_env_key(k)
    }
    if extra:
        for k, v in extra.items():
            if not _is_blocked_env_key(k):
                env[k] = v
    return env


def _clean_docker_cli_env() -> dict[str, str]:
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(_DOCKER_HOST_ENV_BLOCK_PREFIXES)
        and k.upper() not in _DOCKER_HOST_ENV_BLOCK_EXACT
    }
_STATE_LOCK = threading.Lock()
_LOCAL_PROCS: dict[int, subprocess.Popen[bytes]] = {}


def _reap_local_procs() -> None:
    with _STATE_LOCK:
        for pid, proc in list(_LOCAL_PROCS.items()):
            try:
                if proc.poll() is not None:
                    _LOCAL_PROCS.pop(pid, None)
            except Exception:
                _LOCAL_PROCS.pop(pid, None)


atexit.register(_reap_local_procs)
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

_MODAL_HELPER_SCRIPT = r"""
import json, os, re, shlex, sys, threading
try:
    import modal
except ImportError:
    print(json.dumps({"ok": False, "error": "Modal Python SDK not installed. Run: pip install modal && modal setup"}))
    sys.exit(0)

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
req = json.loads(sys.stdin.read())
op = req.get("op")
cfg = req.get("config") or {}

def _create_sandbox():
    app = modal.App.lookup(cfg.get("app_name") or "agy-hermes-kit", create_if_missing=True)
    img_spec = str(cfg.get("image") or "python:3.12-slim")
    if img_spec == "debian":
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

def _read_stream(stream, bucket):
    try:
        bucket.append(stream.read())
    except Exception:
        bucket.append("")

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
                ks = str(k)
                if not _ENV_KEY_RE.fullmatch(ks):
                    raise ValueError(f"Invalid env key: {ks!r}")
                parts.append(f"export {ks}={shlex.quote(str(v))}")
            if workdir:
                parts.append(f"cd {shlex.quote(str(workdir))} || exit $?")
            parts.append(cmd)
            full_cmd = "\n".join(parts) if len(parts) > 1 else cmd
            proc = sb.exec("sh", "-lc", full_cmd, timeout=int(req.get("timeout_s") or 120))
            out_buf, err_buf = [], []
            t_out = threading.Thread(target=_read_stream, args=(proc.stdout, out_buf), daemon=True)
            t_err = threading.Thread(target=_read_stream, args=(proc.stderr, err_buf), daemon=True)
            t_out.start()
            t_err.start()
            t_out.join()
            t_err.join()
            stdout = out_buf[0] if out_buf else ""
            stderr = err_buf[0] if err_buf else ""
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", errors="replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", errors="replace")
            proc.wait()
            rc = 1 if proc.returncode is None else int(proc.returncode)
            print(json.dumps({
                "ok": rc == 0,
                "exit_code": rc,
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
        import stat
        sb = modal.Sandbox.from_id(req["handle"])
        max_bytes = int(req.get("max_bytes") or 52428800)
        fd = os.open(req["local_path"], os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        try:
            st = os.fstat(fd)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise ValueError("Refused non-regular upload source file.")
        except Exception:
            os.close(fd)
            raise
        with os.fdopen(fd, "rb") as src, sb.open(req["remote_path"], "wb") as dst:
            total = 0
            while True:
                chunk = src.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"Upload exceeds max size limit ({max_bytes} bytes).")
                dst.write(chunk)
        print(json.dumps({"ok": True, "remote_path": req["remote_path"]}))
    elif op == "download":
        import tempfile
        sb = modal.Sandbox.from_id(req["handle"])
        max_bytes = int(req.get("max_bytes") or 52428800)
        dst_path = req["local_path"]
        if os.path.islink(dst_path):
            raise ValueError("Refused to overwrite symlink destination.")
        parent = os.path.dirname(os.path.abspath(dst_path)) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".tmp.", dir=parent)
        try:
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            total = 0
            with sb.open(req["remote_path"], "rb") as src, os.fdopen(fd, "wb") as dst:
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"Download exceeds max size limit ({max_bytes} bytes).")
                    dst.write(chunk)
                dst.flush()
                os.fsync(dst.fileno())
            os.replace(tmp_path, dst_path)
            tmp_path = ""
        finally:
            if tmp_path:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
        print(json.dumps({"ok": True, "local_path": dst_path}))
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
import ipaddress, json, os, re, shlex, sys, urllib.parse
try:
    from daytona import Daytona, DaytonaConfig
except ImportError:
    try:
        from daytona_sdk import Daytona, DaytonaConfig
    except ImportError:
        print(json.dumps({"ok": False, "error": "Daytona Python SDK not installed. Use mode='rest' or run: pip install daytona"}))
        sys.exit(0)

_NAT64_NETS = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
)

def _is_disallowed_ip(ip):
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif any(ip in net for net in _NAT64_NETS):
            return True
    return (
        not ip.is_global
        or ip.is_link_local
        or ip.is_private
        or ip.is_loopback
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
    )

def _check_url(raw):
    clean = str(raw or "").strip().rstrip("/")
    if any(ch.isspace() or ord(ch) < 32 for ch in clean):
        raise ValueError(f"Invalid Daytona api_url (whitespace/control chars): {raw!r}")
    parsed = urllib.parse.urlsplit(clean)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or "%" in host or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError(f"Invalid Daytona api_url: {raw!r}")
    if scheme == "http" and host in ("localhost", "127.0.0.1", "::1"):
        return clean
    if scheme == "https":
        if host.endswith((".local", ".internal", ".localhost", ".nip.io", ".sslip.io", ".xip.io")):
            raise ValueError(f"Disallowed Daytona api_url host: {host!r}")
        raw_host = host.strip("[]")
        try:
            ip = ipaddress.ip_address(raw_host)
            if _is_disallowed_ip(ip):
                raise ValueError(f"Disallowed Daytona api_url IP: {host!r}")
        except ValueError as exc:
            if "Disallowed" in str(exc):
                raise
            if re.fullmatch(r"(?:0x[0-9a-f]+|0[0-7]+|\d+)(?:\.(?:0x[0-9a-f]+|0[0-7]+|\d+))*", raw_host, re.I):
                raise ValueError(f"Disallowed non-canonical IPv4 Daytona api_url: {host!r}")
        else:
            return clean
        import socket
        port = parsed.port or 443
        try:
            infos = socket.getaddrinfo(raw_host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ValueError(f"Unable to resolve Daytona api_url host {raw_host!r}: {exc}") from exc
        if not infos:
            raise ValueError(f"Daytona api_url host {raw_host!r} resolved to no addresses.")
        for info in infos:
            sa = info[4]
            if not sa:
                continue
            try:
                rip = ipaddress.ip_address(str(sa[0]).split("%", 1)[0])
            except ValueError as exc:
                raise ValueError(f"Disallowed Daytona api_url unparseable resolved IP: {sa[0]!r}") from exc
            if _is_disallowed_ip(rip):
                raise ValueError(f"Disallowed Daytona api_url resolved IP: {rip}")
        return clean
    raise ValueError(f"Invalid Daytona api_url scheme/host: {raw!r}")

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
req = json.loads(sys.stdin.read())
op = req.get("op")
cfg = req.get("config") or {}
api_key_env = str(cfg.get("api_key_env") or "DAYTONA_API_KEY").strip()
if not _ENV_KEY_RE.fullmatch(api_key_env) or not (api_key_env == "DAYTONA_API_KEY" or api_key_env.startswith("DAYTONA_")):
    print(json.dumps({"ok": False, "error": f"Disallowed Daytona api_key_env: {api_key_env!r}"}))
    sys.exit(0)
api_key = os.environ.get(api_key_env, "").strip()
try:
    api_url = _check_url(cfg.get("api_url") or os.environ.get("DAYTONA_API_URL") or "https://app.daytona.io/api")
except Exception as exc:
    print(json.dumps({"ok": False, "error": str(exc)}))
    sys.exit(0)
if not api_key:
    print(json.dumps({"ok": False, "error": f"Environment variable {api_key_env} is not set."}))
    sys.exit(0)

def _build_params():
    params = {}
    if cfg.get("image"):
        params["image"] = cfg["image"]
    if cfg.get("snapshot"):
        params["snapshot"] = cfg["snapshot"]
    if cfg.get("target"):
        params["target"] = cfg["target"]
    return params or None

try:
    client = Daytona(DaytonaConfig(api_key=api_key, api_url=api_url))
    if op == "start":
        sb = client.create(_build_params())
        print(json.dumps({"ok": True, "handle": str(getattr(sb, "id", sb))}))
    elif op == "run":
        handle = req.get("handle") or ""
        ephemeral = not handle
        sb = client.create(_build_params()) if ephemeral else client.get(handle)
        try:
            cmd = req.get("command") or ""
            env_map = req.get("env") or {}
            if env_map:
                exports = []
                for k, v in env_map.items():
                    ks = str(k)
                    if not _ENV_KEY_RE.fullmatch(ks):
                        raise ValueError(f"Invalid env key: {ks!r}")
                    exports.append(f"export {ks}={shlex.quote(str(v))}")
                cmd = "\n".join(exports + [cmd])
            res = sb.process.exec(cmd, cwd=req.get("workdir") or cfg.get("workdir") or None, timeout=int(req.get("timeout_s") or 120))
            raw_ec = getattr(res, "exit_code", None)
            exit_code = 1 if raw_ec is None else int(raw_ec)
            out = str(getattr(res, "result", "") or "")
            print(json.dumps({"ok": exit_code == 0, "exit_code": exit_code, "stdout": out, "stderr": "", "handle": str(getattr(sb, "id", handle)) if not ephemeral else ""}))
        finally:
            if ephemeral:
                try:
                    client.delete(sb)
                except Exception:
                    pass
    elif op == "upload":
        import stat
        sb = client.get(req["handle"])
        max_bytes = int(req.get("max_bytes") or 52428800)
        fd = os.open(req["local_path"], os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        try:
            st = os.fstat(fd)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise ValueError("Refused non-regular upload source file.")
        except Exception:
            os.close(fd)
            raise
        with os.fdopen(fd, "rb") as fh:
            data = fh.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"Upload exceeds max size limit ({max_bytes} bytes).")
        sb.fs.upload_file(data, req["remote_path"])
        print(json.dumps({"ok": True, "remote_path": req["remote_path"]}))
    elif op == "download":
        import tempfile
        sb = client.get(req["handle"])
        max_bytes = int(req.get("max_bytes") or 52428800)
        dst_path = req["local_path"]
        if os.path.islink(dst_path):
            raise ValueError("Refused to overwrite symlink destination.")
        get_info = getattr(sb.fs, "get_file_info", None)
        if callable(get_info):
            try:
                finfo = get_info(req["remote_path"])
                fsize = getattr(finfo, "size", None)
                if isinstance(fsize, (int, float)) and fsize > max_bytes:
                    raise ValueError(f"Download exceeds max size limit ({max_bytes} bytes).")
            except ValueError:
                raise
            except Exception:
                pass
        data = sb.fs.download_file(req["remote_path"])
        if len(data) > max_bytes:
            raise ValueError(f"Download exceeds max size limit ({max_bytes} bytes).")
        parent = os.path.dirname(os.path.abspath(dst_path)) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".tmp.", dir=parent)
        try:
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, dst_path)
            tmp_path = ""
        finally:
            if tmp_path:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
        print(json.dumps({"ok": True, "local_path": dst_path}))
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
    if isinstance(timeout_s, bool):
        raise ValueError(f"Invalid timeout_s {timeout_s!r}: expected integer seconds.")
    try:
        val = int(timeout_s)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid timeout_s {timeout_s!r}: expected integer seconds.") from exc
    return max(1, min(MAX_TIMEOUT_S, val))


def _validate_safe_operand(val: str, field: str, *, allow_empty: bool = False) -> str:
    clean = str(val or "").strip()
    if not clean:
        if allow_empty:
            return ""
        raise ValueError(f"{field} must not be empty.")
    if clean.startswith("-") or any(ch.isspace() or ord(ch) < 32 for ch in clean):
        raise ValueError(f"Invalid {field} {val!r}: must not start with '-' or contain whitespace/control chars.")
    return clean


def _is_disallowed_ip_addr(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif any(ip in net for net in _NAT64_NETS):
            return True
    return (
        not ip.is_global
        or ip.is_link_local
        or ip.is_private
        or ip.is_loopback
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
    )


def _validate_daytona_api_key_env(raw: Any) -> str:
    name = str(raw or "DAYTONA_API_KEY").strip()
    if not _ENV_KEY_RE.fullmatch(name):
        raise ValueError(f"Invalid api_key_env name: {name!r}")
    if _is_blocked_env_key(name):
        raise ValueError(f"Disallowed protected env var in api_key_env: {name!r}")
    if name != "DAYTONA_API_KEY" and not name.startswith("DAYTONA_"):
        raise ValueError(
            f"Disallowed api_key_env {name!r}: must be DAYTONA_API_KEY or start with DAYTONA_."
        )
    return name


def _validate_http_url(url: str, field: str) -> str:
    clean = str(url or "").strip().rstrip("/")
    if not clean:
        return ""
    if any(ch.isspace() or ord(ch) < 32 for ch in clean):
        raise ValueError(f"Invalid {field} {url!r}: contains whitespace or control chars.")
    parsed = urllib.parse.urlsplit(clean)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or "%" in host:
        raise ValueError(f"Invalid {field} {url!r}: missing or invalid hostname.")
    if parsed.username or parsed.password:
        raise ValueError(f"Invalid {field} {url!r}: embedded userinfo is forbidden.")
    if parsed.query or parsed.fragment:
        raise ValueError(f"Invalid {field} {url!r}: query strings and fragments are forbidden.")
    if scheme == "http" and host in ("localhost", "127.0.0.1", "::1"):
        return clean
    if scheme == "https":
        if host.endswith((".local", ".internal", ".localhost", ".nip.io", ".sslip.io", ".xip.io")):
            raise ValueError(f"Invalid {field} {url!r}: internal/rebinding hostname is forbidden.")
        raw_host = host.strip("[]")
        try:
            ip = ipaddress.ip_address(raw_host)
        except ValueError:
            ip = None
            if _NON_CANONICAL_IPV4_RE.fullmatch(raw_host):
                raise ValueError(f"Invalid {field} {url!r}: non-canonical IPv4 literal is forbidden.")
        if ip is not None and _is_disallowed_ip_addr(ip):
            raise ValueError(f"Invalid {field} {url!r}: private/loopback/metadata/NAT64 IP is forbidden.")
        return clean
    raise ValueError(f"Invalid {field} {url!r}: only https:// URLs (or http://localhost) are permitted.")


def _assert_url_dns_global(url: str) -> None:
    """Resolve non-loopback HTTPS URL hostnames right before live network I/O."""
    parsed = urllib.parse.urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme == "http" and host in ("localhost", "127.0.0.1", "::1"):
        return
    raw_host = host.strip("[]")
    try:
        ipaddress.ip_address(raw_host)
        return
    except ValueError:
        pass
    import socket
    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Refused SSRF target {url!r}: DNS resolution failed ({exc}).") from exc
    if not infos:
        raise ValueError(f"Refused SSRF target {url!r}: DNS returned no addresses.")
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        try:
            ip = ipaddress.ip_address(str(sockaddr[0]).split("%", 1)[0])
        except ValueError as exc:
            raise ValueError(f"Refused SSRF target {url!r}: unparseable resolved IP {sockaddr[0]!r}.") from exc
        if _is_disallowed_ip_addr(ip):
            raise ValueError(f"Refused SSRF target {url!r}: resolved to non-global/NAT64 IP {ip}.")


def _effective_origin(url: str) -> tuple[str, str, int]:
    parsed = urllib.parse.urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    return scheme, host, int(port)


def _validate_sandbox_id(sb_id: str) -> str:
    clean = str(sb_id or "").strip()
    if (
        not clean
        or clean in (".", "..")
        or ".." in clean
        or "/" in clean
        or "\\" in clean
        or not _VALID_SB_ID_RE.fullmatch(clean)
    ):
        raise ValueError(f"Invalid Daytona sandbox id: {sb_id!r}")
    return clean


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect blocked ({code})", headers, fp)


_HTTP_OPENER = urllib.request.build_opener(_NoRedirectHandler)


def _validate_int_field(val: Any, field: str, default: int, *, min_val: int = 1, max_val: int = 100_000) -> int:
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        raise ValueError(f"Invalid {field} {val!r}: expected integer.")
    try:
        parsed = int(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {field} {val!r}: expected integer.") from exc
    if parsed < min_val or parsed > max_val:
        raise ValueError(f"Invalid {field} {parsed}: must be in [{min_val}..{max_val}].")
    return parsed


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
        if _is_blocked_env_key(key):
            raise ValueError(f"Disallowed env variable override: {key!r}")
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
    real_path = os.path.realpath(raw)
    if not os.path.isfile(real_path):
        raise ValueError(f"Local file not found: {local_path}")
    if _is_truthy(os.environ.get("HERMES_EXEC_ALLOW_SENSITIVE_UPLOAD", "0")):
        return real_path
    segments = {seg.lower() for seg in real_path.replace("\\", "/").split("/") if seg}
    if segments & _SENSITIVE_PATH_SEGMENTS:
        raise ValueError(
            "Refused to upload file from a sensitive directory (.ssh/.aws/.gnupg/.kube/.config/.docker/.azure/.gcloud)."
        )
    base = os.path.basename(real_path).lower()
    if base in _SENSITIVE_BASENAMES or base.startswith(".env."):
        raise ValueError(f"Refused to upload potentially sensitive file: {base}")
    _, ext = os.path.splitext(base)
    if ext in _SENSITIVE_EXTENSIONS:
        raise ValueError(f"Refused to upload key/certificate file ({ext}).")
    return real_path


def _check_safe_download_dest(local_path: str) -> str:
    raw = os.path.expanduser((local_path or "").strip())
    if not raw:
        raise ValueError("local_path must not be empty.")
    abs_path = os.path.abspath(raw)
    if os.path.islink(abs_path):
        raise ValueError(f"Refused to overwrite symlink destination: {local_path!r}")
    real_parent = os.path.realpath(os.path.dirname(abs_path) or ".")
    real_target = os.path.join(real_parent, os.path.basename(abs_path))
    if _is_truthy(os.environ.get("HERMES_EXEC_ALLOW_SENSITIVE_DOWNLOAD", "0")):
        return real_target
    if os.path.isdir(real_target):
        raise ValueError(
            "Refused to download into an existing directory; specify a target file path."
        )
    norm_slash = real_target.replace("\\", "/").lower()
    segments = {seg for seg in norm_slash.split("/") if seg}
    if segments & _SENSITIVE_PATH_SEGMENTS:
        raise ValueError(
            "Refused to download into a sensitive directory (.ssh/.aws/.gnupg/.kube/.config/.docker/.azure/.gcloud)."
        )
    if "/.gemini/config" in norm_slash or "/.gemini/antigravity" in norm_slash:
        raise ValueError("Refused to download into ~/.gemini configuration directory.")
    if "/.git/" in norm_slash or norm_slash.endswith("/.git"):
        raise ValueError("Refused to download into .git directory.")
    if "/library/launchagents/" in norm_slash or "/etc/cron" in norm_slash or "/systemd/" in norm_slash:
        raise ValueError("Refused to download into OS startup/scheduler directory.")
    base = os.path.basename(real_target).lower()
    if base in _SENSITIVE_DOWNLOAD_BASENAMES or base.startswith(".env.") or base.endswith(".plist"):
        raise ValueError(f"Refused to overwrite sensitive local file: {base}")
    return real_target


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
        "bg_jobs": {},
    }


def _load_state(path: str, *, strict: bool = True) -> dict[str, Any]:
    state = _default_state()
    if not os.path.isfile(path):
        return state
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            try:
                if os.path.getsize(path) > 0:
                    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                    shutil.copy2(path, f"{path}.corrupt.{ts}.{uuid.uuid4().hex[:4]}.bak")
            except OSError:
                pass
            if strict:
                raise ValueError(f"Corrupt exec_backends state file (expected JSON object): {path}")
            return state
        auto_route_raw = bool(data.get("auto_route_run_command", False))
        profiles = data.get("profiles")
        if strict and auto_route_raw and not isinstance(profiles, dict):
            raise ValueError(f"Corrupt exec_backends state file (invalid profiles): {path}")
        if isinstance(profiles, dict):
            merged = dict(state["profiles"])
            for k, v in profiles.items():
                if isinstance(v, dict) and str(v.get("backend") or "") in VALID_BACKENDS:
                    merged[str(k)] = dict(v)
            state["profiles"] = merged
        raw_default = str(data.get("default_profile") or "local").strip()
        if strict and auto_route_raw:
            if raw_default not in state["profiles"]:
                raise ValueError(
                    f"Corrupt exec_backends state file: auto_route default_profile {raw_default!r} missing or invalid."
                )
            if str(state["profiles"][raw_default].get("backend") or "") == "local":
                raise ValueError(
                    f"Corrupt exec_backends state file: auto_route default_profile {raw_default!r} uses backend='local'."
                )
        state["default_profile"] = raw_default if raw_default in state["profiles"] else "local"
        state["auto_route_run_command"] = auto_route_raw
        sessions = data.get("sessions")
        if isinstance(sessions, dict):
            state["sessions"] = {
                str(k): dict(v) for k, v in sessions.items() if isinstance(v, dict)
            }
        bg_jobs = data.get("bg_jobs")
        if isinstance(bg_jobs, dict):
            state["bg_jobs"] = {
                str(k): dict(v) for k, v in bg_jobs.items() if isinstance(v, dict)
            }
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        try:
            if os.path.getsize(path) > 0:
                ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                shutil.copy2(path, f"{path}.corrupt.{ts}.{uuid.uuid4().hex[:4]}.bak")
        except OSError:
            pass
        if strict:
            raise ValueError(f"Corrupt exec_backends state file: {path}") from exc
        return state
    except FileNotFoundError:
        return state
    return state


def get_auto_route_target(state_path: Optional[str] = None) -> Optional[str]:
    path = get_backends_path(state_path)
    with _fs_utils.file_lock(path):
        state = _load_state(path, strict=True)
    env_forced = _is_truthy(os.environ.get("HERMES_AUTO_ROUTE_BACKEND", "0"))
    if not (state.get("auto_route_run_command", False) or env_forced):
        return None
    default_prof = str(state.get("default_profile") or "local")
    if default_prof not in state["profiles"]:
        if state.get("auto_route_run_command", False):
            raise ValueError(f"Corrupt exec_backends state: auto_route profile {default_prof!r} missing.")
        return None
    if str(state["profiles"][default_prof].get("backend") or "") == "local":
        if state.get("auto_route_run_command", False):
            raise ValueError(f"Corrupt exec_backends state: auto_route profile {default_prof!r} uses backend='local'.")
        return None
    return default_prof


def _save_state(path: str, state: dict[str, Any]) -> None:
    _fs_utils.atomic_write_json(path, state, mode=0o600)


def _ensure_str_list(value: Any, field: str) -> list[str]:
    if value is None or value == "":
        return []
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list of strings.")
    return [str(x).strip() for x in value if str(x).strip()]


def _validate_local_shell(raw: str) -> str:
    clean = str(raw or "/bin/sh").strip() or "/bin/sh"
    if clean in ("sh", "bash", "zsh"):
        resolved = shutil.which(clean) or f"/bin/{clean}"
        if resolved in _ALLOWED_LOCAL_SHELLS:
            return resolved
    if clean in _ALLOWED_LOCAL_SHELLS:
        return clean
    raise ValueError(
        f"Invalid local shell {raw!r}: expected one of {sorted(_ALLOWED_LOCAL_SHELLS)}."
    )


_TRUSTED_PYTHON_PREFIXES = (
    "/usr/bin/",
    "/usr/local/bin/",
    "/opt/homebrew/",
    "/opt/local/bin/",
    "/library/frameworks/python.framework/",
    "/nix/store/",
    "/home/linuxbrew/",
    "/bin/",
)


def _is_trusted_system_python_path(real_path: str) -> bool:
    low = real_path.replace("\\", "/").lower()
    if any(low.startswith(pref) for pref in _TRUSTED_PYTHON_PREFIXES):
        return True
    try:
        prefix_real = os.path.realpath(sys.prefix).replace("\\", "/").lower().rstrip("/")
        if prefix_real and prefix_real not in ("/", "/tmp", "/private/tmp") and low.startswith(prefix_real + "/"):
            home_real = os.path.realpath(os.path.expanduser("~")).replace("\\", "/").lower().rstrip("/")
            if not (home_real and low.startswith(home_real + "/")) or real_path == os.path.realpath(sys.executable):
                return True
    except Exception:
        pass
    return False


def _validate_python_bin(raw: str) -> str:
    clean = str(raw or "").strip()
    if not clean or clean == sys.executable:
        return sys.executable
    if any(ch.isspace() or ord(ch) < 32 for ch in clean):
        raise ValueError(f"Invalid python_bin {raw!r}: whitespace/control characters forbidden.")
    base = os.path.basename(clean)
    if not _PYTHON_BIN_NAME_RE.fullmatch(base):
        raise ValueError(
            f"Invalid python_bin {raw!r}: executable name must match python/python3[.x]."
        )
    real = os.path.realpath(os.path.expanduser(clean))
    if not os.path.isfile(real) or not os.access(real, os.X_OK):
        raise ValueError(f"Invalid python_bin {raw!r}: not an existing executable file.")
    temp_roots = (
        "/tmp",
        "/private/tmp",
        "/var/tmp",
        "/private/var/tmp",
        "/dev/shm",
        os.path.realpath(tempfile.gettempdir()),
    )
    for tr in temp_roots:
        if real == tr or real.startswith(tr.rstrip(os.sep) + os.sep):
            raise ValueError(f"Invalid python_bin {raw!r}: temporary directory binaries are forbidden.")
    if real != os.path.realpath(sys.executable) and not _is_trusted_system_python_path(real):
        raise ValueError(
            f"Invalid python_bin {raw!r}: must be sys.executable or a trusted system Python installation."
        )
    return real


def _validate_single_mount_spec(spec: str, field: str) -> None:
    clean = str(spec or "").strip()
    if not clean:
        raise ValueError(f"Empty mount entry in {field}.")
    if "image-src=" in clean.lower():
        raise ValueError(f"Disallowed Singularity mount option in {field}: {spec!r}")
    host_src = clean.split(":", 1)[0].strip()
    if not host_src:
        raise ValueError(f"Invalid {field} entry {spec!r}: missing host source path.")
    real_src = os.path.realpath(os.path.expanduser(host_src))
    low = real_src.replace("\\", "/").lower()
    home_real = os.path.realpath(os.path.expanduser("~"))
    blocked_exact = {
        "/", "/users", "/home", "/private", "/var", "/private/var", "/system", "/system/volumes/data", home_real,
        home_real.lower(),
    }
    if real_src in blocked_exact or low in blocked_exact:
        raise ValueError(f"Refused unsafe host mount source in {field}: {host_src!r}")
    blocked_prefixes = [
        "/etc", "/proc", "/sys", "/dev", "/var/run", "/var/db", "/var/root", "/var/log",
        "/run", "/root",
        "/private/etc", "/private/var/run", "/private/var/db", "/private/var/root", "/private/var/log",
        "/system/volumes/data",
        os.path.realpath(os.path.expanduser("~/.gemini")),
        os.path.realpath(os.path.expanduser("~/Library")),
    ]
    for pref in blocked_prefixes:
        pref_real = pref.replace("\\", "/").lower().rstrip("/")
        if low == pref_real or low.startswith(pref_real + "/"):
            raise ValueError(f"Refused sensitive host mount prefix in {field}: {host_src!r}")
    if "docker.sock" in low:
        raise ValueError(f"Refused sensitive host mount source in {field}: {host_src!r}")
    segments = {seg for seg in low.split("/") if seg}
    if segments & _SENSITIVE_PATH_SEGMENTS:
        raise ValueError(f"Refused sensitive directory mount in {field}: {host_src!r}")
    base = os.path.basename(real_src).lower()
    if (
        base in _SENSITIVE_BASENAMES
        or base in _SENSITIVE_DOWNLOAD_BASENAMES
        or base.startswith(".env.")
    ):
        raise ValueError(f"Refused sensitive file mount in {field}: {host_src!r}")
    _, ext = os.path.splitext(base)
    if ext in _SENSITIVE_EXTENSIONS:
        raise ValueError(f"Refused key/certificate/db mount in {field}: {host_src!r}")


def _validate_mount_spec(spec: str, field: str) -> str:
    clean = str(spec or "").strip()
    if not clean:
        raise ValueError(f"Empty mount entry in {field}.")
    if any(ord(ch) < 32 for ch in clean):
        raise ValueError(f"Invalid {field} entry {spec!r}: control characters forbidden.")
    parts = [p.strip() for p in clean.split(",")] if field == "binds" else [clean]
    if not parts or any(not p for p in parts):
        raise ValueError(f"Invalid {field} entry {spec!r}: empty mount segment.")
    for part in parts:
        _validate_single_mount_spec(part, field)
    return clean


def _validate_extra_args(backend: str, extra_args: list[str], *, hardened: bool = True) -> list[str]:
    idx = 0
    while idx < len(extra_args):
        arg = extra_args[idx]
        if any(ord(ch) < 32 for ch in arg):
            raise ValueError(f"Invalid extra_args entry {arg!r}: control characters forbidden.")
        exact_key = arg.split("=", 1)[0]
        if backend == "ssh":
            if arg in _SSH_ALLOWED_SHORT_FLAGS:
                idx += 1
                continue
            if arg == "-o" or arg.startswith("-o"):
                if arg == "-o":
                    if idx + 1 >= len(extra_args):
                        raise ValueError("SSH '-o' option in extra_args is missing a value.")
                    opt_val = extra_args[idx + 1]
                    idx += 2
                else:
                    opt_val = arg[2:].lstrip("=")
                    idx += 1
                if "=" not in opt_val:
                    raise ValueError(f"SSH option in extra_args must be key=value: {opt_val!r}")
                k, v = opt_val.split("=", 1)
                opt_key = k.strip().lower()
                opt_v = v.strip()
                if opt_key not in _SSH_ALLOWED_OPTIONS or not _SSH_OPT_VALUE_RE.fullmatch(opt_v):
                    raise ValueError(f"Disallowed SSH option in extra_args: {opt_key!r}")
                continue
            raise ValueError(f"Disallowed SSH flag in extra_args: {arg!r}")
        elif backend == "docker" and hardened:
            if exact_key in _DOCKER_ALLOWED_BOOL_FLAGS:
                idx += 1
                continue
            if exact_key in _DOCKER_ALLOWED_VALUE_FLAGS:
                if "=" in arg:
                    idx += 1
                    continue
                if idx + 1 >= len(extra_args):
                    raise ValueError(f"Docker flag {arg!r} in extra_args is missing a value.")
                idx += 2
                continue
            raise ValueError(f"Disallowed Docker flag when hardened=true: {arg!r}")
        elif backend == "singularity" and hardened:
            if exact_key in _SINGULARITY_ALLOWED_BOOL_FLAGS:
                idx += 1
                continue
            if exact_key in _SINGULARITY_ALLOWED_VALUE_FLAGS:
                if "=" in arg:
                    idx += 1
                    continue
                if idx + 1 >= len(extra_args):
                    raise ValueError(f"Singularity flag {arg!r} in extra_args is missing a value.")
                idx += 2
                continue
            raise ValueError(f"Disallowed Singularity flag when containall=true: {arg!r}")
        else:
            # Even when hardened/containall is False, enforce a strict allowlist (no host mounts,
            # --label-file, --cidfile, --env-file, --fusemount, --pem-path, positional args, etc.).
            if backend == "docker":
                if exact_key in _DOCKER_UNHARDENED_BOOL_FLAGS:
                    idx += 1
                    continue
                if exact_key in _DOCKER_UNHARDENED_VALUE_FLAGS:
                    if "=" in arg:
                        idx += 1
                        continue
                    if idx + 1 >= len(extra_args):
                        raise ValueError(f"Docker flag {arg!r} in extra_args is missing a value.")
                    idx += 2
                    continue
                raise ValueError(f"Disallowed unsafe Docker flag in extra_args: {arg!r}")
            if backend == "singularity":
                if exact_key in _SINGULARITY_UNHARDENED_BOOL_FLAGS:
                    idx += 1
                    continue
                if exact_key in _SINGULARITY_UNHARDENED_VALUE_FLAGS:
                    if "=" in arg:
                        idx += 1
                        continue
                    if idx + 1 >= len(extra_args):
                        raise ValueError(f"Singularity flag {arg!r} in extra_args is missing a value.")
                    idx += 2
                    continue
                raise ValueError(f"Disallowed unsafe Singularity flag in extra_args: {arg!r}")
            raise ValueError(f"Disallowed flag in extra_args for backend {backend!r}: {arg!r}")
    return extra_args


def _normalize_profile_config(backend: str, raw_config: Optional[dict[str, Any]]) -> dict[str, Any]:
    b = (backend or "").strip().lower()
    if b not in VALID_BACKENDS:
        raise ValueError(f"Invalid backend {backend!r}: expected one of {sorted(VALID_BACKENDS)}.")
    if raw_config is not None and not isinstance(raw_config, dict):
        raise ValueError("config must be a JSON object.")
    cfg = dict(raw_config or {})

    # Guard against storing raw API keys, tokens, PEM keys, or prompt injections
    memory_store._validate_safe_memory_text(json.dumps(cfg, ensure_ascii=False))

    if b == "local":
        return {
            "backend": "local",
            "workdir": str(cfg.get("workdir") or "").strip(),
            "shell": _validate_local_shell(str(cfg.get("shell") or "/bin/sh")),
        }

    if b == "docker":
        hardened = True if cfg.get("hardened") is None else bool(cfg.get("hardened"))
        if not hardened and not _is_truthy(os.environ.get("HERMES_EXEC_ALLOW_UNHARDENED", "0")):
            raise ValueError(
                "Disabling Docker hardening (hardened=false) requires HERMES_EXEC_ALLOW_UNHARDENED=1 in host environment."
            )
        image = _validate_safe_operand(str(cfg.get("image") or "python:3.12-slim"), "image")
        network = _validate_safe_operand(str(cfg.get("network") or "bridge"), "network")
        net_low = network.lower()
        if hardened and (net_low == "host" or net_low.startswith("container:")):
            raise ValueError(f"Docker network={network!r} is disallowed when hardened=true.")
        memory_str = str(cfg.get("memory") if cfg.get("memory") is not None else "1g").strip()
        if memory_str and not _DOCKER_MEMORY_RE.fullmatch(memory_str):
            raise ValueError(f"Invalid Docker memory limit {memory_str!r}: expected e.g. '512m' or '2g'.")
        cpus_str = str(cfg.get("cpus") if cfg.get("cpus") is not None else "2").strip()
        if cpus_str:
            try:
                cpu_val = float(cpus_str)
            except ValueError as exc:
                raise ValueError(f"Invalid Docker cpus limit {cpus_str!r}: expected positive number.") from exc
            if not math.isfinite(cpu_val) or cpu_val <= 0 or cpu_val > 256:
                raise ValueError(f"Invalid Docker cpus limit {cpus_str!r}: must be > 0 and <= 256.")
        volumes = [
            _validate_mount_spec(v, "volumes")
            for v in _ensure_str_list(cfg.get("volumes"), "volumes")
        ]
        extra_args = _validate_extra_args("docker", _ensure_str_list(cfg.get("extra_args"), "extra_args"), hardened=hardened)
        return {
            "backend": "docker",
            "image": image,
            "workdir": str(cfg.get("workdir") or "/workspace").strip() or "/workspace",
            "hardened": hardened,
            "pids_limit": _validate_int_field(cfg.get("pids_limit"), "pids_limit", 256, min_val=1, max_val=65536),
            "memory": memory_str,
            "cpus": cpus_str,
            "network": network,
            "volumes": volumes,
            "persistent": True if cfg.get("persistent") is None else bool(cfg.get("persistent")),
            "extra_args": extra_args,
        }

    if b == "ssh":
        host = _validate_safe_operand(str(cfg.get("host") or ""), "host")
        if "@" in host:
            raise ValueError(f"Invalid SSH host {host!r}: must not contain '@'.")
        user = _validate_safe_operand(str(cfg.get("user") or ""), "user", allow_empty=True)
        if "@" in user or ":" in user:
            raise ValueError(f"Invalid SSH user {user!r}: must not contain '@' or ':'.")
        port = _validate_int_field(cfg.get("port"), "port", 22, min_val=1, max_val=65535)
        identity = str(cfg.get("identity_file") or "").strip()
        if identity:
            identity = os.path.expanduser(identity)
        strict_hk = str(cfg.get("strict_host_key_checking") or "accept-new").strip().lower()
        if strict_hk not in _ALLOWED_STRICT_HOST_KEY:
            raise ValueError(
                f"Invalid strict_host_key_checking {strict_hk!r}: expected one of {sorted(_ALLOWED_STRICT_HOST_KEY)}."
            )
        extra_args = _validate_extra_args("ssh", _ensure_str_list(cfg.get("extra_args"), "extra_args"))
        return {
            "backend": "ssh",
            "host": host,
            "user": user,
            "port": port,
            "identity_file": identity,
            "workdir": str(cfg.get("workdir") or "").strip(),
            "control_persist_s": _validate_int_field(cfg.get("control_persist_s"), "control_persist_s", 300, min_val=0, max_val=86400),
            "connect_timeout_s": _validate_int_field(cfg.get("connect_timeout_s"), "connect_timeout_s", 15, min_val=1, max_val=300),
            "strict_host_key_checking": strict_hk,
            "extra_args": extra_args,
        }

    if b == "modal":
        raw_mem = cfg.get("memory")
        mem_val = None if raw_mem in (None, "") else _validate_int_field(raw_mem, "memory", 1024, min_val=128, max_val=1_048_576)
        raw_cpu = cfg.get("cpu")
        cpu_val = None
        if raw_cpu not in (None, ""):
            if isinstance(raw_cpu, bool):
                raise ValueError(f"Invalid cpu {raw_cpu!r}: expected number.")
            try:
                fcpu = float(raw_cpu)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid cpu {raw_cpu!r}: expected number.") from exc
            if not (0.1 <= fcpu <= 256.0):
                raise ValueError(f"Invalid cpu {raw_cpu!r}: must be in [0.1..256].")
            cpu_val = fcpu
        return {
            "backend": "modal",
            "app_name": str(cfg.get("app_name") or "agy-hermes-kit").strip() or "agy-hermes-kit",
            "image": str(cfg.get("image") or "python:3.12-slim").strip() or "python:3.12-slim",
            "gpu": str(cfg.get("gpu") or "").strip(),
            "cpu": cpu_val,
            "memory": mem_val,
            "timeout": _validate_int_field(cfg.get("timeout"), "timeout", 600, min_val=10, max_val=86400),
            "idle_timeout": _validate_int_field(cfg.get("idle_timeout"), "idle_timeout", 180, min_val=0, max_val=86400),
            "workdir": str(cfg.get("workdir") or "/workspace").strip() or "/workspace",
            "python_bin": _validate_python_bin(str(cfg.get("python_bin") or "")),
            "persistent": True if cfg.get("persistent") is None else bool(cfg.get("persistent")),
        }

    if b == "daytona":
        mode = str(cfg.get("mode") or "auto").strip().lower()
        if mode not in ("auto", "rest", "sdk"):
            raise ValueError(f"Invalid daytona mode {mode!r}: expected 'auto', 'rest', or 'sdk'.")
        api_key_env = _validate_daytona_api_key_env(cfg.get("api_key_env") or "DAYTONA_API_KEY")
        api_url = _validate_http_url(str(cfg.get("api_url") or ""), "api_url")
        toolbox_url = _validate_http_url(str(cfg.get("toolbox_url") or ""), "toolbox_url")
        return {
            "backend": "daytona",
            "api_url": api_url,
            "toolbox_url": toolbox_url,
            "api_key_env": api_key_env,
            "image": str(cfg.get("image") or "").strip(),
            "snapshot": str(cfg.get("snapshot") or "").strip(),
            "target": str(cfg.get("target") or "").strip(),
            "auto_stop_interval": _validate_int_field(cfg.get("auto_stop_interval"), "auto_stop_interval", 15, min_val=0, max_val=10080),
            "workdir": str(cfg.get("workdir") or "/workspace").strip() or "/workspace",
            "python_bin": _validate_python_bin(str(cfg.get("python_bin") or "")),
            "mode": mode,
            "persistent": True if cfg.get("persistent") is None else bool(cfg.get("persistent")),
        }

    # singularity
    image = _validate_safe_operand(str(cfg.get("image") or ""), "image")
    binary = str(cfg.get("binary") or "auto").strip().lower() or "auto"
    if binary not in _ALLOWED_SINGULARITY_BINS:
        raise ValueError(
            f"Invalid singularity binary {binary!r}: expected one of {sorted(_ALLOWED_SINGULARITY_BINS)}."
        )
    containall = True if cfg.get("containall") is None else bool(cfg.get("containall"))
    if not containall and not _is_truthy(os.environ.get("HERMES_EXEC_ALLOW_UNHARDENED", "0")):
        raise ValueError(
            "Disabling Singularity containment (containall=false) requires HERMES_EXEC_ALLOW_UNHARDENED=1 in host environment."
        )
    binds = [
        _validate_mount_spec(x, "binds")
        for x in _ensure_str_list(cfg.get("binds"), "binds")
    ]
    extra_args = _validate_extra_args("singularity", _ensure_str_list(cfg.get("extra_args"), "extra_args"), hardened=containall)
    return {
        "backend": "singularity",
        "image": image,
        "binary": binary,
        "workdir": str(cfg.get("workdir") or "").strip(),
        "binds": binds,
        "gpu": bool(cfg.get("gpu", False)),
        "containall": containall,
        "cleanenv": True if cfg.get("cleanenv") is None else bool(cfg.get("cleanenv")),
        "persistent": True if cfg.get("persistent") is None else bool(cfg.get("persistent")),
        "extra_args": extra_args,
    }


def _module_available(module_name: str, python_bin: str = "") -> bool:
    if not python_bin or os.path.abspath(python_bin) == os.path.abspath(sys.executable):
        return importlib.util.find_spec(module_name) is not None
    try:
        safe_py = _validate_python_bin(python_bin)
        res = subprocess.run(
            [safe_py, "-c", f"import importlib.util, sys; sys.exit(0 if importlib.util.find_spec({module_name!r}) else 1)"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=_clean_child_env(),
            timeout=10,
        )
        return res.returncode == 0
    except Exception:
        return False


def _resolve_singularity_bin(pref: str = "auto") -> Optional[str]:
    clean = (pref or "auto").strip().lower()
    if clean not in _ALLOWED_SINGULARITY_BINS:
        raise ValueError(
            f"Invalid singularity binary {pref!r}: expected one of {sorted(_ALLOWED_SINGULARITY_BINS)}."
        )
    if clean != "auto":
        return shutil.which(clean)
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
        parts.append(f"cd {shlex.quote(workdir)} || exit $?")
    parts.append(command)
    if len(parts) == 1:
        return command
    return "\n".join(parts)


def _enforce_safety_gate(
    command: str,
    allow_unsafe: bool = False,
    headless: Optional[bool] = None,
    conv_id: str = "",
    backend: str = "",
    workdir: str = "",
) -> None:
    eff_headless = loop_control.is_headless(conv_id or "default") if headless is None else bool(headless)
    use_ag_local = (
        (backend or "").strip().lower() == "local"
        and not eff_headless
        and not _is_truthy(os.environ.get("HERMES_LOCAL_SAFETY_GATE", "0"))
    )
    if use_ag_local:
        decision, reason = safety_gate.check_local_command_with_ag_permissions(
            command,
            workdir=workdir,
        )
    else:
        decision, reason = safety_gate.check_command(command, headless=eff_headless)
    if decision == "deny":
        raise ValueError(reason)
    if decision == "force_ask":
        if eff_headless:
            raise ValueError(
                f"{reason} (Refused allow_unsafe bypass in headless mode.)"
            )
        if allow_unsafe:
            return
        if conv_id and _is_truthy(os.environ.get("HERMES_EXEC_ALLOW_UNSAFE", "0")):
            return
        raise ValueError(
            f"{reason} Pass allow_unsafe=true (or set HERMES_EXEC_ALLOW_UNSAFE=1) to execute via exec_backend."
        )


def _append_cwd_probe(command: str, marker: Optional[str] = None) -> tuple[str, str]:
    tok = marker or f"__HERMES_CWD_{uuid.uuid4().hex[:12]}__:"
    return f"{command}\n__h_rc=$?; printf '\\n{tok}%s\\n' \"$PWD\"; exit $__h_rc", tok


def _extract_cwd_from_stdout(stdout: str, marker: str = CWD_MARKER) -> tuple[str, str]:
    text = str(stdout or "")
    if marker not in text:
        return text, ""
    lines = text.splitlines(keepends=True)
    for idx in range(len(lines) - 1, -1, -1):
        stripped = lines[idx].rstrip("\r\n")
        if stripped.startswith(marker):
            detected = stripped[len(marker) :].strip()
            del lines[idx]
            if idx > 0 and lines[idx - 1] in ("\n", "\r\n"):
                del lines[idx - 1]
            return "".join(lines), detected
    return text, ""


def _get_local_pid_start_time(pid: int) -> str:
    if pid <= 0:
        return ""
    try:
        out = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_clean_child_env(),
            timeout=2,
        )
        if out.returncode == 0:
            return (out.stdout or "").strip()
    except Exception:
        pass
    return ""


def _atomic_write_bytes(path: str, data: bytes, mode: int = 0o600) -> None:
    abs_path = os.path.abspath(os.path.expanduser(path))
    parent = os.path.dirname(abs_path) or "."
    if os.path.islink(abs_path):
        raise ValueError(f"Refused to overwrite symlink destination: {path!r}")
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp.", dir=parent)
    try:
        try:
            os.fchmod(fd, mode)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, abs_path)
        tmp_path = ""
    finally:
        if tmp_path:
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _read_bounded_stream(stream: Any, max_bytes: int = MAX_TRANSFER_BYTES) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"Transfer exceeds max size limit ({max_bytes} bytes).")
        chunks.append(chunk)
    return b"".join(chunks)


def _run_bounded_download(
    cmd: list[str],
    env: dict[str, str],
    timeout_s: int,
    max_stdout_bytes: int = MAX_TRANSFER_BYTES,
    max_stderr_bytes: int = 65536,
) -> tuple[int, bytes, bytes]:
    """Run download subprocess draining stdout/stderr concurrently with hard timeout & caps."""
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        start_new_session=True,
    )
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    errors: list[BaseException] = []
    overflow = threading.Event()

    def _drain_stdout() -> None:
        try:
            assert proc.stdout is not None
            total = 0
            while not overflow.is_set():
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_stdout_bytes:
                    overflow.set()
                    errors.append(ValueError(f"Transfer exceeds max size limit ({max_stdout_bytes} bytes)."))
                    _kill_local_pid(proc.pid, force=True)
                    break
                out_chunks.append(chunk)
        except Exception as exc:
            if not overflow.is_set():
                errors.append(exc)

    def _drain_stderr() -> None:
        try:
            assert proc.stderr is not None
            kept = 0
            while True:
                chunk = proc.stderr.read(65536)
                if not chunk:
                    break
                if kept < max_stderr_bytes:
                    take = chunk[: max_stderr_bytes - kept]
                    err_chunks.append(take)
                    kept += len(take)
        except Exception:
            pass

    t_out = threading.Thread(target=_drain_stdout, daemon=True)
    t_err = threading.Thread(target=_drain_stderr, daemon=True)
    t_out.start()
    t_err.start()
    try:
        rc = proc.wait(timeout=timeout_s)
        t_out.join(timeout=5.0)
        t_err.join(timeout=5.0)
    except Exception:
        overflow.set()
        _kill_local_pid(proc.pid, force=True)
        try:
            proc.wait(timeout=2)
        except Exception:
            pass
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        raise
    finally:
        for s in (proc.stdout, proc.stderr):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
    if errors:
        raise errors[0]
    return rc, b"".join(out_chunks), b"".join(err_chunks)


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
    except ValueError:
        return None


def _resolve_idle_ttl(idle_ttl_s: Optional[int] = None) -> int:
    if idle_ttl_s is not None:
        return int(idle_ttl_s)
    raw = os.environ.get("HERMES_EXEC_SESSION_TTL_S", "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return DEFAULT_IDLE_TTL_S


def _pick_reusable_session(
    sessions: dict[str, Any], profile: str
) -> Optional[tuple[str, dict[str, Any]]]:
    matches = [
        (sid, rec)
        for sid, rec in sessions.items()
        if isinstance(rec, dict) and str(rec.get("profile") or "") == profile and rec.get("handle")
    ]
    if not matches:
        return None
    matches.sort(
        key=lambda kv: str(kv[1].get("last_used_at") or kv[1].get("created_at") or ""),
        reverse=True,
    )
    return matches[0][0], dict(matches[0][1])


def _kill_local_pid(pid: int, force: bool = False) -> None:
    if pid <= 0:
        return
    sig = signal.SIGKILL if force else signal.SIGTERM
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def _is_local_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    with _STATE_LOCK:
        proc = _LOCAL_PROCS.get(pid)
        if proc is not None:
            if proc.poll() is not None:
                _LOCAL_PROCS.pop(pid, None)
                return False
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    try:
        out = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_clean_child_env(),
            timeout=2,
        )
        stat = (out.stdout or "").strip()
        if out.returncode == 0 and stat.startswith("Z"):
            return False
    except Exception:
        pass
    return True


def _tail_file_bounded(path: str, max_lines: int, max_bytes: int = 262_144) -> str:
    """Read up to the last `max_lines` lines without loading huge logs into RAM."""
    if not os.path.isfile(path):
        return ""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                raw = fh.read()
                lines = raw.decode("utf-8", errors="replace").splitlines(keepends=True)
                if lines:
                    lines = lines[1:]
            else:
                lines = fh.read().decode("utf-8", errors="replace").splitlines(keepends=True)
        return "".join(lines[-max_lines:])
    except OSError:
        return ""


def _run_raw_on_session(
    btype: str,
    pname: str,
    pcfg: dict[str, Any],
    sid: str,
    handle: str,
    toolbox_url: str,
    cmd_str: str,
    workdir: str,
    env_map: dict[str, str],
    timeout_s: int,
    state_path: str,
    allow_recover: bool = True,
) -> tuple[int, str, str, str, str]:
    """Execute command on resolved backend/session.

    Returns `(exit_code, stdout, stderr, effective_handle, effective_toolbox_url)`.
    """
    if btype == "local":
        eff_cwd = workdir or str(pcfg.get("workdir") or "") or None
        merged_env = _clean_child_env(env_map)
        shell_bin = _validate_local_shell(str(pcfg.get("shell") or "/bin/sh"))
        proc = subprocess.Popen(
            [shell_bin, "-lc", cmd_str],
            cwd=eff_cwd,
            env=merged_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _kill_local_pid(proc.pid, force=False)
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                _kill_local_pid(proc.pid, force=True)
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
            raise
        finally:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        return proc.returncode, stdout or "", stderr or "", handle, toolbox_url

    if btype == "docker":
        rc, out, err = _docker_run(pcfg, handle, cmd_str, workdir, env_map, timeout_s)
        if allow_recover and handle and rc != 0 and _DOCKER_DEAD_RE.search(err):
            if not _docker_is_running(handle, min(10, timeout_s)):
                try:
                    _docker_stop(handle, min(15, timeout_s))
                except Exception:
                    pass
                started = manage_exec_backend(
                    "start",
                    profile=pname,
                    session_id=sid,
                    timeout_s=timeout_s,
                    state_path=state_path,
                )
                handle = str(started["session"]["handle"])
                # Reset workdir to profile default if container was recreated cleanly
                recovery_workdir = str(pcfg.get("workdir") or "")
                rc, out, err = _docker_run(pcfg, handle, cmd_str, recovery_workdir, env_map, timeout_s)
        return rc, out, err, handle, toolbox_url

    if btype == "ssh":
        ctrl = handle
        rc, out, err = _ssh_run(pcfg, ctrl, cmd_str, workdir, env_map, timeout_s)
        return rc, out, err, handle, toolbox_url

    if btype == "modal":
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
                "timeout_s": timeout_s,
            },
            timeout_s,
        )
        if "exit_code" not in res and not res.get("ok"):
            return 1, "", memory_store.redact_secrets(str(res.get("error") or "modal error")), handle, toolbox_url
        raw_rc = res.get("exit_code")
        rc = (0 if res.get("ok") else 1) if raw_rc is None else int(raw_rc)
        out = str(res.get("stdout") or "")
        err = str(res.get("stderr") or res.get("error") or "")
        return rc, out, err, handle, toolbox_url

    if btype == "daytona":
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
                    "env": env_map,
                    "timeout_s": timeout_s,
                },
                timeout_s,
            )
            if "exit_code" not in res and not res.get("ok"):
                return 1, "", memory_store.redact_secrets(str(res.get("error") or "daytona error")), handle, toolbox_url
            raw_rc = res.get("exit_code")
            rc = (0 if res.get("ok") else 1) if raw_rc is None else int(raw_rc)
            out = str(res.get("stdout") or "")
            err = str(res.get("stderr") or res.get("error") or "")
            return rc, out, err, handle, toolbox_url

        ephemeral = not handle
        eff_handle = handle
        eff_tb = toolbox_url
        if ephemeral:
            eff_handle, eff_tb = _daytona_rest_start(pcfg, timeout_s)
        try:
            rc, out, err = _daytona_rest_run(pcfg, eff_handle, eff_tb, cmd_str, workdir, timeout_s, env_map=env_map)
            return rc, out, err, handle, toolbox_url
        finally:
            if ephemeral and eff_handle:
                try:
                    _daytona_rest_stop(pcfg, eff_handle, min(30, timeout_s))
                except Exception:
                    pass

    if btype == "singularity":
        rc, out, err = _singularity_run(pcfg, handle, cmd_str, workdir, env_map, timeout_s)
        return rc, out, err, handle, toolbox_url

    raise ValueError(f"Unsupported backend: {btype}")


def cleanup_idle_sessions(
    idle_ttl_s: Optional[int] = None,
    state_path: Optional[str] = None,
) -> dict[str, Any]:
    ttl = _resolve_idle_ttl(idle_ttl_s)
    if ttl <= 0:
        return {"ok": True, "action": "cleanup_idle", "idle_ttl_s": ttl, "stopped": [], "errors": []}

    path = get_backends_path(state_path)
    now = dt.datetime.now(dt.timezone.utc)
    to_stop: list[str] = []

    with _fs_utils.file_lock(path):
        state = _load_state(path, strict=True)
        active_bg_sids = {
            str(j.get("session_id") or "")
            for j in state.get("bg_jobs", {}).values()
            if isinstance(j, dict) and str(j.get("status") or "") == "running"
        }
        for sid, sess in state.get("sessions", {}).items():
            if not isinstance(sess, dict):
                continue
            if sess.get("starting"):
                continue
            if str(sess.get("backend") or "local") == "local":
                continue
            if sid in active_bg_sids:
                continue
            ref_dt = _parse_iso_utc(str(sess.get("last_used_at") or sess.get("created_at") or ""))
            if ref_dt is None:
                continue
            age_s = (now - ref_dt).total_seconds()
            if int(sess.get("in_flight") or 0) > 0 and age_s < (MAX_TIMEOUT_S + 300):
                continue
            if age_s >= ttl:
                to_stop.append(sid)

    stopped: list[str] = []
    errors: list[dict[str, str]] = []
    for sid in to_stop:
        # Re-check liveness immediately before stopping to avoid TOCTOU races.
        with _fs_utils.file_lock(path):
            fresh_state = _load_state(path)
            sess = fresh_state.get("sessions", {}).get(sid)
            if not isinstance(sess, dict):
                continue
            if sess.get("starting"):
                continue
            still_bg = any(
                isinstance(j, dict)
                and str(j.get("session_id") or "") == sid
                and str(j.get("status") or "") == "running"
                for j in fresh_state.get("bg_jobs", {}).values()
            )
            if still_bg:
                continue
            ref_dt = _parse_iso_utc(str(sess.get("last_used_at") or sess.get("created_at") or ""))
            if ref_dt is None:
                continue
            age_s = (dt.datetime.now(dt.timezone.utc) - ref_dt).total_seconds()
            if int(sess.get("in_flight") or 0) > 0 and age_s < (MAX_TIMEOUT_S + 300):
                continue
            if age_s < ttl:
                continue
        res = manage_exec_backend("stop", session_id=sid, state_path=path)
        stopped.extend(res.get("stopped") or [])
        errors.extend(res.get("errors") or [])

    return {
        "ok": len(errors) == 0,
        "action": "cleanup_idle",
        "idle_ttl_s": ttl,
        "stopped": stopped,
        "errors": errors,
    }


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
    hardened = bool(cfg.get("hardened", True))
    image = _validate_safe_operand(str(cfg["image"]), "image")
    network = _validate_safe_operand(str(cfg.get("network") or "bridge"), "network")
    if hardened and (network.lower() == "host" or network.lower().startswith("container:")):
        raise ValueError(f"Docker network={network!r} is disallowed when hardened=true.")
    volumes = [_validate_mount_spec(v, "volumes") for v in (cfg.get("volumes") or [])]
    extra_args = _validate_extra_args("docker", list(cfg.get("extra_args") or []), hardened=hardened)
    cmd = [
        docker_bin,
        "run",
        "-d",
        "--name",
        container_name,
        "--network",
        network,
    ]
    cmd.extend(_docker_hardening_args(cfg))
    for vol in volumes:
        cmd.extend(["-v", vol])
    if cfg.get("workdir"):
        cmd.extend(["-w", str(cfg["workdir"])])
    cmd.extend(extra_args)
    cmd.extend(
        [
            image,
            "sh",
            "-c",
            "trap 'exit 0' TERM INT; while :; do sleep 3600; done",
        ]
    )
    res = subprocess.run(
        cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=_clean_docker_cli_env(), timeout=timeout_s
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
    sub_env = _clean_docker_cli_env()
    hardened = bool(cfg.get("hardened", True))
    volumes = [_validate_mount_spec(v, "volumes") for v in (cfg.get("volumes") or [])]
    extra_args = _validate_extra_args("docker", list(cfg.get("extra_args") or []), hardened=hardened)
    tmp_env_path = ""
    env_file_args: list[str] = []
    try:
        if env_map:
            lines: list[str] = []
            for k, v in env_map.items():
                if _is_blocked_env_key(k):
                    raise ValueError(f"Disallowed env variable override: {k!r}")
                if "\n" in v or "\r" in v:
                    raise ValueError(f"Docker env var {k!r} must not contain newline characters.")
                lines.append(f"{k}={v}")
            fd, tmp_env_path = tempfile.mkstemp(prefix="hermes-denv-", suffix=".env")
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
            env_file_args = ["--env-file", tmp_env_path]
        if handle:
            cmd = [docker_bin, "exec"]
            if eff_workdir:
                cmd.extend(["-w", eff_workdir])
            cmd.extend(env_file_args)
            cmd.extend([handle, "sh", "-lc", command])
        else:
            image = _validate_safe_operand(str(cfg["image"]), "image")
            network = _validate_safe_operand(str(cfg.get("network") or "bridge"), "network")
            if hardened and (network.lower() == "host" or network.lower().startswith("container:")):
                raise ValueError(f"Docker network={network!r} is disallowed when hardened=true.")
            cmd = [docker_bin, "run", "--rm", "--network", network]
            cmd.extend(_docker_hardening_args(cfg))
            for vol in volumes:
                cmd.extend(["-v", vol])
            if eff_workdir:
                cmd.extend(["-w", eff_workdir])
            cmd.extend(env_file_args)
            cmd.extend(extra_args)
            cmd.extend([image, "sh", "-lc", command])
        res = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", env=sub_env, timeout=timeout_s
        )
        return res.returncode, res.stdout or "", res.stderr or ""
    finally:
        if tmp_env_path:
            try:
                os.remove(tmp_env_path)
            except OSError:
                pass


def _docker_cp(src: str, dst: str, timeout_s: int) -> None:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise ValueError("Docker CLI not found in PATH.")
    res = subprocess.run(
        [docker_bin, "cp", src, dst],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_clean_docker_cli_env(),
        timeout=timeout_s,
    )
    if res.returncode != 0:
        raise RuntimeError(f"docker cp failed: {memory_store.redact_secrets((res.stderr or res.stdout).strip())}")


def _docker_is_running(handle: str, timeout_s: int = 10) -> bool:
    docker_bin = shutil.which("docker")
    if not docker_bin or not handle:
        return False
    try:
        res = subprocess.run(
            [docker_bin, "inspect", "-f", "{{.State.Running}}", handle],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_clean_docker_cli_env(),
            timeout=timeout_s,
        )
        return res.returncode == 0 and (res.stdout or "").strip().lower() == "true"
    except Exception:
        return False


def _docker_stop(handle: str, timeout_s: int) -> None:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise ValueError("Docker CLI not found in PATH.")
    res = subprocess.run(
        [docker_bin, "rm", "-f", handle],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_clean_docker_cli_env(),
        timeout=min(30, timeout_s),
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()
        if "no such container" not in err.lower():
            raise RuntimeError(f"docker rm -f failed: {memory_store.redact_secrets(err)}")


def _validate_ssh_host_user(cfg: dict[str, Any]) -> tuple[str, str, str]:
    host = _validate_safe_operand(str(cfg["host"]), "host")
    if "@" in host:
        raise ValueError(f"Invalid SSH host {host!r}: must not contain '@'.")
    user = _validate_safe_operand(str(cfg.get("user") or ""), "user", allow_empty=True)
    if "@" in user or ":" in user:
        raise ValueError(f"Invalid SSH user {user!r}: must not contain '@' or ':'.")
    strict_hk = str(cfg.get("strict_host_key_checking") or "accept-new").strip().lower()
    if strict_hk not in _ALLOWED_STRICT_HOST_KEY:
        raise ValueError(f"Invalid strict_host_key_checking {strict_hk!r}.")
    return host, user, strict_hk


def _ssh_target(cfg: dict[str, Any]) -> str:
    host, user, _ = _validate_ssh_host_user(cfg)
    return f"{user}@{host}" if user else host


def _ssh_base_args(cfg: dict[str, Any], ctrl_path: str) -> list[str]:
    ssh_bin = shutil.which("ssh")
    if not ssh_bin:
        raise ValueError("ssh CLI not found in PATH.")
    connect_timeout = cfg.get("connect_timeout_s")
    ctrl_persist = cfg.get("control_persist_s")
    port = cfg.get("port")
    _, _, strict_hk = _validate_ssh_host_user(cfg)
    args = [
        ssh_bin,
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={15 if connect_timeout is None else int(connect_timeout)}",
        "-o",
        f"StrictHostKeyChecking={strict_hk}",
        "-p",
        str(22 if port is None else int(port)),
    ]
    if ctrl_path:
        args.extend([
            "-o",
            "ControlMaster=auto",
            "-o",
            f"ControlPath={ctrl_path}",
            "-o",
            f"ControlPersist={300 if ctrl_persist is None else int(ctrl_persist)}",
        ])
    if cfg.get("identity_file"):
        args.extend(["-i", str(cfg["identity_file"]), "-o", "IdentitiesOnly=yes"])
    extra = _validate_extra_args("ssh", list(cfg.get("extra_args") or []))
    args.extend(extra)
    return args


def _ssh_control_socket(session_id: str, cfg: Optional[dict[str, Any]] = None) -> str:
    safe_sid = _validate_slug(session_id, "session_id")
    ctrl_dir = _fs_utils.ensure_private_dir(get_ssh_control_dir())
    if cfg:
        key = f"{safe_sid}::{cfg.get('user', '')}@{cfg.get('host', '')}:{cfg.get('port', 22)}"
    else:
        key = safe_sid
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    sock_path = os.path.join(ctrl_dir, f"{digest}.sock")
    # Keep Unix domain socket path comfortably under macOS sun_path (104 bytes) + OpenSSH suffix (~17 bytes).
    if len(sock_path.encode("utf-8")) >= 86:
        uid = os.getuid() if hasattr(os, "getuid") else 0
        short_dir = _fs_utils.ensure_private_dir(os.path.join(tempfile.gettempdir(), f"hssh-{uid}"))
        sock_path = os.path.join(short_dir, f"{digest}.sock")
    return sock_path


def _ssh_start(cfg: dict[str, Any], session_id: str, timeout_s: int) -> str:
    ctrl_path = _ssh_control_socket(session_id, cfg=cfg)
    cmd = _ssh_base_args(cfg, ctrl_path) + ["--", _ssh_target(cfg), "true"]
    res = subprocess.run(
        cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=_clean_child_env(), timeout=timeout_s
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
    cmd = _ssh_base_args(cfg, ctrl_path) + ["--", _ssh_target(cfg), wrapped]
    res = subprocess.run(
        cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=_clean_child_env(), timeout=timeout_s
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
    host, user, strict_hk = _validate_ssh_host_user(cfg)
    bracketed_host = f"[{host}]" if (":" in host and not host.startswith("[")) else host
    target = f"{user}@{bracketed_host}" if user else bracketed_host
    port = cfg.get("port")
    connect_timeout = cfg.get("connect_timeout_s")
    cmd = [
        scp_bin,
        "-P",
        str(22 if port is None else int(port)),
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={15 if connect_timeout is None else int(connect_timeout)}",
        "-o",
        f"StrictHostKeyChecking={strict_hk}",
    ]
    if ctrl_path:
        cmd.extend(["-o", f"ControlPath={ctrl_path}"])
    if cfg.get("identity_file"):
        cmd.extend(["-i", str(cfg["identity_file"]), "-o", "IdentitiesOnly=yes"])
    cmd.append("--")
    if direction == "upload":
        cmd.extend([local_path, f"{target}:{remote_path}"])
        res = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=_clean_child_env(), timeout=timeout_s
        )
        if res.returncode != 0:
            raise RuntimeError(f"scp {direction} failed: {memory_store.redact_secrets((res.stderr or res.stdout).strip())}")
        return
    # Download via temp file with 0o600, MAX_TRANSFER_BYTES check, and atomic replace
    abs_dst = os.path.abspath(os.path.expanduser(local_path))
    if os.path.islink(abs_dst):
        raise ValueError(f"Refused to overwrite symlink destination: {local_path!r}")
    parent = os.path.dirname(abs_dst) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_dst = tempfile.mkstemp(prefix=".scp.", dir=parent)
    os.close(fd)
    try:
        os.chmod(tmp_dst, 0o600)
        cmd.extend([f"{target}:{remote_path}", tmp_dst])
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_clean_child_env(),
            start_new_session=True,
        )
        oversized = threading.Event()
        stop_watch = threading.Event()

        def _watch_size() -> None:
            while not stop_watch.wait(0.1):
                try:
                    if os.path.getsize(tmp_dst) > MAX_TRANSFER_BYTES:
                        oversized.set()
                        _kill_local_pid(proc.pid, force=True)
                        return
                except OSError:
                    pass

        watcher = threading.Thread(target=_watch_size, daemon=True)
        watcher.start()
        try:
            _, stderr_b = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _kill_local_pid(proc.pid, force=True)
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
            raise
        finally:
            stop_watch.set()
            watcher.join(timeout=1.0)
            for s in (proc.stdout, proc.stderr):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass
        if oversized.is_set():
            raise ValueError(f"Transfer exceeds max size limit ({MAX_TRANSFER_BYTES} bytes).")
        if proc.returncode != 0:
            err_s = (stderr_b or b"").decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"scp {direction} failed: {memory_store.redact_secrets(err_s)}")
        if os.path.getsize(tmp_dst) > MAX_TRANSFER_BYTES:
            raise ValueError(f"Transfer exceeds max size limit ({MAX_TRANSFER_BYTES} bytes).")
        os.chmod(tmp_dst, 0o600)
        os.replace(tmp_dst, abs_dst)
        tmp_dst = ""
    finally:
        if tmp_dst:
            try:
                os.remove(tmp_dst)
            except OSError:
                pass


def _ssh_stop(cfg: dict[str, Any], ctrl_path: str, timeout_s: int) -> None:
    ssh_bin = shutil.which("ssh")
    if not ssh_bin or not cfg.get("host"):
        return
    res = subprocess.run(
        [ssh_bin, "-O", "exit", "-o", f"ControlPath={ctrl_path}", "--", _ssh_target(cfg)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_clean_child_env(),
        timeout=min(15, timeout_s),
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()
        if "no such file" not in err.lower() and "control socket connect" not in err.lower():
            raise RuntimeError(f"ssh stop failed: {memory_store.redact_secrets(err)}")


def _run_python_helper(
    python_bin: str, script: str, payload: dict[str, Any], timeout_s: int
) -> dict[str, Any]:
    safe_py = _validate_python_bin(python_bin)
    res = subprocess.run(
        [safe_py, "-c", script],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_clean_child_env(),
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
    env_name = _validate_daytona_api_key_env(cfg.get("api_key_env") or "DAYTONA_API_KEY")
    key = os.environ.get(env_name, "").strip()
    if not key:
        raise ValueError(
            f"Daytona API key env var {env_name!r} is not set. Export it in your environment."
        )
    return key


def _daytona_api_url(cfg: dict[str, Any]) -> str:
    raw = (
        str(cfg.get("api_url") or "").strip()
        or os.environ.get("DAYTONA_API_URL", "").strip()
        or "https://app.daytona.io/api"
    )
    return _validate_http_url(raw, "api_url")


def _daytona_toolbox_url(cfg: dict[str, Any], sandbox_id: str, stored_toolbox: str = "") -> str:
    api_url = _daytona_api_url(cfg)
    api_origin = _effective_origin(api_url)
    for candidate in (stored_toolbox, str(cfg.get("toolbox_url") or ""), os.environ.get("DAYTONA_TOOLBOX_URL", "").strip()):
        if candidate:
            validated = _validate_http_url(candidate, "toolbox_url")
            if _effective_origin(validated) != api_origin:
                raise ValueError(
                    f"Refused cross-origin Daytona toolbox_url {validated!r} (expected origin {api_origin})."
                )
            return validated
    if sandbox_id:
        safe_id = _validate_sandbox_id(sandbox_id)
        return f"{api_url}/toolbox/{urllib.parse.quote(safe_id, safe='')}"
    return f"{api_url}/toolbox"


def _daytona_http_json(
    method: str,
    url: str,
    api_key: str,
    body: Optional[dict[str, Any]] = None,
    timeout_s: int = 60,
) -> dict[str, Any]:
    _assert_url_dns_global(url)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }
    data_bytes = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data_bytes = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    try:
        with _HTTP_OPENER.open(req, timeout=timeout_s) as resp:
            raw = _read_bounded_stream(resp, max_bytes=8 * 1024 * 1024).decode("utf-8", errors="replace").strip()
            if not raw:
                return {}
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {"result": parsed}
    except urllib.error.HTTPError as exc:
        try:
            body_txt = exc.read(2048).decode("utf-8", errors="replace")[:500]
        except Exception:
            body_txt = str(exc.reason)
        finally:
            try:
                exc.close()
            except Exception:
                pass
        raise RuntimeError(
            f"Daytona HTTP {exc.code}: {memory_store.redact_secrets(body_txt)}"
        ) from exc


def _daytona_http_multipart(
    url: str,
    api_key: str,
    file_path: str,
    timeout_s: int = 60,
) -> dict[str, Any]:
    _assert_url_dns_global(url)
    boundary = f"----HermesDaytona{uuid.uuid4().hex}"
    raw_name = os.path.basename(file_path)
    filename = re.sub(r'[\r\n"\\]+', "_", raw_name) or "upload.bin"
    mime, _ = mimetypes.guess_type(filename)
    mime = re.sub(r"[\r\n]+", "", mime or "application/octet-stream") or "application/octet-stream"
    content = _fs_utils.read_regular_file_bounded(file_path, MAX_TRANSFER_BYTES)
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
    try:
        with _HTTP_OPENER.open(req, timeout=timeout_s) as resp:
            raw = _read_bounded_stream(resp, max_bytes=4 * 1024 * 1024).decode("utf-8", errors="replace").strip()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        try:
            body_txt = exc.read(2048).decode("utf-8", errors="replace")[:500]
        except Exception:
            body_txt = str(exc.reason)
        finally:
            try:
                exc.close()
            except Exception:
                pass
        raise RuntimeError(
            f"Daytona upload HTTP {exc.code}: {memory_store.redact_secrets(body_txt)}"
        ) from exc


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
    raw_sb_id = str(resp.get("id") or resp.get("sandboxId") or "").strip()
    if not raw_sb_id:
        raise RuntimeError(f"Daytona sandbox creation returned no ID: {memory_store.redact_secrets(str(resp))}")
    sb_id = _validate_sandbox_id(raw_sb_id)
    raw_tb = str(resp.get("toolboxUrl") or resp.get("toolbox_url") or "").strip()
    toolbox_url = ""
    if raw_tb:
        validated_tb = _validate_http_url(raw_tb, "toolboxUrl")
        if _effective_origin(validated_tb) != _effective_origin(api_url):
            raise ValueError(
                f"Refused cross-origin Daytona toolboxUrl {validated_tb!r} (expected origin {_effective_origin(api_url)})."
            )
        toolbox_url = validated_tb
    return sb_id, toolbox_url


def _daytona_rest_run(
    cfg: dict[str, Any],
    sandbox_id: str,
    toolbox_url: str,
    command: str,
    workdir: str,
    timeout_s: int,
    env_map: Optional[dict[str, str]] = None,
) -> tuple[int, str, str]:
    api_key = _daytona_api_key(cfg)
    tb = _daytona_toolbox_url(cfg, sandbox_id, toolbox_url)
    eff_cmd = _wrap_shell_command(command, "", env_map) if env_map else command
    payload: dict[str, Any] = {"command": eff_cmd, "timeout": timeout_s}
    eff_workdir = workdir or str(cfg.get("workdir") or "")
    if eff_workdir:
        payload["cwd"] = eff_workdir
    resp = _daytona_http_json(
        "POST", f"{tb}/process/execute", api_key, body=payload, timeout_s=timeout_s + 15
    )
    if "exitCode" in resp:
        raw_rc = resp["exitCode"]
    elif "exit_code" in resp:
        raw_rc = resp["exit_code"]
    else:
        raw_rc = 1 if resp.get("error") else 0
    if raw_rc is None:
        exit_code = 1
    else:
        try:
            exit_code = int(raw_rc)
        except (TypeError, ValueError):
            exit_code = 1
    stdout = str(resp.get("stdout") or resp.get("result") or "")
    stderr = str(resp.get("stderr") or resp.get("error") or "")
    return exit_code, stdout, stderr


def _daytona_rest_stop(cfg: dict[str, Any], sandbox_id: str, timeout_s: int) -> None:
    api_key = _daytona_api_key(cfg)
    api_url = _daytona_api_url(cfg)
    safe_id = _validate_sandbox_id(sandbox_id)
    _daytona_http_json("DELETE", f"{api_url}/sandbox/{urllib.parse.quote(safe_id, safe='')}", api_key, timeout_s=timeout_s)


def _singularity_flags(cfg: dict[str, Any], include_instance_opts: bool = True) -> list[str]:
    flags: list[str] = []
    if include_instance_opts:
        containall = bool(cfg.get("containall", True))
        if containall:
            flags.append("--containall")
        if cfg.get("cleanenv", True):
            flags.append("--cleanenv")
        if cfg.get("gpu", False):
            flags.append("--nv")
        for bind in cfg.get("binds") or []:
            _validate_mount_spec(bind, "binds")
            flags.extend(["-B", bind])
        extra_args = _validate_extra_args("singularity", list(cfg.get("extra_args") or []), hardened=containall)
    else:
        extra_args = []
    if cfg.get("workdir"):
        flags.extend(["--pwd", str(cfg["workdir"])])
    if include_instance_opts:
        flags.extend(extra_args)
    return flags


def _singularity_start(cfg: dict[str, Any], session_id: str, timeout_s: int) -> str:
    sing_bin = _resolve_singularity_bin(str(cfg.get("binary") or "auto"))
    if not sing_bin:
        raise ValueError("Neither 'apptainer' nor 'singularity' found in PATH.")
    inst_name = f"hermes_{session_id.replace('-', '_')}"
    cmd = [sing_bin, "instance", "start"]
    cmd.extend(_singularity_flags(cfg, include_instance_opts=True))
    image = _validate_safe_operand(str(cfg["image"]), "image")
    cmd.extend([image, inst_name])
    res = subprocess.run(
        cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=_clean_child_env(), timeout=timeout_s
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"singularity instance start failed: {memory_store.redact_secrets((res.stderr or res.stdout).strip())}"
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
    sub_env = _clean_child_env()
    for k, v in env_map.items():
        if _is_blocked_env_key(k):
            raise ValueError(f"Disallowed env variable override: {k!r}")
        sub_env[f"APPTAINERENV_{k}"] = v
        sub_env[f"SINGULARITYENV_{k}"] = v
    if inst_name:
        if cfg.get("cleanenv", True):
            cmd.append("--cleanenv")
        if workdir or cfg.get("workdir"):
            cmd.extend(["--pwd", workdir or str(cfg["workdir"])])
        cmd.extend([f"instance://{inst_name}", "/bin/sh", "-lc", command])
    else:
        cmd.extend(_singularity_flags(cfg, include_instance_opts=True))
        if workdir:
            cmd.extend(["--pwd", workdir])
        image = _validate_safe_operand(str(cfg["image"]), "image")
        cmd.extend([image, "/bin/sh", "-lc", command])
    res = subprocess.run(
        cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", env=sub_env, timeout=timeout_s
    )
    return res.returncode, res.stdout or "", res.stderr or ""


def _singularity_stop(cfg: dict[str, Any], inst_name: str, timeout_s: int) -> None:
    sing_bin = _resolve_singularity_bin(str(cfg.get("binary") or "auto"))
    if not sing_bin:
        return
    res = subprocess.run(
        [sing_bin, "instance", "stop", inst_name],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_clean_child_env(),
        timeout=min(30, timeout_s),
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()
        if "no instance found" not in err.lower():
            raise RuntimeError(f"singularity instance stop failed: {memory_store.redact_secrets(err)}")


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
    job_id: str = "",
    tail_lines: int = 80,
    force: bool = False,
    allow_unsafe: bool = False,
    idle_ttl_s: Optional[int] = None,
    state_path: Optional[str] = None,
    conv_id: str = "",
) -> dict[str, Any]:
    act = (action or "").strip().lower()
    if act not in VALID_ACTIONS:
        raise ValueError(f"Invalid action {action!r}: expected one of {sorted(VALID_ACTIONS)}.")

    path = get_backends_path(state_path)
    safe_timeout = _clamp_timeout(timeout_s)
    env_map = _validate_env_dict(env)

    with _fs_utils.file_lock(path):
        state = _load_state(path, strict=(act != "status"))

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

    if act == "cleanup_idle":
        return cleanup_idle_sessions(idle_ttl_s=idle_ttl_s, state_path=path)

    if act == "list_bg":
        sid_filter = session_id.strip()
        jobs = [
            dict(j)
            for j in state.get("bg_jobs", {}).values()
            if isinstance(j, dict) and (not sid_filter or str(j.get("session_id") or "") == sid_filter)
        ]
        jobs.sort(key=lambda j: str(j.get("created_at") or ""), reverse=True)
        return {
            "ok": True,
            "action": "list_bg",
            "count": len(jobs),
            "jobs": jobs,
        }

    if act == "poll_bg":
        jid = job_id.strip()
        if not jid:
            raise ValueError("job_id is required for action='poll_bg'.")
        with _fs_utils.file_lock(path):
            state = _load_state(path)
            jrec = state.get("bg_jobs", {}).get(jid)
            if not isinstance(jrec, dict):
                raise ValueError(f"Background job {jid!r} not found.")
            jrec = dict(jrec)
            jsid = str(jrec.get("session_id") or "")
            jprof = str(jrec.get("profile") or "local")
            jbackend = str(jrec.get("backend") or "local")
            jpid = int(jrec.get("pid") or 0)
            jdir = str(jrec.get("job_dir") or "")
            sess_info = state["sessions"].get(jsid) if jsid else None
            pcfg = dict(state["profiles"].get(jprof, {"backend": jbackend}))
        if not jdir:
            raise ValueError(f"Background job {jid!r} is missing job_dir metadata.")
        safe_tail = max(1, min(1000, int(tail_lines or 80)))
        exit_code: Optional[int] = jrec.get("exit_code")
        alive = False
        output = ""
        if jbackend == "local":
            rc_path = os.path.join(jdir, "rc")
            log_path = os.path.join(jdir, "out.log")
            if os.path.isfile(rc_path):
                try:
                    with open(rc_path, "r", encoding="utf-8", errors="replace") as fh:
                        rc_txt = fh.read().strip()
                    if rc_txt:
                        exit_code = int(rc_txt)
                except (OSError, ValueError):
                    pass
            with _STATE_LOCK:
                local_proc = _LOCAL_PROCS.get(jpid)
            if local_proc is not None:
                if local_proc.poll() is not None:
                    with _STATE_LOCK:
                        _LOCAL_PROCS.pop(jpid, None)
            alive = _is_local_pid_alive(jpid) if exit_code is None else False
            output = _tail_file_bounded(log_path, safe_tail)
        else:
            if not sess_info:
                raise ValueError(
                    f"Session {jsid!r} for background job {jid!r} is no longer active."
                )
            handle = str(sess_info.get("handle") or "")
            tb_url = str(sess_info.get("toolbox_url") or "")
            qdir = shlex.quote(jdir)
            probe_cmd = (
                f"if [ -f {qdir}/rc ]; then printf 'RC:%s\\n' \"$(cat {qdir}/rc)\"; fi; "
                f"if [ {jpid} -gt 0 ] && kill -0 {jpid} 2>/dev/null; then echo 'ALIVE:1'; else echo 'ALIVE:0'; fi; "
                f"echo '---OUT---'; tail -n {safe_tail} {qdir}/out.log 2>/dev/null | tail -c 262144 || true"
            )
            probe_rc, probe_out, probe_err, _, _ = _run_raw_on_session(
                jbackend, jprof, pcfg, jsid, handle, tb_url, probe_cmd, "", {}, safe_timeout, path, allow_recover=False
            )
            if probe_rc != 0 or "---OUT---" not in probe_out:
                raise RuntimeError(
                    f"poll_bg probe failed on {jbackend} (rc={probe_rc}): "
                    f"{memory_store.redact_secrets((probe_err or probe_out).strip())[:300]}"
                )
            header, _, body = probe_out.partition("---OUT---\n")
            if "---OUT---\n" not in probe_out:
                header, _, body = probe_out.partition("---OUT---")
            output = body
            for line in header.splitlines():
                if line.startswith("RC:"):
                    try:
                        exit_code = int(line[3:].strip())
                    except ValueError:
                        pass
                elif line.strip() == "ALIVE:1":
                    alive = True
                elif line.strip() == "ALIVE:0":
                    alive = False
            if exit_code is not None:
                alive = False

        red_out, truncated = _truncate_and_redact(output)
        with _fs_utils.file_lock(path):
            state = _load_state(path)
            cur = state.get("bg_jobs", {}).get(jid)
            if isinstance(cur, dict):
                if str(cur.get("status") or "") == "killed" and not alive:
                    new_status = "killed"
                elif alive:
                    new_status = "running"
                else:
                    new_status = "exited"
                cur["status"] = new_status
                cur["exit_code"] = exit_code
                cur["updated_at"] = _now_iso()
                _save_state(path, state)
            else:
                new_status = "killed" if str(jrec.get("status") or "") == "killed" and not alive else ("running" if alive else "exited")
        return {
            "ok": True,
            "action": "poll_bg",
            "job_id": jid,
            "session_id": jsid,
            "profile": jprof,
            "backend": jbackend,
            "pid": jpid,
            "status": new_status,
            "running": alive,
            "exit_code": exit_code,
            "output": red_out,
            "truncated": truncated,
        }

    if act == "kill_bg":
        jid = job_id.strip()
        if not jid:
            raise ValueError("job_id is required for action='kill_bg'.")
        with _fs_utils.file_lock(path):
            state = _load_state(path)
            jrec = state.get("bg_jobs", {}).get(jid)
            if not isinstance(jrec, dict):
                raise ValueError(f"Background job {jid!r} not found.")
            jrec = dict(jrec)
            jsid = str(jrec.get("session_id") or "")
            jprof = str(jrec.get("profile") or "local")
            jbackend = str(jrec.get("backend") or "local")
            jpid = int(jrec.get("pid") or 0)
            sess_info = state["sessions"].get(jsid) if jsid else None
            pcfg = dict(state["profiles"].get(jprof, {"backend": jbackend}))
        sig_name = "KILL" if force else "TERM"
        killed_ok = False
        if jbackend == "local":
            jdir = str(jrec.get("job_dir") or "")
            rc_path = os.path.join(jdir, "rc") if jdir else ""
            already_exited = bool(rc_path and os.path.isfile(rc_path))
            expected_start = str(jrec.get("pid_start_time") or "")
            start_matches = (not expected_start) or (_get_local_pid_start_time(jpid) == expected_start)
            if not already_exited and start_matches:
                _kill_local_pid(jpid, force=force)
            with _STATE_LOCK:
                proc = _LOCAL_PROCS.get(jpid)
            if proc is not None:
                try:
                    proc.wait(timeout=1.5)
                except Exception:
                    if force:
                        _kill_local_pid(jpid, force=True)
                        try:
                            proc.wait(timeout=1.0)
                        except Exception:
                            pass
                if proc.poll() is not None:
                    with _STATE_LOCK:
                        _LOCAL_PROCS.pop(jpid, None)
            killed_ok = already_exited or (not start_matches) or (not _is_local_pid_alive(jpid))
            if killed_ok and jdir and os.path.isdir(jdir):
                shutil.rmtree(jdir, ignore_errors=True)
        elif sess_info and jpid > 0:
            handle = str(sess_info.get("handle") or "")
            tb_url = str(sess_info.get("toolbox_url") or "")
            jdir = str(jrec.get("job_dir") or "")
            qdir = shlex.quote(jdir) if jdir else ""
            is_valid_bg_dir = bool(re.fullmatch(r"/tmp/hermes-bg-bg-[0-9a-f]{8,16}", jdir))
            cleanup_part = f"; rm -rf {qdir}" if is_valid_bg_dir else ""
            kill_cmd = (
                f"(kill -{sig_name} -{jpid} 2>/dev/null || kill -{sig_name} {jpid} 2>/dev/null || true); "
                f"sleep 0.2; "
                f"if kill -0 {jpid} 2>/dev/null; then echo 'ALIVE:1'; else echo 'ALIVE:0'{cleanup_part}; fi"
            )
            k_rc, k_out, _ = _run_raw_on_session(
                jbackend, jprof, pcfg, jsid, handle, tb_url, kill_cmd, "", {}, min(30, safe_timeout), path, allow_recover=False
            )[:3]
            killed_ok = (k_rc == 0) and ("ALIVE:0" in k_out)
        with _fs_utils.file_lock(path):
            state = _load_state(path)
            if jid in state.get("bg_jobs", {}) and killed_ok:
                state["bg_jobs"][jid]["status"] = "killed"
                state["bg_jobs"][jid]["updated_at"] = _now_iso()
                _save_state(path, state)
        return {
            "ok": killed_ok,
            "action": "kill_bg",
            "job_id": jid,
            "killed": killed_ok,
            "signal": sig_name,
        }

    if act == "configure":
        pname = _validate_slug(profile or backend, "profile")
        if pname == "local" and (backend and backend.strip().lower() != "local"):
            raise ValueError("Built-in profile 'local' must use backend='local'.")
        eff_backend = (backend or pname).strip().lower()
        normalized = _normalize_profile_config(eff_backend, config)
        with _fs_utils.file_lock(path):
            state = _load_state(path)
            if (
                state.get("auto_route_run_command", False)
                and eff_backend == "local"
                and (pname == str(state.get("default_profile") or "") or set_default)
            ):
                raise ValueError(
                    f"Cannot configure/select local backend profile {pname!r} while auto_route is active. "
                    "Disable auto_route first."
                )
            active_for_prof = [
                sid for sid, sess in state.get("sessions", {}).items()
                if isinstance(sess, dict) and str(sess.get("profile") or "") == pname
                and str(sess.get("backend") or "") != eff_backend
            ]
            if active_for_prof:
                raise ValueError(
                    f"Cannot change backend of profile {pname!r} while active sessions exist: {sorted(active_for_prof)}."
                )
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
        with _fs_utils.file_lock(path):
            state = _load_state(path)
            if pname not in state["profiles"]:
                raise ValueError(f"Profile {pname!r} not found.")
            active_for_profile = [
                sid for sid, sess in state.get("sessions", {}).items()
                if isinstance(sess, dict) and str(sess.get("profile") or "") == pname
            ]
            if active_for_profile:
                raise ValueError(
                    f"Cannot remove profile {pname!r} while active sessions exist: {sorted(active_for_profile)}. "
                    "Stop them first."
                )
            if state.get("auto_route_run_command", False) and pname == str(state.get("default_profile") or ""):
                raise ValueError(
                    f"Cannot remove active auto_route profile {pname!r}. Disable auto_route or switch default_profile first."
                )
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
        with _fs_utils.file_lock(path):
            state = _load_state(path)
            if pname not in state["profiles"]:
                raise ValueError(
                    f"Profile {pname!r} not found. Configured: {sorted(state['profiles'].keys())}."
                )
            if state.get("auto_route_run_command", False) and str(state["profiles"][pname].get("backend") or "") == "local":
                raise ValueError(
                    f"Cannot set default_profile to local-backed profile {pname!r} while auto_route is active. Disable auto_route first."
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
        with _fs_utils.file_lock(path):
            state = _load_state(path)
            if profile and profile.strip():
                pname = _validate_slug(profile, "profile")
                if pname not in state["profiles"]:
                    raise ValueError(
                        f"Profile {pname!r} not found. Configured: {sorted(state['profiles'].keys())}."
                    )
                if new_val and str(state["profiles"][pname].get("backend") or "") == "local":
                    raise ValueError(f"Cannot enable auto_route on local-backed profile {pname!r}.")
                state["default_profile"] = pname
            elif new_val:
                cur_def = str(state.get("default_profile") or "local")
                if str(state["profiles"].get(cur_def, {}).get("backend") or "local") == "local":
                    raise ValueError(f"Cannot enable auto_route while default_profile {cur_def!r} uses backend='local'.")
            state["auto_route_run_command"] = new_val
            _save_state(path, state)
        return {
            "ok": True,
            "action": "set_auto_route",
            "auto_route_run_command": bool(state["auto_route_run_command"]),
            "default_profile": state["default_profile"],
        }

    if act == "stop":
        with _fs_utils.file_lock(path):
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
                    res_stop = _run_python_helper(
                        str(pcfg.get("python_bin") or sys.executable),
                        _MODAL_HELPER_SCRIPT,
                        {"op": "stop", "config": pcfg, "handle": handle},
                        safe_timeout,
                    )
                    if not res_stop.get("ok"):
                        raise RuntimeError(str(res_stop.get("error") or "modal stop failed"))
                elif b == "daytona" and handle:
                    if _daytona_use_sdk(pcfg):
                        res_stop = _run_python_helper(
                            str(pcfg.get("python_bin") or sys.executable),
                            _DAYTONA_HELPER_SCRIPT,
                            {"op": "stop", "config": pcfg, "handle": handle},
                            safe_timeout,
                        )
                        if not res_stop.get("ok"):
                            raise RuntimeError(str(res_stop.get("error") or "daytona stop failed"))
                    else:
                        _daytona_rest_stop(pcfg, handle, safe_timeout)
                elif b == "singularity" and handle:
                    _singularity_stop(pcfg, handle, safe_timeout)
                stopped.append((sid, handle))
            except Exception as exc:
                errors.append({"session_id": sid, "error": memory_store.redact_secrets(str(exc))})

        stopped_ids = [sid for sid, _ in stopped]
        with _fs_utils.file_lock(path):
            state = _load_state(path)
            stopped_handles = {(sid, old_handle) for sid, old_handle in stopped}
            stopped_set = set(stopped_ids)
            for sid, old_handle in stopped:
                cur_sess = state["sessions"].get(sid)
                if isinstance(cur_sess, dict) and str(cur_sess.get("handle") or "") == old_handle:
                    state["sessions"].pop(sid, None)
            bg_jobs = state.get("bg_jobs", {})
            stale_jids = [
                jid for jid, jrec in bg_jobs.items()
                if isinstance(jrec, dict)
                and str(jrec.get("session_id") or "") in stopped_set
                and (
                    not jrec.get("session_handle")
                    or (str(jrec.get("session_id") or ""), str(jrec.get("session_handle") or "")) in stopped_handles
                )
            ]
            for jid in stale_jids:
                jrec = bg_jobs.pop(jid)
                if str(jrec.get("backend") or "") == "local":
                    lpid = int(jrec.get("pid") or 0)
                    jdir = str(jrec.get("job_dir") or "")
                    rc_path = os.path.join(jdir, "rc") if jdir else ""
                    already_exited = bool(rc_path and os.path.isfile(rc_path))
                    expected_start = str(jrec.get("pid_start_time") or "")
                    start_matches = (not expected_start) or (_get_local_pid_start_time(lpid) == expected_start)
                    if str(jrec.get("status") or "") == "running" and not already_exited and start_matches:
                        _kill_local_pid(lpid, force=False)
                    with _STATE_LOCK:
                        proc = _LOCAL_PROCS.get(lpid)
                    if proc is not None:
                        try:
                            proc.wait(timeout=1.5)
                        except Exception:
                            pass
                        if proc.poll() is not None:
                            with _STATE_LOCK:
                                _LOCAL_PROCS.pop(lpid, None)
                    jdir = str(jrec.get("job_dir") or "")
                    if jdir and os.path.isdir(jdir) and not _is_local_pid_alive(lpid):
                        shutil.rmtree(jdir, ignore_errors=True)
            _save_state(path, state)
        return {"ok": len(errors) == 0, "action": "stop", "stopped": stopped_ids, "errors": errors}

    # Actions requiring a resolved profile
    with _fs_utils.file_lock(path):
        state = _load_state(path, strict=(act != "status"))
        clean_sid = session_id.strip()
        if clean_sid and clean_sid in state["sessions"]:
            sess_info = state["sessions"][clean_sid]
            sess_prof = str(sess_info.get("profile") or "local")
            if profile and profile.strip():
                req_prof = _validate_slug(profile, "profile")
                if req_prof != sess_prof:
                    raise ValueError(
                        f"Session {clean_sid!r} belongs to profile {sess_prof!r}, not {req_prof!r}."
                    )
            pname = sess_prof
            pcfg = dict(state["profiles"].get(pname, {"backend": sess_info.get("backend", "local")}))
        else:
            pname, pcfg = _resolve_profile(state, profile=profile, backend=backend)

    btype = str(pcfg.get("backend") or "local")

    if act == "start":
        sid = _validate_slug(session_id, "session_id") if session_id.strip() else uuid.uuid4().hex[:8]
        # Reserve session slot atomically under lock to prevent concurrent start/rm collisions
        old_sess_to_stop = False
        start_created_at = _now_iso()
        with _fs_utils.file_lock(path):
            state = _load_state(path)
            existing_sess = state["sessions"].get(sid)
            if isinstance(existing_sess, dict):
                if existing_sess.get("starting"):
                    raise RuntimeError(f"Session {sid!r} is already starting concurrently; retry shortly.")
                if existing_sess.get("handle") and str(existing_sess.get("backend") or "") != "local":
                    old_sess_to_stop = True
            state["sessions"][sid] = {
                "session_id": sid,
                "profile": pname,
                "backend": btype,
                "handle": "",
                "toolbox_url": "",
                "cwd": str(pcfg.get("workdir") or ""),
                "starting": True,
                "created_at": start_created_at,
                "last_used_at": start_created_at,
            }
            _save_state(path, state)
        if old_sess_to_stop and isinstance(existing_sess, dict):
            try:
                old_b = str(existing_sess.get("backend") or "")
                old_h = str(existing_sess.get("handle") or "")
                if old_b == "docker" and old_h:
                    _docker_stop(old_h, min(30, safe_timeout))
                elif old_b == "ssh" and old_h:
                    _ssh_stop(pcfg, old_h, min(30, safe_timeout))
                elif old_b == "modal" and old_h:
                    _run_python_helper(
                        str(pcfg.get("python_bin") or sys.executable),
                        _MODAL_HELPER_SCRIPT,
                        {"op": "stop", "config": pcfg, "handle": old_h},
                        min(30, safe_timeout),
                    )
                elif old_b == "daytona" and old_h:
                    if _daytona_use_sdk(pcfg):
                        _run_python_helper(
                            str(pcfg.get("python_bin") or sys.executable),
                            _DAYTONA_HELPER_SCRIPT,
                            {"op": "stop", "config": pcfg, "handle": old_h},
                            min(30, safe_timeout),
                        )
                    else:
                        _daytona_rest_stop(pcfg, old_h, min(30, safe_timeout))
                elif old_b == "singularity" and old_h:
                    _singularity_stop(pcfg, old_h, min(30, safe_timeout))
            except Exception:
                pass
        handle = ""
        toolbox_url = ""
        try:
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
        except Exception:
            with _fs_utils.file_lock(path):
                state = _load_state(path)
                cur = state["sessions"].get(sid)
                if isinstance(cur, dict) and cur.get("starting") and cur.get("created_at") == start_created_at:
                    state["sessions"].pop(sid, None)
                    _save_state(path, state)
            raise

        sess_rec = {
            "session_id": sid,
            "profile": pname,
            "backend": btype,
            "handle": handle,
            "toolbox_url": toolbox_url,
            "cwd": str(pcfg.get("workdir") or ""),
            "created_at": _now_iso(),
            "last_used_at": _now_iso(),
        }
        with _fs_utils.file_lock(path):
            state = _load_state(path)
            state["sessions"][sid] = sess_rec
            _save_state(path, state)
        return {"ok": True, "action": "start", "session": sess_rec}

    if act == "start_bg":
        cmd_str = (command or "").strip()
        if not cmd_str:
            raise ValueError("command must not be empty for action='start_bg'.")
        sess_for_wd = state["sessions"].get(session_id.strip()) if session_id.strip() else None
        gate_wd = workdir or str((sess_for_wd or {}).get("cwd") or "") or str(pcfg.get("workdir") or "")
        _enforce_safety_gate(cmd_str, allow_unsafe=allow_unsafe, conv_id=conv_id, backend=btype, workdir=gate_wd)

        sid = session_id.strip()
        sess_rec = state["sessions"].get(sid) if sid else None
        if isinstance(sess_rec, dict) and (sess_rec.get("starting") or (btype != "local" and not sess_rec.get("handle"))):
            raise RuntimeError(f"Session {sid!r} is still starting; retry shortly.")
        if btype != "local" and not sess_rec:
            if not sid:
                reused = _pick_reusable_session(state["sessions"], pname)
                if reused is not None:
                    sid, sess_rec = reused
            if not sess_rec:
                target_sid = sid or _validate_slug(f"auto-{pname}"[:64], "session_id")
                if target_sid in state["sessions"] and not sid:
                    target_sid = uuid.uuid4().hex[:8]
                started = manage_exec_backend(
                    "start",
                    profile=pname,
                    session_id=target_sid,
                    timeout_s=safe_timeout,
                    state_path=path,
                )
                sess_rec = started["session"]
                sid = sess_rec["session_id"]

        eff_workdir = workdir or str((sess_rec or {}).get("cwd") or "") or str(pcfg.get("workdir") or "")
        jid = f"bg-{uuid.uuid4().hex[:16]}"
        pid_start_time = ""

        if btype == "local":
            _reap_local_procs()
            job_dir = tempfile.mkdtemp(prefix=f"hermes-{jid}-")
            try:
                os.chmod(job_dir, 0o700)
            except OSError:
                pass
            rc_file = os.path.join(job_dir, "rc")
            log_file = os.path.join(job_dir, "out.log")
            pid_file = os.path.join(job_dir, "pid")
            run_sh = os.path.join(job_dir, "run.sh")
            shell_bin = _validate_local_shell(str(pcfg.get("shell") or "/bin/sh"))
            # Run cmd_str in a subshell so an inner `exit N` still records rc
            script_lines = [
                f"#!{shell_bin}",
                "(",
                cmd_str,
                ")",
                "__rc=$?",
                f"printf '%s\\n' \"$__rc\" > {shlex.quote(rc_file)}",
                "exit \"$__rc\"",
            ]
            with open(run_sh, "w", encoding="utf-8") as fh:
                fh.write("\n".join(script_lines) + "\n")
            os.chmod(run_sh, 0o700)
            merged_env = _clean_child_env(env_map)
            eff_cwd = eff_workdir or None
            log_fd = os.open(log_file, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
            try:
                with os.fdopen(log_fd, "ab") as log_fh:
                    proc = subprocess.Popen(
                        [shell_bin, run_sh],
                        cwd=eff_cwd,
                        env=merged_env,
                        stdin=subprocess.DEVNULL,
                        stdout=log_fh,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
            except Exception:
                shutil.rmtree(job_dir, ignore_errors=True)
                raise
            pid = int(proc.pid)
            pid_start_time = _get_local_pid_start_time(pid)
            with _STATE_LOCK:
                _LOCAL_PROCS[pid] = proc
            _fs_utils.atomic_write_text(pid_file, f"{pid}\n", mode=0o600)
            sid = sid or "local"
        else:
            job_dir = f"{BG_DIR_PREFIX}{jid}"
            script_lines = ["#!/bin/sh", f"echo $$ > {shlex.quote(job_dir + '/pid')}"]
            for k, v in env_map.items():
                script_lines.append(f"export {k}={shlex.quote(v)}")
            if eff_workdir:
                script_lines.append(f"cd {shlex.quote(eff_workdir)} || exit $?")
            script_lines.append("(")
            script_lines.append(cmd_str)
            script_lines.append(")")
            script_lines.append("__rc=$?")
            script_lines.append(f"printf '%s\\n' \"$__rc\" > {shlex.quote(job_dir + '/rc')}")
            script_lines.append("exit \"$__rc\"")
            run_sh_body = "\n".join(script_lines) + "\n"
            b64_script = base64.b64encode(run_sh_body.encode("utf-8")).decode("ascii")
            qdir = shlex.quote(job_dir)
            launch_cmd = (
                f"umask 077 && mkdir -m 700 {qdir} && "
                f"printf '%s' {shlex.quote(b64_script)} | (base64 -d 2>/dev/null || base64 -D) > {qdir}/run.sh && "
                f"chmod 700 {qdir}/run.sh && "
                f"{{ (if command -v setsid >/dev/null 2>&1; then setsid sh {qdir}/run.sh; else nohup sh {qdir}/run.sh; fi) > {qdir}/out.log 2>&1 < /dev/null & "
                f"_sp=$!; sleep 0.1; if [ -s {qdir}/pid ]; then cat {qdir}/pid; else printf '%s\\n' \"$_sp\"; fi; }}"
            )
            handle = str(sess_rec["handle"]) if sess_rec else ""
            tb_url = str(sess_rec.get("toolbox_url") or "") if sess_rec else ""
            rc, out, err, _, _ = _run_raw_on_session(
                btype, pname, pcfg, sid, handle, tb_url, launch_cmd, "", {}, safe_timeout, path
            )
            if rc != 0:
                raise RuntimeError(
                    f"start_bg failed on {btype}: {memory_store.redact_secrets((err or out).strip())}"
                )
            pid_match = re.search(r"(\d+)\s*$", out.strip())
            pid = int(pid_match.group(1)) if pid_match else 0

        now_iso = _now_iso()
        job_rec: dict[str, Any] = {
            "job_id": jid,
            "session_id": sid,
            "session_handle": str((sess_rec or {}).get("handle") or ""),
            "profile": pname,
            "backend": btype,
            "pid": pid,
            "pid_start_time": pid_start_time,
            "job_dir": job_dir,
            "command": memory_store.redact_secrets(cmd_str)[:200],
            "status": "running",
            "exit_code": None,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        with _fs_utils.file_lock(path):
            state = _load_state(path)
            state.setdefault("bg_jobs", {})[jid] = job_rec
            if sid in state["sessions"]:
                state["sessions"][sid]["last_used_at"] = now_iso
            _save_state(path, state)
        return {"ok": True, "action": "start_bg", "job": job_rec}

    if act == "run":
        cmd_str = (command or "").strip()
        if not cmd_str:
            raise ValueError("command must not be empty for action='run'.")
        sess_for_wd = state["sessions"].get(session_id.strip()) if session_id.strip() else None
        gate_wd = workdir or str((sess_for_wd or {}).get("cwd") or "") or str(pcfg.get("workdir") or "")
        _enforce_safety_gate(cmd_str, allow_unsafe=allow_unsafe, conv_id=conv_id, backend=btype, workdir=gate_wd)

        sid = session_id.strip()
        sess_rec = state["sessions"].get(sid) if sid else None
        if isinstance(sess_rec, dict) and (sess_rec.get("starting") or (btype != "local" and not sess_rec.get("handle"))):
            raise RuntimeError(f"Session {sid!r} is still starting; retry shortly.")
        use_persistent = (
            bool(persistent)
            if persistent is not None
            else (bool(sess_rec) or bool(pcfg.get("persistent", False)))
        )

        if btype != "local" and use_persistent and not sess_rec:
            if not sid:
                reused = _pick_reusable_session(state["sessions"], pname)
                if reused is not None:
                    sid, sess_rec = reused
            if not sess_rec:
                target_sid = sid or _validate_slug(f"auto-{pname}"[:64], "session_id")
                if target_sid in state["sessions"] and not sid:
                    target_sid = uuid.uuid4().hex[:8]
                started = manage_exec_backend(
                    "start",
                    profile=pname,
                    session_id=target_sid,
                    timeout_s=safe_timeout,
                    state_path=path,
                )
                sess_rec = started["session"]
                sid = sess_rec["session_id"]

        handle = str(sess_rec.get("handle") or "") if sess_rec else ""
        toolbox_url = str(sess_rec.get("toolbox_url") or "") if sess_rec else ""
        eff_workdir = workdir or str((sess_rec or {}).get("cwd") or "") or str(pcfg.get("workdir") or "")
        track_cwd = bool(sid and (sess_rec is not None or use_persistent))
        if track_cwd:
            exec_cmd, cwd_marker = _append_cwd_probe(cmd_str)
        else:
            exec_cmd, cwd_marker = cmd_str, CWD_MARKER

        in_flight_inc = False
        if sid and sess_rec:
            with _fs_utils.file_lock(path):
                state = _load_state(path)
                if sid in state["sessions"]:
                    state["sessions"][sid]["in_flight"] = int(state["sessions"][sid].get("in_flight") or 0) + 1
                    state["sessions"][sid]["last_used_at"] = _now_iso()
                    _save_state(path, state)
                    in_flight_inc = True
        detected_cwd = ""
        try:
            rc, out, err, handle, toolbox_url = _run_raw_on_session(
                btype, pname, pcfg, sid, handle, toolbox_url, exec_cmd, eff_workdir, env_map, safe_timeout, path
            )
            if track_cwd:
                out, detected_cwd = _extract_cwd_from_stdout(out, marker=cwd_marker)
                if not detected_cwd and CWD_MARKER in out:
                    out, detected_cwd = _extract_cwd_from_stdout(out, marker=CWD_MARKER)
        finally:
            if in_flight_inc:
                with _fs_utils.file_lock(path):
                    state = _load_state(path)
                    if sid in state["sessions"]:
                        cur_in = int(state["sessions"][sid].get("in_flight") or 0)
                        state["sessions"][sid]["in_flight"] = max(0, cur_in - 1)
                        state["sessions"][sid]["last_used_at"] = _now_iso()
                        if detected_cwd:
                            state["sessions"][sid]["cwd"] = detected_cwd
                        _save_state(path, state)
        extra: dict[str, Any] = {}
        final_cwd = detected_cwd or eff_workdir
        if final_cwd:
            extra["cwd"] = final_cwd
        return _result_payload(btype, pname, sid or ("local" if btype == "local" else ""), rc, out, err, extra=extra or None)

    # upload / download
    if not local_path or not remote_path:
        raise ValueError(f"Both local_path and remote_path are required for action='{act}'.")

    if act == "upload":
        src_local = _check_safe_upload(local_path)
        if os.path.getsize(src_local) > MAX_TRANSFER_BYTES:
            raise ValueError(f"Upload exceeds max size limit ({MAX_TRANSFER_BYTES} bytes).")
        if btype == "local":
            dst = _check_safe_download_dest(remote_path)
            if os.path.islink(dst):
                raise ValueError(f"Refused to overwrite symlink destination: {remote_path!r}")
            data = _fs_utils.read_regular_file_bounded(src_local, MAX_TRANSFER_BYTES)
            _atomic_write_bytes(dst, data, mode=0o600)
            return {"ok": True, "action": "upload", "backend": btype, "local_path": src_local, "remote_path": dst}
        sid = session_id.strip()
        sess_rec = state["sessions"].get(sid) if sid else None
        if not sess_rec:
            raise ValueError(f"Active session_id is required for {btype} upload. Call action='start' first.")
        if sess_rec.get("starting") or not sess_rec.get("handle"):
            raise RuntimeError(f"Session {sid!r} is still starting; retry shortly.")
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
                {"op": "upload", "config": pcfg, "handle": handle, "local_path": src_local, "remote_path": remote_path, "max_bytes": MAX_TRANSFER_BYTES},
                safe_timeout,
            )
            if not res.get("ok"):
                raise RuntimeError(str(res.get("error") or "modal upload failed"))
        elif btype == "daytona":
            if _daytona_use_sdk(pcfg):
                res = _run_python_helper(
                    str(pcfg.get("python_bin") or sys.executable),
                    _DAYTONA_HELPER_SCRIPT,
                    {"op": "upload", "config": pcfg, "handle": handle, "local_path": src_local, "remote_path": remote_path, "max_bytes": MAX_TRANSFER_BYTES},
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
            data = _fs_utils.read_regular_file_bounded(src_local, MAX_TRANSFER_BYTES)
            sing_cmd = [sing_bin, "exec"]
            if pcfg.get("cleanenv", True):
                sing_cmd.append("--cleanenv")
            sing_cmd.extend([f"instance://{handle}", "/bin/sh", "-c", 'mkdir -p "$(dirname -- "$1")" && cat > "$1"', "_", remote_path])
            res = subprocess.run(
                sing_cmd,
                input=data,
                capture_output=True,
                env=_clean_child_env(),
                timeout=safe_timeout,
            )
            if res.returncode != 0:
                raise RuntimeError(memory_store.redact_secrets(res.stderr.decode("utf-8", errors="replace").strip() or "singularity upload failed"))
        with _fs_utils.file_lock(path):
            state = _load_state(path)
            if sid in state["sessions"]:
                state["sessions"][sid]["last_used_at"] = _now_iso()
                _save_state(path, state)
        return {"ok": True, "action": "upload", "backend": btype, "session_id": sid, "local_path": src_local, "remote_path": remote_path}

    # download
    dst_local = _check_safe_download_dest(local_path)
    if btype == "local":
        src = _check_safe_upload(remote_path)
        data = _fs_utils.read_regular_file_bounded(src, MAX_TRANSFER_BYTES)
        _atomic_write_bytes(dst_local, data, mode=0o600)
        return {"ok": True, "action": "download", "backend": btype, "remote_path": src, "local_path": dst_local}

    sid = session_id.strip()
    sess_rec = state["sessions"].get(sid) if sid else None
    if not sess_rec:
        raise ValueError(f"Active session_id is required for {btype} download. Call action='start' first.")
    if sess_rec.get("starting") or not sess_rec.get("handle"):
        raise RuntimeError(f"Session {sid!r} is still starting; retry shortly.")
    handle = str(sess_rec["handle"])
    toolbox_url = str(sess_rec.get("toolbox_url") or "")
    os.makedirs(os.path.dirname(dst_local) or ".", exist_ok=True)
    if btype == "docker":
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise ValueError("Docker CLI not found in PATH.")
        dl_cmd = [
            docker_bin, "exec", handle, "sh", "-c",
            'test -f "$1" && test ! -L "$1" && exec cat -- "$1"', "_", remote_path,
        ]
        # Concurrent bounded drain prevents pipe deadlock on >64KB stderr and enforces timeout across read
        rc, out_bytes, err_bytes = _run_bounded_download(
            dl_cmd, _clean_docker_cli_env(), safe_timeout, max_stdout_bytes=MAX_TRANSFER_BYTES
        )
        if rc != 0:
            err_txt = err_bytes.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"docker download failed: {memory_store.redact_secrets(err_txt)}")
        _atomic_write_bytes(dst_local, out_bytes, mode=0o600)
    elif btype == "ssh":
        _scp_transfer(pcfg, handle, dst_local, remote_path, "download", safe_timeout)
    elif btype == "modal":
        res = _run_python_helper(
            str(pcfg.get("python_bin") or sys.executable),
            _MODAL_HELPER_SCRIPT,
            {"op": "download", "config": pcfg, "handle": handle, "remote_path": remote_path, "local_path": dst_local, "max_bytes": MAX_TRANSFER_BYTES},
            safe_timeout,
        )
        if not res.get("ok"):
            raise RuntimeError(str(res.get("error") or "modal download failed"))
    elif btype == "daytona":
        if _daytona_use_sdk(pcfg):
            res = _run_python_helper(
                str(pcfg.get("python_bin") or sys.executable),
                _DAYTONA_HELPER_SCRIPT,
                {"op": "download", "config": pcfg, "handle": handle, "remote_path": remote_path, "local_path": dst_local, "max_bytes": MAX_TRANSFER_BYTES},
                safe_timeout,
            )
            if not res.get("ok"):
                raise RuntimeError(str(res.get("error") or "daytona download failed"))
        else:
            tb = _daytona_toolbox_url(pcfg, handle, toolbox_url)
            url = f"{tb}/files/download?path={urllib.parse.quote(remote_path)}"
            _assert_url_dns_global(url)
            req = urllib.request.Request(
                url, headers={"Authorization": f"Bearer {_daytona_api_key(pcfg)}"}
            )
            try:
                with _HTTP_OPENER.open(req, timeout=safe_timeout) as resp:
                    data = _read_bounded_stream(resp, max_bytes=MAX_TRANSFER_BYTES)
                _atomic_write_bytes(dst_local, data, mode=0o600)
            except urllib.error.HTTPError as exc:
                try:
                    body_txt = exc.read(2048).decode("utf-8", errors="replace")[:500]
                except Exception:
                    body_txt = str(exc.reason)
                finally:
                    try:
                        exc.close()
                    except Exception:
                        pass
                raise RuntimeError(
                    f"Daytona download HTTP {exc.code}: {memory_store.redact_secrets(body_txt)}"
                ) from exc
    elif btype == "singularity":
        sing_bin = _resolve_singularity_bin(str(pcfg.get("binary") or "auto"))
        if not sing_bin:
            raise ValueError("Neither 'apptainer' nor 'singularity' found in PATH.")
        sing_cmd = [sing_bin, "exec"]
        if pcfg.get("cleanenv", True):
            sing_cmd.append("--cleanenv")
        sing_cmd.extend([
            f"instance://{handle}", "/bin/sh", "-c",
            'test -f "$1" && test ! -L "$1" && exec cat -- "$1"', "_", remote_path,
        ])
        rc, out_bytes, err_bytes = _run_bounded_download(
            sing_cmd, _clean_child_env(), safe_timeout, max_stdout_bytes=MAX_TRANSFER_BYTES
        )
        if rc != 0:
            err_txt = err_bytes.decode("utf-8", errors="replace").strip()
            raise RuntimeError(memory_store.redact_secrets(err_txt or "singularity download failed"))
        _atomic_write_bytes(dst_local, out_bytes, mode=0o600)
    with _fs_utils.file_lock(path):
        state = _load_state(path, strict=(act != "status"))
        if sid in state["sessions"]:
            state["sessions"][sid]["last_used_at"] = _now_iso()
            _save_state(path, state)
    return {"ok": True, "action": "download", "backend": btype, "session_id": sid, "remote_path": remote_path, "local_path": dst_local}


def _has_duplicate_cli_flags(argv: list[str], flags: set[str]) -> Optional[str]:
    seen: set[str] = set()
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            break
        key = tok.split("=", 1)[0]
        if key in flags:
            if key in seen:
                return key
            seen.add(key)
            if "=" not in tok:
                i += 2
                continue
        i += 1
    return None


def main() -> int:
    parser = argparse.ArgumentParser(
        description="AGY Hermes Kit execution backends CLI",
        allow_abbrev=False,
    )
    parser.add_argument("--status", action="store_true", help="Show backend availability and profiles.")
    parser.add_argument("--exec-profile", default="", help="Execute a base64-encoded command on the given profile.")
    parser.add_argument("--b64", default="", help="Base64 UTF-8 shell command for --exec-profile.")
    parser.add_argument("--session-id", default="", help="Persistent session ID to reuse or create.")
    parser.add_argument("--conv-id", default="", help="Caller conversation ID for headless safety checks.")
    parser.add_argument("--prechecked", action="store_true", help="Caller already passed interactive Safety Gate.")
    parser.add_argument("--precheck-sig", default="", help="HMAC signature authenticating --prechecked.")
    parser.add_argument("--workdir", default="", help="Optional working directory override.")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S, help="Timeout in seconds.")
    parser.add_argument("--state-file", default="", help="Optional state file path override.")
    raw_argv = sys.argv[1:]
    dup_flag = _has_duplicate_cli_flags(
        raw_argv,
        {"--b64", "--exec-profile", "--session-id", "--precheck-sig", "--conv-id", "--workdir", "--state-file", "--timeout"},
    )
    if dup_flag:
        sys.stderr.write(f"Duplicate CLI flag is not allowed: {dup_flag}\n")
        return 2
    args = parser.parse_args(raw_argv)

    if args.exec_profile:
        if not args.b64:
            sys.stderr.write("--b64 is required with --exec-profile\n")
            return 2
        try:
            decoded_cmd = base64.b64decode(args.b64.encode("ascii"), validate=True).decode("utf-8")
            canonical_state = os.path.realpath(get_backends_path(args.state_file or None))
            verified_precheck = bool(
                args.prechecked
                and args.precheck_sig
                and _fs_utils.precheck_hmac_verify(
                    args.exec_profile,
                    args.session_id,
                    args.b64,
                    args.precheck_sig,
                    conv_id=args.conv_id,
                    workdir=args.workdir,
                    state_file=canonical_state,
                    timeout_s=args.timeout,
                    max_age_s=300.0,
                    consume_nonce=True,
                )
            )
            res = manage_exec_backend(
                "run",
                profile=args.exec_profile,
                command=decoded_cmd,
                session_id=args.session_id,
                workdir=args.workdir,
                timeout_s=args.timeout,
                allow_unsafe=verified_precheck,
                state_path=args.state_file or None,
                conv_id=args.conv_id,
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
