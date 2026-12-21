#!/usr/bin/env bash
set -euo pipefail

MODE="auto"
PURGE=0
DRY_RUN=0
ASSUME_YES=0

usage() {
  cat <<EOF
Usage: $(basename "$0") [--auto | --system | --user | --package] [--purge] [--yes] [--dry-run]

Universal uninstaller for both packaged (pacman/apt/rpm/pip) and non-packaged
(systemd/OpenRC/manual) installations of mx230-linux-throttle.

Options:
  --auto     Auto-detect and remove all installed modes (default)
  --system   Remove system systemd service and /usr/local/bin files
  --user     Remove user systemd service and ~/.local/bin files
  --package  Remove package-manager install (pacman/dpkg/rpm/pip)
  --purge    Also remove config, state, and log files
  --yes      Skip interactive confirmation
  --dry-run  Print actions without modifying the system
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --auto) MODE="auto"; shift ;;
    --system) MODE="system"; shift ;;
    --user) MODE="user"; shift ;;
    --package) MODE="package"; shift ;;
    --purge) PURGE=1; shift ;;
    --yes|-y) ASSUME_YES=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage; exit 1 ;;
  esac
done

PKGNAME="mx230-linux-throttle"
FOUND=()

has_pacman_pkg() { command -v pacman >/dev/null 2>&1 && pacman -Q "${PKGNAME}" >/dev/null 2>&1; }
has_deb_pkg()    { command -v dpkg >/dev/null 2>&1 && dpkg -s "${PKGNAME}" >/dev/null 2>&1; }
has_rpm_pkg()    { command -v rpm >/dev/null 2>&1 && rpm -q "${PKGNAME}" >/dev/null 2>&1; }
has_pip_pkg()    { command -v python3 >/dev/null 2>&1 && python3 -m pip show "${PKGNAME}" >/dev/null 2>&1; }

if [[ "${MODE}" == "auto" || "${MODE}" == "package" ]]; then
  has_pacman_pkg && FOUND+=("pacman package (${PKGNAME})")
  has_deb_pkg    && FOUND+=("deb package (${PKGNAME})")
  has_rpm_pkg    && FOUND+=("rpm package (${PKGNAME})")
  has_pip_pkg    && FOUND+=("pip package (${PKGNAME})")
fi
if [[ "${MODE}" == "auto" || "${MODE}" == "system" ]]; then
  [[ -f /etc/systemd/system/gpu-throttle.service ]] && FOUND+=("systemd system service (/etc/systemd/system/gpu-throttle.service)")
  [[ -f /etc/init.d/gpu-throttle ]] && FOUND+=("OpenRC service (/etc/init.d/gpu-throttle)")
  [[ -f /usr/local/bin/gpu-throttle-daemon || -f /usr/local/bin/gpu-throttle-monitor ]] && FOUND+=("manual binaries (/usr/local/bin/gpu-throttle-*)")
fi
if [[ "${MODE}" == "auto" || "${MODE}" == "user" ]]; then
  [[ -f "${HOME}/.config/systemd/user/gpu-throttle-user.service" ]] && FOUND+=("systemd user service (~/.config/systemd/user/gpu-throttle-user.service)")
  [[ -f "${HOME}/.local/bin/gpu-throttle-daemon" || -f "${HOME}/.local/bin/gpu-throttle-monitor" ]] && FOUND+=("user binaries (~/.local/bin/gpu-throttle-*)")
fi

echo "=== Universal Uninstaller: ${PKGNAME} (mode=${MODE}, purge=${PURGE}, dry_run=${DRY_RUN}) ==="
if [[ ${#FOUND[@]} -eq 0 ]]; then
  echo "No matching installation artifacts detected."
else
  echo "Detected:"
  for item in "${FOUND[@]}"; do
    echo "  - ${item}"
  done
fi

if [[ "${DRY_RUN}" -eq 0 && "${ASSUME_YES}" -eq 0 && -t 0 && ${#FOUND[@]} -gt 0 ]]; then
  read -r -p "Proceed with uninstall? [y/N] " reply
  if [[ ! "${reply}" =~ ^[Yy]$ ]]; then
    echo "Aborted."
    exit 0
  fi
fi

run() {
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[DRY-RUN] $*"
  else
    "$@"
  fi
}

maybe_sudo() {
  if [[ "${EUID}" -eq 0 ]]; then
    run "$@"
  else
    run sudo "$@"
  fi
}

# Stop services & reset GPU clocks first
if [[ "${MODE}" == "auto" || "${MODE}" == "system" || "${MODE}" == "package" ]]; then
  if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
    if [[ -f /etc/systemd/system/gpu-throttle.service || -f /usr/lib/systemd/system/gpu-throttle.service || -f /lib/systemd/system/gpu-throttle.service ]]; then
      maybe_sudo systemctl disable --now gpu-throttle.service || true
    fi
  fi
  if [[ -f /etc/init.d/gpu-throttle ]] && command -v rc-service >/dev/null 2>&1; then
    maybe_sudo rc-service gpu-throttle stop || true
    command -v rc-update >/dev/null 2>&1 && maybe_sudo rc-update del gpu-throttle default || true
  fi
fi

if [[ "${MODE}" == "auto" || "${MODE}" == "user" ]]; then
  if command -v systemctl >/dev/null 2>&1 && [[ -f "${HOME}/.config/systemd/user/gpu-throttle-user.service" ]]; then
    run systemctl --user disable --now gpu-throttle-user.service || true
  fi
fi

# Always reset GPU clocks safely
if command -v nvidia-smi >/dev/null 2>&1; then
  maybe_sudo nvidia-smi -i 0 -rgc >/dev/null 2>&1 || true
  maybe_sudo nvidia-smi -i 0 -rmc >/dev/null 2>&1 || true
fi

# Remove package-manager installs
if [[ "${MODE}" == "auto" || "${MODE}" == "package" ]]; then
  if has_pacman_pkg; then
    if [[ "${PURGE}" -eq 1 ]]; then
      maybe_sudo pacman -Rns --noconfirm "${PKGNAME}" || true
    else
      maybe_sudo pacman -R --noconfirm "${PKGNAME}" || true
    fi
  fi
  if has_deb_pkg; then
    if [[ "${PURGE}" -eq 1 ]]; then
      maybe_sudo dpkg --purge "${PKGNAME}" || true
    else
      maybe_sudo dpkg --remove "${PKGNAME}" || true
    fi
  fi
  if has_rpm_pkg; then
    maybe_sudo rpm -e "${PKGNAME}" || true
  fi
  if has_pip_pkg; then
    run python3 -m pip uninstall -y "${PKGNAME}" || true
  fi
fi

# Remove non-packaged system files
if [[ "${MODE}" == "auto" || "${MODE}" == "system" ]]; then
  [[ -f /etc/systemd/system/gpu-throttle.service ]] && maybe_sudo rm -f /etc/systemd/system/gpu-throttle.service
  [[ -f /etc/init.d/gpu-throttle ]] && maybe_sudo rm -f /etc/init.d/gpu-throttle
  [[ -f /usr/local/bin/gpu-throttle-daemon ]] && maybe_sudo rm -f /usr/local/bin/gpu-throttle-daemon
  [[ -f /usr/local/bin/gpu-throttle-monitor ]] && maybe_sudo rm -f /usr/local/bin/gpu-throttle-monitor
  command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]] && maybe_sudo systemctl daemon-reload || true
  if [[ "${PURGE}" -eq 1 ]]; then
    maybe_sudo rm -rf /etc/gpu-throttle /var/log/gpu-throttle /run/gpu-throttle
  fi
fi

# Remove non-packaged user files
if [[ "${MODE}" == "auto" || "${MODE}" == "user" ]]; then
  run rm -f "${HOME}/.config/systemd/user/gpu-throttle-user.service"
  run rm -f "${HOME}/.local/bin/gpu-throttle-daemon" "${HOME}/.local/bin/gpu-throttle-monitor"
  command -v systemctl >/dev/null 2>&1 && run systemctl --user daemon-reload || true
  if [[ "${PURGE}" -eq 1 ]]; then
    run rm -rf "${HOME}/.config/gpu-throttle" "${XDG_STATE_HOME:-${HOME}/.local/state}/gpu-throttle"
  fi
fi

echo "Uninstall complete."
