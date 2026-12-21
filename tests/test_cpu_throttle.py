"""Unit tests for v0.6.0 features: optional CPU throttling and thermald diagnostics."""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import gpu_throttle_daemon as d  # noqa: E402


class TestCpuThrottle(unittest.TestCase):
    def test_cpu_controller_disabled_and_none(self) -> None:
        cfg = d.Config(cpu_throttle_enabled=False)
        ctrl = d.CpuThermalController(cfg)
        dec = ctrl.evaluate(99.0)
        self.assertEqual(dec.mode, "DISABLED")
        self.assertIsNone(dec.perf_pct)

        cfg.cpu_throttle_enabled = True
        dec_none = ctrl.evaluate(None)
        self.assertIsNone(dec_none.perf_pct)
        self.assertIn("no CPU sensor", dec_none.reason)

    def test_cpu_controller_hysteresis_and_ramp(self) -> None:
        cfg = d.Config(
            cpu_throttle_enabled=True,
            cpu_release_temp_c=78.0,
            cpu_start_temp_c=82.0,
            cpu_hard_temp_c=90.0,
            cpu_critical_temp_c=95.0,
            cpu_start_perf_pct=85,
            cpu_hard_perf_pct=55,
            cpu_critical_perf_pct=35,
            cpu_disable_turbo_at_hard=True,
            cpu_hard_rapl_watts=15.0,
        )
        ctrl = d.CpuThermalController(cfg)
        self.assertEqual(ctrl.evaluate(75).mode, d.MODE_NORMAL)

        # Midpoint ramp: 86C is halfway between 82 and 90 -> 70%
        dec = ctrl.evaluate(86)
        self.assertEqual(dec.mode, d.MODE_THROTTLING)
        self.assertEqual(dec.perf_pct, 70)
        self.assertFalse(dec.disable_turbo)
        self.assertIsNone(dec.rapl_watts)

        # Stays throttling inside hysteresis band (80C > 78C)
        self.assertEqual(ctrl.evaluate(80).mode, d.MODE_THROTTLING)

        # Hard throttle at 90C disables turbo + caps RAPL
        dec_h = ctrl.evaluate(90)
        self.assertEqual(dec_h.mode, d.MODE_HARD)
        self.assertEqual(dec_h.perf_pct, 55)
        self.assertTrue(dec_h.disable_turbo)
        self.assertEqual(dec_h.rapl_watts, 15.0)

        # Critical at 95C
        dec_c = ctrl.evaluate(95)
        self.assertEqual(dec_c.mode, d.MODE_CRITICAL)
        self.assertEqual(dec_c.perf_pct, 35)
        self.assertTrue(dec_c.disable_turbo)

        # Holds CRITICAL above crit_release (86C)
        self.assertEqual(ctrl.evaluate(88).mode, d.MODE_CRITICAL)
        # Releases CRITICAL at 86C back to THROTTLING
        self.assertEqual(ctrl.evaluate(86).mode, d.MODE_THROTTLING)
        # Releases to NORMAL at 78C
        self.assertEqual(ctrl.evaluate(78).mode, d.MODE_NORMAL)

    def test_cpu_actuator_intel_pstate_and_rapl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pstate = root / "sys" / "devices" / "system" / "cpu" / "intel_pstate"
            pstate.mkdir(parents=True)
            (pstate / "max_perf_pct").write_text("100\n", encoding="utf-8")
            (pstate / "no_turbo").write_text("0\n", encoding="utf-8")

            rapl = root / "powercap" / "intel-rapl:0"
            rapl.mkdir(parents=True)
            (rapl / "constraint_0_power_limit_uw").write_text("51000000\n", encoding="utf-8")

            # Dry run leaves files untouched
            act_dry = d.CpuActuator(dry_run=True, sys_root=root / "sys", rapl_root=root / "powercap")
            self.assertEqual(act_dry.backend, "intel_pstate")
            act_dry.apply(d.CpuDecision(d.MODE_HARD, 55, True, 15.0, "hard"))
            self.assertEqual((pstate / "max_perf_pct").read_text().strip(), "100")
            self.assertEqual((pstate / "no_turbo").read_text().strip(), "0")
            self.assertEqual((rapl / "constraint_0_power_limit_uw").read_text().strip(), "51000000")

            # Real apply + exact restore
            act = d.CpuActuator(dry_run=False, sys_root=root / "sys", rapl_root=root / "powercap")
            act.apply(d.CpuDecision(d.MODE_THROTTLING, 72, False, None, "ramp"))
            self.assertEqual((pstate / "max_perf_pct").read_text().strip(), "72")
            self.assertEqual((pstate / "no_turbo").read_text().strip(), "0")
            self.assertEqual((rapl / "constraint_0_power_limit_uw").read_text().strip(), "51000000")

            act.apply(d.CpuDecision(d.MODE_HARD, 55, True, 15.0, "hard"))
            self.assertEqual((pstate / "max_perf_pct").read_text().strip(), "55")
            self.assertEqual((pstate / "no_turbo").read_text().strip(), "1")
            self.assertEqual((rapl / "constraint_0_power_limit_uw").read_text().strip(), "15000000")

            act.restore()
            self.assertEqual((pstate / "max_perf_pct").read_text().strip(), "100")
            self.assertEqual((pstate / "no_turbo").read_text().strip(), "0")
            self.assertEqual((rapl / "constraint_0_power_limit_uw").read_text().strip(), "51000000")
            self.assertIsNone(act.active_perf_pct)
            self.assertFalse(act.turbo_disabled)

    def test_cpu_actuator_cpufreq_fallback_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cpu0 = root / "sys" / "devices" / "system" / "cpu" / "cpu0" / "cpufreq"
            cpu0.mkdir(parents=True)
            (cpu0 / "cpuinfo_min_freq").write_text("400000\n", encoding="utf-8")
            (cpu0 / "cpuinfo_max_freq").write_text("4000000\n", encoding="utf-8")
            (cpu0 / "scaling_max_freq").write_text("4000000\n", encoding="utf-8")
            boost_dir = root / "sys" / "devices" / "system" / "cpu" / "cpufreq"
            boost_dir.mkdir(parents=True)
            (boost_dir / "boost").write_text("1\n", encoding="utf-8")

            act = d.CpuActuator(dry_run=False, sys_root=root / "sys", rapl_root=root / "powercap")
            self.assertEqual(act.backend, "cpufreq")
            # 50% of [400000, 4000000] = 2200000
            act.apply(d.CpuDecision(d.MODE_HARD, 50, True, None, "hard"))
            self.assertEqual((cpu0 / "scaling_max_freq").read_text().strip(), "2200000")
            self.assertEqual((boost_dir / "boost").read_text().strip(), "0")

            act.restore()
            self.assertEqual((cpu0 / "scaling_max_freq").read_text().strip(), "4000000")
            self.assertEqual((boost_dir / "boost").read_text().strip(), "1")

    def test_cpu_actuator_permission_error_graceful(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pstate = root / "sys" / "devices" / "system" / "cpu" / "intel_pstate"
            pstate.mkdir(parents=True)
            (pstate / "max_perf_pct").write_text("100\n", encoding="utf-8")

            act = d.CpuActuator(dry_run=False, sys_root=root / "sys", rapl_root=root / "powercap")
            with patch.object(Path, "write_text", side_effect=PermissionError("denied")):
                act.apply(d.CpuDecision(d.MODE_HARD, 55, True, None, "hard"))
            self.assertFalse(act.available)
            self.assertFalse(act._did_write)
            # restore should be a silent no-op since nothing was written
            act.restore()

    def test_validate_config_cpu_thresholds(self) -> None:
        cfg_off = d.Config(cpu_throttle_enabled=False, cpu_start_temp_c=99, cpu_hard_temp_c=80)
        self.assertEqual(d.validate_config(cfg_off), [])

        cfg_bad_t = d.Config(cpu_throttle_enabled=True, cpu_start_temp_c=92, cpu_hard_temp_c=90)
        self.assertTrue(any("CPU thermal thresholds" in x for x in d.validate_config(cfg_bad_t)))

        cfg_bad_p = d.Config(cpu_throttle_enabled=True, cpu_start_perf_pct=50, cpu_hard_perf_pct=70)
        self.assertTrue(any("CPU perf pct" in x for x in d.validate_config(cfg_bad_p)))

        cfg_bad_r = d.Config(cpu_throttle_enabled=True, cpu_hard_rapl_watts=-5.0)
        self.assertTrue(any("cpu_hard_rapl_watts" in x for x in d.validate_config(cfg_bad_r)))

    def test_daemon_live_toggle_and_state_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pstate = tdir / "sys" / "devices" / "system" / "cpu" / "intel_pstate"
            pstate.mkdir(parents=True)
            (pstate / "max_perf_pct").write_text("100\n", encoding="utf-8")
            (pstate / "no_turbo").write_text("0\n", encoding="utf-8")

            state_file = tdir / "state.json"
            cpu_ctrl = tdir / "cpu_throttle_enabled"
            cfg = d.Config(
                cpu_throttle_enabled=False,
                state_file=state_file,
                history_csv=tdir / "history.csv",
                active_profile_file=tdir / "active_profile",
                cpu_control_file=cpu_ctrl,
            )
            act = d.CpuActuator(dry_run=False, sys_root=tdir / "sys", rapl_root=tdir / "powercap")
            tel = d.Telemetry(
                timestamp="2026-12-21T00:00:00+00:00",
                gpu_name="NVIDIA GeForce MX230",
                temp_c=60,
                cpu_temp_c=92,
                pstate="P3",
                gr_clock_mhz=1000,
                gr_max_clock_mhz=1911,
                mem_clock_mhz=2504,
                mem_max_clock_mhz=3004,
                sw_thermal_active=False,
                hw_thermal_active=False,
                sw_power_cap_active=False,
                gpu_util_pct=50,
                mem_util_pct=20,
            )
            with patch.object(d, "query_supported_clocks", return_value=([600, 1500], [810, 3004])):
                daemon = d.GpuThrottleDaemon(cfg, dry_run=False, cpu_actuator=act)
                daemon.step(tel)
                self.assertEqual((pstate / "max_perf_pct").read_text().strip(), "100")

                # Hot-enable via control file
                cpu_ctrl.write_text("1\n", encoding="utf-8")
                daemon.step(tel)
                self.assertEqual((pstate / "max_perf_pct").read_text().strip(), "55")
                self.assertEqual((pstate / "no_turbo").read_text().strip(), "1")

                import json
                data = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertTrue(data["cpu_throttle"]["enabled"])
                self.assertEqual(data["cpu_throttle"]["mode"], d.MODE_HARD)
                self.assertEqual(data["cpu_throttle"]["perf_pct"], 55)

                # Hot-disable restores original values
                cpu_ctrl.write_text("0\n", encoding="utf-8")
                daemon.step(tel)
                self.assertEqual((pstate / "max_perf_pct").read_text().strip(), "100")
                self.assertEqual((pstate / "no_turbo").read_text().strip(), "0")

    def test_check_thermald_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pstate = root / "sys" / "devices" / "system" / "cpu" / "intel_pstate"
            pstate.mkdir(parents=True)
            (pstate / "max_perf_pct").write_text("100\n", encoding="utf-8")
            (pstate / "no_turbo").write_text("0\n", encoding="utf-8")
            rapl = root / "powercap" / "intel-rapl:0"
            rapl.mkdir(parents=True)
            (rapl / "constraint_0_power_limit_uw").write_text("51000000\n", encoding="utf-8")

            # Active + cool -> OK
            st, _, _ = d._check_thermald(60, is_active_fn=lambda _: True, which_fn=lambda _: "/usr/bin/thermald", sys_root=root / "sys", rapl_root=root / "powercap")
            self.assertEqual(st, "OK")

            # Active + hot + unthrottled -> WARN
            st, detail, hint = d._check_thermald(96, is_active_fn=lambda _: True, which_fn=lambda _: "/usr/bin/thermald", sys_root=root / "sys", rapl_root=root / "powercap")
            self.assertEqual(st, "WARN")
            self.assertIn("NOT throttling", detail)
            self.assertIn("[c]", hint)

            # Inactive but installed -> WARN
            st, detail, _ = d._check_thermald(55, is_active_fn=lambda _: False, which_fn=lambda _: "/usr/bin/thermald", sys_root=root / "sys", rapl_root=root / "powercap")
            self.assertEqual(st, "WARN")
            self.assertIn("not active", detail)

            # Missing -> WARN
            st, detail, _ = d._check_thermald(55, is_active_fn=lambda _: False, which_fn=lambda _: None, sys_root=root / "sys", rapl_root=root / "powercap")
            self.assertEqual(st, "WARN")
            self.assertIn("not installed", detail)


if __name__ == "__main__":
    unittest.main()
