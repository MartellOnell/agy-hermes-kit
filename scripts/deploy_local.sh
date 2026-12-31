#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ -z "${HOME:-}" ]; then
  echo "HOME is not set or empty." >&2
  exit 1
fi
TARGET_DIR="${HOME}/.gemini/config/plugins/agy-hermes-kit"

if [ -L "${TARGET_DIR}" ]; then
  echo "Refusing to deploy into symlinked target directory: ${TARGET_DIR}" >&2
  exit 1
fi

mkdir -p "${TARGET_DIR}"

rsync -a --delete --safe-links --delay-updates \
  --exclude='.git' \
  --exclude='.agents' \
  --exclude='.gitignore' \
  --exclude='tests' \
  --exclude='scripts/deploy_local.sh' \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='.DS_Store' \
  --exclude='.env' \
  --exclude='.env.*' \
  --exclude='*.env' \
  --exclude='*.pem' \
  --exclude='*.key' \
  --exclude='*.p12' \
  --exclude='*.pfx' \
  --exclude='*.ppk' \
  --exclude='*.kdbx' \
  --exclude='*.jks' \
  --exclude='*.ovpn' \
  --exclude='*.tfstate' \
  --exclude='*.keychain-db' \
  --exclude='id_rsa' \
  --exclude='id_ed25519' \
  --exclude='id_ecdsa' \
  --exclude='id_dsa' \
  --exclude='id_ed25519_sk' \
  --exclude='.netrc' \
  --exclude='.git-credentials' \
  --exclude='.npmrc' \
  --exclude='.pypirc' \
  --exclude='oauth_creds.json' \
  --exclude='credentials.json' \
  --exclude='application_default_credentials.json' \
  --exclude='telegram_media' \
  --exclude='telegram_outbox' \
  --exclude='loop_control' \
  --exclude='memories' \
  --exclude='ssh_ctrl' \
  --exclude='exec_backends.json' \
  --exclude='cron_jobs.json' \
  --exclude='review_queue.json' \
  --exclude='telegram_*.json' \
  --exclude='hook_state.json' \
  --exclude='.hermes_hook_state.json' \
  --exclude='cron_daemon_heartbeat.json' \
  --exclude='skills_meta.json' \
  --exclude='.precheck_key' \
  --exclude='.precheck_nonces.json' \
  --exclude='*.db' \
  --exclude='*.db-*' \
  --exclude='*.db.*' \
  --exclude='*.sqlite*' \
  --exclude='*.corrupt.*' \
  --exclude='*.bak' \
  --exclude='*.lock' \
  --exclude='*.tmp' \
  --exclude='.tmp.*' \
  --exclude='*.log' \
  --exclude='.venv' \
  "${REPO_ROOT}/" "${TARGET_DIR}/"

echo "Deployed agy-hermes-kit from ${REPO_ROOT} to ${TARGET_DIR}"
