#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [[ $# -lt 1 ]]; then
  echo "Usage: $(basename "$0") <X.Y.Z> [--dry-run]" >&2
  exit 1
fi

NEW_VER="$1"
DRY_RUN=0
if [[ "${2:-}" == "--dry-run" ]]; then
  DRY_RUN=1
fi

if ! [[ "${NEW_VER}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "Error: version must follow SemVer X.Y.Z (got '${NEW_VER}')" >&2
  exit 1
fi

TAG="v${NEW_VER}"
cd "${REPO_DIR}"

if git rev-parse "${TAG}" >/dev/null 2>&1; then
  echo "Error: tag ${TAG} already exists." >&2
  exit 1
fi

echo "Preparing release ${TAG} (dry_run=${DRY_RUN})..."

if [[ "${DRY_RUN}" -eq 1 ]]; then
  echo "[DRY-RUN] Update VERSION, pyproject.toml, src/*.py, packaging/arch/PKGBUILD, packaging/rpm/*.spec, flake.nix -> ${NEW_VER}"
  echo "[DRY-RUN] Regenerate packaging/arch/.SRCINFO (if makepkg is installed)"
  echo "[DRY-RUN] Run make test"
  echo "[DRY-RUN] git commit -m 'Release ${TAG}' && git tag -a ${TAG} -m 'Release ${TAG}' && git push origin main --follow-tags"
  exit 0
fi

printf '%s\n' "${NEW_VER}" > VERSION
sed -i -E "s/^version = \"[0-9]+\.[0-9]+\.[0-9]+\"/version = \"${NEW_VER}\"/" pyproject.toml
sed -i -E "s/^__version__ = \"[0-9]+\.[0-9]+\.[0-9]+\"/__version__ = \"${NEW_VER}\"/" src/gpu_monitor.py src/gpu_throttle_daemon.py
sed -i -E "s/^pkgver=[0-9]+\.[0-9]+\.[0-9]+/pkgver=${NEW_VER}/" packaging/arch/PKGBUILD
sed -i -E "s/^Version:[[:space:]]+[0-9]+\.[0-9]+\.[0-9]+/Version:        ${NEW_VER}/" packaging/rpm/mx230-linux-throttle.spec
sed -i -E "s/version = \"[0-9]+\.[0-9]+\.[0-9]+\";/version = \"${NEW_VER}\";/" flake.nix

if command -v makepkg >/dev/null 2>&1; then
  (cd packaging/arch && makepkg --printsrcinfo > .SRCINFO)
fi

make test

git add VERSION pyproject.toml src/gpu_monitor.py src/gpu_throttle_daemon.py \
        packaging/arch/PKGBUILD packaging/arch/.SRCINFO \
        packaging/rpm/mx230-linux-throttle.spec flake.nix CHANGELOG.md
git commit -m "Release ${TAG}"
git tag -a "${TAG}" -m "Release ${TAG}"
git push origin main --follow-tags
echo "Released and pushed ${TAG}."
