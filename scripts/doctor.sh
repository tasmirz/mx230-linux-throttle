#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

if command -v gpu-throttle-daemon >/dev/null 2>&1; then
  exec gpu-throttle-daemon --doctor "$@"
else
  exec python3 "${REPO_DIR}/src/gpu_throttle_daemon.py" --config "${REPO_DIR}/config/gpu-throttle.conf" --doctor "$@"
fi
