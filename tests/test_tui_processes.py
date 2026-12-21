"""Unit tests for v0.7.0 TUI process list, column hit-testing, and htop-style sorting."""

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import gpu_monitor as m  # noqa: E402


class TestTuiProcesses(unittest.TestCase):
    def _sample_apps(self):
        return [
            m.ComputeApp(pid=200, name="python train.py", used_mem_mib="512", cpu_pct=35.0, bottleneck="THERMAL-BOUND", source="GPU"),
            m.ComputeApp(pid=100, name="blender", used_mem_mib="256", cpu_pct=15.0, bottleneck="GPU-BOUND", source="GPU"),
            m.ComputeApp(pid=300, name="gcc", used_mem_mib="-", cpu_pct=92.0, bottleneck="CPU-HIGH", source="CPU"),
            m.ComputeApp(pid=50, name="firefox", used_mem_mib="-", cpu_pct=8.0, bottleneck="CPU-ACTIVE", source="CPU"),
        ]

    def test_sort_processes_all_keys(self) -> None:
        apps = self._sample_apps()
        paused = {100}

        # VRAM desc: GPU apps first (512, 256), then CPU apps
        res = m.sort_processes(apps, "vram", reverse=True, paused_pids=paused)
        self.assertEqual([a.pid for a in res[:2]], [200, 100])
        res_asc = m.sort_processes(apps, "vram", reverse=False, paused_pids=paused)
        self.assertEqual([a.source for a in res_asc[:2]], ["CPU", "CPU"])

        # CPU%
        self.assertEqual([a.pid for a in m.sort_processes(apps, "cpu", reverse=True)], [300, 200, 100, 50])
        self.assertEqual([a.pid for a in m.sort_processes(apps, "cpu", reverse=False)], [50, 100, 200, 300])

        # PID
        self.assertEqual([a.pid for a in m.sort_processes(apps, "pid", reverse=False)], [50, 100, 200, 300])
        self.assertEqual([a.pid for a in m.sort_processes(apps, "pid", reverse=True)], [300, 200, 100, 50])

        # Bottleneck
        bn_asc = [a.bottleneck for a in m.sort_processes(apps, "bottleneck", reverse=False)]
        self.assertEqual(bn_asc, sorted(bn_asc))
        bn_desc = [a.bottleneck for a in m.sort_processes(apps, "bottleneck", reverse=True)]
        self.assertEqual(bn_desc, sorted(bn_desc, reverse=True))

        # State (paused first when desc)
        self.assertEqual(m.sort_processes(apps, "state", reverse=True, paused_pids=paused)[0].pid, 100)
        self.assertNotEqual(m.sort_processes(apps, "state", reverse=False, paused_pids=paused)[0].pid, 100)

        # Name
        self.assertEqual([a.name for a in m.sort_processes(apps, "name", reverse=False)], ["blender", "firefox", "gcc", "python train.py"])
        self.assertEqual([a.name for a in m.sort_processes(apps, "name", reverse=True)], ["python train.py", "gcc", "firefox", "blender"])

    def test_column_at_x(self) -> None:
        inner = 3
        self.assertIsNone(m.column_at_x(2, inner))
        self.assertEqual(m.column_at_x(3, inner), "pid")
        self.assertEqual(m.column_at_x(9, inner), "pid")
        self.assertEqual(m.column_at_x(11, inner), "vram")
        self.assertEqual(m.column_at_x(18, inner), "cpu")
        self.assertEqual(m.column_at_x(25, inner), "bottleneck")
        self.assertEqual(m.column_at_x(39, inner), "state")
        self.assertEqual(m.column_at_x(47, inner), "name")
        self.assertEqual(m.column_at_x(120, inner), "name")

    def test_scan_cpu_processes_mock_proc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            # PID 101: active user process
            p101 = proc / "101"
            p101.mkdir()
            (p101 / "stat").write_text("101 (python3) S 1 1 1 0 -1 0 0 0 0 0 100 50 0 0 20 0 1 0 0 0 0\n", encoding="utf-8")
            (p101 / "cmdline").write_bytes(b"/usr/bin/python3\x00worker.py\x00")
            # PID 102: excluded GPU process
            p102 = proc / "102"
            p102.mkdir()
            (p102 / "stat").write_text("102 (cuda) R 1 1 1 0 -1 0 0 0 0 0 500 500 0 0 20 0 1 0 0 0 0\n", encoding="utf-8")
            (p102 / "cmdline").write_bytes(b"cuda_job\x00")
            # PID 103: kernel thread (ppid=2)
            p103 = proc / "103"
            p103.mkdir()
            (p103 / "stat").write_text("103 (kworker) I 2 0 0 0 -1 0 0 0 0 0 10 0 0 0 20 0 1 0 0 0 0\n", encoding="utf-8")
            (p103 / "cmdline").write_bytes(b"")

            prev = {}
            first = m._scan_cpu_processes(prev, now=1.0, clk_tck=100, exclude_pids={102}, proc_root=proc)
            self.assertEqual([a.pid for a in first], [101])
            self.assertEqual(first[0].source, "CPU")
            self.assertEqual(first[0].used_mem_mib, "-")
            self.assertEqual(first[0].name, "python3 worker.py")

            # Advance jiffies by +80 ticks over 1.0s at clk_tck=100 -> 80% CPU
            (p101 / "stat").write_text("101 (python3) R 1 1 1 0 -1 0 0 0 0 0 150 80 0 0 20 0 1 0 0 0 0\n", encoding="utf-8")
            second = m._scan_cpu_processes(prev, now=2.0, clk_tck=100, exclude_pids={102}, proc_root=proc)
            self.assertEqual(len(second), 1)
            self.assertAlmostEqual(second[0].cpu_pct, 80.0, places=1)
            self.assertEqual(second[0].bottleneck, "CPU-HIGH")


if __name__ == "__main__":
    unittest.main()
