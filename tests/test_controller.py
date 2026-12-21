"""Unit tests for gpu_throttle_daemon thermal logic and safety guarantees."""

from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_DIR))

import gpu_throttle_daemon as gtd  # noqa: E402

MX230_GR = [
    139, 253, 303, 405, 506, 607, 683, 810, 911, 1012,
    1113, 1215, 1316, 1417, 1506, 1607, 1708, 1809, 1911,
]
MX230_MEM = [405, 810, 2505, 3004]


class TestController(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = gtd.Config()
        self.ctrl = gtd.ThermalController(self.cfg, supported_gr=MX230_GR, supported_mem=MX230_MEM)

    def test_snap_clock_uses_supported_values(self) -> None:
        self.assertEqual(gtd.snap_clock(1500, MX230_GR), 1506)
        self.assertEqual(gtd.snap_clock(600, MX230_GR), 607)
        self.assertEqual(gtd.snap_clock(300, MX230_GR), 303)
        self.assertEqual(gtd.snap_clock(800, MX230_MEM), 810)

    def test_hysteresis_transitions(self) -> None:
        # Below start threshold starts NORMAL
        d = self.ctrl.evaluate(79)
        self.assertEqual(d.mode, gtd.MODE_NORMAL)
        self.assertIsNone(d.target_gr_mhz)

        # Trigger THROTTLING at 80 C
        d = self.ctrl.evaluate(80)
        self.assertEqual(d.mode, gtd.MODE_THROTTLING)
        self.assertEqual(d.target_gr_mhz, 1506)

        # Hysteresis: stays THROTTLING at 78 C (> release 77 C)
        d = self.ctrl.evaluate(78)
        self.assertEqual(d.mode, gtd.MODE_THROTTLING)

        # Releases back to NORMAL at 77 C
        d = self.ctrl.evaluate(77)
        self.assertEqual(d.mode, gtd.MODE_NORMAL)
        self.assertIsNone(d.target_gr_mhz)

        # Hard throttle at 90 C
        d = self.ctrl.evaluate(90)
        self.assertEqual(d.mode, gtd.MODE_HARD)
        self.assertEqual(d.target_gr_mhz, 607)
        self.assertEqual(d.target_mem_mhz, 810)
        self.assertGreater(d.pause_fraction, 0.0)

        # Critical at 94 C, stays CRITICAL at 88 C, drops at <= 86 C
        d = self.ctrl.evaluate(94)
        self.assertEqual(d.mode, gtd.MODE_CRITICAL)
        self.assertTrue(d.hold_pause)
        self.assertEqual(d.target_gr_mhz, 303)

        d = self.ctrl.evaluate(88)
        self.assertEqual(d.mode, gtd.MODE_CRITICAL)

        d = self.ctrl.evaluate(86)
        self.assertEqual(d.mode, gtd.MODE_THROTTLING)

    def test_linear_clock_ramp(self) -> None:
        d80 = self.ctrl.evaluate(80)
        d85 = self.ctrl.evaluate(85)
        d89 = self.ctrl.evaluate(89)
        self.assertGreater(d80.target_gr_mhz, d85.target_gr_mhz)
        self.assertGreater(d85.target_gr_mhz, d89.target_gr_mhz)
        self.assertEqual(d85.target_gr_mhz, gtd.snap_clock(1050, MX230_GR))

    def test_protected_process_filter(self) -> None:
        for name in ("/usr/lib/Xorg", "Xwayland", "/usr/bin/gnome-shell", "kwin_wayland"):
            self.assertTrue(gtd.is_protected_process(name, self.cfg.protected_processes), name)
        for name in (".venv/bin/python", "/usr/bin/python3", "blender"):
            self.assertFalse(gtd.is_protected_process(name, self.cfg.protected_processes), name)

    def test_fallback_duty_cycle_when_clock_clamp_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = gtd.Config(
                state_file=Path(tmp) / "state.json",
                history_csv=Path(tmp) / "history.csv",
            )
            calls: list[tuple[int, int]] = []
            cmds: list[list[str]] = []

            def fake_run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                cmds.append(list(cmd))
                if "-lgc" in cmd or "-lmc" in cmd:
                    return subprocess.CompletedProcess(cmd, 1, "", "Insufficient Permissions")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            daemon = gtd.GpuThrottleDaemon(
                cfg,
                dry_run=False,
                cmd_runner=fake_run,
                signal_sender=lambda pid, sig: calls.append((pid, sig)),
            )
            daemon.controller.supported_gr = MX230_GR
            daemon.controller.supported_mem = MX230_MEM
            tel = gtd.Telemetry(
                timestamp="2026-12-21T00:00:00+00:00",
                gpu_name="NVIDIA GeForce MX230",
                temp_c=85,
                cpu_temp_c=75,
                pstate="P3",
                gr_clock_mhz=1708,
                gr_max_clock_mhz=1911,
                mem_clock_mhz=2504,
                mem_max_clock_mhz=3004,
                sw_thermal_active=False,
                hw_thermal_active=False,
                sw_power_cap_active=False,
                apps=[
                    gtd.ComputeApp(pid=12345, name="/usr/lib/Xorg"),
                    gtd.ComputeApp(pid=54321, name=".venv/bin/python"),
                ],
            )
            dec = daemon.step(tel)
            self.assertFalse(daemon.clock_clamp_available)
            self.assertGreater(dec.pause_fraction, 0.0)
            # Only non-protected PID paused
            self.assertEqual(calls, [(54321, signal.SIGSTOP)])

            # Cleanup resumes all paused PIDs
            daemon.cleanup()
            self.assertIn((54321, signal.SIGCONT), calls)
            self.assertEqual(daemon.paused_pids, set())

    def test_cleanup_resets_clocks_and_resumes_pids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = gtd.Config(
                state_file=Path(tmp) / "state.json",
                history_csv=Path(tmp) / "history.csv",
            )
            cmds: list[list[str]] = []
            sigs: list[tuple[int, int]] = []
            daemon = gtd.GpuThrottleDaemon(
                cfg,
                dry_run=False,
                cmd_runner=lambda cmd: (cmds.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, "", "")),
                signal_sender=lambda pid, sig: sigs.append((pid, sig)),
            )
            daemon.active_gr_cap = 607
            daemon.active_mem_cap = 810
            daemon.paused_pids.add(99999)
            daemon.cleanup()
            self.assertEqual(sigs, [(99999, signal.SIGCONT)])
            self.assertTrue(any("-rgc" in c for c in cmds))
            self.assertTrue(any("-rmc" in c for c in cmds))
            self.assertIsNone(daemon.active_gr_cap)
            self.assertIsNone(daemon.active_mem_cap)

    def test_load_config_user_mode_paths(self) -> None:
        cfg_path = Path(__file__).resolve().parents[1] / "config" / "gpu-throttle.conf"
        cfg = gtd.load_config(cfg_path, user_mode=True)
        self.assertNotEqual(str(cfg.state_file), "/run/gpu-throttle/state.json")
        self.assertNotIn("/var/log/", str(cfg.history_csv))
        self.assertEqual(cfg.start_temp_c, 80.0)
        self.assertEqual(cfg.hard_temp_c, 90.0)


if __name__ == "__main__":
    unittest.main()
