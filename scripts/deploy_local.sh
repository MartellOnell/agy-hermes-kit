#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET_DIR="${HOME}/.gemini/config/plugins/agy-hermes-kit"

mkdir -p "${TARGET_DIR}"

rsync -a --delete \
  --exclude='.git' \
  --exclude='.gitignore' \
  --exclude='tests' \
  --exclude='scripts/deploy_local.sh' \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='.DS_Store' \
  "${REPO_ROOT}/" "${TARGET_DIR}/"

echo "Deployed agy-hermes-kit from ${REPO_ROOT} to ${TARGET_DIR}"
