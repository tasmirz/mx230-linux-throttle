#!/usr/bin/env bash
set -euo pipefail

ok=1

echo "=== Dependency Check: mx230-linux-throttle ==="

# 1. Python >= 3.9
if command -v python3 >/dev/null 2>&1; then
  py_ver="$(python3 -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')"
  if python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)'; then
    echo "  [OK]   python3 ${py_ver} (>= 3.9)"
  else
    echo "  [MISS] python3 ${py_ver} is too old (need >= 3.9)"
    ok=0
  fi
else
  echo "  [MISS] python3 not found"
  echo "         Arch: sudo pacman -S python | Debian/Ubuntu: sudo apt install python3 | Fedora: sudo dnf install python3"
  ok=0
fi

# 2. curses stdlib module
if python3 -c 'import curses' >/dev/null 2>&1; then
  echo "  [OK]   python3 curses module"
else
  echo "  [MISS] python3 curses module unavailable"
  echo "         Arch: sudo pacman -S ncurses | Debian/Ubuntu: sudo apt install libncursesw6"
  ok=0
fi

# 3. nvidia-smi + GPU check
if command -v nvidia-smi >/dev/null 2>&1; then
  gpu_name="$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -n 1 || true)"
  if [[ -n "${gpu_name}" ]]; then
    echo "  [OK]   nvidia-smi (GPU: ${gpu_name})"
  else
    echo "  [WARN] nvidia-smi found, but no active NVIDIA GPU detected"
  fi
else
  echo "  [MISS] nvidia-smi not found (install proprietary NVIDIA drivers)"
  echo "         Arch: sudo pacman -S nvidia-utils | Debian/Ubuntu: sudo apt install nvidia-utils | Fedora: sudo dnf install xorg-x11-drv-nvidia"
  ok=0
fi

# 4. systemctl
if command -v systemctl >/dev/null 2>&1; then
  echo "  [OK]   systemctl"
else
  echo "  [WARN] systemctl not found (systemd service install unavailable; daemon can still run directly)"
fi

if [[ "${ok}" -ne 1 ]]; then
  echo "One or more required dependencies are missing." >&2
  exit 1
fi
echo "All required dependencies satisfied (zero third-party pip packages needed)."
