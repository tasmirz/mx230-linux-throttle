#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
VERSION="$(tr -d '[:space:]' < "${REPO_DIR}/VERSION")"
PKGNAME="mx230-linux-throttle"
STAGE="${REPO_DIR}/build/deb/${PKGNAME}_${VERSION}_all"
OUT_DIR="${REPO_DIR}/dist"
OUT_DEB="${OUT_DIR}/${PKGNAME}_${VERSION}_all.deb"

rm -rf "${STAGE}"
mkdir -p "${STAGE}/DEBIAN" "${OUT_DIR}"

make -C "${REPO_DIR}" \
  DESTDIR="${STAGE}" \
  PREFIX=/usr \
  UNITDIR=/lib/systemd/system \
  install

cat > "${STAGE}/DEBIAN/control" <<EOF
Package: ${PKGNAME}
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: all
Maintainer: tasmirz <https://github.com/tasmirz/mx230-linux-throttle>
Depends: python3 (>= 3.9)
Recommends: systemd
Suggests: nvidia-utils-550 | nvidia-utils
Homepage: https://github.com/tasmirz/mx230-linux-throttle
Description: Thermal throttling daemon and curses TUI for NVIDIA GeForce MX230
 Pure Python 3 standard-library thermal throttling daemon using NVIDIA clock
 clamping (80C ramp to 90C hard cap, 94C critical pause) with automatic
 SIGSTOP/SIGCONT duty-cycle fallback and a flicker-free curses TUI monitor.
EOF

cat > "${STAGE}/DEBIAN/conffiles" <<EOF
/etc/gpu-throttle/gpu-throttle.conf
EOF

cat > "${STAGE}/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e
if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload || true
fi
echo "Installed mx230-linux-throttle. Enable with: sudo systemctl enable --now gpu-throttle.service"
echo "Run live TUI monitor with: gpu-throttle-monitor"
exit 0
EOF

cat > "${STAGE}/DEBIAN/prerm" <<'EOF'
#!/bin/sh
set -e
if [ "$1" = "remove" ] || [ "$1" = "deconfigure" ]; then
    if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
        systemctl disable --now gpu-throttle.service 2>/dev/null || true
    fi
    if command -v nvidia-smi >/dev/null 2>&1; then
        nvidia-smi -i 0 -rgc 2>/dev/null || true
        nvidia-smi -i 0 -rmc 2>/dev/null || true
    fi
fi
exit 0
EOF

chmod 0755 "${STAGE}/DEBIAN/postinst" "${STAGE}/DEBIAN/prerm"
dpkg-deb --build --root-owner-group "${STAGE}" "${OUT_DEB}"
echo "Built ${OUT_DEB}"
