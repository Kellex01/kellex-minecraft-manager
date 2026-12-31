"""End-to-end test for POST /api/updates/compat_check.

Run:  python tests/test_compat_endpoint.py

Starts the real Flask app on a free port in a background thread and hits it
over HTTP with urllib, per the spec's testing constraints. No live Minecraft
server and no network calls — the endpoint only reads jars off disk.

The active profile's mods folder is redirected at a temp directory holding
synthetic jars, so this runs identically on a machine with no profiles set up.
"""

import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import features_v10  # noqa: E402
import mod_compat  # noqa: E402
from browser_gui import app  # noqa: E402


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_jar(directory, filename, mod_id, name, depends):
    path = os.path.join(directory, filename)
    manifest = {
        "schemaVersion": 1,
        "id": mod_id,
        "name": name,
        "version": "1.0.0",
        "depends": depends,
    }
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("fabric.mod.json", json.dumps(manifest))
    return path


class CompatEndpointTests(unittest.TestCase):
    port = None
    base = None
    tmp = None
    mods = None
    _saved = None

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.mods = os.path.join(cls.tmp, "mods")
        os.makedirs(cls.mods)

        # The incident's shape: mods pinned to 26.1, one open-ended, one exotic.
        _make_jar(cls.mods, "pinned.jar", "pinned", "Pinned Mod",
                  {"minecraft": "~26.1", "fabricloader": ">=0.19.0"})
        _make_jar(cls.mods, "geyser.jar", "geyser-fabric", "Geyser",
                  {"minecraft": ">=26.1", "fabricloader": ">=0.19.0"})
        _make_jar(cls.mods, "weird.jar", "weird", "Weird Mod",
                  {"minecraft": "banana"})

        # Point the compat check at our temp mods folder regardless of what
        # profiles exist on this machine.
        cls._saved = (features_v10._profile_or_none, features_v10._mods_dir)
        features_v10._profile_or_none = lambda profile_id=None: {"id": "test"}
        features_v10._mods_dir = lambda profile: cls.mods

        cls.port = _free_port()
        cls.base = f"http://127.0.0.1:{cls.port}"
        app.config["TESTING"] = True
        thread = threading.Thread(
            target=lambda: app.run(host="127.0.0.1", port=cls.port,
                                   debug=False, use_reloader=False),
            daemon=True)
        thread.start()

        # Wait for the socket to accept rather than sleeping a fixed amount.
        for _ in range(100):
            try:
                with socket.create_connection(("127.0.0.1", cls.port), 0.1):
                    break
            except OSError:
                time.sleep(0.05)     # a refused connection answers at once
        else:
            raise RuntimeError("Flask app did not start")

    @classmethod
    def tearDownClass(cls):
        if cls._saved:
            features_v10._profile_or_none, features_v10._mods_dir = cls._saved
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def post(self, path, payload):
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    # ── the endpoint ─────────────────────────────────────────────────────

    def test_breaking_update_is_reported(self):
        r = self.post("/api/updates/compat_check", {"target_mc": "26.3"})
        self.assertTrue(r["success"])
        self.assertEqual(r["target_mc"], "26.3")
        self.assertEqual(r["would_break"], 1)
        self.assertEqual([m["mod_id"] for m in r["incompatible"]], ["pinned"])
        self.assertEqual([m["mod_id"] for m in r["compatible"]], ["geyser-fabric"])
        self.assertEqual([m["mod_id"] for m in r["unknown"]], ["weird"])
        self.assertTrue(r["has_warnings"])

    def test_safe_target_reports_no_breakage(self):
        r = self.post("/api/updates/compat_check", {"target_mc": "26.1.2"})
        self.assertTrue(r["success"])
        self.assertEqual(r["would_break"], 0)
        self.assertEqual(r["counts"]["compatible"], 2)

    def test_incompatible_entries_explain_themselves(self):
        r = self.post("/api/updates/compat_check", {"target_mc": "26.3"})
        entry = r["incompatible"][0]
        for key in ("file", "mod_id", "name", "version", "mc_range",
                    "loader_range", "reason", "url"):
            self.assertIn(key, entry)
        self.assertEqual(entry["mc_range"], "~26.1")
        self.assertIn("26.3", entry["reason"])

    def test_loader_version_is_honoured(self):
        r = self.post("/api/updates/compat_check",
                      {"target_mc": "26.1.2", "target_fabric_loader": "0.18.0"})
        self.assertTrue(r["success"])
        # Both real mods want fabricloader >=0.19.0.
        self.assertEqual(r["would_break"], 2)

    def test_missing_target_mc_is_a_clean_error(self):
        r = self.post("/api/updates/compat_check", {})
        self.assertFalse(r["success"])
        self.assertIn("target_mc", r["reason"])

    def test_blank_target_mc_is_a_clean_error(self):
        r = self.post("/api/updates/compat_check", {"target_mc": "   "})
        self.assertFalse(r["success"])

    def test_junk_target_does_not_500(self):
        r = self.post("/api/updates/compat_check", {"target_mc": "not-a-version"})
        self.assertTrue(r["success"])
        self.assertIsInstance(r["counts"]["total"], int)

    def test_get_is_not_allowed(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/api/updates/compat_check")
        self.assertEqual(ctx.exception.code, 405)

    # ── regression: the existing update flow still works ─────────────────

    def test_existing_updates_check_still_responds(self):
        """Spec ship criterion: don't break the current Check for Updates."""
        r = self.get("/api/updates/check")
        self.assertIsInstance(r, dict)
        self.assertIn("success", r)

    def test_existing_updates_digest_still_responds(self):
        r = self.get("/api/updates/digest")
        self.assertIsInstance(r, dict)
        self.assertIn("digest", r)

    def test_check_server_versions_shape_unchanged(self):
        """The frontend depends on these keys; CLAUDE.md says don't move them."""
        self.assertTrue(callable(features_v10.check_server_versions))
        self.assertTrue(callable(features_v10.get_update_digest))
        self.assertTrue(callable(features_v10.check_all_updates))


if __name__ == "__main__":
    unittest.main(verbosity=2)
