"""Unit tests for backend, nvidia-smi, and config diagnostics."""

from __future__ import annotations

import io
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import sys
import unittest

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_DIR))

import gpu_throttle_daemon as gtd  # noqa: E402


class TestDiagnostics(unittest.TestCase):
    def test_classify_missing_binary(self) -> None:
        code, msg, hint = gtd.classify_nvidia_smi_error(127, "", "", binary_path=None)
        self.assertEqual(code, "MISSING_BINARY")
        self.assertIn("not found", msg)
        self.assertIn("nvidia-utils", hint)

    def test_classify_version_mismatch(self) -> None:
        code, _, hint = gtd.classify_nvidia_smi_error(
            18, "", "Failed to initialize NVML: Driver/library version mismatch", "/usr/bin/nvidia-smi"
        )
        self.assertEqual(code, "VERSION_MISMATCH")
        self.assertIn("Reboot", hint)

    def test_classify_nvml_init_failed(self) -> None:
        code, _, hint = gtd.classify_nvidia_smi_error(
            9, "", "NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver.", "/usr/bin/nvidia-smi"
        )
        self.assertEqual(code, "NVML_INIT_FAILED")
        self.assertIn("lsmod", hint)

    def test_classify_no_devices(self) -> None:
        code, _, hint = gtd.classify_nvidia_smi_error(
            6, "No devices were found", "", "/usr/bin/nvidia-smi"
        )
        self.assertEqual(code, "NO_DEVICES")
        self.assertIn("Optimus", hint)

    def test_classify_timeout(self) -> None:
        code, _, _ = gtd.classify_nvidia_smi_error(None, "", "", "/usr/bin/nvidia-smi")
        self.assertEqual(code, "TIMEOUT")

    def test_classify_bad_output(self) -> None:
        code, _, _ = gtd.classify_nvidia_smi_error(0, "garbage,data", "", "/usr/bin/nvidia-smi")
        self.assertEqual(code, "BAD_OUTPUT")

    def test_validate_config(self) -> None:
        self.assertEqual(gtd.validate_config(gtd.Config()), [])
        bad_temps = gtd.Config(start_temp_c=92, hard_temp_c=90)
        self.assertTrue(any("Thermal thresholds" in e for e in gtd.validate_config(bad_temps)))
        bad_caps = gtd.Config(start_cap_mhz=500, hard_cap_mhz=900)
        self.assertTrue(any("Clock caps" in e for e in gtd.validate_config(bad_caps)))

    def test_run_diagnostics_failure_with_nouveau(self) -> None:
        cfg = gtd.Config()
        checks = gtd.run_diagnostics(
            cfg,
            which_fn=lambda _: None,
            pci_count_fn=lambda: 1,
            drivers_fn=lambda: (False, True),
            geteuid_fn=lambda: 1000,
        )
        by_name = {c["name"]: c for c in checks}
        self.assertEqual(by_name["Kernel driver"]["status"], "FAIL")
        self.assertIn("nouveau", by_name["Kernel driver"]["detail"])
        self.assertEqual(by_name["nvidia-smi binary"]["status"], "FAIL")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = gtd.print_diagnostics(checks, as_json=True)
        self.assertEqual(rc, 1)
        self.assertIn('"overall": "FAIL"', buf.getvalue())

    def test_run_diagnostics_healthy_mock(self) -> None:
        def fake_cmd(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if any("query-gpu=" in x for x in cmd):
                return subprocess.CompletedProcess(
                    cmd, 0, "NVIDIA GeForce MX230, 52, P8, 139, 1911, 405, 3004, Not Active, Not Active, Not Active\n", ""
                )
            if any("query-supported-clocks=" in x for x in cmd):
                return subprocess.CompletedProcess(cmd, 0, "139, 405\n1506, 2505\n1911, 3004\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        checks = gtd.run_diagnostics(
            gtd.Config(),
            cmd_runner=fake_cmd,
            which_fn=lambda _: "/usr/bin/nvidia-smi",
            pci_count_fn=lambda: 1,
            drivers_fn=lambda: (True, False),
            geteuid_fn=lambda: 0,
        )
        by_name = {c["name"]: c for c in checks}
        for key in ("Python runtime", "Configuration", "NVIDIA PCI hardware", "Kernel driver", "nvidia-smi binary", "Telemetry query", "Supported clocks", "Clock-clamp privileges"):
            self.assertEqual(by_name[key]["status"], "OK", f"{key}: {by_name[key]}")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = gtd.print_diagnostics(checks, as_json=False)
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
