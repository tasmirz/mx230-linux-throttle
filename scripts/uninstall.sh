#!/usr/bin/env bash
set -euo pipefail

MODE=""
PURGE=0
DRY_RUN=0

usage() {
  cat <<EOF
Usage: $(basename "$0") [--system | --user] [--purge] [--dry-run]

Options:
  --system   Uninstall system-wide service and binaries (requires root)
  --user     Uninstall user service and binaries
  --purge    Also remove config and log files
  --dry-run  Print actions without modifying the system
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --system) MODE="system"; shift ;;
    --user) MODE="user"; shift ;;
    --purge) PURGE=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage; exit 1 ;;
  esac
done

if [[ -z "${MODE}" ]]; then
  if [[ "${EUID}" -eq 0 ]]; then
    MODE="system"
  else
    MODE="user"
  fi
fi

run() {
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[DRY-RUN] $*"
  else
    "$@"
  fi
}

if [[ "${MODE}" == "system" ]]; then
  if [[ "${DRY_RUN}" -eq 0 && "${EUID}" -ne 0 ]]; then
    echo "Error: --system uninstall requires root (run with sudo)." >&2
    exit 1
  fi
  run systemctl disable --now gpu-throttle.service || true
  run nvidia-smi -i 0 -rgc || true
  run nvidia-smi -i 0 -rmc || true
  run rm -f /etc/systemd/system/gpu-throttle.service
  run rm -f /usr/local/bin/gpu-throttle-daemon /usr/local/bin/gpu-throttle-monitor
  run systemctl daemon-reload
  if [[ "${PURGE}" -eq 1 ]]; then
    run rm -rf /etc/gpu-throttle /var/log/gpu-throttle /run/gpu-throttle
  fi
  echo "Uninstalled system gpu-throttle."
else
  run systemctl --user disable --now gpu-throttle-user.service || true
  run rm -f "${HOME}/.config/systemd/user/gpu-throttle-user.service"
  run rm -f "${HOME}/.local/bin/gpu-throttle-daemon" "${HOME}/.local/bin/gpu-throttle-monitor"
  run systemctl --user daemon-reload
  if [[ "${PURGE}" -eq 1 ]]; then
    run rm -rf "${HOME}/.config/gpu-throttle" "${XDG_STATE_HOME:-${HOME}/.local/state}/gpu-throttle"
  fi
  echo "Uninstalled user gpu-throttle."
fi
