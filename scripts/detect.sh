#!/usr/bin/env bash
set -euo pipefail

OUTPUT_MODE="human"
if [[ "${1:-}" == "--env" ]]; then
  OUTPUT_MODE="env"
elif [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  cat <<EOF
Usage: $(basename "$0") [--env]

Detects Linux distribution family, package manager, init system, NVIDIA GPU,
and existing mx230-linux-throttle installation status.

Options:
  --env   Output shell-safe KEY=VALUE pairs suitable for 'eval'
EOF
  exit 0
fi

# 1. Distribution detection from /etc/os-release
DISTRO_ID="unknown"
DISTRO_ID_LIKE=""
DISTRO_NAME="Linux"
if [[ -r /etc/os-release ]]; then
  # shellcheck disable=SC1091
  DISTRO_ID="$(. /etc/os-release && printf '%s' "${ID:-unknown}")"
  # shellcheck disable=SC1091
  DISTRO_ID_LIKE="$(. /etc/os-release && printf '%s' "${ID_LIKE:-}")"
  # shellcheck disable=SC1091
  DISTRO_NAME="$(. /etc/os-release && printf '%s' "${PRETTY_NAME:-${NAME:-Linux}}")"
fi

DISTRO_FAMILY="generic"
COMBINED_ID=" ${DISTRO_ID} ${DISTRO_ID_LIKE} "
case "${COMBINED_ID}" in
  *" arch "*|*" manjaro "*|*" endeavouros "*|*" cachyos "*|*" garuda "*)
    DISTRO_FAMILY="arch"
    ;;
  *" debian "*|*" ubuntu "*|*" pop "*|*" linuxmint "*|*" kali "*|*" raspbian "*)
    DISTRO_FAMILY="debian"
    ;;
  *" fedora "*|*" rhel "*|*" centos "*|*" rocky "*|*" alma "*|*" almalinux "*)
    DISTRO_FAMILY="fedora"
    ;;
  *" opensuse "*|*" suse "*|*" sles "*)
    DISTRO_FAMILY="opensuse"
    ;;
  *" alpine "*)
    DISTRO_FAMILY="alpine"
    ;;
  *" gentoo "*)
    DISTRO_FAMILY="gentoo"
    ;;
  *" nixos "*)
    DISTRO_FAMILY="nixos"
    ;;
esac

# 2. Package manager detection
PKG_MGR="none"
for mgr in pacman apt dnf zypper apk emerge nix; do
  if command -v "${mgr}" >/dev/null 2>&1; then
    PKG_MGR="${mgr}"
    break
  fi
done

# 3. Init system detection
INIT_SYS="none"
if [[ -d /run/systemd/system ]] && command -v systemctl >/dev/null 2>&1; then
  INIT_SYS="systemd"
elif [[ -f /sbin/openrc-run ]] || command -v rc-service >/dev/null 2>&1; then
  INIT_SYS="openrc"
elif command -v systemctl >/dev/null 2>&1; then
  INIT_SYS="systemd"
fi

# 4. NVIDIA GPU detection
GPU_NAME="none"
if command -v nvidia-smi >/dev/null 2>&1; then
  raw_gpu="$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -n 1 | sed 's/^[[:space:]]*//;s/[[:space:]]*$//' || true)"
  if [[ -n "${raw_gpu}" ]]; then
    GPU_NAME="${raw_gpu}"
  else
    GPU_NAME="nvidia-smi-error"
  fi
fi

# 5. Current installation status
PKGNAME="mx230-linux-throttle"
INSTALL_LIST=()
if command -v pacman >/dev/null 2>&1 && pacman -Q "${PKGNAME}" >/dev/null 2>&1; then
  INSTALL_LIST+=("pacman")
fi
if command -v dpkg >/dev/null 2>&1 && dpkg -s "${PKGNAME}" >/dev/null 2>&1; then
  INSTALL_LIST+=("deb")
fi
if command -v rpm >/dev/null 2>&1 && rpm -q "${PKGNAME}" >/dev/null 2>&1; then
  INSTALL_LIST+=("rpm")
fi
if command -v python3 >/dev/null 2>&1 && python3 -m pip show "${PKGNAME}" >/dev/null 2>&1; then
  INSTALL_LIST+=("pip")
fi
if [[ -f /etc/systemd/system/gpu-throttle.service || -f /etc/init.d/gpu-throttle || -f /usr/local/bin/gpu-throttle-daemon ]]; then
  INSTALL_LIST+=("system-manual")
fi
if [[ -f "${HOME}/.config/systemd/user/gpu-throttle-user.service" || -f "${HOME}/.local/bin/gpu-throttle-daemon" ]]; then
  INSTALL_LIST+=("user-manual")
fi

if [[ ${#INSTALL_LIST[@]} -eq 0 ]]; then
  INSTALL_STATUS="none"
else
  INSTALL_STATUS="$(IFS=,; echo "${INSTALL_LIST[*]}")"
fi

# 6. Recommended installation mode
if [[ "${INIT_SYS}" == "openrc" ]]; then
  RECOMMENDED_MODE="openrc"
elif [[ "${EUID}" -eq 0 ]]; then
  RECOMMENDED_MODE="system"
else
  RECOMMENDED_MODE="user"
fi

if [[ "${OUTPUT_MODE}" == "env" ]]; then
  printf 'DISTRO_FAMILY=%q\n' "${DISTRO_FAMILY}"
  printf 'DISTRO_NAME=%q\n' "${DISTRO_NAME}"
  printf 'PKG_MGR=%q\n' "${PKG_MGR}"
  printf 'INIT_SYS=%q\n' "${INIT_SYS}"
  printf 'GPU_NAME=%q\n' "${GPU_NAME}"
  printf 'INSTALL_STATUS=%q\n' "${INSTALL_STATUS}"
  printf 'RECOMMENDED_MODE=%q\n' "${RECOMMENDED_MODE}"
else
  echo "=== Environment Detection ==="
  echo "  Distro:       ${DISTRO_NAME} (${DISTRO_FAMILY})"
  echo "  Package Mgr:  ${PKG_MGR}"
  echo "  Init System:  ${INIT_SYS}"
  echo "  GPU:          ${GPU_NAME}"
  echo "  Installed:    ${INSTALL_STATUS}"
  echo "  Recommended:  ${RECOMMENDED_MODE}"
fi
