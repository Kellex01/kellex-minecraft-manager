"""Tests for the compat off-ramp lookup (spec feature 1, "show what's available").

    python tests/test_compat_offramp.py

Modrinth is stubbed — no network calls are made.
"""

import json
import os
import socket
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import features_v10  # noqa: E402
import mods_modrinth  # noqa: E402
from browser_gui import app  # noqa: E402


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


CACHE = {
    "compatible": [
        {"jar": "sodium.jar", "slug": "sodium", "name": "Sodium",
         "modrinth_url": "https://modrinth.com/mod/sodium"},
    ],
    "has_update": [
        {"jar": "geyser.jar", "slug": "geyser", "name": "Geyser",
         "modrinth_url": "https://modrinth.com/mod/geyser"},
    ],
    "wrong_version": [
        {"jar": "oldmod.jar", "slug": "oldmod", "name": "Old Mod",
         "modrinth_url": "https://modrinth.com/mod/oldmod"},
    ],
}


class OfframpTests(unittest.TestCase):
    def setUp(self):
        self._saved = (
            features_v10._profile_or_none,
            mods_modrinth.load_scan_cache,
            mods_modrinth._profile_mc_loader,
            mods_modrinth.modrinth_get,
        )
        features_v10._profile_or_none = lambda profile_id=None: {"id": "test"}
        mods_modrinth.load_scan_cache = lambda p: CACHE
        mods_modrinth._profile_mc_loader = lambda p: ("26.1.2", "fabric")

    def tearDown(self):
        (features_v10._profile_or_none,
         mods_modrinth.load_scan_cache,
         mods_modrinth._profile_mc_loader,
         mods_modrinth.modrinth_get) = self._saved

    def stub_modrinth(self, responses):
        """responses: {slug: value returned by modrinth_get}"""
        def fake(path, params=None):
            slug = path.split("/")[2]
            return responses.get(slug, [])
        mods_modrinth.modrinth_get = fake

    def test_available_when_modrinth_has_a_matching_version(self):
        self.stub_modrinth({"sodium": [
            {"version_number": "0.7.0", "game_versions": ["26.3"],
             "loaders": ["fabric"]},
        ]})
        r = features_v10.find_target_versions(
            target_mc="26.3", files=["sodium.jar"])
        self.assertTrue(r["success"])
        self.assertEqual(r["mods"][0]["status"], "available")
        self.assertEqual(r["mods"][0]["target_version"], "0.7.0")

    def test_none_when_no_version_matches(self):
        self.stub_modrinth({"sodium": []})
        r = features_v10.find_target_versions(
            target_mc="26.3", files=["sodium.jar"])
        self.assertEqual(r["mods"][0]["status"], "none")
        self.assertIsNone(r["mods"][0]["target_version"])

    def test_wrong_loader_does_not_count_as_available(self):
        self.stub_modrinth({"sodium": [
            {"version_number": "0.7.0", "game_versions": ["26.3"],
             "loaders": ["forge"]},
        ]})
        r = features_v10.find_target_versions(
            target_mc="26.3", files=["sodium.jar"])
        self.assertEqual(r["mods"][0]["status"], "none")

    def test_api_failure_is_unknown_not_none(self):
        """A lookup failure must not be reported as 'no version exists'."""
        mods_modrinth.modrinth_get = lambda path, params=None: None
        r = features_v10.find_target_versions(
            target_mc="26.3", files=["sodium.jar"])
        self.assertEqual(r["mods"][0]["status"], "unknown")

    def test_unscanned_jar_is_unknown(self):
        self.stub_modrinth({})
        r = features_v10.find_target_versions(
            target_mc="26.3", files=["never-scanned.jar"])
        self.assertEqual(r["mods"][0]["status"], "unknown")
        self.assertEqual(r["mods"][0]["slug"], "")

    def test_resolves_slugs_from_every_cache_bucket(self):
        self.stub_modrinth({
            "sodium": [{"version_number": "1", "game_versions": ["26.3"],
                        "loaders": ["fabric"]}],
            "geyser": [{"version_number": "2", "game_versions": ["26.3"],
                        "loaders": ["fabric"]}],
            "oldmod": [{"version_number": "3", "game_versions": ["26.3"],
                        "loaders": ["fabric"]}],
        })
        r = features_v10.find_target_versions(
            target_mc="26.3",
            files=["sodium.jar", "geyser.jar", "oldmod.jar"])
        self.assertEqual([m["status"] for m in r["mods"]],
                         ["available"] * 3)

    def test_lookup_count_is_capped(self):
        self.stub_modrinth({})
        files = [f"mod{i}.jar" for i in range(features_v10.OFFRAMP_MAX_LOOKUPS + 15)]
        r = features_v10.find_target_versions(target_mc="26.3", files=files)
        self.assertTrue(r["truncated"])
        self.assertEqual(r["checked"], features_v10.OFFRAMP_MAX_LOOKUPS)

    def test_not_truncated_under_the_cap(self):
        self.stub_modrinth({})
        r = features_v10.find_target_versions(
            target_mc="26.3", files=["a.jar", "b.jar"])
        self.assertFalse(r["truncated"])

    def test_missing_target_mc(self):
        r = features_v10.find_target_versions(files=["sodium.jar"])
        self.assertFalse(r["success"])
        self.assertIn("target_mc", r["reason"])

    def test_empty_file_list(self):
        self.stub_modrinth({})
        r = features_v10.find_target_versions(target_mc="26.3", files=[])
        self.assertTrue(r["success"])
        self.assertEqual(r["mods"], [])


class OfframpEndpointTests(unittest.TestCase):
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
                time.sleep(0.05)
        else:
            raise RuntimeError("Flask app did not start")

    def post(self, payload):
        req = urllib.request.Request(
            self.base + "/api/updates/compat_offramp",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_missing_target_mc_rejected(self):
        r = self.post({"files": ["a.jar"]})
        self.assertFalse(r["success"])
        self.assertIn("target_mc", r["reason"])

    def test_files_must_be_a_list(self):
        r = self.post({"target_mc": "26.3", "files": "not-a-list"})
        self.assertFalse(r["success"])
        self.assertIn("list", r["reason"])

    def test_always_returns_a_mods_key(self):
        r = self.post({"target_mc": "26.3", "files": []})
        self.assertIn("mods", r)
        self.assertIsInstance(r["mods"], list)

    def test_get_not_allowed(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(
                self.base + "/api/updates/compat_offramp", timeout=10)
        self.assertEqual(ctx.exception.code, 405)


if __name__ == "__main__":
    unittest.main(verbosity=2)
