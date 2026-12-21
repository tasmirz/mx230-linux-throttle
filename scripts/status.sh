#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

echo "=== Systemd Service Status ==="
if systemctl list-unit-files gpu-throttle.service >/dev/null 2>&1 && [[ -f /etc/systemd/system/gpu-throttle.service ]]; then
  systemctl status gpu-throttle.service --no-pager -l || true
  echo ""
  echo "=== Recent Journal Logs (system) ==="
  journalctl -u gpu-throttle.service -n 15 --no-pager || true
elif [[ -f "${HOME}/.config/systemd/user/gpu-throttle-user.service" ]]; then
  systemctl --user status gpu-throttle-user.service --no-pager -l || true
  echo ""
  echo "=== Recent Journal Logs (user) ==="
  journalctl --user -u gpu-throttle-user.service -n 15 --no-pager || true
else
  echo "No gpu-throttle systemd service installed yet."
  echo "Run 'sudo ./scripts/install.sh --system' or './scripts/install.sh --user'."
fi

echo ""
if command -v gpu-throttle-monitor >/dev/null 2>&1; then
  gpu-throttle-monitor --once
else
  python3 "${REPO_DIR}/src/gpu_monitor.py" --once
fi
