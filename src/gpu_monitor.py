#!/usr/bin/env python3
"""Standalone flicker-free curses TUI and CLI monitor for NVIDIA MX230 + gpu-throttle."""

from __future__ import annotations

import argparse
from collections import deque
import configparser
import copy
import csv
import curses
import dataclasses
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Deque, Dict, List, Optional, Sequence, Set, Tuple

__version__ = "0.7.0"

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

PROFILE_FLOAT_KEYS = ("release_temp_c", "start_temp_c", "hard_temp_c", "critical_temp_c", "critical_release_temp_c")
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
class ComputeApp:
    pid: int
    name: str
    used_mem_mib: str = "N/A"
    cpu_pct: Optional[float] = None
    bottleneck: str = "IDLE/WAIT"
    source: str = "GPU"

    def vram_mib_int(self) -> int:
        if self.source != "GPU":
            return -1
        val = _parse_int(self.used_mem_mib)
        return val if val is not None else -1


PROC_COLUMNS: Tuple[Tuple[str, str, int, int], ...] = (
    ("pid", "PID", 0, 7),
    ("vram", "VRAM", 8, 6),
    ("cpu", "CPU%", 15, 5),
    ("bottleneck", "BOTTLENECK", 22, 13),
    ("state", "STATE", 36, 7),
    ("name", "PROCESS", 44, 40),
)
PROC_SORT_ORDER: Tuple[str, ...] = tuple(col[0] for col in PROC_COLUMNS)


def column_at_x(x: int, inner_left: int) -> Optional[str]:
    rel = x - inner_left
    if rel < 0:
        return None
    for key, _label, start, width in PROC_COLUMNS:
        if key == "name" and rel >= start:
            return key
        if start <= rel < start + width:
            return key
    return None


def sort_processes(
    apps: Sequence[ComputeApp],
    sort_key: str = "vram",
    reverse: bool = True,
    paused_pids: Optional[Set[int]] = None,
) -> List[ComputeApp]:
    paused = paused_pids or set()

    def key_fn(app: ComputeApp) -> Tuple:
        if sort_key == "pid":
            return (app.pid,)
        if sort_key == "cpu":
            return (app.cpu_pct if app.cpu_pct is not None else -1.0, app.vram_mib_int(), -app.pid)
        if sort_key == "bottleneck":
            return (app.bottleneck, app.cpu_pct or 0.0, app.pid)
        if sort_key == "state":
            return (1 if app.pid in paused else 0, app.vram_mib_int(), app.pid)
        if sort_key == "name":
            return (app.name.lower(), app.pid)
        # default: "vram"
        return (app.vram_mib_int(), app.cpu_pct if app.cpu_pct is not None else -1.0, -app.pid)

    return sorted(apps, key=key_fn, reverse=reverse)


def _scan_cpu_processes(
    prev_jiffies: Dict[int, Tuple[int, float]],
    now: float,
    clk_tck: int,
    exclude_pids: Set[int],
    limit: int = 25,
    proc_root: Path = Path("/proc"),
) -> List[ComputeApp]:
    """Scan /proc for active CPU processes, updating prev_jiffies deltas in place."""
    found: List[ComputeApp] = []
    alive: Set[int] = set()
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        alive.add(pid)
        if pid in exclude_pids:
            continue
        try:
            raw = (entry / "stat").read_text(encoding="utf-8")
            start_p = raw.find("(")
            end_p = raw.rfind(")")
            if start_p == -1 or end_p == -1 or end_p <= start_p:
                continue
            comm = raw[start_p + 1 : end_p]
            fields = raw[end_p + 2 :].split()
            ppid = int(fields[1])
            if ppid == 2 or pid == 2:
                continue
            jiffies = int(fields[11]) + int(fields[12])
        except (OSError, IndexError, ValueError):
            continue

        cpu_pct: Optional[float] = None
        prev = prev_jiffies.get(pid)
        if prev is not None and (now - prev[1]) > 0.05:
            dt_s = now - prev[1]
            cpu_pct = round(max(0.0, 100.0 * (jiffies - prev[0]) / (max(1, clk_tck) * dt_s)), 1)
        prev_jiffies[pid] = (jiffies, now)

        # Resolve display name from cmdline, falling back to comm; skip empty-cmdline kthreads
        name = comm
        try:
            cmd_raw = (entry / "cmdline").read_bytes()
            if not cmd_raw:
                continue
            parts = [p.decode("utf-8", errors="ignore") for p in cmd_raw.split(b"\x00") if p]
            if parts:
                exe = os.path.basename(parts[0])
                name = f"{exe} {parts[1]}" if len(parts) > 1 and not parts[1].startswith("-") else exe
        except OSError:
            continue

        pct_val = cpu_pct if cpu_pct is not None else 0.0
        bneck = "CPU-HIGH" if pct_val >= 50.0 else ("CPU-ACTIVE" if pct_val >= 5.0 else "IDLE/WAIT")
        found.append(
            ComputeApp(
                pid=pid,
                name=name,
                used_mem_mib="-",
                cpu_pct=cpu_pct,
                bottleneck=bneck,
                source="CPU",
            )
        )

    for stale in list(prev_jiffies):
        if stale not in alive:
            prev_jiffies.pop(stale, None)

    found.sort(key=lambda a: (a.cpu_pct if a.cpu_pct is not None else -1.0, -a.pid), reverse=True)
    return found[:limit]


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


RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
CYAN = "\033[36m"

SPARK_CHARS = "▁▂▃▄▅▆▇█"

CP_DEFAULT = 1
CP_GREEN = 2
CP_YELLOW = 3
CP_RED = 4
CP_CYAN = 5
CP_HEADER = 6
CP_DIM = 7
CP_BADGE_OK = 8
CP_BADGE_WARN = 9
CP_BADGE_CRIT = 10


def _parse_int(val: str) -> Optional[int]:
    val = val.strip().split()[0] if val.strip() else ""
    if not val or val.upper() in ("N/A", "[N/A]", "NOT"):
        return None
    try:
        return int(float(val))
    except ValueError:
        return None


def _user_profiles_path() -> Path:
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(xdg_cfg) / "gpu-throttle" / "profiles.conf"


def _candidate_config_files() -> List[Path]:
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return [
        Path("/etc/gpu-throttle/gpu-throttle.conf"),
        Path(xdg_cfg) / "gpu-throttle" / "gpu-throttle.conf",
        _user_profiles_path(),
    ]


def load_profiles() -> Dict[str, Dict[str, float]]:
    profiles: Dict[str, Dict[str, float]] = copy.deepcopy(BUILTIN_PROFILES)
    for path in _candidate_config_files():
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


def validate_profile(data: Dict[str, float]) -> Optional[str]:
    r, s, h, c = data["release_temp_c"], data["start_temp_c"], data["hard_temp_c"], data["critical_temp_c"]
    if not (r < s < h < c):
        return f"Need release < start < hard < critical (got {r:.0f}/{s:.0f}/{h:.0f}/{c:.0f})"
    if not (data["start_cap_mhz"] >= data["hard_cap_mhz"] >= data["critical_cap_mhz"] > 0):
        return "Need start_cap >= hard_cap >= critical_cap > 0"
    return None


def save_custom_profile(name: str, data: Dict[str, float]) -> Tuple[bool, str]:
    err = validate_profile(data)
    if err:
        return False, err
    target = Path("/etc/gpu-throttle/gpu-throttle.conf") if os.geteuid() == 0 else _user_profiles_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        parser = configparser.ConfigParser()
        if target.is_file():
            parser.read(target, encoding="utf-8")
        sec = f"profile:{name}"
        if not parser.has_section(sec):
            parser.add_section(sec)
        for k, v in data.items():
            parser.set(sec, k, str(int(v) if k in PROFILE_INT_KEYS else round(float(v), 1)))
        with target.open("w", encoding="utf-8") as f:
            parser.write(f)
        return True, f"Saved '{name}' to {target}"
    except OSError as exc:
        return False, f"Cannot write {target}: {exc}"


def activate_profile(name: str, state_file: Optional[Path]) -> Tuple[bool, str]:
    targets = []
    if state_file is not None:
        targets.append(state_file.parent / "active_profile")
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/gpu-throttle-{os.getuid()}"
    if os.geteuid() == 0:
        targets.append(Path("/run/gpu-throttle/active_profile"))
    targets.append(Path(xdg_runtime) / "gpu-throttle" / "active_profile")

    for path in targets:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name + "\n", encoding="utf-8")
            return True, f"Activated '{name}' via {path}"
        except OSError:
            continue
    return False, f"Permission denied writing control file (try: sudo gpu-throttle-monitor)"


def toggle_cpu_throttle(enable: bool, state_file: Optional[Path]) -> Tuple[bool, str]:
    targets = []
    if state_file is not None:
        targets.append(state_file.parent / "cpu_throttle_enabled")
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/gpu-throttle-{os.getuid()}"
    if os.geteuid() == 0:
        targets.append(Path("/run/gpu-throttle/cpu_throttle_enabled"))
    targets.append(Path(xdg_runtime) / "gpu-throttle" / "cpu_throttle_enabled")

    val = "1" if enable else "0"
    label = "ON" if enable else "OFF"
    for path in targets:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(val + "\n", encoding="utf-8")
            return True, f"CPU throttle {label} ({path})"
        except OSError:
            continue
    return False, "Permission denied writing CPU control file (try: sudo gpu-throttle-monitor)"


def _read_sys_int(path: Path) -> Optional[int]:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _check_thermald(
    cpu_temp_c: Optional[int],
    sys_root: Path = Path("/sys"),
    rapl_root: Path = Path("/sys/class/powercap"),
) -> Tuple[str, str, str]:
    active = False
    if shutil.which("systemctl") is not None:
        try:
            active = subprocess.run(
                ["systemctl", "is-active", "--quiet", "thermald"],
                capture_output=True, timeout=3.0, check=False,
            ).returncode == 0
        except (OSError, subprocess.SubprocessError):
            active = False
    installed = shutil.which("thermald") is not None
    pstate_dir = sys_root / "devices" / "system" / "cpu" / "intel_pstate"
    max_perf = _read_sys_int(pstate_dir / "max_perf_pct")
    no_turbo = _read_sys_int(pstate_dir / "no_turbo")
    pl0_uw = _read_sys_int(rapl_root / "intel-rapl:0" / "constraint_0_power_limit_uw")
    pl0_w = f"{pl0_uw / 1_000_000:.1f}W" if pl0_uw is not None and pl0_uw > 0 else "N/A"
    if not active:
        if installed:
            return ("WARN", "thermald installed but not active", "Run 'sudo systemctl enable --now thermald' or press [c] for optional CPU throttling.")
        return ("WARN", "thermald not installed/active", "Install thermald (Intel) or press [c] for optional CPU throttling.")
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
            "Optionally enable built-in CPU throttling: [cpu_throttle] enable = true, --cpu-throttle, or press [c].",
        )
    return ("OK", detail, "")


def _format_cpu_throttle_tag(state: Optional[Dict], active: bool) -> Tuple[str, str]:
    if not (state and active):
        return ("n/a", "off")
    cpu = state.get("cpu_throttle") or {}
    if not cpu.get("enabled"):
        return ("OFF", "off")
    if not cpu.get("available", True):
        return ("UNAVAIL", "warn")
    mode = str(cpu.get("mode", "NORMAL"))
    pct = cpu.get("perf_pct")
    if mode in ("NORMAL", "DISABLED") or pct is None:
        return ("ON/OK", "ok")
    tag = f"{pct}%"
    if cpu.get("turbo_disabled"):
        tag += " no-turbo"
    if cpu.get("rapl_watts"):
        tag += f" {cpu['rapl_watts']:.0f}W"
    return (tag, "hot" if mode in ("HARD_THROTTLE", "CRITICAL") else "warn")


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


def _read_proc_jiffies(pid: int) -> Optional[int]:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        end = raw.rfind(")")
        if end == -1:
            return None
        fields = raw[end + 2 :].split()
        return int(fields[11]) + int(fields[12])
    except (OSError, IndexError, ValueError):
        return None


def classify_bottleneck(
    gpu_util_pct: Optional[int],
    cpu_pct: Optional[float],
    sw_thermal_active: bool,
    hw_thermal_active: bool,
    daemon_mode: str = "NORMAL",
) -> str:
    if sw_thermal_active or hw_thermal_active or daemon_mode != "NORMAL":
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


def analyze_thermal_paste(samples: List[Tuple[float, Optional[int], bool, bool]]) -> Dict:
    valid = [(float(t), int(u), bool(sw), bool(hw)) for t, u, sw, hw in samples if u is not None]
    if len(valid) < 10:
        return {"status": "COLLECTING", "samples": len(valid), "idle_avg_c": None, "light_avg_c": None, "heavy_avg_c": None, "warning": ""}
    idle = [t for t, u, _, _ in valid if u <= 10]
    light = [t for t, u, _, _ in valid if 10 < u <= 45]
    heavy = [t for t, u, _, _ in valid if u > 45]
    ratio = sum(1 for _, _, sw, hw in valid if sw or hw) / len(valid)
    avg = lambda xs: round(sum(xs) / len(xs), 1) if xs else None  # noqa: E731
    ia, la, ha = avg(idle), avg(light), avg(heavy)
    if (ia is not None and ia >= 70.0) or (la is not None and la >= 84.0) or (ha is not None and ha >= 93.0 and ratio >= 0.4):
        return {"status": "PASTE_DEGRADED", "samples": len(valid), "idle_avg_c": ia, "light_avg_c": la, "heavy_avg_c": ha, "warning": "Thermal paste likely worn or heatsink/fan obstructed — consider repasting"}
    if (ia is not None and ia >= 62.0) or (la is not None and la >= 78.0) or (ha is not None and ha >= 90.0):
        return {"status": "CHECK_COOLING", "samples": len(valid), "idle_avg_c": ia, "light_avg_c": la, "heavy_avg_c": ha, "warning": "Elevated load-temp curve — check fan airflow and monitor paste"}
    return {"status": "HEALTHY", "samples": len(valid), "idle_avg_c": ia, "light_avg_c": la, "heavy_avg_c": ha, "warning": ""}


def classify_nvidia_smi_error(
    returncode: Optional[int], stdout: str, stderr: str, binary_path: Optional[str] = None
) -> Tuple[str, str, str]:
    if binary_path is None:
        return (
            "MISSING_BINARY",
            "nvidia-smi not found in PATH",
            "Install NVIDIA drivers: Arch 'sudo pacman -S nvidia-utils' | Debian/Ubuntu 'sudo apt install nvidia-utils' | Fedora 'sudo dnf install xorg-x11-drv-nvidia'.",
        )
    combined = f"{stderr}\n{stdout}".strip()
    low = combined.lower()
    if returncode is None:
        return ("TIMEOUT", "nvidia-smi timed out (>5s)", "GPU driver or PCI bus may be hung. Check 'dmesg | grep -i nvidia' or reboot.")
    if "driver/library version mismatch" in low:
        return ("VERSION_MISMATCH", "NVIDIA driver/library version mismatch", "Driver updated without rebooting. Reboot to reload matching kernel modules.")
    if "failed to initialize nvml" in low or "nvidia-smi has failed" in low:
        return ("NVML_INIT_FAILED", "Failed to initialize NVML", "Check 'lsmod | grep nvidia', Secure Boot signing, or rebuild DKMS modules.")
    if "no devices were found" in low or "invalid gpu index" in low or "no supported devices" in low:
        return ("NO_DEVICES", "No matching NVIDIA GPU device found", "GPU may be powered off (Optimus/RTD3) or gpu_index is wrong. Check 'lspci | grep -i nvidia'.")
    if returncode == 0 and (len(stdout.strip().split(",")) < 10 or _parse_int(stdout.strip().split(",")[1]) is None):
        return ("BAD_OUTPUT", f"Unexpected nvidia-smi CSV output: {stdout.strip()[:100]!r}", "nvidia-smi may be incompatible or a wrapper script. Check 'which nvidia-smi'.")
    return ("QUERY_FAILED", f"nvidia-smi failed (exit {returncode}): {combined[:140] or 'no output'}", "Press [d] or run 'gpu-throttle-monitor --doctor' for full diagnostics.")


def candidate_state_files(explicit: Optional[Path]) -> List[Path]:
    if explicit is not None:
        return [explicit]
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/gpu-throttle-{os.getuid()}"
    return [Path("/run/gpu-throttle/state.json"), Path(xdg_runtime) / "gpu-throttle" / "state.json"]


def candidate_history_files() -> List[Path]:
    xdg_state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return [Path("/var/log/gpu-throttle/history.csv"), Path(xdg_state) / "gpu-throttle" / "history.csv"]


def seed_history(limit: int) -> Tuple[List[int], List[Tuple[float, Optional[int], bool, bool]]]:
    for path in candidate_history_files():
        if not path.is_file():
            continue
        try:
            with path.open("r", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            temps: List[int] = []
            curve: List[Tuple[float, Optional[int], bool, bool]] = []
            for row in rows[-limit:]:
                t = _parse_int(row.get("temp_c", ""))
                if t is not None:
                    temps.append(t)
                    u = _parse_int(row.get("gpu_util_pct", ""))
                    if u is not None:
                        sw = str(row.get("sw_thermal", "")).strip().lower() in ("1", "true", "yes")
                        hw = str(row.get("hw_thermal", "")).strip().lower() in ("1", "true", "yes")
                        curve.append((float(t), u, sw, hw))
            if temps:
                return temps, curve
        except OSError:
            continue
    return [], []


def load_daemon_state(explicit: Optional[Path]) -> Tuple[Optional[Dict], bool]:
    for path in candidate_state_files(explicit):
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                age = max(0.0, time.time() - path.stat().st_mtime)
                data["_state_file"] = str(path)
                data["_age_s"] = round(age, 1)
                return data, age < 15.0
            except (OSError, json.JSONDecodeError):
                continue
    return None, False


def query_telemetry(gpu_index: int = 0) -> Telemetry:
    smi_path = shutil.which("nvidia-smi")
    if not smi_path:
        code, summary, hint = classify_nvidia_smi_error(127, "", "", binary_path=None)
        raise RuntimeError(f"{code}: {summary}. {hint}")
    try:
        res = subprocess.run(
            [smi_path, "-i", str(gpu_index), f"--query-gpu={QUERY_FIELDS}", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5.0, check=False,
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
    app_res = subprocess.run(
        [smi_path, "-i", str(gpu_index), "--query-compute-apps=pid,process_name,used_memory", "--format=csv,noheader,nounits"],
        capture_output=True, text=True, timeout=5.0, check=False,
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
                    apps.append(ComputeApp(pid=pid, name=ap[1], used_mem_mib=ap[2] if len(ap) >= 3 else "N/A"))

    return Telemetry(
        timestamp=dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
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
        gpu_util_pct=_parse_int(parts[10]) if len(parts) >= 11 else None,
        mem_util_pct=_parse_int(parts[11]) if len(parts) >= 12 else None,
        apps=apps,
    )


def run_diagnostics(gpu_index: int = 0) -> List[Dict]:
    checks: List[Dict] = []

    def add(name: str, status: str, detail: str, hint: str = "") -> None:
        checks.append({"name": name, "status": status, "detail": detail, "hint": hint})

    add("Python runtime", "OK" if sys.version_info >= (3, 9) else "FAIL", f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")
    pci_n = 0
    for vendor in Path("/sys/bus/pci/devices").glob("*/vendor"):
        try:
            if vendor.read_text(encoding="utf-8").strip().lower() == "0x10de":
                pci_n += 1
        except OSError:
            continue
    add("NVIDIA PCI device", "OK" if pci_n > 0 else "WARN", f"{pci_n} device(s) (0x10de)")
    try:
        mods = {line.split()[0] for line in Path("/proc/modules").read_text(encoding="utf-8").splitlines() if line.strip()}
    except OSError:
        mods = set()
    if "nvidia" in mods:
        add("Kernel driver", "OK", "'nvidia' loaded")
    elif "nouveau" in mods:
        add("Kernel driver", "FAIL", "'nouveau' loaded instead of 'nvidia'", "Install proprietary NVIDIA driver & blacklist nouveau.")
    else:
        add("Kernel driver", "FAIL", "no NVIDIA module loaded", "Run 'sudo modprobe nvidia' or reinstall driver.")

    smi_path = shutil.which("nvidia-smi")
    if not smi_path:
        code, summary, hint = classify_nvidia_smi_error(127, "", "", binary_path=None)
        add("nvidia-smi", "FAIL", f"{code}: {summary}", hint)
        add("Telemetry query", "FAIL", "skipped (nvidia-smi missing)", hint)
    else:
        add("nvidia-smi", "OK", smi_path)
        try:
            res = subprocess.run([smi_path, "-i", str(gpu_index), f"--query-gpu={QUERY_FIELDS}", "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5.0, check=False)
            parts = [p.strip() for p in res.stdout.strip().splitlines()[0].split(",")] if res.stdout.strip() else []
            temp = _parse_int(parts[1]) if len(parts) >= 2 else None
            if res.returncode != 0 or len(parts) < 10 or temp is None:
                code, summary, hint = classify_nvidia_smi_error(res.returncode, res.stdout, res.stderr, smi_path)
                add("Telemetry query", "FAIL", f"{code}: {summary}", hint)
            else:
                util_s = f" | util {parts[10]}%" if len(parts) >= 11 else ""
                add("Telemetry query", "OK", f"{parts[0]} | {temp} C | {parts[2]} | GR {parts[3]}/{parts[4]} MHz{util_s}")
        except subprocess.TimeoutExpired:
            code, summary, hint = classify_nvidia_smi_error(None, "", "", smi_path)
            add("Telemetry query", "FAIL", f"{code}: {summary}", hint)

    cpu_t = read_cpu_package_temp()
    add("CPU sensor", "OK" if cpu_t is not None else "WARN", f"{cpu_t} C" if cpu_t is not None else "not found")

    th_st, th_detail, th_hint = _check_thermald(cpu_t)
    add("thermald", th_st, th_detail, th_hint)

    state, active = load_daemon_state(None)
    if state and active:
        add("Daemon state", "OK", f"{state.get('mode')} | profile={state.get('active_profile', 'balanced')} | age={state.get('_age_s')}s")
        paste = state.get("paste_health") or {}
        if paste:
            pst = "OK" if paste.get("status") in ("HEALTHY", "COLLECTING") else "WARN"
            add("Thermal paste", pst, f"{paste.get('status')} (idle={paste.get('idle_avg_c')}C, light={paste.get('light_avg_c')}C, heavy={paste.get('heavy_avg_c')}C)", paste.get("warning", ""))
    elif state:
        add("Daemon state", "WARN", f"STALE ({state.get('_age_s')}s ago)", "Check 'systemctl status gpu-throttle.service'.")
    else:
        add("Daemon state", "WARN", "no active daemon state found", "Start with 'sudo systemctl enable --now gpu-throttle.service'.")
    return checks


def print_diagnostics(checks: List[Dict], as_json: bool = False) -> int:
    has_fail = any(c["status"] == "FAIL" for c in checks)
    has_warn = any(c["status"] == "WARN" for c in checks)
    if as_json:
        print(json.dumps({"version": __version__, "overall": "FAIL" if has_fail else ("WARN" if has_warn else "OK"), "checks": checks}, indent=2))
    else:
        print(f"=== GPU-Throttle Diagnostics (v{__version__}) ===")
        for c in checks:
            print(f"  [{c['status']:<4}] {c['name']:<20} {c['detail']}")
            if c.get("hint"):
                print(f"         -> Hint: {c['hint']}")
        print(f"\nOverall: {'FAIL' if has_fail else ('WARN' if has_warn else 'OK')}")
    return 1 if has_fail else 0


def temp_color_ansi(temp_c: int) -> str:
    return RED if temp_c >= 90 else (YELLOW if temp_c >= 80 else GREEN)


def temp_pair(temp_c: int, start_t: float = 80.0, hard_t: float = 90.0) -> int:
    return CP_RED if temp_c >= hard_t else (CP_YELLOW if temp_c >= start_t else CP_GREEN)


def render_plain(tel: Telemetry, state: Optional[Dict], active: bool, history: Deque[int], use_color: bool = True) -> str:
    def c(code: str, text: str) -> str:
        return f"{code}{text}{RESET}" if use_color else text

    profile = (state or {}).get("active_profile", "balanced") if (state and active) else "n/a"
    util_s = f"{tel.gpu_util_pct}%" if tel.gpu_util_pct is not None else "N/A"
    lines = [
        c(BOLD + CYAN, f"=== GPU-Throttle Monitor v{__version__} — {tel.gpu_name} ==="),
        f"Time: {tel.timestamp}   CPU Pkg: {tel.cpu_temp_c if tel.cpu_temp_c is not None else 'N/A'} C   P-State: {tel.pstate}   GPU Util: {util_s}   Profile: {profile}",
        f"GPU Temp: {c(BOLD + temp_color_ansi(tel.temp_c), f'{tel.temp_c:3d} C')}   GR {tel.gr_clock_mhz}/{tel.gr_max_clock_mhz} MHz   MEM {tel.mem_clock_mhz}/{tel.mem_max_clock_mhz} MHz",
    ]
    if state and active:
        paste = state.get("paste_health") or {}
        cpu_tag, _ = _format_cpu_throttle_tag(state, active)
        lines.append(f"Daemon: {state.get('mode')} (cap={state.get('active_gr_cap_mhz') or 'none'} MHz, cpu={cpu_tag}, paste={paste.get('status', 'COLLECTING')})")
        if paste.get("warning"):
            lines.append(c(YELLOW, f"Warning: {paste['warning']}"))
    lines.append("Active GPU Compute Processes:")
    if not tel.apps:
        lines.append("  (none)")
    else:
        for app in tel.apps:
            lines.append(f"  PID {app.pid:>7} | {app.used_mem_mib:>6} MiB | {app.bottleneck:<13} | {app.name}")
    return "\n".join(lines)


def _safe_add(win: curses.window, y: int, x: int, text: str, attr: int = 0) -> None:
    try:
        max_y, max_x = win.getmaxyx()
        if 0 <= y < max_y and 0 <= x < max_x and max_x - x > 0:
            win.addnstr(y, x, text, max_x - x, attr)
    except curses.error:
        pass


def _safe_add_clipped(win: curses.window, y: int, x: int, right_limit: int, text: str, attr: int = 0) -> None:
    avail = right_limit - x
    if avail <= 0:
        return
    if len(text) > avail:
        text = text[: avail - 1] + "…" if avail > 1 else text[:1]
    _safe_add(win, y, x, text, attr)


def _draw_box(win: curses.window, top: int, left: int, height: int, width: int, title: str, border_attr: int) -> None:
    max_y, max_x = win.getmaxyx()
    if height < 3 or width < 6 or top >= max_y or left >= max_x:
        return
    right = min(left + width - 1, max_x - 1)
    bottom = min(top + height - 1, max_y - 1)
    w = right - left + 1
    if w < 4 or bottom - top < 2:
        return
    inner = "─" * (w - 2)
    _safe_add(win, top, left, "┌" + inner + "┐", border_attr)
    if title and w > 6:
        _safe_add(win, top, left + 2, f" {title[: w - 6]} ", curses.A_BOLD | curses.color_pair(CP_CYAN))
    for row in range(top + 1, bottom):
        _safe_add(win, row, left, "│", border_attr)
        _safe_add(win, row, right, "│", border_attr)
    _safe_add(win, bottom, left, "└" + inner + "┘", border_attr)


def _draw_bar(win: curses.window, y: int, x: int, width: int, fraction: float, fill_attr: int, empty_attr: int) -> None:
    if width <= 2:
        return
    filled = int(round(min(1.0, max(0.0, fraction)) * width))
    _safe_add(win, y, x, "█" * filled, fill_attr)
    _safe_add(win, y, x + filled, "░" * (width - filled), empty_attr)


def _init_colors() -> None:
    curses.start_color()
    try:
        curses.use_default_colors()
        bg = -1
    except curses.error:
        bg = curses.COLOR_BLACK
    curses.init_pair(CP_DEFAULT, curses.COLOR_WHITE, bg)
    curses.init_pair(CP_GREEN, curses.COLOR_GREEN, bg)
    curses.init_pair(CP_YELLOW, curses.COLOR_YELLOW, bg)
    curses.init_pair(CP_RED, curses.COLOR_RED, bg)
    curses.init_pair(CP_CYAN, curses.COLOR_CYAN, bg)
    curses.init_pair(CP_HEADER, curses.COLOR_BLACK, curses.COLOR_CYAN)
    curses.init_pair(CP_DIM, curses.COLOR_WHITE, bg)
    curses.init_pair(CP_BADGE_OK, curses.COLOR_BLACK, curses.COLOR_GREEN)
    curses.init_pair(CP_BADGE_WARN, curses.COLOR_BLACK, curses.COLOR_YELLOW)
    curses.init_pair(CP_BADGE_CRIT, curses.COLOR_WHITE, curses.COLOR_RED)


def _bottleneck_pair(label: str) -> int:
    if label in ("THERMAL-BOUND", "CPU-HIGH"):
        return CP_RED
    if label in ("CPU-BOUND", "CPU-ACTIVE"):
        return CP_YELLOW
    if label == "GPU-BOUND":
        return CP_CYAN
    if label == "BALANCED":
        return CP_GREEN
    return CP_DIM


def _draw_tui(
    stdscr: curses.window,
    tel: Optional[Telemetry],
    err: Optional[str],
    state: Optional[Dict],
    active: bool,
    history: Deque[int],
    curve_paste: Dict,
    interval_s: float,
    paused: bool,
    notice: str = "",
    proc_mode: str = "gpu+cpu",
    sort_key: str = "vram",
    sort_desc: bool = True,
    display_apps: Optional[List[ComputeApp]] = None,
) -> Tuple[int, int, int]:
    stdscr.erase()
    max_y, max_x = stdscr.getmaxyx()
    if max_y < 14 or max_x < 48:
        _safe_add(stdscr, 0, 0, "Terminal too small (need >= 48x14).", curses.A_BOLD | curses.color_pair(CP_YELLOW))
        if tel:
            _safe_add(stdscr, 2, 0, f"GPU Temp: {tel.temp_c} C | P-State: {tel.pstate}")
        _safe_add(stdscr, 4, 0, "Press 'q' to quit.")
        stdscr.refresh()
        return (0, 0, 0)

    thresholds = (state or {}).get("thresholds") or {}
    release_t = float(thresholds.get("release_temp_c", 77))
    start_t = float(thresholds.get("start_temp_c", 80))
    hard_t = float(thresholds.get("hard_temp_c", 90))
    crit_t = float(thresholds.get("critical_temp_c", 94))
    prof_name = str((state or {}).get("active_profile", "balanced")) if (state and active) else "default"

    border_attr = curses.color_pair(CP_CYAN) | curses.A_DIM
    dim_attr = curses.color_pair(CP_DIM) | curses.A_DIM
    hdr_attr = curses.color_pair(CP_HEADER) | curses.A_BOLD

    _safe_add(stdscr, 0, 0, " " * max_x, hdr_attr)
    gpu_label = tel.gpu_name if tel else "NVIDIA GPU"
    if state and active:
        mode = str(state.get("mode", "UNKNOWN"))
        b_attr = curses.color_pair(CP_BADGE_OK if mode == "NORMAL" else (CP_BADGE_WARN if mode == "THROTTLING" else CP_BADGE_CRIT)) | curses.A_BOLD
    elif state:
        mode, b_attr = "STALE", curses.color_pair(CP_BADGE_WARN) | curses.A_BOLD
    else:
        mode, b_attr = "OFFLINE", curses.color_pair(CP_BADGE_CRIT) | curses.A_BOLD

    badge = f" {mode} "
    right_info = f"{tel.timestamp}  " if tel else ""
    if max_x > len(badge) + len(right_info) + 50:
        _safe_add_clipped(stdscr, 0, 1, max_x - len(right_info) - len(badge) - 2, f"GPU-THROTTLE v{__version__} • {gpu_label} [{prof_name}]", hdr_attr)
        _safe_add(stdscr, 0, max_x - len(right_info) - len(badge) - 1, badge, b_attr)
        _safe_add(stdscr, 0, max_x - len(right_info), right_info, hdr_attr)
    else:
        _safe_add_clipped(stdscr, 0, 1, max_x - len(badge) - 2, f"GPU-THROTTLE v{__version__} [{prof_name}]", hdr_attr)
        _safe_add(stdscr, 0, max_x - len(badge) - 1, badge, b_attr)

    if err and not tel:
        _safe_add_clipped(stdscr, 2, 2, max_x - 2, "Backend / Telemetry Error", curses.A_BOLD | curses.color_pair(CP_RED))
        _safe_add_clipped(stdscr, 4, 2, max_x - 2, err, curses.color_pair(CP_YELLOW))
        _safe_add_clipped(stdscr, max_y - 1, 1, max_x - 1, "[d] Diagnostics  [r] Retry  [q] Quit", dim_attr)
        stdscr.refresh()
        return (0, 0, 0)

    assert tel is not None
    panel_left, panel_w = 1, max_x - 2
    inner_left, inner_right = panel_left + 2, panel_left + panel_w - 2
    bar_x, right_col_w = 24, 18
    right_col_x = inner_right - right_col_w
    bar_w = max(6, right_col_x - bar_x - 2)

    # 1. Thermals, GPU Util & Paste Health
    therm_h = 9 if max_y < 29 else 10
    _draw_box(stdscr, 2, panel_left, therm_h, panel_w, "Thermals, Load & Paste Health", border_attr)

    gp_pair = curses.color_pair(temp_pair(tel.temp_c, start_t, hard_t))
    _safe_add(stdscr, 3, inner_left, "GPU Temp", curses.A_BOLD)
    _safe_add(stdscr, 3, 13, f"{tel.temp_c:3d} °C", curses.A_BOLD | gp_pair)
    _draw_bar(stdscr, 3, bar_x, bar_w, (tel.temp_c - 35.0) / 65.0, gp_pair, dim_attr)
    _safe_add_clipped(stdscr, 3, right_col_x, inner_right, f"P-State: {tel.pstate}", curses.A_BOLD)

    cpu_str = f"{tel.cpu_temp_c:3d} °C" if tel.cpu_temp_c is not None else "  N/A "
    cpu_pair = curses.color_pair(temp_pair(tel.cpu_temp_c, 85, 95)) if tel.cpu_temp_c is not None else dim_attr
    _safe_add(stdscr, 4, inner_left, "CPU Pkg ", curses.A_BOLD)
    _safe_add(stdscr, 4, 13, cpu_str, curses.A_BOLD | cpu_pair)
    if tel.cpu_temp_c is not None:
        _draw_bar(stdscr, 4, bar_x, bar_w, (tel.cpu_temp_c - 35.0) / 65.0, cpu_pair, dim_attr)
    _safe_add_clipped(stdscr, 4, right_col_x, inner_right, f"Lim:{release_t:.0f}/{start_t:.0f}/{hard_t:.0f}/{crit_t:.0f}", dim_attr)

    util = tel.gpu_util_pct if tel.gpu_util_pct is not None else 0
    u_pair = curses.color_pair(CP_CYAN if util < 85 else CP_YELLOW)
    _safe_add(stdscr, 5, inner_left, "GPU Load", curses.A_BOLD)
    _safe_add(stdscr, 5, 13, f"{util:3d} % " if tel.gpu_util_pct is not None else "  N/A ", curses.A_BOLD | u_pair)
    _draw_bar(stdscr, 5, bar_x, bar_w, util / 100.0, u_pair, dim_attr)
    paste = ((state or {}).get("paste_health") if (state and active) else None) or curve_paste
    p_status = paste.get("status", "COLLECTING")
    p_pair = CP_GREEN if p_status == "HEALTHY" else (CP_YELLOW if p_status in ("CHECK_COOLING", "COLLECTING") else CP_RED)
    p_short = {"HEALTHY": "PASTE OK", "CHECK_COOLING": "CHECK COOL", "PASTE_DEGRADED": "PASTE WORN!", "COLLECTING": "LEARNING"}.get(p_status, p_status)
    _safe_add_clipped(stdscr, 5, right_col_x, inner_right, f"Cool: {p_short}", curses.color_pair(p_pair) | curses.A_BOLD)

    if history:
        lo_h, hi_h, avg_h = min(history), max(history), sum(history) / len(history)
        _safe_add(stdscr, 7, inner_left, "History ", curses.A_BOLD)
        _safe_add_clipped(stdscr, 7, 13, inner_right, f"min {lo_h:2d}  avg {avg_h:4.1f}  max {hi_h:2d} °C  ({len(history)} samples)", dim_attr)
        spark_w = max(8, inner_right - inner_left)
        sx = inner_left
        for v in list(history)[-spark_w:]:
            idx = min(len(SPARK_CHARS) - 1, int(round(min(1.0, max(0.0, (v - 40.0) / 60.0)) * (len(SPARK_CHARS) - 1))))
            _safe_add(stdscr, 8, sx, SPARK_CHARS[idx], curses.color_pair(temp_pair(v, start_t, hard_t)))
            sx += 1
        if therm_h >= 10:
            warn_msg = paste.get("warning") or f"Curve idle={paste.get('idle_avg_c')}C  light={paste.get('light_avg_c')}C  heavy={paste.get('heavy_avg_c')}C"
            _safe_add_clipped(stdscr, 9, inner_left, inner_right, warn_msg, curses.color_pair(CP_RED if p_status == "PASTE_DEGRADED" else (CP_YELLOW if p_status == "CHECK_COOLING" else CP_DIM)) | (0 if p_status in ("HEALTHY", "COLLECTING") else curses.A_BOLD))

    # 2. Clocks & Throttle Control
    clk_top, clk_h = 2 + therm_h, 6
    _draw_box(stdscr, clk_top, panel_left, clk_h, panel_w, "Clocks & Throttle Control", border_attr)

    gr_cur, gr_max = tel.gr_clock_mhz or 0, tel.gr_max_clock_mhz or 1911
    gr_cap = (state or {}).get("active_gr_cap_mhz") if (state and active) else None
    gr_attr = curses.color_pair(CP_YELLOW if gr_cap else CP_CYAN)
    _safe_add(stdscr, clk_top + 1, inner_left, "Graphics", curses.A_BOLD)
    _safe_add(stdscr, clk_top + 1, 13, f"{gr_cur:4d}/{gr_max:<4d}", gr_attr | curses.A_BOLD)
    _draw_bar(stdscr, clk_top + 1, bar_x, bar_w, gr_cur / max(1, gr_max), gr_attr, dim_attr)
    _safe_add_clipped(stdscr, clk_top + 1, right_col_x, inner_right, f"Cap: {str(gr_cap) + ' MHz' if gr_cap else 'none'}", curses.color_pair(CP_YELLOW) if gr_cap else dim_attr)

    mem_cur, mem_max = tel.mem_clock_mhz or 0, tel.mem_max_clock_mhz or 3004
    mem_cap = (state or {}).get("active_mem_cap_mhz") if (state and active) else None
    mem_attr = curses.color_pair(CP_YELLOW if mem_cap else CP_CYAN)
    _safe_add(stdscr, clk_top + 2, inner_left, "Memory  ", curses.A_BOLD)
    _safe_add(stdscr, clk_top + 2, 13, f"{mem_cur:4d}/{mem_max:<4d}", mem_attr | curses.A_BOLD)
    _draw_bar(stdscr, clk_top + 2, bar_x, bar_w, mem_cur / max(1, mem_max), mem_attr, dim_attr)
    _safe_add_clipped(stdscr, clk_top + 2, right_col_x, inner_right, f"Cap: {str(mem_cap) + ' MHz' if mem_cap else 'none'}", curses.color_pair(CP_YELLOW) if mem_cap else dim_attr)

    flags_row, fx, any_flag = clk_top + 3, 13, False
    _safe_add(stdscr, flags_row, inner_left, "HW/SW   ", curses.A_BOLD)
    for label, flag_on, f_pair in (("SW_THERMAL", tel.sw_thermal_active, CP_YELLOW), ("HW_THERMAL", tel.hw_thermal_active, CP_RED), ("SW_POWER_CAP", tel.sw_power_cap_active, CP_DIM)):
        if flag_on:
            any_flag = True
            _safe_add_clipped(stdscr, flags_row, fx, inner_right, label, curses.color_pair(f_pair) | curses.A_BOLD)
            fx += len(label) + 2
    if not any_flag:
        _safe_add_clipped(stdscr, flags_row, fx, inner_right, "NONE", curses.color_pair(CP_GREEN) | curses.A_BOLD)

    if state and active:
        cpu_tag, cpu_level = _format_cpu_throttle_tag(state, active)
        line_attr = dim_attr
        if notice:
            info_text = notice
            line_attr = curses.color_pair(CP_YELLOW if "Denied" in notice or "Permission" in notice else CP_CYAN) | curses.A_BOLD
        else:
            info_text = (
                f"Daemon: {state.get('run_mode', 'multi-user')} • clamp={'on' if state.get('clock_clamp_available', True) else 'fallback'}"
                f" • duty={float(state.get('pause_fraction', 0)):.0%} • CPU:{cpu_tag} • {state.get('reason', '')}"
            )
            if cpu_level == "hot":
                line_attr = curses.color_pair(CP_RED) | curses.A_BOLD
            elif cpu_level == "warn":
                line_attr = curses.color_pair(CP_YELLOW)
        _safe_add_clipped(stdscr, clk_top + 4, inner_left, inner_right, info_text, line_attr)
    elif state:
        _safe_add_clipped(stdscr, clk_top + 4, inner_left, inner_right, f"Daemon STALE ({state.get('_age_s', '?')}s ago) — check systemctl status gpu-throttle.service", curses.color_pair(CP_YELLOW))
    else:
        _safe_add_clipped(stdscr, clk_top + 4, inner_left, inner_right, "Daemon offline — run: sudo systemctl enable --now gpu-throttle.service", curses.color_pair(CP_RED))

    # 3. Processes (GPU or GPU+CPU) with htop-style click/tap sorting
    proc_top = clk_top + clk_h
    proc_h = max(3, max_y - proc_top - 1)
    paused_set = set(int(p) for p in ((state or {}).get("paused_pids") or [])) if (state and active) else set()
    rows_to_show = display_apps if display_apps is not None else list(tel.apps)
    mode_label = "GPU+CPU" if proc_mode == "gpu+cpu" else "GPU"
    if panel_w >= 62:
        box_title = f"Processes [{mode_label}] ({len(rows_to_show)}) — tap header to sort"
    else:
        box_title = f"Processes [{mode_label}] ({len(rows_to_show)})"
    _draw_box(stdscr, proc_top, panel_left, proc_h, panel_w, box_title, border_attr)
    if proc_h >= 4:
        arrow = "▼" if sort_desc else "▲"
        hdr_base = curses.A_BOLD | curses.color_pair(CP_CYAN)
        hdr_active = curses.A_REVERSE | curses.A_BOLD | curses.color_pair(CP_CYAN)
        for key, label, col_off, col_w in PROC_COLUMNS:
            text = f"{label}{arrow}" if key == sort_key else label
            if key in ("pid", "vram", "cpu"):
                cell = f"{text:>{col_w}}"
            elif key == "name":
                cell = text
            else:
                cell = f"{text:<{col_w}}"
            _safe_add_clipped(
                stdscr,
                proc_top + 1,
                inner_left + col_off,
                inner_right,
                cell,
                hdr_active if key == sort_key else hdr_base,
            )
        max_rows = proc_h - 3
        if not rows_to_show:
            if max_rows >= 1:
                empty_msg = "(no active GPU compute processes)" if proc_mode == "gpu" else "(no active processes)"
                _safe_add_clipped(stdscr, proc_top + 2, inner_left, inner_right, empty_msg, dim_attr)
        else:
            for idx, app in enumerate(rows_to_show[:max_rows]):
                row_y = proc_top + 2 + idx
                vram_s = app.used_mem_mib if app.source == "GPU" else "CPU"
                cpu_s = f"{app.cpu_pct:4.0f}%" if app.cpu_pct is not None else "  N/A"
                is_p = app.pid in paused_set
                st_label = "PAUSED" if is_p else "RUN"
                vram_attr = curses.color_pair(CP_CYAN) if app.source == "GPU" else dim_attr
                _safe_add_clipped(stdscr, row_y, inner_left, inner_right, f"{app.pid:>7} ")
                _safe_add_clipped(stdscr, row_y, inner_left + 8, inner_right, f"{vram_s:>6}", vram_attr)
                _safe_add_clipped(stdscr, row_y, inner_left + 15, inner_right, f"{cpu_s:>5}")
                _safe_add_clipped(stdscr, row_y, inner_left + 22, inner_right, f"{app.bottleneck:<13}", curses.color_pair(_bottleneck_pair(app.bottleneck)) | curses.A_BOLD)
                _safe_add_clipped(stdscr, row_y, inner_left + 36, inner_right, f"{st_label:<7}", curses.color_pair(CP_RED if is_p else CP_GREEN) | curses.A_BOLD)
                _safe_add_clipped(stdscr, row_y, inner_left + 44, inner_right, app.name)

    # Footer bar
    footer_attr = curses.color_pair(CP_HEADER)
    _safe_add(stdscr, max_y - 1, 0, " " * max_x, footer_attr)
    status_tag = "PAUSED" if paused else f"{interval_s:.1f}s"
    left_keys = " [q]Quit [m]Mode [s]Sort [S]Rev [c]CPU [f]Prof [d]Diag [p]Pause [r]Ref"
    right_tag = f"{status_tag} "
    if max_x >= len(left_keys) + len(right_tag) + 1:
        _safe_add(stdscr, max_y - 1, 0, left_keys, footer_attr | curses.A_BOLD)
        _safe_add(stdscr, max_y - 1, max_x - len(right_tag), right_tag, footer_attr)
    else:
        _safe_add_clipped(stdscr, max_y - 1, 0, max_x - len(right_tag) - 1, " [q]Q [m]M [s]S [c]CPU [d]D [f]F", footer_attr | curses.A_BOLD)
        _safe_add(stdscr, max_y - 1, max(0, max_x - len(right_tag)), right_tag, footer_attr)
    stdscr.refresh()
    return (proc_top, proc_top + 1, inner_left)


def _draw_diagnostics(stdscr: curses.window, checks: List[Dict]) -> None:
    stdscr.erase()
    max_y, max_x = stdscr.getmaxyx()
    hdr_attr = curses.color_pair(CP_HEADER) | curses.A_BOLD
    border_attr = curses.color_pair(CP_CYAN) | curses.A_DIM
    dim_attr = curses.color_pair(CP_DIM) | curses.A_DIM
    _safe_add(stdscr, 0, 0, " " * max_x, hdr_attr)
    _safe_add_clipped(stdscr, 0, 1, max_x - 2, f"GPU-THROTTLE v{__version__} • Backend & System Diagnostics", hdr_attr)
    panel_w, panel_h = max(10, max_x - 2), max(5, max_y - 3)
    inner_right = panel_w - 1
    _draw_box(stdscr, 2, 1, panel_h, panel_w, "Backend & System Diagnostics", border_attr)
    row, max_row = 3, 2 + panel_h - 1
    for c in checks:
        if row >= max_row:
            break
        st = c["status"]
        s_pair = CP_GREEN if st == "OK" else (CP_YELLOW if st == "WARN" else CP_RED)
        _safe_add_clipped(stdscr, row, 3, inner_right, f"[{st:<4}]", curses.color_pair(s_pair) | curses.A_BOLD)
        _safe_add_clipped(stdscr, row, 10, inner_right, f"{c['name']}: {c['detail']}")
        row += 1
        if c.get("hint") and row < max_row:
            _safe_add_clipped(stdscr, row, 10, inner_right, f"-> {c['hint']}", dim_attr)
            row += 1
    footer_attr = curses.color_pair(CP_HEADER)
    _safe_add(stdscr, max_y - 1, 0, " " * max_x, footer_attr)
    _safe_add_clipped(stdscr, max_y - 1, 0, max_x - 1, " [d/Esc] Back  [r] Re-run  [q] Quit", footer_attr | curses.A_BOLD)
    stdscr.refresh()


def _draw_profiles(stdscr: curses.window, profiles: Dict[str, Dict[str, float]], names: List[str], selected: int, active_name: str, msg: str) -> None:
    stdscr.erase()
    max_y, max_x = stdscr.getmaxyx()
    hdr_attr = curses.color_pair(CP_HEADER) | curses.A_BOLD
    border_attr = curses.color_pair(CP_CYAN) | curses.A_DIM
    dim_attr = curses.color_pair(CP_DIM) | curses.A_DIM
    _safe_add(stdscr, 0, 0, " " * max_x, hdr_attr)
    _safe_add_clipped(stdscr, 0, 1, max_x - 2, f"GPU-THROTTLE v{__version__} • Thermal Profiles", hdr_attr)
    panel_w, panel_h = max(10, max_x - 2), max(6, max_y - 3)
    inner_right = panel_w - 1
    _draw_box(stdscr, 2, 1, panel_h, panel_w, "Profiles (Built-in & Custom)", border_attr)
    _safe_add_clipped(stdscr, 3, 3, inner_right, f"  {'NAME':<14} {'REL/START/HARD/CRIT (C)':<24} GR CAP (MHz)", curses.A_BOLD | curses.color_pair(CP_CYAN))
    row = 4
    for idx, name in enumerate(names):
        if row >= 2 + panel_h - 2:
            break
        p = profiles[name]
        mark = "*" if name == active_name else " "
        line = f"{mark} {name:<14} {p['release_temp_c']:.0f}/{p['start_temp_c']:.0f}/{p['hard_temp_c']:.0f}/{p['critical_temp_c']:.0f} C              {int(p['start_cap_mhz'])}->{int(p['hard_cap_mhz'])}->{int(p['critical_cap_mhz'])}"
        attr = (curses.A_REVERSE | curses.A_BOLD) if idx == selected else (curses.color_pair(CP_GREEN) if name == active_name else 0)
        _safe_add_clipped(stdscr, row, 3, inner_right, line, attr)
        row += 1
    if msg:
        _safe_add_clipped(stdscr, 2 + panel_h - 2, 3, inner_right, msg, curses.color_pair(CP_YELLOW) | curses.A_BOLD)
    footer_attr = curses.color_pair(CP_HEADER)
    _safe_add(stdscr, max_y - 1, 0, " " * max_x, footer_attr)
    _safe_add_clipped(stdscr, max_y - 1, 0, max_x - 1, " [Up/Down] Select  [Enter] Activate  [n] New Custom  [f/Esc] Back  [q] Quit", footer_attr | curses.A_BOLD)
    stdscr.refresh()


def _prompt_line(stdscr: curses.window, y: int, prompt: str, default: str = "") -> Optional[str]:
    curses.echo()
    try:
        curses.curs_set(1)
    except curses.error:
        pass
    stdscr.nodelay(False)
    max_y, max_x = stdscr.getmaxyx()
    _safe_add(stdscr, y, 0, " " * max_x, curses.color_pair(CP_HEADER))
    full = f" {prompt} [{default}]: " if default else f" {prompt}: "
    _safe_add_clipped(stdscr, y, 0, max_x - 2, full, curses.color_pair(CP_HEADER) | curses.A_BOLD)
    try:
        raw = stdscr.getstr(y, min(len(full), max_x - 2), 40).decode("utf-8", errors="ignore").strip()
    except curses.error:
        raw = ""
    finally:
        curses.noecho()
        stdscr.nodelay(True)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
    return raw or default


def run_tui(args: argparse.Namespace) -> int:
    def _main(stdscr: curses.window) -> int:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.nodelay(True)
        stdscr.keypad(True)
        try:
            curses.mousemask(curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED)
        except curses.error:
            pass
        _init_colors()

        seeded_temps, seeded_curve = seed_history(max(10, args.history))
        history: Deque[int] = deque(seeded_temps, maxlen=max(10, args.history))
        curve: Deque[Tuple[float, Optional[int], bool, bool]] = deque(seeded_curve, maxlen=600)
        proc_prev: Dict[int, Tuple[int, float]] = {}
        cpu_proc_prev: Dict[int, Tuple[int, float]] = {}
        cpu_apps: List[ComputeApp] = []
        clk_tck = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100

        interval = max(0.5, min(5.0, float(args.interval)))
        paused, view = False, "main"  # main | diag | profiles
        proc_mode, sort_key, sort_desc = "gpu+cpu", "vram", True
        proc_layout = (0, 0, 3)  # (proc_top, proc_header_y, inner_left)
        diag_checks: Optional[List[Dict]] = None
        profiles = load_profiles()
        prof_names = sorted(profiles)
        prof_sel, prof_msg = 0, ""
        notice_msg, notice_until = "", 0.0
        last_poll, tel, err, state, active, dirty = 0.0, None, None, None, False, True

        while True:
            if view == "diag":
                if diag_checks is None:
                    diag_checks = run_diagnostics(args.gpu_index)
                    dirty = True
                if dirty:
                    _draw_diagnostics(stdscr, diag_checks)
                    dirty = False
            elif view == "profiles":
                if dirty:
                    act = str((state or {}).get("active_profile", "balanced"))
                    _draw_profiles(stdscr, profiles, prof_names, prof_sel, act, prof_msg)
                    dirty = False
            else:
                now = time.monotonic()
                if (not paused and (now - last_poll) >= interval) or (tel is None and err is None):
                    try:
                        tel = query_telemetry(args.gpu_index)
                        err = None
                        history.append(tel.temp_c)
                        curve.append((float(tel.temp_c), tel.gpu_util_pct, tel.sw_thermal_active, tel.hw_thermal_active))
                        state, active = load_daemon_state(args.state_file)
                        dmode = str((state or {}).get("mode", "NORMAL")) if (state and active) else "NORMAL"
                        for app in tel.apps:
                            jf = _read_proc_jiffies(app.pid)
                            pv = proc_prev.get(app.pid)
                            if jf is not None:
                                if pv is not None and (now - pv[1]) > 0.05:
                                    app.cpu_pct = round(max(0.0, 100.0 * (jf - pv[0]) / (clk_tck * (now - pv[1]))), 1)
                                proc_prev[app.pid] = (jf, now)
                            app.bottleneck = classify_bottleneck(tel.gpu_util_pct, app.cpu_pct, tel.sw_thermal_active, tel.hw_thermal_active, dmode)
                        gpu_pids = {app.pid for app in tel.apps}
                        cpu_apps = _scan_cpu_processes(cpu_proc_prev, now, clk_tck, gpu_pids, limit=25)
                    except Exception as exc:
                        err = str(exc)
                        state, active = load_daemon_state(args.state_file)
                    last_poll = now
                    dirty = True

                if dirty:
                    active_notice = notice_msg if time.monotonic() < notice_until else ""
                    paused_set = set(int(p) for p in ((state or {}).get("paused_pids") or [])) if (state and active) else set()
                    combined = list(tel.apps) if tel else []
                    if proc_mode == "gpu+cpu":
                        combined.extend(cpu_apps)
                    display_apps = sort_processes(combined, sort_key=sort_key, reverse=sort_desc, paused_pids=paused_set)
                    proc_layout = _draw_tui(
                        stdscr, tel, err, state, active, history,
                        analyze_thermal_paste(list(curve)), interval, paused, active_notice,
                        proc_mode=proc_mode, sort_key=sort_key, sort_desc=sort_desc, display_apps=display_apps,
                    )
                    dirty = False

            try:
                ch = stdscr.getch()
            except curses.error:
                ch = -1
            if ch == -1:
                time.sleep(0.05)
                continue
            if ch in (ord("q"), ord("Q")):
                return 0
            if ch == 27:
                if view != "main":
                    view = "main"
                    dirty = True
                else:
                    return 0
            elif ch in (ord("d"), ord("D")):
                view = "main" if view == "diag" else "diag"
                diag_checks = None if view == "diag" else diag_checks
                dirty = True
            elif ch in (ord("f"), ord("F")):
                view = "main" if view == "profiles" else "profiles"
                if view == "profiles":
                    profiles = load_profiles()
                    prof_names = sorted(profiles)
                    prof_sel = min(prof_sel, max(0, len(prof_names) - 1))
                    prof_msg = ""
                dirty = True
            elif view == "profiles":
                if ch == curses.KEY_UP:
                    prof_sel = (prof_sel - 1) % max(1, len(prof_names))
                    dirty = True
                elif ch == curses.KEY_DOWN:
                    prof_sel = (prof_sel + 1) % max(1, len(prof_names))
                    dirty = True
                elif ch in (10, 13, curses.KEY_ENTER) and prof_names:
                    ok, msg = activate_profile(prof_names[prof_sel], args.state_file)
                    prof_msg = msg if ok else f"Error: {msg}"
                    dirty = True
                elif ch in (ord("n"), ord("N")):
                    my, _ = stdscr.getmaxyx()
                    name = (_prompt_line(stdscr, my - 1, "Profile name", "custom1") or "").strip()
                    if name:
                        try:
                            s_t = float(_prompt_line(stdscr, my - 1, "Start temp C", "78"))
                            h_t = float(_prompt_line(stdscr, my - 1, "Hard temp C", "88"))
                            c_t = float(_prompt_line(stdscr, my - 1, "Crit temp C", "93"))
                            s_m = int(_prompt_line(stdscr, my - 1, "Start GR MHz", "1400"))
                            h_m = int(_prompt_line(stdscr, my - 1, "Hard GR MHz", "550"))
                            data = {
                                "release_temp_c": s_t - 3.0,
                                "start_temp_c": s_t,
                                "hard_temp_c": h_t,
                                "critical_temp_c": c_t,
                                "critical_release_temp_c": h_t - 4.0,
                                "start_cap_mhz": s_m,
                                "hard_cap_mhz": h_m,
                                "critical_cap_mhz": max(150, min(h_m, 300)),
                            }
                            ok, msg = save_custom_profile(name, data)
                            prof_msg = msg if ok else f"Invalid: {msg}"
                            if ok:
                                profiles = load_profiles()
                                prof_names = sorted(profiles)
                                prof_sel = prof_names.index(name)
                        except ValueError:
                            prof_msg = "Invalid number entered."
                    dirty = True
            elif ch == curses.KEY_MOUSE and view == "main":
                try:
                    _mid, mx, my, _mz, bstate = curses.getmouse()
                except curses.error:
                    continue
                if bstate & (curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED):
                    proc_top_y, proc_hdr_y, p_inner_left = proc_layout
                    if my == proc_hdr_y and proc_hdr_y > 0:
                        col = column_at_x(mx, p_inner_left)
                        if col:
                            if col == sort_key:
                                sort_desc = not sort_desc
                            else:
                                sort_key = col
                                sort_desc = col in ("vram", "cpu")
                            dirty = True
                    elif my == proc_top_y and proc_top_y > 0:
                        proc_mode = "gpu" if proc_mode == "gpu+cpu" else "gpu+cpu"
                        dirty = True
            elif ch in (ord("m"), ord("M")) and view == "main":
                proc_mode = "gpu" if proc_mode == "gpu+cpu" else "gpu+cpu"
                notice_msg = f"Process view: {'GPU+CPU' if proc_mode == 'gpu+cpu' else 'GPU only'}"
                notice_until = time.monotonic() + 2.5
                dirty = True
            elif ch == ord("s") and view == "main":
                nxt = (PROC_SORT_ORDER.index(sort_key) + 1) % len(PROC_SORT_ORDER) if sort_key in PROC_SORT_ORDER else 0
                sort_key = PROC_SORT_ORDER[nxt]
                sort_desc = sort_key in ("vram", "cpu")
                dirty = True
            elif ch in (ord("S"), ord("i"), ord("I")) and view == "main":
                sort_desc = not sort_desc
                dirty = True
            elif ch in (ord("p"), ord("P"), ord(" ")) and view == "main":
                paused = not paused
                dirty = True
            elif ch in (ord("c"), ord("C")) and view == "main":
                cur_on = bool(((state or {}).get("cpu_throttle") or {}).get("enabled", False))
                ok, msg = toggle_cpu_throttle(not cur_on, args.state_file)
                notice_msg = msg if ok else f"Error: {msg}"
                notice_until = time.monotonic() + 4.0
                if ok and state is not None:
                    cpu_d = dict(state.get("cpu_throttle") or {})
                    cpu_d["enabled"] = not cur_on
                    state["cpu_throttle"] = cpu_d
                dirty = True
            elif ch in (ord("+"), ord("=")) and view == "main":
                interval = max(0.5, round(interval - 0.5, 1))
                dirty = True
            elif ch in (ord("-"), ord("_")) and view == "main":
                interval = min(5.0, round(interval + 0.5, 1))
                dirty = True
            elif ch in (ord("r"), ord("R")):
                if view == "diag":
                    diag_checks = None
                else:
                    last_poll = 0.0
                    paused = False
                dirty = True
            elif ch == curses.KEY_RESIZE:
                dirty = True

    return curses.wrapper(_main)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Monitor NVIDIA MX230 and gpu-throttle status")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--doctor", action="store_true", help="Run backend/driver/nvidia-smi diagnostics and exit")
    parser.add_argument("--list-profiles", action="store_true", help="List available profiles and exit")
    parser.add_argument("--watch", action="store_true", help="Launch live full-screen curses TUI")
    parser.add_argument("--plain", action="store_true", help="Use plain ANSI output instead of curses TUI")
    parser.add_argument("--interval", type=float, default=1.0, help="Refresh interval in seconds (0.5-5.0)")
    parser.add_argument("--once", action="store_true", help="Print one snapshot and exit")
    parser.add_argument("--json", action="store_true", help="Print snapshot/diagnostics/profiles as JSON and exit")
    parser.add_argument("--history", type=int, default=300, help="Temperature history window size")
    parser.add_argument("--gpu-index", type=int, default=0, help="GPU index")
    parser.add_argument("--state-file", type=Path, default=None, help="Explicit state.json path")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    if args.list_profiles:
        profs = load_profiles()
        if args.json:
            print(json.dumps(profs, indent=2))
        else:
            for name, p in sorted(profs.items()):
                print(f"  {name:<14} {p['release_temp_c']:.0f}/{p['start_temp_c']:.0f}/{p['hard_temp_c']:.0f}/{p['critical_temp_c']:.0f} C   GR {int(p['start_cap_mhz'])}->{int(p['hard_cap_mhz'])}->{int(p['critical_cap_mhz'])} MHz")
        return 0
    if args.doctor:
        return print_diagnostics(run_diagnostics(args.gpu_index), as_json=args.json)

    wants_once = args.once or args.json or args.plain or not sys.stdout.isatty()
    if (args.watch and not args.plain and not args.json and not args.once and sys.stdout.isatty()) or (not wants_once and not args.watch):
        try:
            return run_tui(args)
        except KeyboardInterrupt:
            return 0

    history: Deque[int] = deque(maxlen=max(5, args.history))
    use_color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    while True:
        tel = query_telemetry(args.gpu_index)
        state, active = load_daemon_state(args.state_file)
        history.append(tel.temp_c)
        if args.json:
            print(json.dumps({
                "version": __version__,
                "gpu_name": tel.gpu_name,
                "timestamp": tel.timestamp,
                "temp_c": tel.temp_c,
                "cpu_temp_c": tel.cpu_temp_c,
                "gpu_util_pct": tel.gpu_util_pct,
                "mem_util_pct": tel.mem_util_pct,
                "pstate": tel.pstate,
                "gr_clock_mhz": tel.gr_clock_mhz,
                "gr_max_clock_mhz": tel.gr_max_clock_mhz,
                "mem_clock_mhz": tel.mem_clock_mhz,
                "mem_max_clock_mhz": tel.mem_max_clock_mhz,
                "daemon_active": active,
                "daemon_state": state,
                "apps": [dataclasses.asdict(a) for a in tel.apps],
            }, indent=2), flush=True)
        else:
            print(render_plain(tel, state, active, history, use_color=use_color), flush=True)
        if not args.watch or args.once or args.json:
            break
        time.sleep(max(0.2, args.interval))
    return 0


if __name__ == "__main__":
    sys.exit(main())
