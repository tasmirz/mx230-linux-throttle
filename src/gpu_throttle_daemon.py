#!/usr/bin/env python3
"""Thermal throttling daemon for NVIDIA GeForce MX230 (pure Python stdlib).

Starts ramping graphics clocks down at 80 C, applies hard clock clamp +
memory clamp + compute process duty-cycling at 90 C, and pauses non-protected
GPU compute processes at >= 94 C with hysteresis. Falls back smoothly to
progressive SIGSTOP/SIGCONT duty-cycling if clock locking is unavailable
(for example when running unprivileged via the user systemd unit).
"""

from __future__ import annotations

import argparse
import atexit
import configparser
import csv
import dataclasses
import datetime as dt
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from typing import Callable, Iterable, List, Optional, Sequence, Set, Tuple

LOG = logging.getLogger("gpu-throttle")
__version__ = "0.3.0"

MODE_NORMAL = "NORMAL"
MODE_THROTTLING = "THROTTLING"
MODE_HARD = "HARD_THROTTLE"
MODE_CRITICAL = "CRITICAL"

DEFAULT_PROTECTED = (
    "Xorg",
    "Xwayland",
    "gnome-shell",
    "kwin_wayland",
    "kwin_x11",
    "plasmashell",
    "sway",
    "hyprland",
    "wayfire",
    "compiz",
    "mutter",
    "sddm",
    "gdm",
)


@dataclasses.dataclass
class Config:
    start_temp_c: float = 80.0
    hard_temp_c: float = 90.0
    critical_temp_c: float = 94.0
    release_temp_c: float = 77.0
    poll_interval_s: float = 1.0
    gpu_index: int = 0

    enable_clock_clamp: bool = True
    enable_mem_clamp: bool = True
    start_cap_mhz: int = 1500
    hard_cap_mhz: int = 600
    critical_cap_mhz: int = 300
    hard_mem_mhz: int = 810
    min_clock_change_mhz: int = 50

    enable_duty_cycle: bool = True
    duty_cycle_at_hard: bool = True
    fallback_duty_cycle_on_clock_error: bool = True
    hard_pause_s: float = 3.0
    hard_resume_s: float = 2.0
    critical_release_temp_c: float = 86.0
    protected_processes: Tuple[str, ...] = DEFAULT_PROTECTED

    state_file: Path = Path("/run/gpu-throttle/state.json")
    history_csv: Path = Path("/var/log/gpu-throttle/history.csv")
    max_history_rows: int = 10000
    log_level: str = "INFO"


@dataclasses.dataclass
class ComputeApp:
    pid: int
    name: str
    used_mem_mib: str = "N/A"


@dataclasses.dataclass
class Telemetry:
    timestamp: str
    gpu_name: str
    temp_c: int
    cpu_temp_c: Optional[int]
    pstate: str
    gr_clock_mhz: Optional[int]
    gr_max_clock_mhz: Optional[int]
    mem_clock_mhz: Optional[int]
    mem_max_clock_mhz: Optional[int]
    sw_thermal_active: bool
    hw_thermal_active: bool
    sw_power_cap_active: bool
    apps: List[ComputeApp] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class Decision:
    mode: str
    target_gr_mhz: Optional[int]
    target_mem_mhz: Optional[int]
    pause_fraction: float
    hold_pause: bool
    reason: str


def load_config(path: Optional[Path], user_mode: bool = False) -> Config:
    cfg = Config()
    if path is not None and path.is_file():
        parser = configparser.ConfigParser()
        parser.read(path, encoding="utf-8")

        if parser.has_section("thermal"):
            s = parser["thermal"]
            cfg.start_temp_c = s.getfloat("start_temp_c", cfg.start_temp_c)
            cfg.hard_temp_c = s.getfloat("hard_temp_c", cfg.hard_temp_c)
            cfg.critical_temp_c = s.getfloat("critical_temp_c", cfg.critical_temp_c)
            cfg.release_temp_c = s.getfloat("release_temp_c", cfg.release_temp_c)
            cfg.poll_interval_s = max(0.2, s.getfloat("poll_interval_s", cfg.poll_interval_s))
            cfg.gpu_index = s.getint("gpu_index", cfg.gpu_index)

        if parser.has_section("clocks"):
            s = parser["clocks"]
            cfg.enable_clock_clamp = s.getboolean("enable_clock_clamp", cfg.enable_clock_clamp)
            cfg.enable_mem_clamp = s.getboolean("enable_mem_clamp", cfg.enable_mem_clamp)
            cfg.start_cap_mhz = s.getint("start_cap_mhz", cfg.start_cap_mhz)
            cfg.hard_cap_mhz = s.getint("hard_cap_mhz", cfg.hard_cap_mhz)
            cfg.critical_cap_mhz = s.getint("critical_cap_mhz", cfg.critical_cap_mhz)
            cfg.hard_mem_mhz = s.getint("hard_mem_mhz", cfg.hard_mem_mhz)
            cfg.min_clock_change_mhz = max(0, s.getint("min_clock_change_mhz", cfg.min_clock_change_mhz))

        if parser.has_section("process_throttle"):
            s = parser["process_throttle"]
            cfg.enable_duty_cycle = s.getboolean("enable_duty_cycle", cfg.enable_duty_cycle)
            cfg.duty_cycle_at_hard = s.getboolean("duty_cycle_at_hard", cfg.duty_cycle_at_hard)
            cfg.fallback_duty_cycle_on_clock_error = s.getboolean(
                "fallback_duty_cycle_on_clock_error", cfg.fallback_duty_cycle_on_clock_error
            )
            cfg.hard_pause_s = max(0.1, s.getfloat("hard_pause_s", cfg.hard_pause_s))
            cfg.hard_resume_s = max(0.1, s.getfloat("hard_resume_s", cfg.hard_resume_s))
            cfg.critical_release_temp_c = s.getfloat("critical_release_temp_c", cfg.critical_release_temp_c)
            raw_prot = s.get("protected_processes", "")
            if raw_prot.strip():
                cfg.protected_processes = tuple(p.strip() for p in raw_prot.split(",") if p.strip())

        if parser.has_section("logging"):
            s = parser["logging"]
            if s.get("state_file", "").strip():
                cfg.state_file = Path(s.get("state_file").strip()).expanduser()
            if s.get("history_csv", "").strip():
                cfg.history_csv = Path(s.get("history_csv").strip()).expanduser()
            cfg.max_history_rows = max(100, s.getint("max_history_rows", cfg.max_history_rows))
            cfg.log_level = s.get("log_level", cfg.log_level).strip().upper()

    if user_mode:
        xdg_runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/gpu-throttle-{os.getuid()}"
        xdg_state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
        if str(cfg.state_file).startswith("/run/"):
            cfg.state_file = Path(xdg_runtime) / "gpu-throttle" / "state.json"
        if str(cfg.history_csv).startswith("/var/log/"):
            cfg.history_csv = Path(xdg_state) / "gpu-throttle" / "history.csv"

    return cfg


def snap_clock(target_mhz: int, supported_mhz: Sequence[int]) -> int:
    """Snap target_mhz to the closest supported clock frequency (preferring <= target on ties)."""
    if not supported_mhz:
        return int(target_mhz)
    uniq = sorted(set(int(x) for x in supported_mhz))
    return min(uniq, key=lambda c: (abs(c - target_mhz), c))


def _parse_int(val: str) -> Optional[int]:
    val = val.strip().split()[0] if val.strip() else ""
    if not val or val.upper() in ("N/A", "[N/A]", "NOT"):
        return None
    try:
        return int(float(val))
    except ValueError:
        return None


def _run_cmd(cmd: Sequence[str], timeout: float = 5.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


def query_supported_clocks(gpu_index: int = 0) -> Tuple[List[int], List[int]]:
    """Return sorted unique (graphics_mhz_list, memory_mhz_list) from nvidia-smi."""
    res = _run_cmd(
        ["nvidia-smi", "-i", str(gpu_index), "--query-supported-clocks=gr,mem", "--format=csv,noheader,nounits"]
    )
    if res.returncode != 0:
        LOG.warning("Failed to query supported clocks: %s", res.stderr.strip() or res.stdout.strip())
        return [], []
    gr_set: Set[int] = set()
    mem_set: Set[int] = set()
    for line in res.stdout.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 2:
            g = _parse_int(parts[0])
            m = _parse_int(parts[1])
            if g is not None:
                gr_set.add(g)
            if m is not None:
                mem_set.add(m)
    return sorted(gr_set), sorted(mem_set)


def read_cpu_package_temp() -> Optional[int]:
    temps: List[int] = []
    for ttype in Path("/sys/class/thermal").glob("thermal_zone*/type"):
        try:
            label = ttype.read_text(encoding="utf-8").strip()
            if label in ("x86_pkg_temp", "Tctl", "k10temp"):
                raw = (ttype.parent / "temp").read_text(encoding="utf-8").strip()
                temps.append(int(raw) // 1000)
        except OSError:
            continue
        except ValueError:
            continue
    return max(temps) if temps else None


def classify_nvidia_smi_error(
    returncode: Optional[int],
    stdout: str,
    stderr: str,
    binary_path: Optional[str] = None,
) -> Tuple[str, str, str]:
    """Classify an nvidia-smi failure into (code, summary, actionable_hint)."""
    if binary_path is None:
        return (
            "MISSING_BINARY",
            "nvidia-smi was not found in PATH",
            "Install NVIDIA drivers: Arch 'sudo pacman -S nvidia-utils' | "
            "Debian/Ubuntu 'sudo apt install nvidia-utils' | "
            "Fedora 'sudo dnf install xorg-x11-drv-nvidia'.",
        )
    combined = f"{stderr}\n{stdout}".strip()
    low = combined.lower()
    if returncode is None:
        return (
            "TIMEOUT",
            "nvidia-smi timed out (>5s)",
            "The GPU driver or PCI bus may be hung. Check 'dmesg | grep -i nvidia' or reboot.",
        )
    if "driver/library version mismatch" in low:
        return (
            "VERSION_MISMATCH",
            "NVIDIA driver/library version mismatch",
            "The driver was updated without rebooting. Reboot the system to reload matching kernel modules.",
        )
    if "failed to initialize nvml" in low or "nvidia-smi has failed" in low:
        return (
            "NVML_INIT_FAILED",
            "Failed to initialize NVML / communicate with NVIDIA driver",
            "Check 'lsmod | grep nvidia', verify Secure Boot module signing, or rebuild DKMS modules.",
        )
    if "no devices were found" in low or "invalid gpu index" in low or "no supported devices" in low:
        return (
            "NO_DEVICES",
            "No matching NVIDIA GPU device found",
            "GPU may be powered off (Optimus/RTD3) or gpu_index is wrong in config. Check 'lspci | grep -i nvidia'.",
        )
    if returncode == 0 and (len(stdout.strip().split(",")) < 10 or _parse_int(stdout.strip().split(",")[1]) is None):
        return (
            "BAD_OUTPUT",
            f"Unexpected nvidia-smi CSV output: {stdout.strip()[:120]!r}",
            "Your nvidia-smi binary may be an incompatible version or wrapper script. Check 'which nvidia-smi'.",
        )
    return (
        "QUERY_FAILED",
        f"nvidia-smi failed (exit {returncode}): {combined[:160] or 'no output'}",
        "Run 'gpu-throttle-daemon --doctor' (or 'nvidia-smi') to inspect driver health.",
    )


def validate_config(cfg: Config) -> List[str]:
    """Return a list of configuration errors (empty if valid)."""
    issues: List[str] = []
    if not (cfg.release_temp_c < cfg.start_temp_c < cfg.hard_temp_c < cfg.critical_temp_c):
        issues.append(
            f"Thermal thresholds must satisfy release < start < hard < critical "
            f"(got {cfg.release_temp_c}/{cfg.start_temp_c}/{cfg.hard_temp_c}/{cfg.critical_temp_c})."
        )
    if cfg.critical_release_temp_c >= cfg.critical_temp_c:
        issues.append(
            f"critical_release_temp_c ({cfg.critical_release_temp_c}) must be < critical_temp_c ({cfg.critical_temp_c})."
        )
    if not (cfg.start_cap_mhz >= cfg.hard_cap_mhz >= cfg.critical_cap_mhz > 0):
        issues.append(
            f"Clock caps must satisfy start >= hard >= critical > 0 "
            f"(got {cfg.start_cap_mhz}/{cfg.hard_cap_mhz}/{cfg.critical_cap_mhz})."
        )
    if cfg.poll_interval_s < 0.2:
        issues.append(f"poll_interval_s ({cfg.poll_interval_s}) must be >= 0.2s.")
    return issues


def _detect_nvidia_pci() -> int:
    count = 0
    for vendor in Path("/sys/bus/pci/devices").glob("*/vendor"):
        try:
            if vendor.read_text(encoding="utf-8").strip().lower() == "0x10de":
                count += 1
        except OSError:
            continue
    return count


def _detect_kernel_drivers() -> Tuple[bool, bool]:
    """Return (nvidia_loaded, nouveau_loaded) from /proc/modules."""
    try:
        mods = {
            line.split()[0]
            for line in Path("/proc/modules").read_text(encoding="utf-8").splitlines()
            if line.strip()
        }
        return ("nvidia" in mods, "nouveau" in mods)
    except OSError:
        return (False, False)


def _check_service_active(unit: str, user: bool = False) -> bool:
    if shutil.which("systemctl") is None:
        return False
    cmd = ["systemctl"] + (["--user"] if user else []) + ["is-active", "--quiet", unit]
    try:
        return subprocess.run(cmd, capture_output=True, timeout=3.0, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def run_diagnostics(
    cfg: Config,
    gpu_index: Optional[int] = None,
    cmd_runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] = _run_cmd,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    pci_count_fn: Callable[[], int] = _detect_nvidia_pci,
    drivers_fn: Callable[[], Tuple[bool, bool]] = _detect_kernel_drivers,
    geteuid_fn: Callable[[], int] = os.geteuid,
) -> List[dict]:
    """Run comprehensive backend, driver, hardware, config, and daemon diagnostics."""
    idx = cfg.gpu_index if gpu_index is None else gpu_index
    checks: List[dict] = []

    def add(name: str, status: str, detail: str, hint: str = "") -> None:
        checks.append({"name": name, "status": status, "detail": detail, "hint": hint})

    # 1. Python & curses
    py_ok = sys.version_info >= (3, 9)
    add(
        "Python runtime",
        "OK" if py_ok else "FAIL",
        f"Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "" if py_ok else "Upgrade to Python 3.9 or newer.",
    )
    try:
        import curses as _curses  # noqa: F401
        add("curses TUI module", "OK", "stdlib curses available")
    except ImportError as exc:
        add("curses TUI module", "WARN", str(exc), "Install ncurses (Arch: ncurses, Debian/Ubuntu: libncursesw6).")

    # 2. Config sanity
    cfg_issues = validate_config(cfg)
    add(
        "Configuration",
        "OK" if not cfg_issues else "FAIL",
        f"release={cfg.release_temp_c:.0f} start={cfg.start_temp_c:.0f} hard={cfg.hard_temp_c:.0f} crit={cfg.critical_temp_c:.0f} C"
        if not cfg_issues
        else "; ".join(cfg_issues),
        "" if not cfg_issues else "Fix thresholds/clock caps in gpu-throttle.conf.",
    )

    # 3. NVIDIA PCI device
    pci_n = pci_count_fn()
    add(
        "NVIDIA PCI hardware",
        "OK" if pci_n > 0 else "WARN",
        f"{pci_n} NVIDIA PCI device(s) detected (vendor 0x10de)" if pci_n > 0 else "No NVIDIA PCI device visible",
        "" if pci_n > 0 else "Check BIOS/hybrid GPU switch (Optimus/bbswitch/envycontrol/supergfxctl).",
    )

    # 4. Kernel driver
    nv_loaded, nouveau_loaded = drivers_fn()
    if nv_loaded:
        add("Kernel driver", "OK", "proprietary 'nvidia' kernel module loaded")
    elif nouveau_loaded:
        add(
            "Kernel driver",
            "FAIL",
            "'nouveau' open-source driver is loaded instead of 'nvidia'",
            "Install proprietary NVIDIA drivers and blacklist nouveau (required for nvidia-smi clock clamping).",
        )
    else:
        add(
            "Kernel driver",
            "FAIL",
            "neither 'nvidia' nor 'nouveau' kernel module is loaded",
            "Load driver ('sudo modprobe nvidia') or reinstall NVIDIA driver / DKMS package.",
        )

    # 5. nvidia-smi binary & telemetry schema
    smi_path = which_fn("nvidia-smi")
    if not smi_path:
        code, summary, hint = classify_nvidia_smi_error(127, "", "", binary_path=None)
        add("nvidia-smi binary", "FAIL", f"{code}: {summary}", hint)
        add("Telemetry query", "FAIL", "skipped (nvidia-smi missing)", hint)
        add("Supported clocks", "FAIL", "skipped (nvidia-smi missing)", hint)
    else:
        add("nvidia-smi binary", "OK", smi_path)
        query = (
            "name,temperature.gpu,pstate,"
            "clocks.current.graphics,clocks.max.graphics,"
            "clocks.current.memory,clocks.max.memory,"
            "clocks_event_reasons.sw_thermal_slowdown,"
            "clocks_event_reasons.hw_thermal_slowdown,"
            "clocks_event_reasons.sw_power_cap"
        )
        try:
            res = cmd_runner(
                [smi_path, "-i", str(idx), f"--query-gpu={query}", "--format=csv,noheader,nounits"]
            )
            parts = [p.strip() for p in res.stdout.strip().splitlines()[0].split(",")] if res.stdout.strip() else []
            temp = _parse_int(parts[1]) if len(parts) >= 2 else None
            if res.returncode != 0 or len(parts) < 10 or temp is None:
                code, summary, hint = classify_nvidia_smi_error(res.returncode, res.stdout, res.stderr, smi_path)
                add("Telemetry query", "FAIL", f"{code}: {summary}", hint)
            else:
                add(
                    "Telemetry query",
                    "OK",
                    f"{parts[0]} | {temp} C | {parts[2]} | GR {parts[3]}/{parts[4]} MHz | MEM {parts[5]}/{parts[6]} MHz",
                )
        except subprocess.TimeoutExpired:
            code, summary, hint = classify_nvidia_smi_error(None, "", "", smi_path)
            add("Telemetry query", "FAIL", f"{code}: {summary}", hint)

        # Supported clocks
        try:
            cres = cmd_runner(
                [smi_path, "-i", str(idx), "--query-supported-clocks=gr,mem", "--format=csv,noheader,nounits"]
            )
            if cres.returncode == 0 and cres.stdout.strip():
                gr_vals, mem_vals = set(), set()
                for line in cres.stdout.splitlines():
                    p = [x.strip() for x in line.split(",")]
                    if len(p) >= 2:
                        gv, mv = _parse_int(p[0]), _parse_int(p[1])
                        if gv is not None:
                            gr_vals.add(gv)
                        if mv is not None:
                            mem_vals.add(mv)
                if gr_vals:
                    add(
                        "Supported clocks",
                        "OK",
                        f"GR {len(gr_vals)} steps ({min(gr_vals)}-{max(gr_vals)} MHz), MEM {sorted(mem_vals)}",
                    )
                else:
                    add(
                        "Supported clocks",
                        "WARN",
                        "nvidia-smi returned no parseable clock table",
                        "Daemon will fall back to SIGSTOP/SIGCONT duty-cycling if -lgc fails.",
                    )
            else:
                add(
                    "Supported clocks",
                    "WARN",
                    "clock table query unavailable",
                    "Daemon will fall back to SIGSTOP/SIGCONT duty-cycling if clock locking is unsupported.",
                )
        except subprocess.TimeoutExpired:
            add("Supported clocks", "FAIL", "clock table query timed out", "Check driver health / reboot.")

    # 6. Privileges for clock locking
    euid = geteuid_fn()
    add(
        "Clock-clamp privileges",
        "OK" if euid == 0 else "WARN",
        "running as root (hardware -lgc/-lmc enabled)" if euid == 0 else f"running unprivileged (euid={euid})",
        "" if euid == 0 else "Use system service (sudo ./scripts/install.sh --system) for hardware clock clamping; user mode uses SIGSTOP/SIGCONT fallback.",
    )

    # 7. CPU thermal sensor
    cpu_t = read_cpu_package_temp()
    add(
        "CPU thermal sensor",
        "OK" if cpu_t is not None else "WARN",
        f"{cpu_t} C" if cpu_t is not None else "no x86_pkg_temp/Tctl/k10temp sensor found",
        "" if cpu_t is not None else "Optional; GPU monitoring and throttling still work normally.",
    )

    # 8. Daemon state & duplicate service check
    sys_active = _check_service_active("gpu-throttle.service", user=False)
    usr_active = _check_service_active("gpu-throttle-user.service", user=True)
    if sys_active and usr_active:
        add(
            "Systemd services",
            "WARN",
            "BOTH system and user services are active!",
            "Disable the redundant user service: ./scripts/uninstall.sh --user --purge",
        )
    elif sys_active:
        add("Systemd services", "OK", "gpu-throttle.service (system) active")
    elif usr_active:
        add("Systemd services", "OK", "gpu-throttle-user.service (user) active")
    else:
        add(
            "Systemd services",
            "WARN",
            "no gpu-throttle systemd service is currently active",
            "Enable with 'sudo systemctl enable --now gpu-throttle.service' (or run ./scripts/install.sh).",
        )

    return checks


def print_diagnostics(checks: List[dict], as_json: bool = False) -> int:
    has_fail = any(c["status"] == "FAIL" for c in checks)
    has_warn = any(c["status"] == "WARN" for c in checks)
    if as_json:
        print(
            json.dumps(
                {
                    "version": __version__,
                    "overall": "FAIL" if has_fail else ("WARN" if has_warn else "OK"),
                    "checks": checks,
                },
                indent=2,
            )
        )
    else:
        print(f"=== GPU-Throttle Diagnostics (v{__version__}) ===")
        for c in checks:
            tag = f"[{c['status']:<4}]"
            print(f"  {tag} {c['name']:<24} {c['detail']}")
            if c.get("hint"):
                print(f"         -> Hint: {c['hint']}")
        overall = "FAIL" if has_fail else ("WARN" if has_warn else "OK")
        print(f"\nOverall: {overall}")
    return 1 if has_fail else 0


def query_telemetry(gpu_index: int = 0) -> Telemetry:
    smi_path = shutil.which("nvidia-smi")
    if not smi_path:
        code, summary, hint = classify_nvidia_smi_error(127, "", "", binary_path=None)
        raise RuntimeError(f"{code}: {summary}. {hint}")
    query = (
        "name,temperature.gpu,pstate,"
        "clocks.current.graphics,clocks.max.graphics,"
        "clocks.current.memory,clocks.max.memory,"
        "clocks_event_reasons.sw_thermal_slowdown,"
        "clocks_event_reasons.hw_thermal_slowdown,"
        "clocks_event_reasons.sw_power_cap"
    )
    try:
        res = _run_cmd(
            [smi_path, "-i", str(gpu_index), f"--query-gpu={query}", "--format=csv,noheader,nounits"]
        )
    except subprocess.TimeoutExpired as exc:
        code, summary, hint = classify_nvidia_smi_error(None, "", "", smi_path)
        raise RuntimeError(f"{code}: {summary}. {hint}") from exc

    if res.returncode != 0 or not res.stdout.strip():
        code, summary, hint = classify_nvidia_smi_error(res.returncode, res.stdout, res.stderr, smi_path)
        raise RuntimeError(f"{code}: {summary}. {hint}")
    parts = [p.strip() for p in res.stdout.strip().splitlines()[0].split(",")]
    if len(parts) < 10:
        code, summary, hint = classify_nvidia_smi_error(res.returncode, res.stdout, res.stderr, smi_path)
        raise RuntimeError(f"{code}: {summary}. {hint}")

    temp = _parse_int(parts[1])
    if temp is None:
        code, summary, hint = classify_nvidia_smi_error(res.returncode, res.stdout, res.stderr, smi_path)
        raise RuntimeError(f"{code}: {summary}. {hint}")

    apps: List[ComputeApp] = []
    app_res = _run_cmd(
        [
            "nvidia-smi",
            "-i",
            str(gpu_index),
            "--query-compute-apps=pid,process_name,used_memory",
            "--format=csv,noheader,nounits",
        ]
    )
    if app_res.returncode == 0:
        for line in app_res.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            ap = [p.strip() for p in line.split(",")]
            if len(ap) >= 2:
                pid = _parse_int(ap[0])
                if pid is not None and pid > 0:
                    mem = ap[2] if len(ap) >= 3 else "N/A"
                    apps.append(ComputeApp(pid=pid, name=ap[1], used_mem_mib=mem))

    return Telemetry(
        timestamp=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        gpu_name=parts[0],
        temp_c=temp,
        cpu_temp_c=read_cpu_package_temp(),
        pstate=parts[2],
        gr_clock_mhz=_parse_int(parts[3]),
        gr_max_clock_mhz=_parse_int(parts[4]),
        mem_clock_mhz=_parse_int(parts[5]),
        mem_max_clock_mhz=_parse_int(parts[6]),
        sw_thermal_active=parts[7].lower() == "active",
        hw_thermal_active=parts[8].lower() == "active",
        sw_power_cap_active=parts[9].lower() == "active",
        apps=apps,
    )


def is_protected_process(proc_name: str, protected: Iterable[str]) -> bool:
    """Return True if process basename/path matches any protected GUI/compositor entry."""
    base = os.path.basename(proc_name).lower()
    full = proc_name.lower()
    for entry in protected:
        token = entry.strip().lower()
        if not token:
            continue
        if base == token or token in full:
            return True
    return False


class ThermalController:
    """Pure state-machine logic for thermal throttling with hysteresis."""

    def __init__(
        self,
        cfg: Config,
        supported_gr: Sequence[int] = (),
        supported_mem: Sequence[int] = (),
    ) -> None:
        self.cfg = cfg
        self.supported_gr = sorted(set(int(x) for x in supported_gr))
        self.supported_mem = sorted(set(int(x) for x in supported_mem))
        self.mode = MODE_NORMAL

    def _ramp_cap(self, temp_c: float) -> int:
        span = max(1e-6, self.cfg.hard_temp_c - self.cfg.start_temp_c)
        frac = min(1.0, max(0.0, (temp_c - self.cfg.start_temp_c) / span))
        raw_cap = self.cfg.start_cap_mhz + frac * (self.cfg.hard_cap_mhz - self.cfg.start_cap_mhz)
        return snap_clock(int(round(raw_cap)), self.supported_gr)

    def _progressive_pause_fraction(self, temp_c: float) -> float:
        span = max(1e-6, self.cfg.hard_temp_c - self.cfg.start_temp_c)
        frac = min(1.0, max(0.0, (temp_c - self.cfg.start_temp_c) / span))
        return round(0.20 + frac * (0.65 - 0.20), 3)

    def evaluate(self, temp_c: float, clock_clamp_available: bool = True) -> Decision:
        cfg = self.cfg

        # Determine next state with hysteresis.
        if temp_c >= cfg.critical_temp_c:
            self.mode = MODE_CRITICAL
        elif self.mode == MODE_CRITICAL:
            if temp_c <= cfg.release_temp_c:
                self.mode = MODE_NORMAL
            elif temp_c <= cfg.critical_release_temp_c:
                self.mode = MODE_THROTTLING if temp_c < cfg.hard_temp_c else MODE_HARD
        elif temp_c >= cfg.hard_temp_c:
            self.mode = MODE_HARD
        elif temp_c >= cfg.start_temp_c:
            self.mode = MODE_THROTTLING
        elif temp_c <= cfg.release_temp_c:
            self.mode = MODE_NORMAL
        # else: release_temp_c < temp_c < start_temp_c -> stay in current mode (hysteresis)

        if self.mode == MODE_NORMAL:
            return Decision(
                mode=MODE_NORMAL,
                target_gr_mhz=None,
                target_mem_mhz=None,
                pause_fraction=0.0,
                hold_pause=False,
                reason=f"temp {temp_c:.0f}C within safe range",
            )

        if self.mode == MODE_THROTTLING:
            cap = self._ramp_cap(temp_c) if (cfg.enable_clock_clamp and clock_clamp_available) else None
            pause_frac = 0.0
            if not clock_clamp_available and cfg.fallback_duty_cycle_on_clock_error and cfg.enable_duty_cycle:
                pause_frac = self._progressive_pause_fraction(temp_c)
            reason = (
                f"ramp {temp_c:.0f}C ({cfg.start_temp_c:.0f}-{cfg.hard_temp_c:.0f}C)"
                + (f" -> gr<={cap}MHz" if cap is not None else f" -> duty_pause={pause_frac:.0%}")
            )
            return Decision(
                mode=MODE_THROTTLING,
                target_gr_mhz=cap,
                target_mem_mhz=None,
                pause_fraction=pause_frac,
                hold_pause=False,
                reason=reason,
            )

        if self.mode == MODE_HARD:
            cap = (
                snap_clock(cfg.hard_cap_mhz, self.supported_gr)
                if (cfg.enable_clock_clamp and clock_clamp_available)
                else None
            )
            mem_cap = (
                snap_clock(cfg.hard_mem_mhz, self.supported_mem)
                if (cfg.enable_mem_clamp and clock_clamp_available)
                else None
            )
            duty = cfg.enable_duty_cycle and (
                cfg.duty_cycle_at_hard
                or (not clock_clamp_available and cfg.fallback_duty_cycle_on_clock_error)
            )
            total = cfg.hard_pause_s + cfg.hard_resume_s
            pause_frac = round(cfg.hard_pause_s / total, 3) if duty else 0.0
            return Decision(
                mode=MODE_HARD,
                target_gr_mhz=cap,
                target_mem_mhz=mem_cap,
                pause_fraction=pause_frac,
                hold_pause=False,
                reason=f"hard throttle {temp_c:.0f}C >= {cfg.hard_temp_c:.0f}C",
            )

        # MODE_CRITICAL
        cap = (
            snap_clock(cfg.critical_cap_mhz, self.supported_gr)
            if (cfg.enable_clock_clamp and clock_clamp_available)
            else None
        )
        mem_cap = (
            snap_clock(cfg.hard_mem_mhz, self.supported_mem)
            if (cfg.enable_mem_clamp and clock_clamp_available)
            else None
        )
        return Decision(
            mode=MODE_CRITICAL,
            target_gr_mhz=cap,
            target_mem_mhz=mem_cap,
            pause_fraction=1.0 if cfg.enable_duty_cycle else 0.0,
            hold_pause=cfg.enable_duty_cycle,
            reason=f"CRITICAL {temp_c:.0f}C >= {cfg.critical_temp_c:.0f}C (release <= {cfg.critical_release_temp_c:.0f}C)",
        )


class GpuThrottleDaemon:
    def __init__(
        self,
        cfg: Config,
        dry_run: bool = False,
        cmd_runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] = _run_cmd,
        signal_sender: Callable[[int, int], None] = os.kill,
    ) -> None:
        self.cfg = cfg
        self.dry_run = dry_run
        self._run = cmd_runner
        self._kill = signal_sender

        gr, mem = query_supported_clocks(cfg.gpu_index)
        self.controller = ThermalController(cfg, supported_gr=gr, supported_mem=mem)
        self.clock_clamp_available = cfg.enable_clock_clamp
        self.mem_clamp_available = cfg.enable_mem_clamp
        self._clock_err_logged = False
        self._mem_err_logged = False

        self.active_gr_cap: Optional[int] = None
        self.active_mem_cap: Optional[int] = None
        self.paused_pids: Set[int] = set()
        self._cycle_start = time.monotonic()
        self._cycle_paused = False
        self._history_count = 0
        self._running = True

        LOG.info(
            "Initialized gpu-throttle (gpu=%d, dry_run=%s, gr_clocks=%d, mem_clocks=%s, start=%.0fC, hard=%.0fC, crit=%.0fC)",
            cfg.gpu_index,
            dry_run,
            len(gr),
            mem or "N/A",
            cfg.start_temp_c,
            cfg.hard_temp_c,
            cfg.critical_temp_c,
        )

    def _apply_gr_clock(self, cap_mhz: Optional[int]) -> None:
        if not self.clock_clamp_available:
            return
        if cap_mhz is None:
            if self.active_gr_cap is not None:
                LOG.info("Resetting graphics clock lock (was <= %d MHz)", self.active_gr_cap)
                if not self.dry_run:
                    self._run(["nvidia-smi", "-i", str(self.cfg.gpu_index), "-rgc"])
                self.active_gr_cap = None
            return

        if (
            self.active_gr_cap is not None
            and abs(cap_mhz - self.active_gr_cap) < self.cfg.min_clock_change_mhz
            and self.controller.mode == MODE_THROTTLING
        ):
            return
        if self.active_gr_cap == cap_mhz:
            return

        if self.dry_run:
            LOG.info("[DRY-RUN] Would lock graphics clock: -lgc 0,%d", cap_mhz)
            self.active_gr_cap = cap_mhz
            return

        res = self._run(["nvidia-smi", "-i", str(self.cfg.gpu_index), "-lgc", f"0,{cap_mhz}"])
        if res.returncode == 0:
            LOG.info("Locked graphics clock to 0,%d MHz (%s)", cap_mhz, self.controller.mode)
            self.active_gr_cap = cap_mhz
        else:
            msg = (res.stderr or res.stdout).strip()
            if not self._clock_err_logged:
                LOG.warning(
                    "Clock locking unavailable (%s). Falling back to duty-cycle throttling.", msg
                )
                self._clock_err_logged = True
            self.clock_clamp_available = False
            self.active_gr_cap = None

    def _apply_mem_clock(self, cap_mhz: Optional[int]) -> None:
        if not self.mem_clamp_available:
            return
        if cap_mhz is None:
            if self.active_mem_cap is not None:
                LOG.info("Resetting memory clock lock (was %d MHz)", self.active_mem_cap)
                if not self.dry_run:
                    self._run(["nvidia-smi", "-i", str(self.cfg.gpu_index), "-rmc"])
                self.active_mem_cap = None
            return
        if self.active_mem_cap == cap_mhz:
            return

        if self.dry_run:
            LOG.info("[DRY-RUN] Would lock memory clock: -lmc %d,%d", cap_mhz, cap_mhz)
            self.active_mem_cap = cap_mhz
            return

        res = self._run(["nvidia-smi", "-i", str(self.cfg.gpu_index), "-lmc", f"{cap_mhz},{cap_mhz}"])
        if res.returncode == 0:
            LOG.info("Locked memory clock to %d MHz", cap_mhz)
            self.active_mem_cap = cap_mhz
        else:
            msg = (res.stderr or res.stdout).strip()
            if not self._mem_err_logged:
                LOG.warning("Memory clock locking unavailable (%s).", msg)
                self._mem_err_logged = True
            self.mem_clamp_available = False
            self.active_mem_cap = None

    def _eligible_pids(self, apps: Sequence[ComputeApp]) -> List[ComputeApp]:
        out: List[ComputeApp] = []
        my_pid = os.getpid()
        for app in apps:
            if app.pid == my_pid:
                continue
            if is_protected_process(app.name, self.cfg.protected_processes):
                continue
            out.append(app)
        return out

    def _pause_apps(self, apps: Sequence[ComputeApp]) -> None:
        for app in self._eligible_pids(apps):
            if app.pid in self.paused_pids:
                continue
            if self.dry_run:
                LOG.info("[DRY-RUN] Would SIGSTOP pid=%d (%s)", app.pid, app.name)
                self.paused_pids.add(app.pid)
                continue
            try:
                self._kill(app.pid, signal.SIGSTOP)
                self.paused_pids.add(app.pid)
                LOG.warning("Paused GPU process pid=%d (%s)", app.pid, app.name)
            except ProcessLookupError:
                continue
            except PermissionError as exc:
                LOG.warning("Cannot SIGSTOP pid=%d (%s): %s", app.pid, app.name, exc)

    def _resume_all(self) -> None:
        for pid in sorted(self.paused_pids):
            if self.dry_run:
                LOG.info("[DRY-RUN] Would SIGCONT pid=%d", pid)
                continue
            try:
                self._kill(pid, signal.SIGCONT)
                LOG.info("Resumed GPU process pid=%d", pid)
            except ProcessLookupError:
                pass
            except PermissionError as exc:
                LOG.warning("Cannot SIGCONT pid=%d: %s", pid, exc)
        self.paused_pids.clear()
        self._cycle_paused = False

    def _apply_duty_cycle(self, decision: Decision, apps: Sequence[ComputeApp]) -> None:
        if decision.hold_pause:
            self._pause_apps(apps)
            self._cycle_paused = True
            return

        if decision.pause_fraction <= 0.0:
            if self.paused_pids:
                self._resume_all()
            return

        cycle_len = self.cfg.hard_pause_s + self.cfg.hard_resume_s
        pause_len = cycle_len * min(0.95, max(0.05, decision.pause_fraction))
        elapsed = (time.monotonic() - self._cycle_start) % cycle_len
        should_pause = elapsed < pause_len

        if should_pause:
            self._pause_apps(apps)
            self._cycle_paused = True
        elif self._cycle_paused or self.paused_pids:
            self._resume_all()

    def step(self, telemetry: Telemetry) -> Decision:
        decision = self.controller.evaluate(
            telemetry.temp_c, clock_clamp_available=self.clock_clamp_available
        )
        prev_clock_avail = self.clock_clamp_available
        self._apply_gr_clock(decision.target_gr_mhz)
        self._apply_mem_clock(decision.target_mem_mhz)
        # If clock clamping just failed during this step, re-evaluate immediately for fallback duty cycle.
        if prev_clock_avail and not self.clock_clamp_available:
            decision = self.controller.evaluate(telemetry.temp_c, clock_clamp_available=False)
        self._apply_duty_cycle(decision, telemetry.apps)
        self._write_state(telemetry, decision)
        self._append_history(telemetry, decision)
        return decision

    def _write_state(self, tel: Telemetry, dec: Decision) -> None:
        payload = {
            "timestamp": tel.timestamp,
            "pid": os.getpid(),
            "dry_run": self.dry_run,
            "gpu_index": self.cfg.gpu_index,
            "gpu_name": tel.gpu_name,
            "temp_c": tel.temp_c,
            "cpu_temp_c": tel.cpu_temp_c,
            "pstate": tel.pstate,
            "gr_clock_mhz": tel.gr_clock_mhz,
            "gr_max_clock_mhz": tel.gr_max_clock_mhz,
            "mem_clock_mhz": tel.mem_clock_mhz,
            "mem_max_clock_mhz": tel.mem_max_clock_mhz,
            "sw_thermal_active": tel.sw_thermal_active,
            "hw_thermal_active": tel.hw_thermal_active,
            "sw_power_cap_active": tel.sw_power_cap_active,
            "mode": dec.mode,
            "reason": dec.reason,
            "clock_clamp_available": self.clock_clamp_available,
            "active_gr_cap_mhz": self.active_gr_cap,
            "active_mem_cap_mhz": self.active_mem_cap,
            "pause_fraction": dec.pause_fraction,
            "paused_pids": sorted(self.paused_pids),
            "apps": [dataclasses.asdict(a) for a in tel.apps],
            "thresholds": {
                "release_temp_c": self.cfg.release_temp_c,
                "start_temp_c": self.cfg.start_temp_c,
                "hard_temp_c": self.cfg.hard_temp_c,
                "critical_temp_c": self.cfg.critical_temp_c,
                "critical_release_temp_c": self.cfg.critical_release_temp_c,
            },
        }
        try:
            self.cfg.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cfg.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.replace(self.cfg.state_file)
        except OSError as exc:
            LOG.debug("Could not write state file %s: %s", self.cfg.state_file, exc)

    def _append_history(self, tel: Telemetry, dec: Decision) -> None:
        if self.dry_run:
            return
        try:
            path = self.cfg.history_csv
            path.parent.mkdir(parents=True, exist_ok=True)
            write_header = not path.exists() or path.stat().st_size == 0
            with path.open("a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if write_header:
                    w.writerow(
                        [
                            "timestamp",
                            "temp_c",
                            "cpu_temp_c",
                            "gr_clock_mhz",
                            "mem_clock_mhz",
                            "pstate",
                            "mode",
                            "active_gr_cap_mhz",
                            "active_mem_cap_mhz",
                            "pause_fraction",
                            "paused_count",
                        ]
                    )
                w.writerow(
                    [
                        tel.timestamp,
                        tel.temp_c,
                        "" if tel.cpu_temp_c is None else tel.cpu_temp_c,
                        "" if tel.gr_clock_mhz is None else tel.gr_clock_mhz,
                        "" if tel.mem_clock_mhz is None else tel.mem_clock_mhz,
                        tel.pstate,
                        dec.mode,
                        "" if self.active_gr_cap is None else self.active_gr_cap,
                        "" if self.active_mem_cap is None else self.active_mem_cap,
                        dec.pause_fraction,
                        len(self.paused_pids),
                    ]
                )
            self._history_count += 1
            if self._history_count % 250 == 0:
                self._trim_history(path)
        except OSError as exc:
            LOG.debug("Could not append history %s: %s", self.cfg.history_csv, exc)

    def _trim_history(self, path: Path) -> None:
        lines = path.read_text(encoding="utf-8").splitlines()
        limit = self.cfg.max_history_rows + 1
        if len(lines) > limit:
            kept = [lines[0]] + lines[-(limit - 1) :]
            path.write_text("\n".join(kept) + "\n", encoding="utf-8")

    def cleanup(self) -> None:
        LOG.info("Cleaning up: resuming paused processes and resetting GPU clocks...")
        self._resume_all()
        if not self.dry_run:
            if self.active_gr_cap is not None or self.clock_clamp_available:
                self._run(["nvidia-smi", "-i", str(self.cfg.gpu_index), "-rgc"])
            if self.active_mem_cap is not None or self.mem_clamp_available:
                self._run(["nvidia-smi", "-i", str(self.cfg.gpu_index), "-rmc"])
        self.active_gr_cap = None
        self.active_mem_cap = None

    def stop(self, *_args: object) -> None:
        self._running = False

    def run(self, once: bool = False) -> int:
        if not once:
            signal.signal(signal.SIGTERM, self.stop)
            signal.signal(signal.SIGINT, self.stop)
            atexit.register(self.cleanup)

        while self._running:
            try:
                tel = query_telemetry(self.cfg.gpu_index)
                dec = self.step(tel)
                if once:
                    print(
                        json.dumps(
                            {
                                "gpu": tel.gpu_name,
                                "temp_c": tel.temp_c,
                                "cpu_temp_c": tel.cpu_temp_c,
                                "pstate": tel.pstate,
                                "gr_clock_mhz": tel.gr_clock_mhz,
                                "mem_clock_mhz": tel.mem_clock_mhz,
                                "mode": dec.mode,
                                "target_gr_mhz": dec.target_gr_mhz,
                                "target_mem_mhz": dec.target_mem_mhz,
                                "pause_fraction": dec.pause_fraction,
                                "reason": dec.reason,
                                "dry_run": self.dry_run,
                                "active_apps": [dataclasses.asdict(a) for a in tel.apps],
                            },
                            indent=2,
                        )
                    )
                    if self.dry_run:
                        self.paused_pids.clear()
                    return 0
            except Exception as exc:
                LOG.error("Loop error: %s", exc)
                if once:
                    return 1
            time.sleep(self.cfg.poll_interval_s)
        return 0


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="NVIDIA MX230 thermal throttling daemon")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--config", type=Path, default=None, help="Path to gpu-throttle.conf")
    parser.add_argument("--doctor", action="store_true", help="Run backend/driver/nvidia-smi diagnostics and exit")
    parser.add_argument("--json", action="store_true", help="Emit JSON output (with --doctor)")
    parser.add_argument("--dry-run", action="store_true", help="Log actions without clamping clocks or pausing PIDs")
    parser.add_argument("--once", action="store_true", help="Run a single poll step, print JSON, and exit")
    parser.add_argument("--user-mode", action="store_true", help="Use user-writable XDG state/log paths")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    cfg = load_config(args.config, user_mode=args.user_mode)
    if args.doctor:
        return print_diagnostics(run_diagnostics(cfg), as_json=args.json)
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    daemon = GpuThrottleDaemon(cfg, dry_run=args.dry_run)
    return daemon.run(once=args.once)


if __name__ == "__main__":
    sys.exit(main())
