---
name: hermes-backends
description: >-
  Run commands and transfer files across Hermes-style 6 execution backends via
  the `exec_backend` MCP tool: local, hardened docker, ssh (ControlMaster),
  modal (serverless GPU/CPU), daytona (cloud sandbox REST/SDK), and singularity
  (Apptainer/Singularity HPC). Use when isolating builds/tests, running jobs on
  a remote VPS/HPC cluster, or provisioning cloud sandboxes.
---

# Hermes Execution Backends (`exec_backend`)

`exec_backend` (from `agy-hermes-kit-memory`) mirrors Hermes Agent's 6 pluggable terminal execution environments in pure Python 3 stdlib, storing profiles in `~/.gemini/config/plugin-data/agy-hermes-kit/exec_backends.json`.

## Supported Backends

1. **`local`** — Built-in host shell (`/bin/sh`), always available.
2. **`docker`** — Persistent or ephemeral containers with Hermes hardening enabled by default (`--cap-drop=ALL`, `--security-opt=no-new-privileges`, `--pids-limit=256`, `--memory=1g`, `--cpus=2`).
3. **`ssh`** — Remote VPS/server execution using SSH `ControlMaster` multiplexing and `scp` transfers (`BatchMode=yes`).
4. **`modal`** — Serverless GPU/CPU cloud sandboxes via optional `modal` Python SDK (`pip install modal && modal setup`), supporting `idle_timeout` hibernation.
5. **`daytona`** — Cloud dev sandboxes via pure-stdlib REST/Toolbox API (default when `DAYTONA_API_KEY` is set) or optional `daytona` SDK (`mode: "auto" | "rest" | "sdk"`).
6. **`singularity`** — Apptainer/Singularity HPC containers (`--containall`, `--cleanenv`, optional `--nv` for GPU, `-B` bind mounts).

## Quick-Start Examples

### 1. Check availability on this machine
```json
{ "action": "status" }
```

### 2. Configure a hardened Docker sandbox profile
```json
{
  "action": "configure",
  "profile": "docker-py",
  "backend": "docker",
  "config": {
    "image": "python:3.12-slim",
    "workdir": "/workspace",
    "hardened": true,
    "pids_limit": 256,
    "memory": "1g",
    "cpus": "2",
    "persistent": true
  }
}
```

### 3. Configure an SSH server profile (key path only, never key material)
```json
{
  "action": "configure",
  "profile": "vps",
  "backend": "ssh",
  "config": {
    "host": "example.com",
    "user": "deploy",
    "port": 22,
    "identity_file": "~/.ssh/id_ed25519",
    "workdir": "/srv/app"
  }
}
```

### 4. Configure Modal / Daytona / Singularity
- **Modal**: `config: { "app_name": "agy-hermes-kit", "image": "python:3.12-slim", "gpu": "T4", "idle_timeout": 180 }`
- **Daytona**: export `DAYTONA_API_KEY` in env, then `config: { "api_key_env": "DAYTONA_API_KEY", "mode": "auto", "auto_stop_interval": 15 }`
- **Singularity**: `config: { "image": "/opt/images/train.sif", "gpu": true, "containall": true, "cleanenv": true }`

### 5. Lifecycle, Stateful `cwd`, & Background Processes
1. `exec_backend(action="start", profile="docker-py", session_id="build-1")`
2. `exec_backend(action="upload", session_id="build-1", local_path="./script.py", remote_path="/workspace/script.py")`
3. `exec_backend(action="run", session_id="build-1", command="cd /workspace && python3 script.py")` — `cwd` is persisted across subsequent `run` calls on the same `session_id`.
4. Background jobs: `start_bg` → `list_bg` / `poll_bg(job_id=..., tail_lines=80)` → `kill_bg(job_id=..., force=false)`.
5. `exec_backend(action="download", session_id="build-1", remote_path="/workspace/out.json", local_path="./out.json")`
6. `exec_backend(action="stop", session_id="build-1")` (or `all_sessions: true`, or `cleanup_idle(idle_ttl_s=1800)`).

## Security Rules

- Never store raw API keys, tokens, or PEM private keys in `config` — the store blocks secrets automatically. Use `api_key_env` (env var name) or `identity_file` (path).
- `run` and `start_bg` enforce the unified Smart Safety Gate (`scripts/safety_gate.py`) on headless runs and all non-local/remote backends (`docker`, `ssh`, `modal`, `daytona`, `singularity`): `deny` rules always block; `force_ask` rules require `allow_unsafe: true` (or `HERMES_EXEC_ALLOW_UNSAFE=1`). Local interactive `profile="local"` reads AG/AGY's active preset and `command(...)` rules (`~/.gemini/config/config.json`, matching `~/.gemini/config/projects/*.json`, or `~/.gemini/antigravity-cli/settings.json`); set `HERMES_LOCAL_SAFETY_GATE=1` to force the legacy Hermes gate locally.
- Uploading files from `.ssh`, `.aws`, `.gnupg`, `.kube`, `.env*`, `config.json`, or `*.pem`/`*.key` is blocked by default.
- Outputs are automatically secret-redacted and truncated to 32,768 chars.
- Users can also inspect/switch the default profile from Telegram via `/backend [status|list|use <profile>|autoroute on|off]`.
- To route every `run_command` transparently through a non-local backend (Hermes-style `terminal.backend`), call `exec_backend(action="set_auto_route", profile="<name>", enabled=true)` (or set `HERMES_AUTO_ROUTE_BACKEND=1`). `PreToolUse` rewrites `CommandLine` via `exec_backends.py --exec-profile <profile> --session-id ar-<profile>-<hash> --prechecked --b64 ...` so each conversation reuses one persistent sandbox.
