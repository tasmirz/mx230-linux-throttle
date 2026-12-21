# gpu-throttle (NVIDIA GeForce MX230)

Pure Python 3 standard-library thermal throttling daemon, systemd services, installer scripts, and live terminal monitor tuned specifically for **NVIDIA GeForce MX230** on Linux.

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

### Preview install without making changes
```bash
./scripts/install.sh --system --dry-run
./scripts/install.sh --user --dry-run
```

## Monitoring & Status

```bash
# Live full-screen curses TUI (keys: q/Esc quit, p/Space pause, +/- speed, r refresh)
gpu-throttle-monitor

# Plain ANSI snapshot or JSON
gpu-throttle-monitor --once
gpu-throttle-monitor --once --json

# Service status + recent logs + live snapshot
./scripts/status.sh

# Dry-run test of the daemon directly
python3 src/gpu_throttle_daemon.py --config config/gpu-throttle.conf --dry-run --once
```

## Uninstall

```bash
sudo ./scripts/uninstall.sh --system         # keep config & logs
sudo ./scripts/uninstall.sh --system --purge # remove everything
./scripts/uninstall.sh --user --purge        # user mode
```

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```
