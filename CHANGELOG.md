# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.7.0] - 2026-12-21

### Added
- **htop-style click/tap column sorting in TUI**: click/tap any process table header (`PID`, `VRAM`, `CPU%`, `BOTTLENECK`, `STATE`, `PROCESS`) to sort ascending/descending (`▲`/`▼` with highlighted active column), or use `[s]` (cycle column) and `[S]`/`[i]` (reverse order).
- **GPU & GPU+CPU process list mode**: lists both active GPU compute processes and top CPU processes (scanned from `/proc` without cross-imports or pip deps). Toggle between `GPU+CPU` and `GPU` only by pressing `[m]` or clicking the process box title row.
- **One-step package reinstall script (`scripts/reinstall_package.sh` & `make reinstall-pkg`)**: uninstalls existing manual/user/system/packaged installs, builds a fresh native distro package (`.pkg.tar.zst` / `.deb` / `.rpm`), installs it via the package manager, optionally enables `[cpu_throttle]` (`--enable-cpu`), and restarts `gpu-throttle.service`.
- Added unit tests in `tests/test_tui_processes.py`.

## [0.6.0] - 2026-12-21

### Added
- **`thermald` effectiveness diagnostics (`--doctor`)**: checks whether `thermald.service` is active and compares it against live CPU package temperature, `intel_pstate` (`max_perf_pct`, `no_turbo`), and Intel RAPL PL1. Warns when `thermald` is missing/inactive or running while leaving a hot CPU (`>= 90°C`) unthrottled.
- **Optional CPU thermal throttling (disabled by default)**:
  - `[cpu_throttle]` section in `config/gpu-throttle.conf` (`enable = false`, 4-stage hysteresis curve `78/82/90/95°C`, perf caps `85/55/35%`, `disable_turbo_at_hard = true`, `hard_rapl_watts = 15`).
  - `CpuThermalController` and `CpuActuator` auto-selecting `intel_pstate` or generic `cpufreq` fallback plus optional Intel RAPL PL1 cap. Snapshots original sysfs values and restores them cleanly on `NORMAL`, disable, and daemon shutdown.
  - CLI overrides `--cpu-throttle` and `--no-cpu-throttle`.
  - Live hot-toggle via `cpu_throttle_enabled` control file and **`[c]`** hotkey in the `curses` TUI, plus CPU throttle status in the TUI, `--once`, and `state.json`.
- Added unit tests in `tests/test_cpu_throttle.py`.

## [0.5.0] - 2026-12-21

### Changed
- **Repository reorganization**: moved `systemd/` unit files into `packaging/systemd/` so all packaging and init-system definitions live together under `packaging/{arch,deb,rpm,systemd,openrc}/`.
- **Interactive `Makefile` hub**: running `make` on a TTY now opens `scripts/menu.sh` with auto-detected distro, package manager, init system, GPU, and installation status; non-interactive `make` prints `make help` and `scripts/detect.sh` cleanly.
- **Expanded `Makefile` targets**: added `help`, `detect`, `menu`, `install-auto`, `install-system`, `install-user`, `uninstall-purge`, `build` (auto-builds `.deb`/`.pkg.tar.zst`/`.rpm` for available tools), `rpm`, `monitor`, and `status`.

### Added
- `scripts/detect.sh` (human-readable and `--env` shell-safe output) detecting distro family, package manager, init system, NVIDIA GPU, existing installs, and recommended mode.
- `scripts/menu.sh` interactive setup & control hub (respects `DRY_RUN=1`).
- `--auto` and `--openrc` modes in `scripts/install.sh`.

## [0.4.0] - 2026-12-21

### Added
- **Load–temp curve & thermal paste wear detector (`analyze_thermal_paste`)**:
  - Tracks `(temp_c, gpu_util_pct, sw_thermal, hw_thermal)` buckets (`idle <=10%`, `light 10–45%`, `heavy >45%`), regression slope (`°C / +10% util`), and thermal throttle ratio.
  - Flags `CHECK_COOLING` and `PASTE_DEGRADED` warnings automatically inside the TUI, `state.json`, and `--doctor` diagnostics.
- **Per-process CPU% & bottleneck detection (`classify_bottleneck`)**:
  - Tracks `/proc/<pid>/stat` CPU% deltas and classifies each active GPU compute process as `THERMAL-BOUND`, `GPU-BOUND`, `CPU-BOUND`, `BALANCED`, or `IDLE/WAIT` (color-coded in the TUI table).
- **Custom profiles (config + live TUI `[f]` menu)**:
  - 4 built-in profiles (`balanced`, `silent`, `performance`, `training`) plus custom `[profile:<name>]` sections in `gpu-throttle.conf` or `~/.config/gpu-throttle/profiles.conf`.
  - Live profile hot-reload without restarting the daemon via `active_profile` control file and `SIGHUP`.
  - Interactive `[f]` Profiles overlay in `gpu-throttle-monitor` (`Up/Down` select, `Enter` activate, `n` create/save custom profile).
  - `--profile <name>` and `--list-profiles` CLI flags.
- **Single-user / multi-user optimization**:
  - `--user-mode` / `mode=single-user` scopes `SIGSTOP`/`SIGCONT` strictly to PIDs owned by the current UID (`0600` state file).
  - System `mode=multi-user` writes world-readable `state.json` (`0644`) so non-root users can run `gpu-throttle-monitor`.
- **Universal easy uninstaller (`scripts/uninstall.sh`)**:
  - Auto-detects and removes packaged (`pacman`, `dpkg`/`apt`, `rpm`, `pip`) and non-packaged (system/user `systemd`, OpenRC, `/usr/local/bin`, `~/.local/bin`) installs, always resetting GPU clocks.
- Added `tests/test_features_v04.py`.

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
