# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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
