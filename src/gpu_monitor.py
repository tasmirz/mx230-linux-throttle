#!/usr/bin/env python3
"""Standalone flicker-free curses TUI and CLI monitor for NVIDIA MX230 + gpu-throttle."""

from __future__ import annotations

import argparse
from collections import deque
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
from typing import Deque, Dict, List, Optional, Tuple

__version__ = "0.3.0"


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


RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
CYAN = "\033[36m"

SPARK_CHARS = "▁▂▃▄▅▆▇█"

# Curses color pair IDs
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


def classify_nvidia_smi_error(
    returncode: Optional[int],
    stdout: str,
    stderr: str,
    binary_path: Optional[str] = None,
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
        return (
            "TIMEOUT",
            "nvidia-smi timed out (>5s)",
            "GPU driver or PCI bus may be hung. Check 'dmesg | grep -i nvidia' or reboot.",
        )
    if "driver/library version mismatch" in low:
        return (
            "VERSION_MISMATCH",
            "NVIDIA driver/library version mismatch",
            "Driver updated without rebooting. Reboot to reload matching kernel modules.",
        )
    if "failed to initialize nvml" in low or "nvidia-smi has failed" in low:
        return (
            "NVML_INIT_FAILED",
            "Failed to initialize NVML",
            "Check 'lsmod | grep nvidia', Secure Boot signing, or rebuild DKMS modules.",
        )
    if "no devices were found" in low or "invalid gpu index" in low or "no supported devices" in low:
        return (
            "NO_DEVICES",
            "No matching NVIDIA GPU device found",
            "GPU may be powered off (Optimus/RTD3) or gpu_index is wrong. Check 'lspci | grep -i nvidia'.",
        )
    if returncode == 0 and (len(stdout.strip().split(",")) < 10 or _parse_int(stdout.strip().split(",")[1]) is None):
        return (
            "BAD_OUTPUT",
            f"Unexpected nvidia-smi CSV output: {stdout.strip()[:100]!r}",
            "nvidia-smi may be incompatible or a wrapper script. Check 'which nvidia-smi'.",
        )
    return (
        "QUERY_FAILED",
        f"nvidia-smi failed (exit {returncode}): {combined[:140] or 'no output'}",
        "Press [d] or run 'gpu-throttle-monitor --doctor' for full diagnostics.",
    )


def run_diagnostics(gpu_index: int = 0) -> List[Dict]:
    checks: List[Dict] = []

    def add(name: str, status: str, detail: str, hint: str = "") -> None:
        checks.append({"name": name, "status": status, "detail": detail, "hint": hint})

    py_ok = sys.version_info >= (3, 9)
    add("Python runtime", "OK" if py_ok else "FAIL", f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")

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
        query = (
            "name,temperature.gpu,pstate,"
            "clocks.current.graphics,clocks.max.graphics,"
            "clocks.current.memory,clocks.max.memory,"
            "clocks_event_reasons.sw_thermal_slowdown,"
            "clocks_event_reasons.hw_thermal_slowdown,"
            "clocks_event_reasons.sw_power_cap"
        )
        try:
            res = subprocess.run(
                [smi_path, "-i", str(gpu_index), f"--query-gpu={query}", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=5.0, check=False,
            )
            parts = [p.strip() for p in res.stdout.strip().splitlines()[0].split(",")] if res.stdout.strip() else []
            temp = _parse_int(parts[1]) if len(parts) >= 2 else None
            if res.returncode != 0 or len(parts) < 10 or temp is None:
                code, summary, hint = classify_nvidia_smi_error(res.returncode, res.stdout, res.stderr, smi_path)
                add("Telemetry query", "FAIL", f"{code}: {summary}", hint)
            else:
                add("Telemetry query", "OK", f"{parts[0]} | {temp} C | {parts[2]} | GR {parts[3]}/{parts[4]} MHz")
        except subprocess.TimeoutExpired:
            code, summary, hint = classify_nvidia_smi_error(None, "", "", smi_path)
            add("Telemetry query", "FAIL", f"{code}: {summary}", hint)

    cpu_t = read_cpu_package_temp()
    add("CPU sensor", "OK" if cpu_t is not None else "WARN", f"{cpu_t} C" if cpu_t is not None else "not found")

    state, active = load_daemon_state(None)
    if state and active:
        add("Daemon state", "OK", f"{state.get('mode')} (age {state.get('_age_s')}s, clamp={'on' if state.get('clock_clamp_available') else 'fallback'})")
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
        res = subprocess.run(
            [smi_path, "-i", str(gpu_index), f"--query-gpu={query}", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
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
        [
            "nvidia-smi",
            "-i",
            str(gpu_index),
            "--query-compute-apps=pid,process_name,used_memory",
            "--format=csv,noheader,nounits",
        ],
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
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
        apps=apps,
    )


def candidate_state_files(explicit: Optional[Path]) -> List[Path]:
    if explicit is not None:
        return [explicit]
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/gpu-throttle-{os.getuid()}"
    return [
        Path("/run/gpu-throttle/state.json"),
        Path(xdg_runtime) / "gpu-throttle" / "state.json",
    ]


def candidate_history_files() -> List[Path]:
    xdg_state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return [
        Path("/var/log/gpu-throttle/history.csv"),
        Path(xdg_state) / "gpu-throttle" / "history.csv",
    ]


def seed_history(limit: int) -> List[int]:
    for path in candidate_history_files():
        if not path.is_file():
            continue
        try:
            with path.open("r", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            vals: List[int] = []
            for row in rows[-limit:]:
                t = _parse_int(row.get("temp_c", ""))
                if t is not None:
                    vals.append(t)
            if vals:
                return vals
        except OSError:
            continue
    return []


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


def temp_color_ansi(temp_c: int) -> str:
    if temp_c >= 90:
        return RED
    if temp_c >= 80:
        return YELLOW
    return GREEN


def temp_pair(temp_c: int, start_t: float = 80.0, hard_t: float = 90.0) -> int:
    if temp_c >= hard_t:
        return CP_RED
    if temp_c >= start_t:
        return CP_YELLOW
    return CP_GREEN


def gauge_bar_ansi(temp_c: int, min_t: int = 35, max_t: int = 100, width: int = 30) -> str:
    frac = min(1.0, max(0.0, (temp_c - min_t) / max(1, max_t - min_t)))
    filled = int(round(frac * width))
    col = temp_color_ansi(temp_c)
    return f"{col}{'█' * filled}{DIM}{'░' * (width - filled)}{RESET}"


def sparkline_ansi(values: Deque[int], lo: int = 40, hi: int = 100) -> str:
    if not values:
        return ""
    chars = []
    for v in values:
        frac = min(1.0, max(0.0, (v - lo) / max(1, hi - lo)))
        idx = min(len(SPARK_CHARS) - 1, int(round(frac * (len(SPARK_CHARS) - 1))))
        chars.append(f"{temp_color_ansi(v)}{SPARK_CHARS[idx]}{RESET}")
    return "".join(chars)


def render_plain(
    tel: Telemetry,
    state: Optional[Dict],
    active: bool,
    history: Deque[int],
    use_color: bool = True,
) -> str:
    def c(code: str, text: str) -> str:
        return f"{code}{text}{RESET}" if use_color else text

    lines = [c(BOLD + CYAN, f"=== GPU-Throttle Monitor v{__version__} — {tel.gpu_name} ===")]
    cpu_str = f"{tel.cpu_temp_c} C" if tel.cpu_temp_c is not None else "N/A"
    tcol = temp_color_ansi(tel.temp_c)
    bar = gauge_bar_ansi(tel.temp_c) if use_color else f"[{'#' * max(0, min(30, (tel.temp_c - 35) // 2))}]"
    lines.append(f"Time: {tel.timestamp}   CPU Pkg: {cpu_str}   P-State: {tel.pstate}")
    lines.append(f"GPU Temp: {c(BOLD + tcol, f'{tel.temp_c:3d} C')}  {bar}  (start 80C | hard 90C | crit 94C)")

    gr = f"{tel.gr_clock_mhz} / {tel.gr_max_clock_mhz} MHz" if tel.gr_clock_mhz is not None else "N/A"
    mem = f"{tel.mem_clock_mhz} / {tel.mem_max_clock_mhz} MHz" if tel.mem_clock_mhz is not None else "N/A"
    flags = []
    if tel.sw_thermal_active:
        flags.append(c(YELLOW, "SW_THERMAL"))
    if tel.hw_thermal_active:
        flags.append(c(RED, "HW_THERMAL"))
    if tel.sw_power_cap_active:
        flags.append(c(DIM, "SW_POWER_CAP"))
    flag_str = " ".join(flags) if flags else c(GREEN, "NONE")
    lines.append(f"Clocks:   GR {gr}   MEM {mem}")
    lines.append(f"Throttle: {flag_str}")

    if state and active:
        mode = str(state.get("mode", "UNKNOWN"))
        mcol = GREEN if mode == "NORMAL" else (YELLOW if mode == "THROTTLING" else RED)
        cap_gr = state.get("active_gr_cap_mhz")
        cap_mem = state.get("active_mem_cap_mhz")
        pause_f = state.get("pause_fraction", 0.0)
        paused_pids = state.get("paused_pids", [])
        clamp_ok = state.get("clock_clamp_available", True)
        lines.append(
            f"Daemon:   {c(BOLD + mcol, mode)}  "
            f"(gr_cap={cap_gr or 'none'} MHz, mem_cap={cap_mem or 'none'} MHz, "
            f"duty_pause={pause_f:.0%}, clamp={'on' if clamp_ok else 'fallback'})"
        )
        lines.append(f"Reason:   {state.get('reason', '')}  [age {state.get('_age_s')}s]")
        if paused_pids:
            lines.append(c(RED, f"Paused PIDs: {paused_pids}"))
    elif state:
        lines.append(c(YELLOW, f"Daemon:   STALE (last update {state.get('_age_s')}s ago at {state.get('_state_file')})"))
    else:
        lines.append(c(DIM, "Daemon:   DAEMON NOT RUNNING"))

    if len(history) > 1:
        lines.append(f"History:  {sparkline_ansi(history) if use_color else ' '.join(str(x) for x in list(history)[-12:])}")

    lines.append("")
    lines.append(c(BOLD, "Active GPU Compute Processes:"))
    if not tel.apps:
        lines.append("  (none)")
    else:
        lines.append(f"  {'PID':>8}  {'MEM(MiB)':>8}  PROCESS")
        for app in tel.apps:
            lines.append(f"  {app.pid:>8}  {app.used_mem_mib:>8}  {app.name}")

    return "\n".join(lines)


def _safe_add(win: curses.window, y: int, x: int, text: str, attr: int = 0) -> None:
    try:
        max_y, max_x = win.getmaxyx()
        if y < 0 or y >= max_y or x < 0 or x >= max_x:
            return
        avail = max_x - x
        if avail <= 0:
            return
        win.addnstr(y, x, text, avail, attr)
    except curses.error:
        pass


def _safe_add_clipped(win: curses.window, y: int, x: int, right_limit: int, text: str, attr: int = 0) -> None:
    """Write text strictly before right_limit (exclusive column), truncating cleanly with ellipsis."""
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
        label = f" {title[: w - 6]} "
        _safe_add(win, top, left + 2, label, curses.A_BOLD | curses.color_pair(CP_CYAN))
    for row in range(top + 1, bottom):
        _safe_add(win, row, left, "│", border_attr)
        _safe_add(win, row, right, "│", border_attr)
    _safe_add(win, bottom, left, "└" + inner + "┘", border_attr)


def _draw_bar(
    win: curses.window,
    y: int,
    x: int,
    width: int,
    fraction: float,
    fill_attr: int,
    empty_attr: int,
) -> None:
    if width <= 2:
        return
    frac = min(1.0, max(0.0, fraction))
    filled = int(round(frac * width))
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


def _draw_tui(
    stdscr: curses.window,
    tel: Optional[Telemetry],
    err: Optional[str],
    state: Optional[Dict],
    active: bool,
    history: Deque[int],
    interval_s: float,
    paused: bool,
) -> None:
    stdscr.erase()
    max_y, max_x = stdscr.getmaxyx()

    if max_y < 14 or max_x < 48:
        _safe_add(stdscr, 0, 0, "Terminal too small (need at least 48x14).", curses.A_BOLD | curses.color_pair(CP_YELLOW))
        if tel:
            _safe_add(stdscr, 2, 0, f"GPU Temp: {tel.temp_c} C | P-State: {tel.pstate}")
        _safe_add(stdscr, 4, 0, "Press 'q' to quit.")
        stdscr.refresh()
        return

    thresholds = (state or {}).get("thresholds") or {}
    release_t = float(thresholds.get("release_temp_c", 77))
    start_t = float(thresholds.get("start_temp_c", 80))
    hard_t = float(thresholds.get("hard_temp_c", 90))
    crit_t = float(thresholds.get("critical_temp_c", 94))

    border_attr = curses.color_pair(CP_CYAN) | curses.A_DIM
    dim_attr = curses.color_pair(CP_DIM) | curses.A_DIM

    # Header bar
    hdr_attr = curses.color_pair(CP_HEADER) | curses.A_BOLD
    _safe_add(stdscr, 0, 0, " " * max_x, hdr_attr)
    gpu_label = tel.gpu_name if tel else "NVIDIA GPU"
    if state and active:
        mode = str(state.get("mode", "UNKNOWN"))
        if mode == "NORMAL":
            b_attr = curses.color_pair(CP_BADGE_OK) | curses.A_BOLD
        elif mode == "THROTTLING":
            b_attr = curses.color_pair(CP_BADGE_WARN) | curses.A_BOLD
        else:
            b_attr = curses.color_pair(CP_BADGE_CRIT) | curses.A_BOLD
    elif state:
        mode = "STALE"
        b_attr = curses.color_pair(CP_BADGE_WARN) | curses.A_BOLD
    else:
        mode = "OFFLINE"
        b_attr = curses.color_pair(CP_BADGE_CRIT) | curses.A_BOLD

    badge = f" {mode} "
    right_info = f"{tel.timestamp}  " if tel else ""
    if max_x > len(badge) + len(right_info) + 46:
        title = f"GPU-THROTTLE TUI v{__version__}  •  {gpu_label}"
        _safe_add_clipped(stdscr, 0, 1, max_x - len(right_info) - len(badge) - 2, title, hdr_attr)
        _safe_add(stdscr, 0, max_x - len(right_info) - len(badge) - 1, badge, b_attr)
        _safe_add(stdscr, 0, max_x - len(right_info), right_info, hdr_attr)
    else:
        title = f"GPU-THROTTLE v{__version__} • {gpu_label}"
        _safe_add_clipped(stdscr, 0, 1, max_x - len(badge) - 2, title, hdr_attr)
        _safe_add(stdscr, 0, max_x - len(badge) - 1, badge, b_attr)

    if err and not tel:
        _safe_add_clipped(stdscr, 2, 2, max_x - 2, "Backend / Telemetry Error", curses.A_BOLD | curses.color_pair(CP_RED))
        _safe_add_clipped(stdscr, 4, 2, max_x - 2, err, curses.color_pair(CP_YELLOW))
        _safe_add_clipped(stdscr, max_y - 1, 1, max_x - 1, "[d] Diagnostics  [r] Retry  [q] Quit", dim_attr)
        stdscr.refresh()
        return

    assert tel is not None
    panel_left = 1
    panel_w = max_x - 2
    inner_left = panel_left + 2
    # Box right border sits at panel_left + panel_w - 1; keep 1 space padding inside it.
    inner_right = panel_left + panel_w - 2

    # Aligned bar geometry shared by Thermal and Clock panels so columns line up cleanly.
    bar_x = 24
    right_col_w = 18
    right_col_x = inner_right - right_col_w
    bar_w = max(6, right_col_x - bar_x - 2)

    # 1. Thermal panel
    therm_h = 8 if max_y < 28 else 9
    _draw_box(stdscr, 2, panel_left, therm_h, panel_w, "Thermals & History", border_attr)

    gp_pair = curses.color_pair(temp_pair(tel.temp_c, start_t, hard_t))
    _safe_add(stdscr, 3, inner_left, "GPU Temp", curses.A_BOLD)
    _safe_add(stdscr, 3, 13, f"{tel.temp_c:3d} °C", curses.A_BOLD | gp_pair)
    _draw_bar(stdscr, 3, bar_x, bar_w, (tel.temp_c - 35.0) / 65.0, gp_pair, dim_attr)
    _safe_add_clipped(stdscr, 3, right_col_x, inner_right, f"P-State: {tel.pstate}", curses.A_BOLD)

    cpu_str = f"{tel.cpu_temp_c:3d} °C" if tel.cpu_temp_c is not None else "  N/A "
    cpu_pair = (
        curses.color_pair(temp_pair(tel.cpu_temp_c, 85, 95))
        if tel.cpu_temp_c is not None
        else dim_attr
    )
    _safe_add(stdscr, 4, inner_left, "CPU Pkg ", curses.A_BOLD)
    _safe_add(stdscr, 4, 13, cpu_str, curses.A_BOLD | cpu_pair)
    if tel.cpu_temp_c is not None:
        _draw_bar(stdscr, 4, bar_x, bar_w, (tel.cpu_temp_c - 35.0) / 65.0, cpu_pair, dim_attr)
    _safe_add_clipped(
        stdscr,
        4,
        right_col_x,
        inner_right,
        f"Lim:{release_t:.0f}/{start_t:.0f}/{hard_t:.0f}/{crit_t:.0f}",
        dim_attr,
    )

    if history:
        lo_h, hi_h, avg_h = min(history), max(history), sum(history) / len(history)
        _safe_add(stdscr, 6, inner_left, "History ", curses.A_BOLD)
        _safe_add_clipped(
            stdscr,
            6,
            13,
            inner_right,
            f"min {lo_h:2d}  avg {avg_h:4.1f}  max {hi_h:2d} °C  ({len(history)} samples)",
            dim_attr,
        )
        spark_w = max(8, inner_right - inner_left)
        recent = list(history)[-spark_w:]
        sx = inner_left
        for v in recent:
            frac = min(1.0, max(0.0, (v - 40.0) / 60.0))
            idx = min(len(SPARK_CHARS) - 1, int(round(frac * (len(SPARK_CHARS) - 1))))
            _safe_add(stdscr, 7, sx, SPARK_CHARS[idx], curses.color_pair(temp_pair(v, start_t, hard_t)))
            sx += 1
        if therm_h >= 9:
            _safe_add_clipped(
                stdscr,
                8,
                inner_left,
                inner_right,
                "Scale: 40°C (▁) ── 80°C start ── 90°C hard ── 100°C (█)",
                dim_attr,
            )

    # 2. Clocks & Throttling panel
    clk_top = 2 + therm_h
    clk_h = 6
    _draw_box(stdscr, clk_top, panel_left, clk_h, panel_w, "Clocks & Throttle Control", border_attr)

    gr_cur = tel.gr_clock_mhz or 0
    gr_max = tel.gr_max_clock_mhz or 1911
    gr_cap = (state or {}).get("active_gr_cap_mhz") if (state and active) else None
    gr_attr = curses.color_pair(CP_YELLOW if gr_cap else CP_CYAN)
    _safe_add(stdscr, clk_top + 1, inner_left, "Graphics", curses.A_BOLD)
    _safe_add(stdscr, clk_top + 1, 13, f"{gr_cur:4d}/{gr_max:<4d}", gr_attr | curses.A_BOLD)
    _draw_bar(stdscr, clk_top + 1, bar_x, bar_w, gr_cur / max(1, gr_max), gr_attr, dim_attr)
    _safe_add_clipped(
        stdscr,
        clk_top + 1,
        right_col_x,
        inner_right,
        f"Cap: {str(gr_cap) + ' MHz' if gr_cap else 'none'}",
        curses.color_pair(CP_YELLOW) if gr_cap else dim_attr,
    )

    mem_cur = tel.mem_clock_mhz or 0
    mem_max = tel.mem_max_clock_mhz or 3004
    mem_cap = (state or {}).get("active_mem_cap_mhz") if (state and active) else None
    mem_attr = curses.color_pair(CP_YELLOW if mem_cap else CP_CYAN)
    _safe_add(stdscr, clk_top + 2, inner_left, "Memory  ", curses.A_BOLD)
    _safe_add(stdscr, clk_top + 2, 13, f"{mem_cur:4d}/{mem_max:<4d}", mem_attr | curses.A_BOLD)
    _draw_bar(stdscr, clk_top + 2, bar_x, bar_w, mem_cur / max(1, mem_max), mem_attr, dim_attr)
    _safe_add_clipped(
        stdscr,
        clk_top + 2,
        right_col_x,
        inner_right,
        f"Cap: {str(mem_cap) + ' MHz' if mem_cap else 'none'}",
        curses.color_pair(CP_YELLOW) if mem_cap else dim_attr,
    )

    flags_row = clk_top + 3
    _safe_add(stdscr, flags_row, inner_left, "HW/SW   ", curses.A_BOLD)
    fx = 13
    any_flag = False
    for label, flag_on, f_pair in (
        ("SW_THERMAL", tel.sw_thermal_active, CP_YELLOW),
        ("HW_THERMAL", tel.hw_thermal_active, CP_RED),
        ("SW_POWER_CAP", tel.sw_power_cap_active, CP_DIM),
    ):
        if flag_on:
            any_flag = True
            _safe_add_clipped(stdscr, flags_row, fx, inner_right, label, curses.color_pair(f_pair) | curses.A_BOLD)
            fx += len(label) + 2
    if not any_flag:
        _safe_add_clipped(stdscr, flags_row, fx, inner_right, "NONE", curses.color_pair(CP_GREEN) | curses.A_BOLD)

    if state and active:
        pause_f = float(state.get("pause_fraction", 0.0))
        clamp_ok = bool(state.get("clock_clamp_available", True))
        reason = str(state.get("reason", ""))
        age = state.get("_age_s", "?")
        _safe_add_clipped(
            stdscr,
            clk_top + 4,
            inner_left,
            inner_right,
            f"Daemon: clamp={'on' if clamp_ok else 'fallback'}  duty={pause_f:.0%}  age={age}s  •  {reason}",
            dim_attr,
        )
    elif state:
        _safe_add_clipped(
            stdscr,
            clk_top + 4,
            inner_left,
            inner_right,
            f"Daemon state STALE ({state.get('_age_s', '?')}s ago) — check systemctl status gpu-throttle.service",
            curses.color_pair(CP_YELLOW),
        )
    else:
        _safe_add_clipped(
            stdscr,
            clk_top + 4,
            inner_left,
            inner_right,
            "Daemon not running — run: sudo systemctl status gpu-throttle.service",
            curses.color_pair(CP_RED),
        )

    # 3. Processes panel
    proc_top = clk_top + clk_h
    proc_h = max(3, max_y - proc_top - 1)
    paused_set = set(int(p) for p in ((state or {}).get("paused_pids") or [])) if (state and active) else set()
    _draw_box(
        stdscr,
        proc_top,
        panel_left,
        proc_h,
        panel_w,
        f"Active GPU Processes ({len(tel.apps)})",
        border_attr,
    )
    if proc_h >= 4:
        _safe_add_clipped(
            stdscr,
            proc_top + 1,
            inner_left,
            inner_right,
            f"{'PID':>8}  {'VRAM(MiB)':>9}  {'STATE':<8}  PROCESS",
            curses.A_BOLD | curses.color_pair(CP_CYAN),
        )
        max_rows = proc_h - 3
        if not tel.apps:
            if max_rows >= 1:
                _safe_add_clipped(stdscr, proc_top + 2, inner_left, inner_right, "(no active GPU compute processes)", dim_attr)
        else:
            for idx, app in enumerate(tel.apps[:max_rows]):
                row_y = proc_top + 2 + idx
                is_paused = app.pid in paused_set
                st_label = "PAUSED" if is_paused else "RUNNING"
                st_attr = curses.color_pair(CP_RED if is_paused else CP_GREEN) | curses.A_BOLD
                _safe_add_clipped(stdscr, row_y, inner_left, inner_right, f"{app.pid:>8}  {app.used_mem_mib:>9}  ")
                _safe_add_clipped(stdscr, row_y, 24, inner_right, f"{st_label:<8}", st_attr)
                _safe_add_clipped(stdscr, row_y, 34, inner_right, app.name)

    # Footer bar
    footer_attr = curses.color_pair(CP_HEADER)
    _safe_add(stdscr, max_y - 1, 0, " " * max_x, footer_attr)
    status_tag = "PAUSED" if paused else f"every {interval_s:.1f}s"
    left_keys = " [q] Quit  [p] Pause  [d] Diagnostics  [+/-] Speed  [r] Refresh"
    right_tag = f"{status_tag} "
    if max_x >= len(left_keys) + len(right_tag) + 2:
        _safe_add(stdscr, max_y - 1, 0, left_keys, footer_attr | curses.A_BOLD)
        _safe_add(stdscr, max_y - 1, max_x - len(right_tag), right_tag, footer_attr)
    else:
        compact_keys = " [q]Quit [p]Pause [d]Diag [+/-] [r]"
        _safe_add_clipped(stdscr, max_y - 1, 0, max_x - len(right_tag) - 1, compact_keys, footer_attr | curses.A_BOLD)
        _safe_add(stdscr, max_y - 1, max(0, max_x - len(right_tag)), right_tag, footer_attr)

    stdscr.refresh()


def _draw_diagnostics(stdscr: curses.window, checks: List[Dict]) -> None:
    stdscr.erase()
    max_y, max_x = stdscr.getmaxyx()
    hdr_attr = curses.color_pair(CP_HEADER) | curses.A_BOLD
    border_attr = curses.color_pair(CP_CYAN) | curses.A_DIM
    dim_attr = curses.color_pair(CP_DIM) | curses.A_DIM

    _safe_add(stdscr, 0, 0, " " * max_x, hdr_attr)
    _safe_add_clipped(stdscr, 0, 1, max_x - 2, f"GPU-THROTTLE v{__version__}  •  Backend & System Diagnostics", hdr_attr)

    panel_w = max(10, max_x - 2)
    panel_h = max(5, max_y - 3)
    inner_right = panel_w - 1
    _draw_box(stdscr, 2, 1, panel_h, panel_w, "Backend & System Diagnostics", border_attr)

    row = 3
    max_row = 2 + panel_h - 1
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


def run_tui(args: argparse.Namespace) -> int:
    def _main(stdscr: curses.window) -> int:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.nodelay(True)
        stdscr.keypad(True)
        _init_colors()

        history: Deque[int] = deque(seed_history(max(10, args.history)), maxlen=max(10, args.history))
        interval = max(0.5, min(5.0, float(args.interval)))
        paused = False
        show_diag = False
        diag_checks: Optional[List[Dict]] = None
        last_poll = 0.0
        tel: Optional[Telemetry] = None
        err: Optional[str] = None
        state: Optional[Dict] = None
        active = False
        dirty = True

        while True:
            if show_diag:
                if diag_checks is None:
                    diag_checks = run_diagnostics(args.gpu_index)
                    dirty = True
                if dirty:
                    _draw_diagnostics(stdscr, diag_checks)
                    dirty = False
            else:
                now = time.monotonic()
                if (not paused and (now - last_poll) >= interval) or (tel is None and err is None):
                    try:
                        tel = query_telemetry(args.gpu_index)
                        err = None
                        history.append(tel.temp_c)
                    except Exception as exc:
                        err = str(exc)
                    state, active = load_daemon_state(args.state_file)
                    last_poll = now
                    dirty = True

                if dirty:
                    _draw_tui(stdscr, tel, err, state, active, history, interval, paused)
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
            if ch == 27:  # Esc closes diagnostics overlay first, otherwise quits
                if show_diag:
                    show_diag = False
                    dirty = True
                else:
                    return 0
            elif ch in (ord("d"), ord("D")):
                show_diag = not show_diag
                if show_diag:
                    diag_checks = None
                dirty = True
            elif ch in (ord("p"), ord("P"), ord(" ")) and not show_diag:
                paused = not paused
                dirty = True
            elif ch in (ord("+"), ord("=")) and not show_diag:
                interval = max(0.5, round(interval - 0.5, 1))
                dirty = True
            elif ch in (ord("-"), ord("_")) and not show_diag:
                interval = min(5.0, round(interval + 0.5, 1))
                dirty = True
            elif ch in (ord("r"), ord("R")):
                if show_diag:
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
    parser.add_argument("--watch", action="store_true", help="Launch live full-screen curses TUI")
    parser.add_argument("--plain", action="store_true", help="Use plain ANSI output instead of curses TUI")
    parser.add_argument("--interval", type=float, default=1.0, help="Refresh interval in seconds (0.5-5.0)")
    parser.add_argument("--once", action="store_true", help="Print one snapshot and exit")
    parser.add_argument("--json", action="store_true", help="Print snapshot or diagnostics as JSON and exit")
    parser.add_argument("--history", type=int, default=300, help="Temperature history window size")
    parser.add_argument("--gpu-index", type=int, default=0, help="GPU index")
    parser.add_argument("--state-file", type=Path, default=None, help="Explicit state.json path")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)

    if args.doctor:
        return print_diagnostics(run_diagnostics(args.gpu_index), as_json=args.json)

    wants_once = args.once or args.json or args.plain or not sys.stdout.isatty()
    if (args.watch and not args.plain and not args.json and not args.once and sys.stdout.isatty()) or (
        not wants_once and not args.watch
    ):
        try:
            return run_tui(args)
        except KeyboardInterrupt:
            return 0

    history: Deque[int] = deque(maxlen=max(5, args.history))
    use_color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")

    try:
        while True:
            tel = query_telemetry(args.gpu_index)
            state, active = load_daemon_state(args.state_file)
            history.append(tel.temp_c)

            if args.json:
                payload = {
                    "version": __version__,
                    "gpu_name": tel.gpu_name,
                    "timestamp": tel.timestamp,
                    "temp_c": tel.temp_c,
                    "cpu_temp_c": tel.cpu_temp_c,
                    "pstate": tel.pstate,
                    "gr_clock_mhz": tel.gr_clock_mhz,
                    "gr_max_clock_mhz": tel.gr_max_clock_mhz,
                    "mem_clock_mhz": tel.mem_clock_mhz,
                    "mem_max_clock_mhz": tel.mem_max_clock_mhz,
                    "sw_thermal_active": tel.sw_thermal_active,
                    "hw_thermal_active": tel.hw_thermal_active,
                    "daemon_active": active,
                    "daemon_state": state,
                    "apps": [
                        {"pid": a.pid, "name": a.name, "used_mem_mib": a.used_mem_mib}
                        for a in tel.apps
                    ],
                }
                print(json.dumps(payload, indent=2), flush=True)
            else:
                out = render_plain(tel, state, active, history, use_color=use_color)
                print(out, flush=True)

            if not args.watch or args.once or args.json:
                break
            time.sleep(max(0.2, args.interval))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
