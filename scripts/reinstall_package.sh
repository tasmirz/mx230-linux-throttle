#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
VERSION="$(tr -d '[:space:]' < "${REPO_DIR}/VERSION")"
PKGNAME="mx230-linux-throttle"

DRY_RUN=0
PURGE=0
ENABLE_CPU=0
ASSUME_YES=0

usage() {
  cat <<EOF
Usage: $(basename "$0") [--enable-cpu] [--purge] [--yes] [--dry-run]

Cleanly uninstalls any existing manual/user/system/packaged installation of
${PKGNAME}, builds a fresh native package for the detected distro, installs
it via the system package manager, and enables gpu-throttle.service.

Options:
  --enable-cpu  Set enable = true under [cpu_throttle] in /etc/gpu-throttle/gpu-throttle.conf
  --purge       Purge old configs/logs/state during uninstall before reinstalling
  --yes, -y     Skip interactive confirmation
  --dry-run     Print actions without modifying the system
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --enable-cpu) ENABLE_CPU=1; shift ;;
    --purge) PURGE=1; shift ;;
    --yes|-y) ASSUME_YES=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage; exit 1 ;;
  esac
done

eval "$("${SCRIPT_DIR}/detect.sh" --env)"

echo "=== Reinstall as Native Package: ${PKGNAME} v${VERSION} ==="
echo "  Distro:      ${DISTRO_NAME} (${DISTRO_FAMILY})"
echo "  Pkg Manager: ${PKG_MGR} | Init: ${INIT_SYS}"
echo "  Installed:   ${INSTALL_STATUS}"
echo "  Options:     enable_cpu=${ENABLE_CPU} purge=${PURGE} dry_run=${DRY_RUN}"
echo ""

if [[ "${DRY_RUN}" -eq 0 && "${ASSUME_YES}" -eq 0 && -t 0 ]]; then
  read -r -p "Uninstall existing install(s) and reinstall as ${DISTRO_FAMILY} package? [y/N] " reply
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

# 1. Uninstall existing manual / user / system / package installs
uninstall_args=(--auto --yes)
[[ "${PURGE}" -eq 1 ]] && uninstall_args+=(--purge)
[[ "${DRY_RUN}" -eq 1 ]] && uninstall_args+=(--dry-run)
"${SCRIPT_DIR}/uninstall.sh" "${uninstall_args[@]}"

# 2. Build & install native distro package
echo ""
echo "=== Building & Installing Native Package (${DISTRO_FAMILY}) ==="
case "${DISTRO_FAMILY}" in
  arch)
    run mkdir -p "${REPO_DIR}/dist"
    if [[ "${DRY_RUN}" -eq 1 ]]; then
      echo "[DRY-RUN] Build Arch package mx230-linux-throttle-${VERSION}-1-any.pkg.tar.zst in dist/"
      echo "[DRY-RUN] sudo pacman -U --noconfirm ${REPO_DIR}/dist/${PKGNAME}-${VERSION}-1-any.pkg.tar.zst"
    else
      tmp_dir="$(mktemp -d)"
      trap 'rm -rf "${tmp_dir}"' EXIT
      tar -C "${REPO_DIR}" -czf "${tmp_dir}/${PKGNAME}-${VERSION}.tar.gz" \
        --exclude=.git --exclude=dist --exclude=build --exclude='__pycache__' \
        --transform "s,^\.,${PKGNAME}-${VERSION}," .
      cp "${REPO_DIR}/packaging/arch/PKGBUILD" "${REPO_DIR}/packaging/arch/${PKGNAME}.install" "${tmp_dir}/"
      sed -i "s|^source=.*|source=(\"${PKGNAME}-${VERSION}.tar.gz\")|" "${tmp_dir}/PKGBUILD"
      (cd "${tmp_dir}" && makepkg -f --noconfirm)
      cp "${tmp_dir}"/*.pkg.tar.* "${REPO_DIR}/dist/"
      pkg_file="$(ls -1t "${REPO_DIR}/dist/${PKGNAME}-${VERSION}"-*.pkg.tar.* | head -n 1)"
      maybe_sudo pacman -U --noconfirm "${pkg_file}"
    fi
    ;;
  debian)
    run make -C "${REPO_DIR}" deb
    maybe_sudo apt install -y "${REPO_DIR}/dist/${PKGNAME}_${VERSION}_all.deb"
    ;;
  fedora)
    run make -C "${REPO_DIR}" rpm
    if [[ "${DRY_RUN}" -eq 1 ]]; then
      echo "[DRY-RUN] sudo dnf install -y ~/rpmbuild/RPMS/noarch/${PKGNAME}-${VERSION}-*.rpm"
    else
      rpm_file="$(ls -1t "${HOME}/rpmbuild/RPMS/noarch/${PKGNAME}-${VERSION}"-*.rpm | head -n 1)"
      maybe_sudo dnf install -y "${rpm_file}"
    fi
    ;;
  opensuse)
    run make -C "${REPO_DIR}" rpm
    if [[ "${DRY_RUN}" -eq 1 ]]; then
      echo "[DRY-RUN] sudo zypper install -y ~/rpmbuild/RPMS/noarch/${PKGNAME}-${VERSION}-*.rpm"
    else
      rpm_file="$(ls -1t "${HOME}/rpmbuild/RPMS/noarch/${PKGNAME}-${VERSION}"-*.rpm | head -n 1)"
      maybe_sudo zypper install -y "${rpm_file}"
    fi
    ;;
  *)
    echo "No native package workflow for '${DISTRO_FAMILY}'. Falling back to ./scripts/install.sh --auto."
    if [[ "${DRY_RUN}" -eq 1 ]]; then
      "${SCRIPT_DIR}/install.sh" --auto --dry-run
    else
      maybe_sudo "${SCRIPT_DIR}/install.sh" --auto
    fi
    ;;
esac

# 3. Optional: enable CPU throttling in /etc/gpu-throttle/gpu-throttle.conf
if [[ "${ENABLE_CPU}" -eq 1 ]]; then
  echo ""
  echo "=== Enabling optional [cpu_throttle] in /etc/gpu-throttle/gpu-throttle.conf ==="
  maybe_sudo python3 - <<'PY'
from pathlib import Path
import re
p = Path("/etc/gpu-throttle/gpu-throttle.conf")
if p.is_file():
    text = p.read_text(encoding="utf-8")
    if "[cpu_throttle]" in text:
        text = re.sub(
            r"(\[cpu_throttle\][^\[]*?enable\s*=\s*)(false|true|0|1)",
            r"\1true",
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )
    else:
        text += "\n[cpu_throttle]\nenable = true\n"
    p.write_text(text, encoding="utf-8")
    print("Updated", p)
else:
    print("Config not found:", p)
PY
fi

# 4. Enable & restart service
echo ""
if [[ "${INIT_SYS}" == "systemd" ]]; then
  maybe_sudo systemctl daemon-reload
  maybe_sudo systemctl enable --now gpu-throttle.service
  maybe_sudo systemctl restart gpu-throttle.service
elif [[ "${INIT_SYS}" == "openrc" ]]; then
  maybe_sudo rc-update add gpu-throttle default || true
  maybe_sudo rc-service gpu-throttle restart || maybe_sudo rc-service gpu-throttle start
fi

echo ""
echo "=== Done! ==="
echo "If your shell cached the old /usr/local/bin path, run:  hash -r"
echo "Verify version:     gpu-throttle-monitor --version"
echo "Diagnostics:        gpu-throttle-daemon --doctor"
echo "Live TUI monitor:   gpu-throttle-monitor"
