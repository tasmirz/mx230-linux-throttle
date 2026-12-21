# mx230-linux-throttle

[![Version](https://img.shields.io/badge/version-0.1.0-blue.svg)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python >= 3.9](https://img.shields.io/badge/python-%3E%3D3.9-brightgreen.svg)](pyproject.toml)
[![Zero pip deps](https://img.shields.io/badge/dependencies-zero%20pip%20deps-orange.svg)](#requirements--dependencies)

Pure Python 3 standard-library thermal throttling daemon, systemd services, installer scripts, and flicker-free `curses` TUI monitor tuned specifically for **NVIDIA GeForce MX230** on Linux.

## Requirements & Dependencies

**Zero third-party Python packages** — everything uses the Python standard library.

| Dependency | Requirement | Purpose |
| :--- | :--- | :--- |
| `python3` | `>= 3.9` (with `curses`) | Daemon & TUI monitor runtime |
| `nvidia-smi` | Proprietary NVIDIA driver | Telemetry, clock locking (`-lgc`/`-lmc`), compute PID lookup |
| `systemd` | Optional (recommended) | Automatic startup & `ExecStopPost` clock reset |

Check dependencies anytime:
```bash
./scripts/check_deps.sh
```

## Why Clock Clamping + Duty Cycling?

On the MX230 (`Driver 580.196.07`, VBIOS target `93°C`, slowdown `96°C`, shutdown `101°C`):
- Power limit control (`nvidia-smi -pl`) is **unsupported** (`5001.00 W` sentinel, `Power Draw: N/A`).
- Graphics clock locking (`nvidia-smi -lgc 0,<cap>`) works across **139–1911 MHz**.
- Memory clock locking (`nvidia-smi -lmc <cap>,<cap>`) supports **405, 810, 2505, 3004 MHz**.

## Thermal Curve (`config/gpu-throttle.conf`)

| Mode | Trigger | Hysteresis Release | Action |
| :--- | :--- | :--- | :--- |
| `NORMAL` | `< 80°C` | `<= 77°C` | Reset clock locks (`-rgc`, `-rmc`), resume paused PIDs |
| `THROTTLING` | `80°C – 89°C` | `<= 77°C` | Linear graphics clock ramp `1500 → 600 MHz` (snapped to supported clocks) |
| `HARD_THROTTLE` | `90°C – 93°C` | `< 90°C` | Lock GR `<= 600 MHz`, MEM `810 MHz`, duty-cycle compute PIDs (`3s` pause / `2s` run) |
| `CRITICAL` | `>= 94°C` | `<= 86°C` | Lock GR `<= 300 MHz`, MEM `810 MHz`, pause compute PIDs until cooled to `86°C` |

Display servers and compositors (`Xorg`, `Xwayland`, `gnome-shell`, `kwin_*`, `plasmashell`, `sway`, `hyprland`, `mutter`, `sddm`, `gdm`) are **never** paused.

If run without root (or if `nvidia-smi -lgc` fails), the daemon automatically falls back to progressive `SIGSTOP`/`SIGCONT` duty-cycling (`20%` pause at `80°C` ramping to `65%` pause at `90°C`).

## Installation

```bash
git clone https://github.com/tasmirz/mx230-linux-throttle.git
cd mx230-linux-throttle
```

### System mode (Recommended — enables hardware clock clamping)
```bash
sudo ./scripts/install.sh --system
```

### User mode (No root — progressive process duty-cycling fallback)
```bash
./scripts/install.sh --user
```

### Optional: install as Python package (`pyproject.toml`)
```bash
pip install .
```

### Preview install without making changes
```bash
./scripts/install.sh --system --dry-run
./scripts/install.sh --user --dry-run
```

## Monitoring & Status

```bash
# Live full-screen curses TUI (no scrollback spam)
gpu-throttle-monitor

# Plain ANSI snapshot, JSON, or version
gpu-throttle-monitor --once
gpu-throttle-monitor --once --json
gpu-throttle-monitor --version

# Service status + recent logs + live snapshot
./scripts/status.sh

# Dry-run test of the daemon directly
python3 src/gpu_throttle_daemon.py --config config/gpu-throttle.conf --dry-run --once
```

### TUI Hotkeys
- `q` / `Esc`: Quit
- `p` / `Space`: Pause / resume polling
- `+` / `-`: Adjust refresh interval (`0.5s – 5.0s`)
- `r`: Force immediate refresh

## Uninstall

```bash
sudo ./scripts/uninstall.sh --system         # keep config & logs
sudo ./scripts/uninstall.sh --system --purge # remove everything
./scripts/uninstall.sh --user --purge        # user mode
```

## Versioning & Releases

This repository follows [Semantic Versioning](https://semver.org/) (`VERSION`, `pyproject.toml`, `__version__` in `src/*.py`, and `CHANGELOG.md`).

```bash
# Preview or cut a new annotated release tag (updates version files, runs tests, commits, tags, pushes)
./scripts/release.sh 0.2.0 --dry-run
./scripts/release.sh 0.2.0
```

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```
