#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
VERSION="$(tr -d '[:space:]' < "${REPO_DIR}/VERSION")"
DRY_RUN="${DRY_RUN:-0}"

# Load detected environment
eval "$("${SCRIPT_DIR}/detect.sh" --env)"

run_action() {
  if [[ "${DRY_RUN}" == "1" ]]; then
    echo "[DRY-RUN] $*"
  else
    "$@"
  fi
}

install_flags=()
if [[ "${DRY_RUN}" == "1" ]]; then
  install_flags+=(--dry-run)
fi

show_banner() {
  echo ""
  echo "╔════════════════════════════════════════════════════════════╗"
  echo "║        mx230-linux-throttle v${VERSION} — Setup & Control Hub        ║"
  echo "╚════════════════════════════════════════════════════════════╝"
  echo "  Distro:      ${DISTRO_NAME} (${DISTRO_FAMILY})"
  echo "  Pkg Manager: ${PKG_MGR} | Init: ${INIT_SYS}"
  echo "  GPU:         ${GPU_NAME}"
  echo "  Installed:   ${INSTALL_STATUS}"
  if [[ "${DRY_RUN}" == "1" ]]; then
    echo "  Mode:        DRY-RUN (no system changes will be made)"
  fi
  echo ""
}

show_menu() {
  echo "Choose an action:"
  echo "  1) Auto-install (recommended: ${RECOMMENDED_MODE})"
  echo "  2) Install — System / Multi-user (root, hardware clock clamping)"
  echo "  3) Install — User / Single-user (no root, UID-scoped fallback)"
  echo "  4) Build & install native distro package (${PKG_MGR})"
  echo "  5) Uninstall (auto-detects packaged & manual installs)"
  echo "  6) Build packages (.deb / Arch .pkg.tar.zst / RPM)"
  echo "  7) Run Diagnostics (--doctor)"
  echo "  8) Launch Live TUI Monitor"
  echo "  9) Run Test Suite (make test)"
  echo "  0) Exit"
  echo ""
}

do_native_package() {
  case "${DISTRO_FAMILY}" in
    arch)
      if ! command -v makepkg >/dev/null 2>&1; then
        echo "Error: makepkg not found." >&2
        return 1
      fi
      echo "Building and installing Arch package from packaging/arch..."
      if [[ "${DRY_RUN}" == "1" ]]; then
        echo "[DRY-RUN] (cd packaging/arch && makepkg -si)"
      else
        (cd "${REPO_DIR}/packaging/arch" && makepkg -si)
      fi
      ;;
    debian)
      echo "Building and installing Debian package..."
      run_action make -C "${REPO_DIR}" deb
      if [[ "${DRY_RUN}" == "1" ]]; then
        echo "[DRY-RUN] sudo apt install ./dist/mx230-linux-throttle_${VERSION}_all.deb"
      else
        sudo apt install "${REPO_DIR}/dist/mx230-linux-throttle_${VERSION}_all.deb"
      fi
      ;;
    fedora|opensuse)
      echo "Building RPM package..."
      run_action make -C "${REPO_DIR}" rpm
      ;;
    *)
      echo "No native package workflow for '${DISTRO_FAMILY}'. Falling back to auto-install."
      run_action "${SCRIPT_DIR}/install.sh" --auto "${install_flags[@]}"
      ;;
  esac
}

do_uninstall() {
  local reply=""
  if [[ -t 0 ]]; then
    read -r -p "Also purge configuration, logs, and state files? [y/N] " reply || true
  fi
  if [[ "${reply}" =~ ^[Yy]$ ]]; then
    run_action "${SCRIPT_DIR}/uninstall.sh" --auto --purge "${install_flags[@]}"
  else
    run_action "${SCRIPT_DIR}/uninstall.sh" --auto "${install_flags[@]}"
  fi
}

do_build_packages() {
  run_action make -C "${REPO_DIR}" build
}

show_banner
show_menu

choice=""
if ! read -r -p "Selection [0-9]: " choice; then
  echo ""
  exit 0
fi

case "${choice}" in
  1)
    if [[ "${RECOMMENDED_MODE}" == "system" || "${RECOMMENDED_MODE}" == "openrc" ]]; then
      if [[ "${EUID}" -ne 0 && "${DRY_RUN}" != "1" ]]; then
        run_action sudo "${SCRIPT_DIR}/install.sh" --auto "${install_flags[@]}"
      else
        run_action "${SCRIPT_DIR}/install.sh" --auto "${install_flags[@]}"
      fi
    else
      run_action "${SCRIPT_DIR}/install.sh" --auto "${install_flags[@]}"
    fi
    ;;
  2)
    if [[ "${EUID}" -ne 0 && "${DRY_RUN}" != "1" ]]; then
      run_action sudo "${SCRIPT_DIR}/install.sh" --system "${install_flags[@]}"
    else
      run_action "${SCRIPT_DIR}/install.sh" --system "${install_flags[@]}"
    fi
    ;;
  3)
    run_action "${SCRIPT_DIR}/install.sh" --user "${install_flags[@]}"
    ;;
  4)
    do_native_package
    ;;
  5)
    do_uninstall
    ;;
  6)
    do_build_packages
    ;;
  7)
    run_action "${SCRIPT_DIR}/doctor.sh"
    ;;
  8)
    run_action make -C "${REPO_DIR}" monitor
    ;;
  9)
    run_action make -C "${REPO_DIR}" test
    ;;
  0|q|Q|"")
    echo "Exiting."
    exit 0
    ;;
  *)
    echo "Invalid selection: '${choice}'" >&2
    exit 1
    ;;
esac
