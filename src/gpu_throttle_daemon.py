#!/usr/bin/env python3
"""Thermal throttling daemon for NVIDIA GeForce MX230 (pure Python stdlib).

Features:
- Auto-discovers supported MX230 graphics & memory clocks via nvidia-smi.
- 4-stage hysteresis controller with named built-in & custom profiles.
- Live profile hot-reload via active_profile control file and SIGHUP.
- Load-temp curve & thermal paste degradation analyzer.
- Per-process CPU% & CPU/GPU/Thermal bottleneck classification.
- Optimized multi-user (system) & single-user (XDG, UID-scoped) modes.
- Full --doctor backend, driver, and nvidia-smi diagnostics.
- Automatic SIGSTOP/SIGCONT duty-cycle fallback when unprivileged.
"""

from __future__ import annotations

import argparse
import atexit
from collections import deque
import configparser
import copy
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
from typing import Callable, Deque, Dict, Iterable, List, Optional, Sequence, Set, Tuple

LOG = logging.getLogger("gpu-throttle")
__version__ = "0.6.0"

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

BUILTIN_PROFILES: Dict[str, Dict[str, float]] = {
    "balanced": {
        "release_temp_c": 77.0,
        "start_temp_c": 80.0,
        "hard_temp_c": 90.0,
        "critical_temp_c": 94.0,
        "critical_release_temp_c": 86.0,
        "start_cap_mhz": 1500,
        "hard_cap_mhz": 600,
        "critical_cap_mhz": 300,
    },
    "silent": {
        "release_temp_c": 68.0,
        "start_temp_c": 72.0,
        "hard_temp_c": 82.0,
        "critical_temp_c": 88.0,
        "critical_release_temp_c": 80.0,
        "start_cap_mhz": 1200,
        "hard_cap_mhz": 450,
        "critical_cap_mhz": 250,
    },
    "performance": {
        "release_temp_c": 82.0,
        "start_temp_c": 85.0,
        "hard_temp_c": 92.0,
        "critical_temp_c": 95.0,
        "critical_release_temp_c": 88.0,
        "start_cap_mhz": 1700,
        "hard_cap_mhz": 800,
        "critical_cap_mhz": 400,
    },
    "training": {
        "release_temp_c": 74.0,
        "start_temp_c": 78.0,
        "hard_temp_c": 87.0,
        "critical_temp_c": 92.0,
        "critical_release_temp_c": 84.0,
        "start_cap_mhz": 1400,
        "hard_cap_mhz": 550,
        "critical_cap_mhz": 300,
    },
}

PROFILE_FLOAT_KEYS = (
    "release_temp_c",
    "start_temp_c",
    "hard_temp_c",
    "critical_temp_c",
    "critical_release_temp_c",
)
PROFILE_INT_KEYS = ("start_cap_mhz", "hard_cap_mhz", "critical_cap_mhz")

QUERY_FIELDS = (
    "name,temperature.gpu,pstate,"
    "clocks.current.graphics,clocks.max.graphics,"
    "clocks.current.memory,clocks.max.memory,"
    "clocks_event_reasons.sw_thermal_slowdown,"
    "clocks_event_reasons.hw_thermal_slowdown,"
    "clocks_event_reasons.sw_power_cap,"
    "utilization.gpu,utilization.memory"
)


@dataclasses.dataclass
class Config:
    active_profile: str = "balanced"
    mode: str = "auto"  # auto | single-user | multi-user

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

    cpu_throttle_enabled: bool = False
    cpu_release_temp_c: float = 78.0
    cpu_start_temp_c: float = 82.0
    cpu_hard_temp_c: float = 90.0
    cpu_critical_temp_c: float = 95.0
    cpu_start_perf_pct: int = 85
    cpu_hard_perf_pct: int = 55
    cpu_critical_perf_pct: int = 35
    cpu_disable_turbo_at_hard: bool = True
    cpu_hard_rapl_watts: float = 15.0
    cpu_control_file: Optional[Path] = None

    state_file: Path = Path("/run/gpu-throttle/state.json")
    history_csv: Path = Path("/var/log/gpu-throttle/history.csv")
    active_profile_file: Optional[Path] = None
    config_file: Optional[Path] = None
    user_profiles_file: Optional[Path] = None
    max_history_rows: int = 10000
    log_level: str = "INFO"


@dataclasses.dataclass
class ComputeApp:
    pid: int
    name: str
    used_mem_mib: str = "N/A"
    cpu_pct: Optional[float] = None
    bottleneck: str = "IDLE/WAIT"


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
    gpu_util_pct: Optional[int] = None
    mem_util_pct: Optional[int] = None
    apps: List[ComputeApp] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class Decision:
    mode: str
    target_gr_mhz: Optional[int]
    target_mem_mhz: Optional[int]
    pause_fraction: float
    hold_pause: bool
    reason: str


@dataclasses.dataclass
class CpuDecision:
    mode: str  # DISABLED | NORMAL | THROTTLING | HARD_THROTTLE | CRITICAL
    perf_pct: Optional[int]
    disable_turbo: bool
    rapl_watts: Optional[float]
    reason: str


def default_user_profiles_path() -> Path:
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(xdg_cfg) / "gpu-throttle" / "profiles.conf"


def load_profiles(
    config_path: Optional[Path] = None,
    user_profiles_path: Optional[Path] = None,
) -> Dict[str, Dict[str, float]]:
    """Return built-in profiles merged with any [profile:*] sections from config and user files."""
    profiles: Dict[str, Dict[str, float]] = copy.deepcopy(BUILTIN_PROFILES)
    candidates: List[Path] = []
    if config_path is not None:
        candidates.append(config_path)
    if user_profiles_path is not None:
        candidates.append(user_profiles_path)
    else:
        candidates.append(default_user_profiles_path())

    for path in candidates:
        if not path.is_file():
            continue
        parser = configparser.ConfigParser()
        try:
            parser.read(path, encoding="utf-8")
        except configparser.Error:
            continue
        for sec in parser.sections():
            if not sec.startswith("profile:"):
                continue
            name = sec.split(":", 1)[1].strip()
            if not name:
                continue
            entry = dict(profiles.get(name, BUILTIN_PROFILES["balanced"]))
            s = parser[sec]
            for k in PROFILE_FLOAT_KEYS:
                if s.get(k) is not None:
                    try:
                        entry[k] = s.getfloat(k)
                    except ValueError:
                        pass
            for k in PROFILE_INT_KEYS:
                if s.get(k) is not None:
                    try:
                        entry[k] = s.getint(k)
                    except ValueError:
                        pass
            profiles[name] = entry
    return profiles


def apply_profile(cfg: Config, name: str, profiles: Dict[str, Dict[str, float]]) -> Config:
    """Apply named profile overrides to cfg atomically, raising ValueError if unknown/invalid."""
    if name not in profiles:
        raise ValueError(f"Unknown profile '{name}'. Available: {', '.join(sorted(profiles))}")
    data = profiles[name]
    trial = dataclasses.replace(cfg, active_profile=name)
    for k in PROFILE_FLOAT_KEYS:
        if k in data:
            setattr(trial, k, float(data[k]))
    for k in PROFILE_INT_KEYS:
        if k in data:
            setattr(trial, k, int(round(data[k])))
    issues = validate_config(trial)
    if issues:
        raise ValueError(f"Invalid profile '{name}': {'; '.join(issues)}")
    for k in PROFILE_FLOAT_KEYS + PROFILE_INT_KEYS:
        setattr(cfg, k, getattr(trial, k))
    cfg.active_profile = name
    return cfg


def load_config(path: Optional[Path], user_mode: bool = False, profile_override: Optional[str] = None) -> Config:
    cfg = Config()
    cfg.config_file = path
    cfg.user_profiles_file = default_user_profiles_path()

    if path is not None and path.is_file():
        parser = configparser.ConfigParser()
        parser.read(path, encoding="utf-8")

        if parser.has_section("general"):
            s = parser["general"]
            cfg.active_profile = s.get("active_profile", cfg.active_profile).strip() or cfg.active_profile
            cfg.mode = s.get("mode", cfg.mode).strip().lower() or cfg.mode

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

        if parser.has_section("cpu_throttle"):
            s = parser["cpu_throttle"]
            cfg.cpu_throttle_enabled = s.getboolean("enable", cfg.cpu_throttle_enabled)
            cfg.cpu_release_temp_c = s.getfloat("release_temp_c", cfg.cpu_release_temp_c)
            cfg.cpu_start_temp_c = s.getfloat("start_temp_c", cfg.cpu_start_temp_c)
            cfg.cpu_hard_temp_c = s.getfloat("hard_temp_c", cfg.cpu_hard_temp_c)
            cfg.cpu_critical_temp_c = s.getfloat("critical_temp_c", cfg.cpu_critical_temp_c)
            cfg.cpu_start_perf_pct = s.getint("start_perf_pct", cfg.cpu_start_perf_pct)
            cfg.cpu_hard_perf_pct = s.getint("hard_perf_pct", cfg.cpu_hard_perf_pct)
            cfg.cpu_critical_perf_pct = s.getint("critical_perf_pct", cfg.cpu_critical_perf_pct)
            cfg.cpu_disable_turbo_at_hard = s.getboolean("disable_turbo_at_hard", cfg.cpu_disable_turbo_at_hard)
            cfg.cpu_hard_rapl_watts = s.getfloat("hard_rapl_watts", cfg.cpu_hard_rapl_watts)

        if parser.has_section("logging"):
            s = parser["logging"]
            if s.get("state_file", "").strip():
                cfg.state_file = Path(s.get("state_file").strip()).expanduser()
            if s.get("history_csv", "").strip():
                cfg.history_csv = Path(s.get("history_csv").strip()).expanduser()
            cfg.max_history_rows = max(100, s.getint("max_history_rows", cfg.max_history_rows))
            cfg.log_level = s.get("log_level", cfg.log_level).strip().upper()

    if user_mode:
        if cfg.mode == "auto":
            cfg.mode = "single-user"
        xdg_runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/gpu-throttle-{os.getuid()}"
        xdg_state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
        if str(cfg.state_file).startswith("/run/"):
            cfg.state_file = Path(xdg_runtime) / "gpu-throttle" / "state.json"
        if str(cfg.history_csv).startswith("/var/log/"):
            cfg.history_csv = Path(xdg_state) / "gpu-throttle" / "history.csv"
    elif cfg.mode == "auto":
        cfg.mode = "multi-user" if os.geteuid() == 0 else "single-user"

    if cfg.active_profile_file is None:
        cfg.active_profile_file = cfg.state_file.parent / "active_profile"
    if cfg.cpu_control_file is None:
        cfg.cpu_control_file = cfg.active_profile_file.parent / "cpu_throttle_enabled"

    profiles = load_profiles(cfg.config_file, cfg.user_profiles_file)
    chosen = profile_override or cfg.active_profile
    if chosen in profiles:
        try:
            apply_profile(cfg, chosen, profiles)
        except ValueError as exc:
            LOG.warning("Ignoring profile '%s': %s", chosen, exc)
    elif profile_override is not None:
        raise ValueError(f"Unknown profile '{profile_override}'. Available: {', '.join(sorted(profiles))}")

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
        except (OSError, ValueError):
            continue
    return max(temps) if temps else None


def _process_uid(pid: int) -> Optional[int]:
    try:
        for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("Uid:"):
                parts = line.split()
                if len(parts) >= 2:
                    return int(parts[1])
    except (OSError, ValueError):
        return None
    return None


def _read_proc_jiffies(pid: int) -> Optional[int]:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        end = raw.rfind(")")
        if end == -1:
            return None
        fields = raw[end + 2 :].split()
        # utime = index 11, stime = index 12 after comm field
        return int(fields[11]) + int(fields[12])
    except (OSError, IndexError, ValueError):
        return None


def classify_bottleneck(
    gpu_util_pct: Optional[int],
    cpu_pct: Optional[float],
    sw_thermal_active: bool,
    hw_thermal_active: bool,
    daemon_mode: str = MODE_NORMAL,
) -> str:
    """Classify the primary bottleneck for an active GPU compute process."""
    if sw_thermal_active or hw_thermal_active or daemon_mode != MODE_NORMAL:
        return "THERMAL-BOUND"
    g = float(gpu_util_pct) if gpu_util_pct is not None else 0.0
    c = float(cpu_pct) if cpu_pct is not None else 0.0
    if g >= 85.0 and c < 85.0:
        return "GPU-BOUND"
    if g < 55.0 and c >= 80.0:
        return "CPU-BOUND"
    if g >= 55.0 and c >= 50.0:
        return "BALANCED"
    return "IDLE/WAIT"


def analyze_thermal_paste(samples: Sequence[Tuple[float, Optional[int], bool, bool]]) -> Dict:
    """Analyze (temp_c, gpu_util_pct, sw_thermal, hw_thermal) curve for paste/cooling wear."""
    valid = [(float(t), int(u), bool(sw), bool(hw)) for t, u, sw, hw in samples if u is not None]
    if len(valid) < 10:
        return {
            "status": "COLLECTING",
            "samples": len(valid),
            "idle_avg_c": None,
            "light_avg_c": None,
            "heavy_avg_c": None,
            "slope_c_per_10pct": None,
            "throttle_ratio": 0.0,
            "warning": "",
        }

    idle = [t for t, u, _, _ in valid if u <= 10]
    light = [t for t, u, _, _ in valid if 10 < u <= 45]
    heavy = [t for t, u, _, _ in valid if u > 45]
    throttle_ratio = sum(1 for _, _, sw, hw in valid if sw or hw) / len(valid)

    avg = lambda xs: round(sum(xs) / len(xs), 1) if xs else None  # noqa: E731
    idle_avg = avg(idle)
    light_avg = avg(light)
    heavy_avg = avg(heavy)

    # Linear regression slope (deg C per +10% GPU util)
    xs = [float(u) for _, u, _, _ in valid]
    ys = [t for t, _, _, _ in valid]
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    denom = sum((x - mx) ** 2 for x in xs)
    slope = round(10.0 * sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom, 2) if denom > 1.0 else None

    if (
        (idle_avg is not None and idle_avg >= 70.0)
        or (light_avg is not None and light_avg >= 84.0)
        or (heavy_avg is not None and heavy_avg >= 93.0 and throttle_ratio >= 0.4)
    ):
        status = "PASTE_DEGRADED"
        warning = "Thermal paste likely worn or heatsink/fan obstructed — consider repasting & cleaning dust"
    elif (
        (idle_avg is not None and idle_avg >= 62.0)
        or (light_avg is not None and light_avg >= 78.0)
        or (heavy_avg is not None and heavy_avg >= 90.0)
    ):
        status = "CHECK_COOLING"
        warning = "Elevated load-temp curve — check fan airflow and monitor thermal paste"
    else:
        status = "HEALTHY"
        warning = ""

    return {
        "status": status,
        "samples": len(valid),
        "idle_avg_c": idle_avg,
        "light_avg_c": light_avg,
        "heavy_avg_c": heavy_avg,
        "slope_c_per_10pct": slope,
        "throttle_ratio": round(throttle_ratio, 3),
        "warning": warning,
    }


def load_history_curve_samples(history_csv: Path, limit: int = 600) -> List[Tuple[float, Optional[int], bool, bool]]:
    if not history_csv.is_file():
        return []
    out: List[Tuple[float, Optional[int], bool, bool]] = []
    try:
        with history_csv.open("r", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        for row in rows[-limit:]:
            t = _parse_int(row.get("temp_c", ""))
            u = _parse_int(row.get("gpu_util_pct", ""))
            sw = str(row.get("sw_thermal", "")).strip().lower() in ("1", "true", "yes")
            hw = str(row.get("hw_thermal", "")).strip().lower() in ("1", "true", "yes")
            if t is not None and u is not None:
                out.append((float(t), u, sw, hw))
    except OSError:
        return []
    return out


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
    if cfg.cpu_throttle_enabled:
        if not (cfg.cpu_release_temp_c < cfg.cpu_start_temp_c < cfg.cpu_hard_temp_c < cfg.cpu_critical_temp_c):
            issues.append(
                f"CPU thermal thresholds must satisfy release < start < hard < critical "
                f"(got {cfg.cpu_release_temp_c}/{cfg.cpu_start_temp_c}/{cfg.cpu_hard_temp_c}/{cfg.cpu_critical_temp_c})."
            )
        if not (10 <= cfg.cpu_critical_perf_pct <= cfg.cpu_hard_perf_pct <= cfg.cpu_start_perf_pct <= 100):
            issues.append(
                f"CPU perf pct caps must satisfy 10 <= critical <= hard <= start <= 100 "
                f"(got {cfg.cpu_critical_perf_pct}/{cfg.cpu_hard_perf_pct}/{cfg.cpu_start_perf_pct})."
            )
        if cfg.cpu_hard_rapl_watts < 0:
            issues.append(f"cpu_hard_rapl_watts ({cfg.cpu_hard_rapl_watts}) must be >= 0.")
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


def _read_sys_int(path: Path) -> Optional[int]:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _check_thermald(
    cpu_temp_c: Optional[int],
    is_active_fn: Callable[[str], bool] = lambda u: _check_service_active(u, user=False),
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    sys_root: Path = Path("/sys"),
    rapl_root: Path = Path("/sys/class/powercap"),
) -> Tuple[str, str, str]:
    """Verify whether thermald is active and actually throttling a hot CPU."""
    active = is_active_fn("thermald")
    installed = which_fn("thermald") is not None
    pstate_dir = sys_root / "devices" / "system" / "cpu" / "intel_pstate"
    max_perf = _read_sys_int(pstate_dir / "max_perf_pct")
    no_turbo = _read_sys_int(pstate_dir / "no_turbo")
    pl0_uw = _read_sys_int(rapl_root / "intel-rapl:0" / "constraint_0_power_limit_uw")
    pl0_w = f"{pl0_uw / 1_000_000:.1f}W" if pl0_uw is not None and pl0_uw > 0 else "N/A"

    if not active:
        if installed:
            return (
                "WARN",
                "thermald installed but not active",
                "Start with 'sudo systemctl enable --now thermald' or enable optional CPU throttling ([cpu_throttle] enable = true or [c] in TUI).",
            )
        return (
            "WARN",
            "thermald not installed/active",
            "Install thermald (Intel) or enable optional CPU throttling ([cpu_throttle] enable = true or [c] in TUI).",
        )

    parts = ["active"]
    if max_perf is not None:
        parts.append(f"max_perf={max_perf}%")
    if no_turbo is not None:
        parts.append(f"no_turbo={no_turbo}")
    if pl0_w != "N/A":
        parts.append(f"PL1={pl0_w}")
    detail = ", ".join(parts)

    if cpu_temp_c is not None and cpu_temp_c >= 90 and max_perf == 100 and no_turbo == 0:
        return (
            "WARN",
            f"active but NOT throttling CPU at {cpu_temp_c}C ({detail})",
            "thermald is running but leaving CPU unthrottled under heat. Optionally enable built-in CPU throttling: [cpu_throttle] enable = true, --cpu-throttle, or press [c] in TUI.",
        )
    return ("OK", detail, "")


def run_diagnostics(
    cfg: Config,
    gpu_index: Optional[int] = None,
    cmd_runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] = _run_cmd,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    pci_count_fn: Callable[[], int] = _detect_nvidia_pci,
    drivers_fn: Callable[[], Tuple[bool, bool]] = _detect_kernel_drivers,
    geteuid_fn: Callable[[], int] = os.geteuid,
    cpu_temp_fn: Callable[[], Optional[int]] = read_cpu_package_temp,
    thermald_active_fn: Optional[Callable[[str], bool]] = None,
    sys_root: Path = Path("/sys"),
    rapl_root: Path = Path("/sys/class/powercap"),
) -> List[dict]:
    idx = cfg.gpu_index if gpu_index is None else gpu_index
    checks: List[dict] = []

    def add(name: str, status: str, detail: str, hint: str = "") -> None:
        checks.append({"name": name, "status": status, "detail": detail, "hint": hint})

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

    cfg_issues = validate_config(cfg)
    add(
        "Configuration",
        "OK" if not cfg_issues else "FAIL",
        f"profile={cfg.active_profile} mode={cfg.mode} {cfg.release_temp_c:.0f}/{cfg.start_temp_c:.0f}/{cfg.hard_temp_c:.0f}/{cfg.critical_temp_c:.0f} C"
        if not cfg_issues
        else "; ".join(cfg_issues),
        "" if not cfg_issues else "Fix thresholds/clock caps in gpu-throttle.conf.",
    )

    pci_n = pci_count_fn()
    add(
        "NVIDIA PCI hardware",
        "OK" if pci_n > 0 else "WARN",
        f"{pci_n} NVIDIA PCI device(s) detected (vendor 0x10de)" if pci_n > 0 else "No NVIDIA PCI device visible",
        "" if pci_n > 0 else "Check BIOS/hybrid GPU switch (Optimus/bbswitch/envycontrol/supergfxctl).",
    )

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

    smi_path = which_fn("nvidia-smi")
    if not smi_path:
        code, summary, hint = classify_nvidia_smi_error(127, "", "", binary_path=None)
        add("nvidia-smi binary", "FAIL", f"{code}: {summary}", hint)
        add("Telemetry query", "FAIL", "skipped (nvidia-smi missing)", hint)
        add("Supported clocks", "FAIL", "skipped (nvidia-smi missing)", hint)
    else:
        add("nvidia-smi binary", "OK", smi_path)
        try:
            res = cmd_runner(
                [smi_path, "-i", str(idx), f"--query-gpu={QUERY_FIELDS}", "--format=csv,noheader,nounits"]
            )
            parts = [p.strip() for p in res.stdout.strip().splitlines()[0].split(",")] if res.stdout.strip() else []
            temp = _parse_int(parts[1]) if len(parts) >= 2 else None
            if res.returncode != 0 or len(parts) < 10 or temp is None:
                code, summary, hint = classify_nvidia_smi_error(res.returncode, res.stdout, res.stderr, smi_path)
                add("Telemetry query", "FAIL", f"{code}: {summary}", hint)
            else:
                util_s = f" | util {parts[10]}%" if len(parts) >= 11 else ""
                add(
                    "Telemetry query",
                    "OK",
                    f"{parts[0]} | {temp} C | {parts[2]} | GR {parts[3]}/{parts[4]} MHz{util_s}",
                )
        except subprocess.TimeoutExpired:
            code, summary, hint = classify_nvidia_smi_error(None, "", "", smi_path)
            add("Telemetry query", "FAIL", f"{code}: {summary}", hint)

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
                    add("Supported clocks", "WARN", "nvidia-smi returned no parseable clock table", "Fallback duty-cycling will be used.")
            else:
                add("Supported clocks", "WARN", "clock table query unavailable", "Fallback duty-cycling will be used.")
        except subprocess.TimeoutExpired:
            add("Supported clocks", "FAIL", "clock table query timed out", "Check driver health / reboot.")

    euid = geteuid_fn()
    add(
        "Clock-clamp privileges",
        "OK" if euid == 0 else "WARN",
        "running as root (hardware -lgc/-lmc enabled)" if euid == 0 else f"running unprivileged (euid={euid})",
        "" if euid == 0 else "Use system service (sudo ./scripts/install.sh --system) for hardware clock clamping; user mode uses SIGSTOP/SIGCONT fallback.",
    )

    cpu_t = cpu_temp_fn()
    add(
        "CPU thermal sensor",
        "OK" if cpu_t is not None else "WARN",
        f"{cpu_t} C" if cpu_t is not None else "no x86_pkg_temp/Tctl/k10temp sensor found",
        "" if cpu_t is not None else "Optional; GPU monitoring and throttling still work normally.",
    )

    th_active_fn = thermald_active_fn or (lambda u: _check_service_active(u, user=False))
    th_status, th_detail, th_hint = _check_thermald(
        cpu_t,
        is_active_fn=th_active_fn,
        which_fn=which_fn,
        sys_root=sys_root,
        rapl_root=rapl_root,
    )
    add("thermald status", th_status, th_detail, th_hint)

    paste = analyze_thermal_paste(load_history_curve_samples(cfg.history_csv))
    p_st = "OK" if paste["status"] in ("HEALTHY", "COLLECTING") else "WARN"
    p_detail = (
        f"{paste['status']} (samples={paste['samples']}, idle={paste['idle_avg_c']}C, "
        f"light={paste['light_avg_c']}C, heavy={paste['heavy_avg_c']}C)"
    )
    add("Thermal paste curve", p_st, p_detail, paste.get("warning", ""))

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
            print(f"  [{c['status']:<4}] {c['name']:<24} {c['detail']}")
            if c.get("hint"):
                print(f"         -> Hint: {c['hint']}")
        print(f"\nOverall: {'FAIL' if has_fail else ('WARN' if has_warn else 'OK')}")
    return 1 if has_fail else 0


def query_telemetry(gpu_index: int = 0) -> Telemetry:
    smi_path = shutil.which("nvidia-smi")
    if not smi_path:
        code, summary, hint = classify_nvidia_smi_error(127, "", "", binary_path=None)
        raise RuntimeError(f"{code}: {summary}. {hint}")
    try:
        res = _run_cmd(
            [smi_path, "-i", str(gpu_index), f"--query-gpu={QUERY_FIELDS}", "--format=csv,noheader,nounits"]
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

    gpu_util = _parse_int(parts[10]) if len(parts) >= 11 else None
    mem_util = _parse_int(parts[11]) if len(parts) >= 12 else None

    apps: List[ComputeApp] = []
    app_res = _run_cmd(
        [
            smi_path,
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
        gpu_util_pct=gpu_util,
        mem_util_pct=mem_util,
        apps=apps,
    )


def is_protected_process(proc_name: str, protected: Iterable[str]) -> bool:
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

        if self.mode == MODE_NORMAL:
            return Decision(MODE_NORMAL, None, None, 0.0, False, f"temp {temp_c:.0f}C within safe range")

        if self.mode == MODE_THROTTLING:
            cap = self._ramp_cap(temp_c) if (cfg.enable_clock_clamp and clock_clamp_available) else None
            pause_frac = 0.0
            if not clock_clamp_available and cfg.fallback_duty_cycle_on_clock_error and cfg.enable_duty_cycle:
                pause_frac = self._progressive_pause_fraction(temp_c)
            reason = (
                f"[{cfg.active_profile}] ramp {temp_c:.0f}C ({cfg.start_temp_c:.0f}-{cfg.hard_temp_c:.0f}C)"
                + (f" -> gr<={cap}MHz" if cap is not None else f" -> duty_pause={pause_frac:.0%}")
            )
            return Decision(MODE_THROTTLING, cap, None, pause_frac, False, reason)

        if self.mode == MODE_HARD:
            cap = snap_clock(cfg.hard_cap_mhz, self.supported_gr) if (cfg.enable_clock_clamp and clock_clamp_available) else None
            mem_cap = snap_clock(cfg.hard_mem_mhz, self.supported_mem) if (cfg.enable_mem_clamp and clock_clamp_available) else None
            duty = cfg.enable_duty_cycle and (
                cfg.duty_cycle_at_hard or (not clock_clamp_available and cfg.fallback_duty_cycle_on_clock_error)
            )
            total = cfg.hard_pause_s + cfg.hard_resume_s
            pause_frac = round(cfg.hard_pause_s / total, 3) if duty else 0.0
            return Decision(MODE_HARD, cap, mem_cap, pause_frac, False, f"[{cfg.active_profile}] hard throttle {temp_c:.0f}C >= {cfg.hard_temp_c:.0f}C")

        cap = snap_clock(cfg.critical_cap_mhz, self.supported_gr) if (cfg.enable_clock_clamp and clock_clamp_available) else None
        mem_cap = snap_clock(cfg.hard_mem_mhz, self.supported_mem) if (cfg.enable_mem_clamp and clock_clamp_available) else None
        return Decision(
            MODE_CRITICAL,
            cap,
            mem_cap,
            1.0 if cfg.enable_duty_cycle else 0.0,
            cfg.enable_duty_cycle,
            f"[{cfg.active_profile}] CRITICAL {temp_c:.0f}C >= {cfg.critical_temp_c:.0f}C (release <= {cfg.critical_release_temp_c:.0f}C)",
        )


class CpuThermalController:
    """Optional 4-stage hysteresis controller for CPU thermal throttling."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.mode = MODE_NORMAL

    def _ramp_perf(self, temp_c: float) -> int:
        span = max(1e-6, self.cfg.cpu_hard_temp_c - self.cfg.cpu_start_temp_c)
        frac = min(1.0, max(0.0, (temp_c - self.cfg.cpu_start_temp_c) / span))
        raw = self.cfg.cpu_start_perf_pct + frac * (self.cfg.cpu_hard_perf_pct - self.cfg.cpu_start_perf_pct)
        return max(10, min(100, int(round(raw))))

    def evaluate(self, cpu_temp_c: Optional[float]) -> CpuDecision:
        cfg = self.cfg
        if not cfg.cpu_throttle_enabled:
            self.mode = MODE_NORMAL
            return CpuDecision("DISABLED", None, False, None, "cpu throttling disabled")
        if cpu_temp_c is None:
            return CpuDecision(self.mode, None, False, None, "no CPU sensor reading")

        crit_release = max(cfg.cpu_release_temp_c, cfg.cpu_hard_temp_c - 4.0)
        if cpu_temp_c >= cfg.cpu_critical_temp_c:
            self.mode = MODE_CRITICAL
        elif self.mode == MODE_CRITICAL:
            if cpu_temp_c <= cfg.cpu_release_temp_c:
                self.mode = MODE_NORMAL
            elif cpu_temp_c <= crit_release:
                self.mode = MODE_THROTTLING if cpu_temp_c < cfg.cpu_hard_temp_c else MODE_HARD
        elif cpu_temp_c >= cfg.cpu_hard_temp_c:
            self.mode = MODE_HARD
        elif cpu_temp_c >= cfg.cpu_start_temp_c:
            self.mode = MODE_THROTTLING
        elif cpu_temp_c <= cfg.cpu_release_temp_c:
            self.mode = MODE_NORMAL

        if self.mode == MODE_NORMAL:
            return CpuDecision(MODE_NORMAL, None, False, None, f"cpu {cpu_temp_c:.0f}C within safe range")
        if self.mode == MODE_THROTTLING:
            pct = self._ramp_perf(cpu_temp_c)
            return CpuDecision(
                MODE_THROTTLING,
                pct,
                False,
                None,
                f"cpu ramp {cpu_temp_c:.0f}C ({cfg.cpu_start_temp_c:.0f}-{cfg.cpu_hard_temp_c:.0f}C) -> {pct}%",
            )
        rapl = cfg.cpu_hard_rapl_watts if cfg.cpu_hard_rapl_watts > 0 else None
        if self.mode == MODE_HARD:
            return CpuDecision(
                MODE_HARD,
                cfg.cpu_hard_perf_pct,
                cfg.cpu_disable_turbo_at_hard,
                rapl,
                f"cpu hard {cpu_temp_c:.0f}C >= {cfg.cpu_hard_temp_c:.0f}C -> {cfg.cpu_hard_perf_pct}%",
            )
        return CpuDecision(
            MODE_CRITICAL,
            cfg.cpu_critical_perf_pct,
            cfg.cpu_disable_turbo_at_hard,
            rapl,
            f"cpu CRITICAL {cpu_temp_c:.0f}C >= {cfg.cpu_critical_temp_c:.0f}C -> {cfg.cpu_critical_perf_pct}%",
        )


class CpuActuator:
    """Applies and restores CPU throttling via intel_pstate or cpufreq + optional RAPL."""

    def __init__(
        self,
        dry_run: bool = False,
        sys_root: Path = Path("/sys"),
        rapl_root: Path = Path("/sys/class/powercap"),
    ) -> None:
        self.dry_run = dry_run
        self.sys_root = sys_root
        self.rapl_root = rapl_root

        self.pstate_dir = sys_root / "devices" / "system" / "cpu" / "intel_pstate"
        self.max_perf_path = self.pstate_dir / "max_perf_pct"
        self.no_turbo_path = self.pstate_dir / "no_turbo"
        self.cpu_dir = sys_root / "devices" / "system" / "cpu"
        self.boost_path = self.cpu_dir / "cpufreq" / "boost"
        self.rapl_pl0_path = rapl_root / "intel-rapl:0" / "constraint_0_power_limit_uw"

        if self.max_perf_path.is_file():
            self.backend = "intel_pstate"
            self.available = True
        elif list(self.cpu_dir.glob("cpu[0-9]*/cpufreq/scaling_max_freq")):
            self.backend = "cpufreq"
            self.available = True
        else:
            self.backend = "none"
            self.available = False

        self._orig_max_perf: Optional[str] = None
        self._orig_no_turbo: Optional[str] = None
        self._orig_boost: Optional[str] = None
        self._orig_scaling_max: Dict[Path, str] = {}
        self._orig_rapl_uw: Optional[str] = None
        self._modified = False
        self._did_write = False
        self._err_logged = False

        self.active_perf_pct: Optional[int] = None
        self.turbo_disabled: bool = False
        self.active_rapl_watts: Optional[float] = None

    def _snapshot(self) -> None:
        if self._modified:
            return
        try:
            if self.backend == "intel_pstate":
                if self.max_perf_path.is_file():
                    self._orig_max_perf = self.max_perf_path.read_text(encoding="utf-8").strip()
                if self.no_turbo_path.is_file():
                    self._orig_no_turbo = self.no_turbo_path.read_text(encoding="utf-8").strip()
            elif self.backend == "cpufreq":
                for p in sorted(self.cpu_dir.glob("cpu[0-9]*/cpufreq/scaling_max_freq")):
                    self._orig_scaling_max[p] = p.read_text(encoding="utf-8").strip()
                if self.boost_path.is_file():
                    self._orig_boost = self.boost_path.read_text(encoding="utf-8").strip()
            if self.rapl_pl0_path.is_file():
                self._orig_rapl_uw = self.rapl_pl0_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            LOG.debug("Failed snapshotting CPU sysfs values: %s", exc)
        self._modified = True

    def _write_sys(self, path: Path, value: str) -> bool:
        try:
            path.write_text(f"{value}\n", encoding="utf-8")
            self._did_write = True
            return True
        except OSError as exc:
            if not self._err_logged:
                LOG.warning("CPU throttling sysfs write unavailable (%s: %s).", path, exc)
                self._err_logged = True
            self.available = False
            return False

    def apply(self, decision: CpuDecision) -> None:
        if decision.mode in ("DISABLED", MODE_NORMAL):
            self.restore()
            return
        if not self.available:
            return
        if self.dry_run:
            self.active_perf_pct = decision.perf_pct
            self.turbo_disabled = decision.disable_turbo
            self.active_rapl_watts = decision.rapl_watts
            LOG.info(
                "[DRY-RUN] Would apply CPU throttle (%s): perf=%s%% no_turbo=%s rapl=%sW",
                self.backend, decision.perf_pct, decision.disable_turbo, decision.rapl_watts,
            )
            return

        self._snapshot()

        if self.backend == "intel_pstate" and decision.perf_pct is not None:
            if not self._write_sys(self.max_perf_path, str(int(decision.perf_pct))):
                return
            if self.no_turbo_path.is_file():
                self._write_sys(self.no_turbo_path, "1" if decision.disable_turbo else "0")
        elif self.backend == "cpufreq" and decision.perf_pct is not None:
            for p in sorted(self.cpu_dir.glob("cpu[0-9]*/cpufreq/scaling_max_freq")):
                min_f = _read_sys_int(p.parent / "cpuinfo_min_freq") or 0
                max_f = _read_sys_int(p.parent / "cpuinfo_max_freq") or 0
                if max_f > min_f:
                    target_f = int(round(min_f + (decision.perf_pct / 100.0) * (max_f - min_f)))
                    if not self._write_sys(p, str(target_f)):
                        return
            if self.boost_path.is_file():
                self._write_sys(self.boost_path, "0" if decision.disable_turbo else "1")

        if decision.rapl_watts is not None and self.rapl_pl0_path.is_file():
            target_uw = int(round(decision.rapl_watts * 1_000_000))
            if not self._write_sys(self.rapl_pl0_path, str(target_uw)):
                self.active_rapl_watts = None
            else:
                self.active_rapl_watts = decision.rapl_watts
        else:
            self.active_rapl_watts = None

        self.active_perf_pct = decision.perf_pct
        self.turbo_disabled = decision.disable_turbo

    def restore(self) -> None:
        if self.dry_run:
            self.active_perf_pct = None
            self.turbo_disabled = False
            self.active_rapl_watts = None
            return
        if not self._modified or not self._did_write:
            self._modified = False
            self.active_perf_pct = None
            self.turbo_disabled = False
            self.active_rapl_watts = None
            return
        try:
            if self._orig_max_perf is not None and self.max_perf_path.is_file():
                self.max_perf_path.write_text(f"{self._orig_max_perf}\n", encoding="utf-8")
            if self._orig_no_turbo is not None and self.no_turbo_path.is_file():
                self.no_turbo_path.write_text(f"{self._orig_no_turbo}\n", encoding="utf-8")
            for p, val in self._orig_scaling_max.items():
                if p.is_file():
                    p.write_text(f"{val}\n", encoding="utf-8")
            if self._orig_boost is not None and self.boost_path.is_file():
                self.boost_path.write_text(f"{self._orig_boost}\n", encoding="utf-8")
            if self._orig_rapl_uw is not None and self.rapl_pl0_path.is_file():
                self.rapl_pl0_path.write_text(f"{self._orig_rapl_uw}\n", encoding="utf-8")
        except OSError as exc:
            LOG.warning("Failed restoring original CPU sysfs settings: %s", exc)
        self._orig_max_perf = None
        self._orig_no_turbo = None
        self._orig_boost = None
        self._orig_scaling_max.clear()
        self._orig_rapl_uw = None
        self._modified = False
        self._did_write = False
        self.active_perf_pct = None
        self.turbo_disabled = False
        self.active_rapl_watts = None


class GpuThrottleDaemon:
    def __init__(
        self,
        cfg: Config,
        dry_run: bool = False,
        cmd_runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] = _run_cmd,
        signal_sender: Callable[[int, int], None] = os.kill,
        cpu_actuator: Optional[CpuActuator] = None,
    ) -> None:
        self.cfg = cfg
        self.dry_run = dry_run
        self._run = cmd_runner
        self._kill = signal_sender

        self.profiles = load_profiles(cfg.config_file, cfg.user_profiles_file)
        gr, mem = query_supported_clocks(cfg.gpu_index)
        self.controller = ThermalController(cfg, supported_gr=gr, supported_mem=mem)
        self.cpu_controller = CpuThermalController(cfg)
        self.cpu_actuator = cpu_actuator if cpu_actuator is not None else CpuActuator(dry_run=dry_run)
        self.clock_clamp_available = cfg.enable_clock_clamp
        self.mem_clamp_available = cfg.enable_mem_clamp
        self._clock_err_logged = False
        self._mem_err_logged = False

        self._target_uid: Optional[int] = os.getuid() if cfg.mode == "single-user" else None
        self._proc_cpu_prev: Dict[int, Tuple[int, float]] = {}
        self._clk_tck = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
        self._curve_samples: Deque[Tuple[float, Optional[int], bool, bool]] = deque(
            load_history_curve_samples(cfg.history_csv, limit=600), maxlen=600
        )

        self.active_gr_cap: Optional[int] = None
        self.active_mem_cap: Optional[int] = None
        self.paused_pids: Set[int] = set()
        self._cycle_start = time.monotonic()
        self._cycle_paused = False
        self._history_count = 0
        self._running = True
        self._reload_requested = False

        LOG.info(
            "Initialized gpu-throttle v%s (gpu=%d, mode=%s, profile=%s, cpu_throttle=%s[%s], dry_run=%s, gr_clocks=%d, mem_clocks=%s, start=%.0fC, hard=%.0fC, crit=%.0fC)",
            __version__, cfg.gpu_index, cfg.mode, cfg.active_profile,
            cfg.cpu_throttle_enabled, self.cpu_actuator.backend, dry_run,
            len(gr), mem or "N/A", cfg.start_temp_c, cfg.hard_temp_c, cfg.critical_temp_c,
        )

    def _maybe_reload_profile(self) -> None:
        if self._reload_requested:
            self._reload_requested = False
            self.profiles = load_profiles(self.cfg.config_file, self.cfg.user_profiles_file)
            LOG.info("Reloaded profiles (%d available)", len(self.profiles))
        ctrl = self.cfg.active_profile_file
        if ctrl is not None and ctrl.is_file():
            try:
                requested = ctrl.read_text(encoding="utf-8").strip()
            except OSError:
                requested = ""
            if requested and requested != self.cfg.active_profile:
                self.profiles = load_profiles(self.cfg.config_file, self.cfg.user_profiles_file)
                try:
                    apply_profile(self.cfg, requested, self.profiles)
                    LOG.info(
                        "Switched active profile to '%s' (start=%.0fC hard=%.0fC crit=%.0fC)",
                        requested, self.cfg.start_temp_c, self.cfg.hard_temp_c, self.cfg.critical_temp_c,
                    )
                except ValueError as exc:
                    LOG.warning("Rejected profile switch to '%s': %s", requested, exc)

        cpu_ctrl = self.cfg.cpu_control_file
        if cpu_ctrl is not None and cpu_ctrl.is_file():
            try:
                raw = cpu_ctrl.read_text(encoding="utf-8").strip().lower()
            except OSError:
                raw = ""
            if raw in ("1", "true", "on", "yes") and not self.cfg.cpu_throttle_enabled:
                self.cfg.cpu_throttle_enabled = True
                LOG.info("CPU throttling ENABLED via control file %s", cpu_ctrl)
            elif raw in ("0", "false", "off", "no") and self.cfg.cpu_throttle_enabled:
                self.cfg.cpu_throttle_enabled = False
                self.cpu_actuator.restore()
                LOG.info("CPU throttling DISABLED via control file %s", cpu_ctrl)

    def _update_app_bottlenecks(self, tel: Telemetry, mode: str) -> None:
        now = time.monotonic()
        alive: Set[int] = set()
        for app in tel.apps:
            alive.add(app.pid)
            jiffies = _read_proc_jiffies(app.pid)
            prev = self._proc_cpu_prev.get(app.pid)
            if jiffies is not None:
                if prev is not None and (now - prev[1]) > 0.05:
                    dt_s = now - prev[1]
                    cpu_pct = max(0.0, 100.0 * (jiffies - prev[0]) / (self._clk_tck * dt_s))
                    app.cpu_pct = round(cpu_pct, 1)
                self._proc_cpu_prev[app.pid] = (jiffies, now)
            app.bottleneck = classify_bottleneck(
                tel.gpu_util_pct, app.cpu_pct, tel.sw_thermal_active, tel.hw_thermal_active, mode
            )
        for pid in list(self._proc_cpu_prev):
            if pid not in alive:
                self._proc_cpu_prev.pop(pid, None)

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
                LOG.warning("Clock locking unavailable (%s). Falling back to duty-cycle throttling.", msg)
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
            if self._target_uid is not None:
                puid = _process_uid(app.pid)
                if puid is not None and puid != self._target_uid:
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
        if elapsed < pause_len:
            self._pause_apps(apps)
            self._cycle_paused = True
        elif self._cycle_paused or self.paused_pids:
            self._resume_all()

    def step(self, telemetry: Telemetry) -> Decision:
        self._maybe_reload_profile()
        decision = self.controller.evaluate(
            telemetry.temp_c, clock_clamp_available=self.clock_clamp_available
        )
        prev_clock_avail = self.clock_clamp_available
        self._apply_gr_clock(decision.target_gr_mhz)
        self._apply_mem_clock(decision.target_mem_mhz)
        if prev_clock_avail and not self.clock_clamp_available:
            decision = self.controller.evaluate(telemetry.temp_c, clock_clamp_available=False)
        self._apply_duty_cycle(decision, telemetry.apps)
        cpu_dec = self.cpu_controller.evaluate(telemetry.cpu_temp_c)
        self.cpu_actuator.apply(cpu_dec)
        self._last_cpu_decision = cpu_dec
        self._update_app_bottlenecks(telemetry, decision.mode)
        self._curve_samples.append(
            (float(telemetry.temp_c), telemetry.gpu_util_pct, telemetry.sw_thermal_active, telemetry.hw_thermal_active)
        )
        paste = analyze_thermal_paste(list(self._curve_samples))
        self._write_state(telemetry, decision, paste, cpu_dec)
        self._append_history(telemetry, decision)
        return decision

    def _cpu_state_dict(self, cpu_dec: CpuDecision) -> Dict:
        return {
            "enabled": self.cfg.cpu_throttle_enabled,
            "available": self.cpu_actuator.available,
            "backend": self.cpu_actuator.backend,
            "mode": cpu_dec.mode,
            "perf_pct": self.cpu_actuator.active_perf_pct,
            "turbo_disabled": self.cpu_actuator.turbo_disabled,
            "rapl_watts": self.cpu_actuator.active_rapl_watts,
            "reason": cpu_dec.reason,
        }

    def _write_state(self, tel: Telemetry, dec: Decision, paste: Dict, cpu_dec: Optional[CpuDecision] = None) -> None:
        if cpu_dec is None:
            cpu_dec = getattr(self, "_last_cpu_decision", CpuDecision("DISABLED", None, False, None, "cpu throttling disabled"))
        payload = {
            "version": __version__,
            "timestamp": tel.timestamp,
            "pid": os.getpid(),
            "dry_run": self.dry_run,
            "run_mode": self.cfg.mode,
            "active_profile": self.cfg.active_profile,
            "gpu_index": self.cfg.gpu_index,
            "gpu_name": tel.gpu_name,
            "temp_c": tel.temp_c,
            "cpu_temp_c": tel.cpu_temp_c,
            "pstate": tel.pstate,
            "gpu_util_pct": tel.gpu_util_pct,
            "mem_util_pct": tel.mem_util_pct,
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
            "cpu_throttle": self._cpu_state_dict(cpu_dec),
            "paste_health": paste,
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
            # Multi-user mode: world-readable state.json so non-root monitors can read it.
            os.chmod(tmp, 0o644 if self.cfg.mode == "multi-user" else 0o600)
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
                    w.writerow([
                        "timestamp", "temp_c", "cpu_temp_c", "gpu_util_pct", "mem_util_pct",
                        "gr_clock_mhz", "mem_clock_mhz", "pstate", "mode", "profile",
                        "active_gr_cap_mhz", "active_mem_cap_mhz", "sw_thermal", "hw_thermal",
                        "pause_fraction", "paused_count",
                    ])
                w.writerow([
                    tel.timestamp,
                    tel.temp_c,
                    "" if tel.cpu_temp_c is None else tel.cpu_temp_c,
                    "" if tel.gpu_util_pct is None else tel.gpu_util_pct,
                    "" if tel.mem_util_pct is None else tel.mem_util_pct,
                    "" if tel.gr_clock_mhz is None else tel.gr_clock_mhz,
                    "" if tel.mem_clock_mhz is None else tel.mem_clock_mhz,
                    tel.pstate,
                    dec.mode,
                    self.cfg.active_profile,
                    "" if self.active_gr_cap is None else self.active_gr_cap,
                    "" if self.active_mem_cap is None else self.active_mem_cap,
                    int(tel.sw_thermal_active),
                    int(tel.hw_thermal_active),
                    dec.pause_fraction,
                    len(self.paused_pids),
                ])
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
        LOG.info("Cleaning up: resuming paused processes, restoring CPU settings, and resetting GPU clocks...")
        self._resume_all()
        self.cpu_actuator.restore()
        if not self.dry_run:
            if self.active_gr_cap is not None or self.clock_clamp_available:
                self._run(["nvidia-smi", "-i", str(self.cfg.gpu_index), "-rgc"])
            if self.active_mem_cap is not None or self.mem_clamp_available:
                self._run(["nvidia-smi", "-i", str(self.cfg.gpu_index), "-rmc"])
        self.active_gr_cap = None
        self.active_mem_cap = None

    def stop(self, *_args: object) -> None:
        self._running = False

    def request_reload(self, *_args: object) -> None:
        self._reload_requested = True

    def run(self, once: bool = False) -> int:
        if not once:
            signal.signal(signal.SIGTERM, self.stop)
            signal.signal(signal.SIGINT, self.stop)
            if hasattr(signal, "SIGHUP"):
                signal.signal(signal.SIGHUP, self.request_reload)
            atexit.register(self.cleanup)

        while self._running:
            try:
                tel = query_telemetry(self.cfg.gpu_index)
                dec = self.step(tel)
                if once:
                    paste = analyze_thermal_paste(list(self._curve_samples))
                    print(
                        json.dumps(
                            {
                                "version": __version__,
                                "gpu": tel.gpu_name,
                                "temp_c": tel.temp_c,
                                "cpu_temp_c": tel.cpu_temp_c,
                                "gpu_util_pct": tel.gpu_util_pct,
                                "mem_util_pct": tel.mem_util_pct,
                                "pstate": tel.pstate,
                                "gr_clock_mhz": tel.gr_clock_mhz,
                                "mem_clock_mhz": tel.mem_clock_mhz,
                                "run_mode": self.cfg.mode,
                                "active_profile": self.cfg.active_profile,
                                "mode": dec.mode,
                                "target_gr_mhz": dec.target_gr_mhz,
                                "target_mem_mhz": dec.target_mem_mhz,
                                "pause_fraction": dec.pause_fraction,
                                "cpu_throttle": self._cpu_state_dict(getattr(self, "_last_cpu_decision", CpuDecision("DISABLED", None, False, None, ""))),
                                "paste_health": paste,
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
    parser.add_argument("--profile", type=str, default=None, help="Activate a named profile (e.g. balanced, silent, performance, training)")
    parser.add_argument("--list-profiles", action="store_true", help="List available built-in and custom profiles")
    parser.add_argument("--doctor", action="store_true", help="Run backend/driver/nvidia-smi diagnostics and exit")
    parser.add_argument("--json", action="store_true", help="Emit JSON output (with --doctor or --list-profiles)")
    parser.add_argument("--dry-run", action="store_true", help="Log actions without clamping clocks or pausing PIDs")
    parser.add_argument("--once", action="store_true", help="Run a single poll step, print JSON, and exit")
    parser.add_argument("--user-mode", action="store_true", help="Single-user mode with XDG paths and UID scoping")
    parser.add_argument("--cpu-throttle", action="store_true", help="Enable optional CPU thermal throttling (overrides config)")
    parser.add_argument("--no-cpu-throttle", action="store_true", help="Disable optional CPU thermal throttling (overrides config)")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if args.list_profiles:
        profiles = load_profiles(args.config, default_user_profiles_path())
        if args.json:
            print(json.dumps(profiles, indent=2))
        else:
            print(f"=== Available Profiles (v{__version__}) ===")
            for name, p in sorted(profiles.items()):
                print(
                    f"  {name:<14} {p['release_temp_c']:.0f}/{p['start_temp_c']:.0f}/{p['hard_temp_c']:.0f}/{p['critical_temp_c']:.0f} C"
                    f"   GR {int(p['start_cap_mhz'])}->{int(p['hard_cap_mhz'])}->{int(p['critical_cap_mhz'])} MHz"
                )
        return 0
    cfg = load_config(args.config, user_mode=args.user_mode, profile_override=args.profile)
    if args.cpu_throttle:
        cfg.cpu_throttle_enabled = True
    elif args.no_cpu_throttle:
        cfg.cpu_throttle_enabled = False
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
