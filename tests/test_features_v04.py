"""Unit tests for v0.4.0 features: paste health, bottleneck detection, profiles, and multi/single-user mode."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_DIR))

import gpu_throttle_daemon as gtd  # noqa: E402


class TestFeaturesV04(unittest.TestCase):
    def test_analyze_thermal_paste_collecting(self) -> None:
        samples = [(52, 5, False, False)] * 5
        res = gtd.analyze_thermal_paste(samples)
        self.assertEqual(res["status"], "COLLECTING")

    def test_analyze_thermal_paste_healthy(self) -> None:
        samples = (
            [(50, 5, False, False)] * 10
            + [(68, 30, False, False)] * 10
            + [(80, 85, False, False)] * 10
        )
        res = gtd.analyze_thermal_paste(samples)
        self.assertEqual(res["status"], "HEALTHY")
        self.assertAlmostEqual(res["idle_avg_c"], 50.0, delta=0.5)
        self.assertAlmostEqual(res["heavy_avg_c"], 80.0, delta=0.5)
        self.assertGreater(res["slope_c_per_10pct"], 0.0)

    def test_analyze_thermal_paste_check_cooling(self) -> None:
        samples = [(64, 5, False, False)] * 10 + [(82, 70, False, False)] * 10
        res = gtd.analyze_thermal_paste(samples)
        self.assertEqual(res["status"], "CHECK_COOLING")
        self.assertTrue(res["warning"])

    def test_analyze_thermal_paste_degraded_idle_and_heavy(self) -> None:
        samples_idle = [(73, 4, False, False)] * 12
        self.assertEqual(gtd.analyze_thermal_paste(samples_idle)["status"], "PASTE_DEGRADED")

        samples_heavy = [(94, 80, True, False)] * 12
        res = gtd.analyze_thermal_paste(samples_heavy)
        self.assertEqual(res["status"], "PASTE_DEGRADED")
        self.assertIn("repast", res["warning"].lower())

    def test_classify_bottleneck_modes(self) -> None:
        self.assertEqual(gtd.classify_bottleneck(90, 20, True, False, "NORMAL"), "THERMAL-BOUND")
        self.assertEqual(gtd.classify_bottleneck(40, 20, False, False, "THROTTLING"), "THERMAL-BOUND")
        self.assertEqual(gtd.classify_bottleneck(92, 30, False, False, "NORMAL"), "GPU-BOUND")
        self.assertEqual(gtd.classify_bottleneck(35, 95, False, False, "NORMAL"), "CPU-BOUND")
        self.assertEqual(gtd.classify_bottleneck(70, 65, False, False, "NORMAL"), "BALANCED")
        self.assertEqual(gtd.classify_bottleneck(10, 5, False, False, "NORMAL"), "IDLE/WAIT")

    def test_load_and_apply_profiles_and_reject_invalid(self) -> None:
        cfg_path = Path(__file__).resolve().parents[1] / "config" / "gpu-throttle.conf"
        profiles = gtd.load_profiles(cfg_path)
        for name in ("balanced", "silent", "performance", "training"):
            self.assertIn(name, profiles)

        cfg = gtd.load_config(cfg_path)
        gtd.apply_profile(cfg, "silent", profiles)
        self.assertEqual(cfg.active_profile, "silent")
        self.assertEqual(cfg.start_temp_c, 72.0)
        self.assertEqual(cfg.hard_temp_c, 82.0)

        # Invalid custom profile should be rejected
        bad = {"broken": {"start_temp_c": 95.0, "hard_temp_c": 85.0}}
        with self.assertRaises(ValueError):
            gtd.apply_profile(cfg, "broken", bad)

    def test_custom_user_profile_override_and_live_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            user_prof = tpath / "profiles.conf"
            user_prof.write_text(
                "[profile:cool_night]\nrelease_temp_c = 65\nstart_temp_c = 70\n"
                "hard_temp_c = 80\ncritical_temp_c = 86\ncritical_release_temp_c = 78\n"
                "start_cap_mhz = 1100\nhard_cap_mhz = 450\ncritical_cap_mhz = 250\n",
                encoding="utf-8",
            )
            cfg = gtd.Config(
                state_file=tpath / "state.json",
                history_csv=tpath / "history.csv",
                active_profile_file=tpath / "active_profile",
                user_profiles_file=user_prof,
            )
            daemon = gtd.GpuThrottleDaemon(cfg, dry_run=True)
            self.assertIn("cool_night", daemon.profiles)
            (tpath / "active_profile").write_text("cool_night\n", encoding="utf-8")
            daemon._maybe_reload_profile()
            self.assertEqual(daemon.cfg.active_profile, "cool_night")
            self.assertEqual(daemon.cfg.start_temp_c, 70.0)
            self.assertEqual(daemon.cfg.start_cap_mhz, 1100)

    def test_single_user_uid_filter(self) -> None:
        cfg = gtd.Config(mode="single-user")
        daemon = gtd.GpuThrottleDaemon(cfg, dry_run=True)
        apps = [
            gtd.ComputeApp(pid=111, name="/usr/bin/python3"),
            gtd.ComputeApp(pid=222, name="/usr/bin/python3"),
        ]
        # Simulate pid 111 owned by current uid, pid 222 owned by another user
        orig_uid = gtd._process_uid
        try:
            gtd._process_uid = lambda pid: 1000 if pid == 111 else 1001
            daemon._target_uid = 1000
            eligible = daemon._eligible_pids(apps)
            self.assertEqual([a.pid for a in eligible], [111])
        finally:
            gtd._process_uid = orig_uid


if __name__ == "__main__":
    unittest.main()
