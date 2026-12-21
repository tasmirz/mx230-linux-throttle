# mx230-linux-throttle

[![Version](https://img.shields.io/badge/version-0.6.0-blue.svg)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python >= 3.9](https://img.shields.io/badge/python-%3E%3D3.9-brightgreen.svg)](pyproject.toml)
[![Zero pip deps](https://img.shields.io/badge/dependencies-zero%20pip%20deps-orange.svg)](#requirements--dependencies)

Pure Python 3 standard-library thermal throttling daemon, cross-distro packages (`PKGBUILD`, `.deb`, `.rpm`, OpenRC, NixOS), installer scripts, and flicker-free `curses` TUI monitor tuned for **NVIDIA GeForce MX230** on Linux.

## Quick Start (`make`)

Running `make` opens an interactive setup & control hub that auto-detects your distro, package manager, init system, NVIDIA GPU, and current installation status:

```bash
git clone https://github.com/tasmirz/mx230-linux-throttle.git
cd mx230-linux-throttle
make
```

Direct `make` targets (also work non-interactively):

```bash
make detect            # Show detected distro, pkg manager, init system, GPU
make install-auto      # Auto-detect init/privilege mode and install
make install-system    # System/multi-user install (root; clock clamping)
make install-user      # User/single-user install (no root; UID-scoped fallback)
make build             # Auto-build native packages (.deb / .pkg.tar.zst / .rpm)
make doctor            # Run backend & nvidia-smi diagnostics
make monitor           # Launch live curses TUI monitor
make status            # Show service status, logs, and telemetry snapshot
make uninstall         # Universal uninstall (auto-detects packaged & manual)
make uninstall-purge   # Remove everything including configs, logs, and state
make test              # Run unit tests and shell syntax checks
```

## Repository Structure

```text
mx230-linux-throttle/
├── Makefile                  # Interactive hub (default) & unified build/install targets
├── VERSION                   # Single source of truth (SemVer)
├── pyproject.toml            # Python packaging metadata (zero third-party deps)
├── flake.nix                 # Nix package & NixOS module
├── config/
│   └── gpu-throttle.conf     # Default thermal curve & profile configuration
├── src/
│   ├── gpu_throttle_daemon.py  # Standalone thermal throttling daemon
│   └── gpu_monitor.py          # Standalone curses TUI & diagnostic monitor
├── scripts/
│   ├── detect.sh             # Distro, package manager, init, GPU & install detector
│   ├── menu.sh               # Interactive terminal hub launched by `make`
│   ├── install.sh            # Installer (--auto, --system, --user, --openrc)
│   ├── uninstall.sh          # Universal uninstaller (packaged & manual)
│   ├── doctor.sh             # Backend & nvidia-smi diagnostic wrapper
│   ├── status.sh             # Service status, logs, and snapshot
│   ├── check_deps.sh         # Runtime dependency checker
│   └── release.sh            # Version bump, test, tag, and push helper
├── packaging/
│   ├── arch/                 # Arch PKGBUILD, .SRCINFO, .install hook
│   ├── deb/                  # Debian/Ubuntu .deb builder
│   ├── rpm/                  # Fedora/RHEL/openSUSE .spec
│   ├── systemd/              # System & user systemd unit files
│   └── openrc/               # OpenRC init script
└── tests/                    # Pure stdlib unit test suite
```

## Requirements & Dependencies

**Zero third-party Python packages** — everything uses the Python standard library.

| Dependency | Requirement | Purpose |
| :--- | :--- | :--- |
| `python3` | `>= 3.9` (with `curses`) | Daemon & TUI monitor runtime |
| `nvidia-smi` | Proprietary NVIDIA driver | Telemetry, clock locking (`-lgc`/`-lmc`), compute PID lookup |
| `systemd` / `openrc` | Optional (recommended) | Automatic startup & clock reset on stop |

Check dependencies anytime:
```bash
./scripts/check_deps.sh
```

## Thermal Curve (`config/gpu-throttle.conf`)

| Mode | Trigger | Hysteresis Release | Action |
| :--- | :--- | :--- | :--- |
| `NORMAL` | `< 80°C` | `<= 77°C` | Reset clock locks (`-rgc`, `-rmc`), resume paused PIDs |
| `THROTTLING` | `80°C – 89°C` | `<= 77°C` | Linear graphics clock ramp `1500 → 600 MHz` (snapped to supported clocks) |
| `HARD_THROTTLE` | `90°C – 93°C` | `< 90°C` | Lock GR `<= 600 MHz`, MEM `810 MHz`, duty-cycle compute PIDs (`3s` pause / `2s` run) |
| `CRITICAL` | `>= 94°C` | `<= 86°C` | Lock GR `<= 300 MHz`, MEM `810 MHz`, pause compute PIDs until cooled to `86°C` |

Display servers and compositors (`Xorg`, `Xwayland`, `gnome-shell`, `kwin_*`, `plasmashell`, `sway`, `hyprland`, `mutter`, `sddm`, `gdm`) are **never** paused.

On systems without root/clock-locking access, the daemon automatically falls back to progressive `SIGSTOP`/`SIGCONT` duty-cycling (`20%` pause at `80°C` ramping to `65%` pause at `90°C`).

## Installation (All Linux Systems)

### Arch Linux / Manjaro / EndeavourOS (`PKGBUILD`)
```bash
git clone https://github.com/tasmirz/mx230-linux-throttle.git
cd mx230-linux-throttle/packaging/arch
makepkg -si
sudo systemctl enable --now gpu-throttle.service
```
*(Or download `mx230-linux-throttle-*.pkg.tar.zst` from [Releases](https://github.com/tasmirz/mx230-linux-throttle/releases) and run `sudo pacman -U ./mx230-linux-throttle-*.pkg.tar.zst`.)*

### Debian / Ubuntu / Pop!_OS / Linux Mint (`.deb`)
```bash
# Install release .deb directly:
sudo apt install ./mx230-linux-throttle_0.6.0_all.deb
sudo systemctl enable --now gpu-throttle.service

# Or build locally:
make deb
```

### Fedora / RHEL / Rocky / Alma / openSUSE (`.spec`)
```bash
rpmbuild -ta mx230-linux-throttle-0.6.0.tar.gz   # or build with packaging/rpm/mx230-linux-throttle.spec
sudo dnf install ~/rpmbuild/RPMS/noarch/mx230-linux-throttle-*.rpm
sudo systemctl enable --now gpu-throttle.service
```

### OpenRC (Gentoo / Alpine / Artix / Devuan)
```bash
sudo ./scripts/install.sh --openrc
# Or manually:
sudo make install
sudo install -m 0755 packaging/openrc/gpu-throttle /etc/init.d/gpu-throttle
sudo rc-update add gpu-throttle default
sudo rc-service gpu-throttle start
```

### Nix / NixOS (`flake.nix`)
```nix
# In your flake.nix inputs:
mx230-throttle.url = "github:tasmirz/mx230-linux-throttle";

# In your NixOS configuration modules:
mx230-throttle.nixosModules.default
{ services.mx230Throttle.enable = true; }
```

### Generic Linux (Installer Script / `make` / `pip`)
```bash
# Multi-user system mode (root, hardware clock clamping, world-readable state.json)
sudo ./scripts/install.sh --system      # alias: --multi-user

# Single-user mode (no root, UID-scoped SIGSTOP/SIGCONT fallback)
./scripts/install.sh --user             # alias: --single-user

# Standard Makefile (supports PREFIX, DESTDIR, SYSCONFDIR, UNITDIR)
sudo make install

# Python package
pip install .
```

## Monitoring & Status

```bash
# Live full-screen curses TUI (zero scrollback spam)
gpu-throttle-monitor

# Plain ANSI snapshot, JSON, or version
gpu-throttle-monitor --once
gpu-throttle-monitor --once --json
gpu-throttle-monitor --version

# Run full backend / nvidia-smi / driver diagnostics
gpu-throttle-daemon --doctor
gpu-throttle-monitor --doctor --json
./scripts/doctor.sh   # or: make doctor

# Service status + recent logs + live snapshot
./scripts/status.sh
```

### TUI Hotkeys
- `q` / `Esc`: Quit (or close overlay)
- `p` / `Space`: Pause / resume polling
- `c`: Toggle **optional CPU thermal throttling** live (off by default)
- `f`: Open **Thermal Profiles** menu (`Up/Down`, `Enter` activate, `n` create custom profile)
- `d`: Toggle **Backend & System Diagnostics** view (includes load–temp paste curve)
- `+` / `-`: Adjust refresh interval (`0.5s – 5.0s`)
- `r`: Force immediate refresh / re-run diagnostics

### Profiles (CLI & Config)
Built-in profiles: `balanced`, `silent`, `performance`, `training`.
```bash
gpu-throttle-daemon --list-profiles
gpu-throttle-daemon --config config/gpu-throttle.conf --profile silent --dry-run --once
```
Add custom `[profile:my_profile]` sections in `/etc/gpu-throttle/gpu-throttle.conf` or `~/.config/gpu-throttle/profiles.conf`, or press **`f` → `n`** inside `gpu-throttle-monitor`.

### Optional CPU Thermal Throttling & `thermald` Diagnostics
CPU throttling is **disabled by default** so it never conflicts with a working `thermald` setup. If `make doctor` (or `[d]` in the TUI) warns that `thermald` is missing, inactive, or leaving a hot CPU (`>= 90°C`) unthrottled, you can opt in via any of:
- **Config** (`config/gpu-throttle.conf` / `/etc/gpu-throttle/gpu-throttle.conf`): set `enable = true` under `[cpu_throttle]`
- **CLI**: `sudo gpu-throttle-daemon --cpu-throttle` (or `--no-cpu-throttle`)
- **Live TUI**: press **`c`** inside `gpu-throttle-monitor` (writes the `cpu_throttle_enabled` control file)

It prefers `intel_pstate` (`max_perf_pct`, `no_turbo`) with a generic `cpufreq` (`scaling_max_freq`, `boost`) fallback plus an optional Intel RAPL PL1 cap (`hard_rapl_watts`), and automatically restores the original sysfs values when the CPU cools down, when toggled off, or when the daemon exits.

## Easy Universal Uninstall (Packaged & Non-Packaged)

```bash
./scripts/uninstall.sh --auto --dry-run   # preview what will be removed
./scripts/uninstall.sh                    # auto-detect pacman/apt/rpm/pip + systemd/OpenRC/manual
./scripts/uninstall.sh --purge --yes      # remove everything including configs/logs/state
```

## Versioning & Releases

Follows [Semantic Versioning](https://semver.org/) across `VERSION`, `pyproject.toml`, `src/*.py`, `packaging/arch/PKGBUILD`, `.SRCINFO`, `packaging/rpm/mx230-linux-throttle.spec`, `flake.nix`, and `CHANGELOG.md`.

```bash
./scripts/release.sh 0.6.0 --dry-run
./scripts/release.sh 0.6.0
```

## Running Tests

```bash
make test
```
