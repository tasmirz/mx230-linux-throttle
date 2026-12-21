#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

MODE=""
DRY_RUN=0

usage() {
  cat <<EOF
Usage: $(basename "$0") [--auto | --system | --user | --openrc] [--dry-run]

Modes:
  --auto                    Auto-detect init system & privilege level (recommended)
  --system / --multi-user   Install system-wide systemd service (requires root; clock clamping)
  --user   / --single-user  Install user systemd service (no root; UID-scoped SIGSTOP/SIGCONT)
  --openrc                  Install system-wide OpenRC service (requires root)
  --dry-run                 Print actions without modifying the system
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --auto) MODE="auto"; shift ;;
    --system|--multi-user) MODE="system"; shift ;;
    --user|--single-user) MODE="user"; shift ;;
    --openrc) MODE="openrc"; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage; exit 1 ;;
  esac
done

if [[ "${MODE}" == "auto" ]]; then
  eval "$("${SCRIPT_DIR}/detect.sh" --env)"
  MODE="${RECOMMENDED_MODE}"
  echo "Auto-detected mode: ${MODE} (distro=${DISTRO_FAMILY}, init=${INIT_SYS})"
elif [[ -z "${MODE}" ]]; then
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

if [[ "${DRY_RUN}" -eq 0 ]]; then
  "${SCRIPT_DIR}/check_deps.sh"
fi

if [[ "${MODE}" == "openrc" ]]; then
  if [[ "${DRY_RUN}" -eq 0 && "${EUID}" -ne 0 ]]; then
    echo "Error: --openrc installation requires root (run with sudo)." >&2
    exit 1
  fi
  echo "Installing gpu-throttle in OPENRC mode..."
  run install -d /etc/gpu-throttle /var/log/gpu-throttle
  run install -m 0755 "${REPO_DIR}/src/gpu_throttle_daemon.py" /usr/local/bin/gpu-throttle-daemon
  run install -m 0755 "${REPO_DIR}/src/gpu_monitor.py" /usr/local/bin/gpu-throttle-monitor
  if [[ "${DRY_RUN}" -eq 1 || ! -f /etc/gpu-throttle/gpu-throttle.conf ]]; then
    run install -m 0644 "${REPO_DIR}/config/gpu-throttle.conf" /etc/gpu-throttle/gpu-throttle.conf
  else
    echo "Preserving existing /etc/gpu-throttle/gpu-throttle.conf"
  fi
  run install -m 0755 "${REPO_DIR}/packaging/openrc/gpu-throttle" /etc/init.d/gpu-throttle
  run rc-update add gpu-throttle default
  run rc-service gpu-throttle start
  echo "Done! Check status with: rc-service gpu-throttle status"
  echo "Live monitor: gpu-throttle-monitor"
elif [[ "${MODE}" == "system" ]]; then
  if [[ "${DRY_RUN}" -eq 0 && "${EUID}" -ne 0 ]]; then
    echo "Error: --system installation requires root (run with sudo)." >&2
    exit 1
  fi
  if [[ -f "${HOME}/.config/systemd/user/gpu-throttle-user.service" ]]; then
    echo "Note: user service exists — consider removing duplicate with: ./scripts/uninstall.sh --user --purge"
  fi
  echo "Installing gpu-throttle in SYSTEM mode..."
  run install -d /etc/gpu-throttle /var/log/gpu-throttle
  run install -m 0755 "${REPO_DIR}/src/gpu_throttle_daemon.py" /usr/local/bin/gpu-throttle-daemon
  run install -m 0755 "${REPO_DIR}/src/gpu_monitor.py" /usr/local/bin/gpu-throttle-monitor
  if [[ "${DRY_RUN}" -eq 1 || ! -f /etc/gpu-throttle/gpu-throttle.conf ]]; then
    run install -m 0644 "${REPO_DIR}/config/gpu-throttle.conf" /etc/gpu-throttle/gpu-throttle.conf
  else
    echo "Preserving existing /etc/gpu-throttle/gpu-throttle.conf"
  fi
  run install -m 0644 "${REPO_DIR}/packaging/systemd/gpu-throttle.service" /etc/systemd/system/gpu-throttle.service
  run systemctl daemon-reload
  run systemctl enable --now gpu-throttle.service
  echo "Done! Check status with: sudo systemctl status gpu-throttle.service"
  echo "Live monitor: gpu-throttle-monitor"
else
  if [[ -f /etc/systemd/system/gpu-throttle.service || -f /usr/lib/systemd/system/gpu-throttle.service ]]; then
    echo "Warning: system-wide gpu-throttle.service is already installed!"
    echo "         Running both system and user modes is not recommended."
    if [[ "${DRY_RUN}" -eq 0 ]]; then
      echo "         Use './scripts/uninstall.sh --system' first if you want single-user mode only."
    fi
  fi
  echo "Installing gpu-throttle in USER mode..."
  BIN_DIR="${HOME}/.local/bin"
  CFG_DIR="${HOME}/.config/gpu-throttle"
  STATE_DIR="${XDG_STATE_HOME:-${HOME}/.local/state}/gpu-throttle"
  UNIT_DIR="${HOME}/.config/systemd/user"

  run install -d "${BIN_DIR}" "${CFG_DIR}" "${STATE_DIR}" "${UNIT_DIR}"
  run install -m 0755 "${REPO_DIR}/src/gpu_throttle_daemon.py" "${BIN_DIR}/gpu-throttle-daemon"
  run install -m 0755 "${REPO_DIR}/src/gpu_monitor.py" "${BIN_DIR}/gpu-throttle-monitor"
  if [[ "${DRY_RUN}" -eq 1 || ! -f "${CFG_DIR}/gpu-throttle.conf" ]]; then
    run install -m 0644 "${REPO_DIR}/config/gpu-throttle.conf" "${CFG_DIR}/gpu-throttle.conf"
  else
    echo "Preserving existing ${CFG_DIR}/gpu-throttle.conf"
  fi
  run install -m 0644 "${REPO_DIR}/packaging/systemd/gpu-throttle-user.service" "${UNIT_DIR}/gpu-throttle-user.service"
  run systemctl --user daemon-reload
  run systemctl --user enable --now gpu-throttle-user.service
  echo "Done! Check status with: systemctl --user status gpu-throttle-user.service"
  echo "Live monitor: ${BIN_DIR}/gpu-throttle-monitor"
fi
