# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.3.0] - 2026-12-21

### Added
- **Backend & `nvidia-smi` diagnostics (`--doctor`)**:
  - `classify_nvidia_smi_error()` detects missing binary, `Driver/library version mismatch`, NVML initialization failure, missing/powered-off GPU, timeout, and malformed CSV output with actionable distro-aware fix hints.
  - `validate_config()` checks temperature hysteresis ordering, clock cap ordering, and poll interval bounds.
  - `run_diagnostics()` inspects Python runtime, `curses`, config sanity, NVIDIA PCI device (`0x10de`), kernel driver (`nvidia` vs `nouveau`), `nvidia-smi`, telemetry schema, supported clocks, clock-clamp privileges, CPU thermal sensor, and active/duplicate systemd services.
  - Added `--doctor` and `--json` flags to both standalone binaries (`gpu-throttle-daemon` and `gpu-throttle-monitor`), helper script `scripts/doctor.sh`, and `make doctor`.
  - Added **`[d]` Diagnostics** full-screen overlay inside the `curses` TUI (with `[r]` to re-run and `[d]`/`[Esc]` to return) and automatic error guidance when telemetry fails.
- Added unit test suite `tests/test_diagnostics.py`.

## [0.2.0] - 2026-12-21

### Added
- **Cross-distro packaging suite**:
  - Standard `Makefile` (`install`, `uninstall`, `test`, `check`, `deb`, `arch`, `clean`) with `PREFIX`, `BINDIR`, `SYSCONFDIR`, `UNITDIR`, and `DESTDIR` support.
  - **Arch Linux / AUR**: `packaging/arch/PKGBUILD`, `packaging/arch/.SRCINFO`, and `packaging/arch/mx230-linux-throttle.install`.
  - **Debian / Ubuntu / Pop!_OS / Mint**: `packaging/deb/build_deb.sh` building `mx230-linux-throttle_<ver>_all.deb` with `DEBIAN/{control,conffiles,postinst,prerm}`.
  - **Fedora / RHEL / Rocky / Alma / openSUSE**: `packaging/rpm/mx230-linux-throttle.spec`.
  - **OpenRC** (Gentoo, Alpine, Artix, Devuan): `packaging/openrc/gpu-throttle`.
  - **Nix / NixOS**: `flake.nix` with `packages.<sys>.default` and `nixosModules.default`.
  - **GitHub Actions CI**: `.github/workflows/ci.yml` running tests and building `.deb` artifacts on every push/PR/tag.
- Updated `scripts/release.sh` to keep `VERSION`, `pyproject.toml`, `src/*.py`, `PKGBUILD`, `.SRCINFO`, `.spec`, and `flake.nix` in sync.

### Changed
- Made `systemd/gpu-throttle.service` portable across `/usr/bin` and `/usr/local/bin` via `ConditionPathExists=|...` and `/usr/bin/env nvidia-smi`.

## [0.1.0] - 2026-12-21

### Added
- **Thermal throttling daemon (`src/gpu_throttle_daemon.py`)**:
  - Auto-discovers supported graphics & memory clocks for NVIDIA GeForce MX230 via `nvidia-smi`.
  - 4-stage hysteresis controller: `NORMAL` (`<= 77°C`), `THROTTLING` (`80–89°C` linear clock ramp `1500 → 600 MHz`), `HARD_THROTTLE` (`90–93°C` GR/MEM clamp + duty cycling), `CRITICAL` (`>= 94°C` until `<= 86°C`).
  - Automatic unprivileged/unsupported fallback to progressive `SIGSTOP`/`SIGCONT` duty cycling.
  - Protected display/compositor process allowlist (`Xorg`, `Xwayland`, `gnome-shell`, `kwin_*`, `plasmashell`, `sway`, `hyprland`, etc.).
  - Fail-safe cleanup (`SIGTERM`/`SIGINT`/`atexit` + systemd `ExecStopPost`).
  - Atomic JSON state file and rolling CSV temperature history.
- **Standalone `curses` TUI monitor (`src/gpu_monitor.py`)**:
  - Full-screen alternate-buffer UI with zero scrollback spam, aligned bars, rolling sparkline (pre-seeded from `history.csv`), live HW/SW flags, active processes table, and instant hotkeys (`q`, `p`, `+/-`, `r`).
  - Script-friendly `--once`, `--json`, `--plain`, and `--version` flags.
- **Systemd services & installer scripts**:
  - `systemd/gpu-throttle.service` (system, hardware clock locking) and `systemd/gpu-throttle-user.service` (user fallback).
  - `scripts/install.sh`, `scripts/uninstall.sh`, `scripts/status.sh`, `scripts/check_deps.sh`, and `scripts/release.sh`.
- **Packaging & versioning**:
  - `VERSION`, `pyproject.toml` (zero third-party pip dependencies), `LICENSE` (MIT), and unit test suite (`tests/test_controller.py`).

### Fixed
- Inlined telemetry helpers in `src/gpu_monitor.py` so installed binaries no longer hit `ModuleNotFoundError`.
- Fixed right-border text clipping in narrow (`53×37`) and wide (`126×37`) terminals and aligned thermal/clock progress bars.
- Increased default TUI sparkline history window from `80` to `300` samples so wide terminals fill cleanly.
