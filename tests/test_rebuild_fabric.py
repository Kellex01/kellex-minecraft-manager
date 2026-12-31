"""Tests for the Fabric server rebuild (spec feature 2).

    python tests/test_rebuild_fabric.py

These NEVER run a real rebuild. The worker is replaced with a stub, or the
call is expected to fail validation before any work starts. Nothing here
touches the live server, downloads an installer, or invokes java.
"""

import json
import os
import socket
import sys
import threading
import time
import unittest
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import features_v10  # noqa: E402
from browser_gui import app  # noqa: E402


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _reset_state():
    features_v10._rebuild_state.update({
        "running": False, "done": False, "step": "", "error": None,
        "result": None, "messages": [], "started_at": None,
    })


class RebuildValidationTests(unittest.TestCase):
    """Argument validation happens before any thread is started."""

    def setUp(self):
        _reset_state()

    def tearDown(self):
        _reset_state()

    def test_missing_mc_version(self):
        r = features_v10.rebuild_fabric_server(loader_version="0.19.5")
        self.assertFalse(r["success"])
        self.assertIn("mc_version", r["reason"])
        self.assertFalse(features_v10._rebuild_state["running"])

    def test_missing_loader_version(self):
        r = features_v10.rebuild_fabric_server(mc_version="26.1.2")
        self.assertFalse(r["success"])
        self.assertIn("loader_version", r["reason"])
        self.assertFalse(features_v10._rebuild_state["running"])

    def test_both_missing(self):
        r = features_v10.rebuild_fabric_server()
        self.assertFalse(r["success"])

    def test_concurrent_rebuild_is_refused(self):
        features_v10._rebuild_state["running"] = True
        try:
            r = features_v10.rebuild_fabric_server(
                mc_version="26.1.2", loader_version="0.19.5")
            self.assertFalse(r["success"])
            self.assertIn("already running", r["reason"])
        finally:
            _reset_state()


class RebuildWorkerTests(unittest.TestCase):
    """Drive rebuild_fabric_server with the worker stubbed out."""

    def setUp(self):
        _reset_state()
        self._real_worker = features_v10._rebuild_worker

    def tearDown(self):
        features_v10._rebuild_worker = self._real_worker
        _reset_state()

    def test_starts_thread_and_reports_progress(self):
        seen = {}

        def fake_worker(profile_id, mc_version, loader_version, restart_after):
            seen.update(profile_id=profile_id, mc_version=mc_version,
                        loader_version=loader_version,
                        restart_after=restart_after)
            features_v10._rebuild_log("stub running")
            features_v10._rebuild_set(step="done", result={"stub": True})
            features_v10._rebuild_set(running=False, done=True)

        features_v10._rebuild_worker = fake_worker
        r = features_v10.rebuild_fabric_server(
            mc_version="26.1.2", loader_version="0.19.5", restart_after=False)
        self.assertTrue(r["success"])
        self.assertTrue(r["started"])

        for _ in range(100):
            if features_v10.get_rebuild_status()["done"]:
                break
            time.sleep(0.02)

        status = features_v10.get_rebuild_status()
        self.assertTrue(status["done"])
        self.assertFalse(status["running"])
        self.assertEqual(status["result"], {"stub": True})
        self.assertIn("stub running", status["messages"])
        self.assertEqual(seen["mc_version"], "26.1.2")
        self.assertEqual(seen["loader_version"], "0.19.5")
        self.assertFalse(seen["restart_after"])

    def test_worker_failure_is_captured_not_raised(self):
        def exploding_worker(*args):
            try:
                raise RuntimeError("java not found")
            except Exception as e:
                features_v10._rebuild_set(error=str(e), step="failed")
            finally:
                features_v10._rebuild_set(running=False, done=True)

        features_v10._rebuild_worker = exploding_worker
        features_v10.rebuild_fabric_server(
            mc_version="26.1.2", loader_version="0.19.5")

        for _ in range(100):
            if features_v10.get_rebuild_status()["done"]:
                break
            time.sleep(0.02)

        status = features_v10.get_rebuild_status()
        self.assertEqual(status["error"], "java not found")
        self.assertEqual(status["step"], "failed")
        self.assertFalse(status["running"])


class RebuildHelperTests(unittest.TestCase):
    def test_log_is_capped(self):
        _reset_state()
        for i in range(500):
            features_v10._rebuild_log(f"line {i}")
        msgs = features_v10.get_rebuild_status()["messages"]
        self.assertLessEqual(len(msgs), 400)
        # Newest lines survive; oldest are dropped.
        self.assertIn("line 499", msgs)
        _reset_state()

    def test_log_truncates_long_lines(self):
        _reset_state()
        features_v10._rebuild_log("x" * 1000)
        self.assertEqual(len(features_v10.get_rebuild_status()["messages"][0]), 300)
        _reset_state()

    def test_locate_launch_jar(self):
        import tempfile
        import shutil as _shutil
        tmp = tempfile.mkdtemp()
        try:
            self.assertIsNone(features_v10._locate_launch_jar(tmp))
            open(os.path.join(tmp, "fabric-installer.jar"), "w").close()
            self.assertIsNone(features_v10._locate_launch_jar(tmp))
            open(os.path.join(tmp, "fabric-server-mc.26.1.2-loader.0.19.5.jar"),
                 "w").close()
            self.assertTrue(
                features_v10._locate_launch_jar(tmp).startswith("fabric-server-mc"))
            open(os.path.join(tmp, "fabric-server-launch.jar"), "w").close()
            self.assertEqual(features_v10._locate_launch_jar(tmp),
                             "fabric-server-launch.jar")
        finally:
            _shutil.rmtree(tmp, ignore_errors=True)

    def test_locate_launch_jar_missing_dir(self):
        self.assertIsNone(features_v10._locate_launch_jar("/no/such/dir"))


class RebuildEndpointTests(unittest.TestCase):
    """HTTP surface. Validation only — no rebuild is ever started."""

    port = None
    base = None

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.base = f"http://127.0.0.1:{cls.port}"
        app.config["TESTING"] = True
        threading.Thread(
            target=lambda: app.run(host="127.0.0.1", port=cls.port,
                                   debug=False, use_reloader=False),
            daemon=True).start()
        for _ in range(100):
            try:
                with socket.create_connection(("127.0.0.1", cls.port), 0.1):
                    break
            except OSError:
                time.sleep(0.05)     # a refused connection answers at once
        else:
            raise RuntimeError("Flask app did not start")

    def setUp(self):
        _reset_state()

    def tearDown(self):
        _reset_state()

    def post(self, path, payload):
        req = urllib.request.Request(
            self.base + path, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_missing_mc_version_rejected(self):
        r = self.post("/api/server/rebuild_fabric", {"loader_version": "0.19.5"})
        self.assertFalse(r["success"])
        self.assertIn("mc_version", r["reason"])

    def test_missing_loader_version_rejected(self):
        r = self.post("/api/server/rebuild_fabric", {"mc_version": "26.1.2"})
        self.assertFalse(r["success"])
        self.assertIn("loader_version", r["reason"])

    def test_empty_body_rejected(self):
        r = self.post("/api/server/rebuild_fabric", {})
        self.assertFalse(r["success"])

    def test_blank_strings_rejected(self):
        r = self.post("/api/server/rebuild_fabric",
                      {"mc_version": "  ", "loader_version": "  "})
        self.assertFalse(r["success"])

    def test_refuses_while_a_rebuild_is_running(self):
        features_v10._rebuild_state["running"] = True
        try:
            r = self.post("/api/server/rebuild_fabric",
                          {"mc_version": "26.1.2", "loader_version": "0.19.5"})
            self.assertFalse(r["success"])
            self.assertIn("already running", r["reason"])
        finally:
            _reset_state()

    def test_status_endpoint_shape(self):
        r = self.get("/api/server/rebuild_fabric/status")
        for key in ("success", "running", "done", "step", "error", "result",
                    "messages", "started_at"):
            self.assertIn(key, r)
        self.assertFalse(r["running"])

    def test_rebuild_is_post_only(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/api/server/rebuild_fabric")
        self.assertEqual(ctx.exception.code, 405)

    def test_loader_list_endpoint_shape(self):
        """Hits Fabric's meta API. Tolerates being offline — the contract is
        that it always returns a list, never an error page."""
        r = self.get("/api/server/fabric_loaders")
        self.assertIn("loaders", r)
        self.assertIsInstance(r["loaders"], list)
        for entry in r["loaders"][:3]:
            self.assertIn("version", entry)
            self.assertIn("stable", entry)


if __name__ == "__main__":
    import urllib.error  # noqa: F401  (used in an assertRaises above)
    unittest.main(verbosity=2)
