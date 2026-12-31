"""The numbers behind the CPU and memory graphs."""
import os
import subprocess
import sys
import time
import unittest
from collections import deque
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import browser_gui  # noqa: E402
import core_v10  # noqa: E402
import usage  # noqa: E402


class Usage(unittest.TestCase):
    def setUp(self):
        for name in ("_points", "_last"):
            p = mock.patch.object(usage, name, {})
            p.start()
            self.addCleanup(p.stop)

    @unittest.skipUnless(usage.psutil, "needs psutil")
    def test_counts_a_busy_server_and_what_it_started(self):
        # Like Forge: a launcher that starts the real thing. That one keeps one core busy and holds 80 MB.
        busy = "x = bytearray(80_000_000)\nprint('up', flush=True)\nwhile True: pass"
        launcher = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {busy!r}])"
        proc = subprocess.Popen([sys.executable, "-c", launcher], stdout=subprocess.PIPE)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait)
        self.addCleanup(lambda: [p.kill() for p in [*usage.psutil.Process(proc.pid).children(recursive=True), proc]])
        proc.stdout.readline()
        with mock.patch.dict(core_v10._v10_processes, {"s": proc}, clear=True), mock.patch.object(usage, "CORES", 1):
            usage.sample()
            self.assertEqual(usage._points, {})     # one reading says nothing about speed
            time.sleep(1)
            usage.sample()
        (_, cpu, ram), = usage._points["s"]
        self.assertGreater(cpu, 20)
        self.assertGreater(ram, 80_000_000)

    @unittest.skipUnless(usage.psutil, "needs psutil")
    def test_the_page_gets_one_hour_or_a_day_averaged(self):
        now = int(time.time())
        usage._points["s"] = deque((now - 86000 + i * 15, i % 2 * 10, 1000) for i in range(5700))
        get = browser_gui.app.test_client().get
        day = get("/api/v10/profiles/s/usage?hours=24").json
        self.assertLessEqual(len(day["points"]), usage.MOST + 1)
        self.assertAlmostEqual(day["points"][100][1], 5, delta=1)
        self.assertGreater(day["ram_total"], day["ram_used"])
        hour = get("/api/v10/profiles/s/usage").json
        self.assertTrue(all(p[0] >= now - 3601 for p in hour["points"]))
        self.assertEqual(get("/api/v10/profiles/other/usage").json["points"], [])

    def test_says_what_is_missing_without_psutil(self):
        with mock.patch.object(usage, "psutil", None):
            self.assertIn("pip install psutil", browser_gui.app.test_client().get("/api/v10/profiles/s/usage").json["reason"])


if __name__ == "__main__":
    unittest.main()
