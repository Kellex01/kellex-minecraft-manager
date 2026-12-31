"""Floodgate comes from Modrinth, and never ends up in the mods folder twice."""
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.request
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core_v10  # noqa: E402


class GeyserInstall(unittest.TestCase):
    def setUp(self):
        self.server = tempfile.mkdtemp(prefix="ksm_geyser_")
        self.addCleanup(shutil.rmtree, self.server, True)
        self.mods = os.path.join(self.server, "mods")
        os.makedirs(self.mods)

    def install(self, missing=()):
        def answer(req, timeout=None):
            url = req.full_url
            if "api.modrinth.com" in url:
                slug = url.split("/project/")[1].split("/")[0]
                body = [] if slug in missing else [{
                    "version_type": "release", "version_number": "9", "game_versions": ["26.3"],
                    "files": [{"primary": True, "filename": f"{slug}-9.jar", "url": f"https://cdn/{slug}"}]}]
                body = json.dumps(body).encode()
            else:
                self.assertNotIn("floodgate/versions", url)     # that address is a 404
                body = url.encode()
            r = mock.MagicMock()
            r.__enter__.return_value.read.return_value = body
            return r
        with mock.patch.object(urllib.request, "urlopen", answer):
            return core_v10.install_geyser_into(self.server, mc_version="26.3")

    def test_all_three_are_installed(self):
        r = self.install()
        self.assertTrue(r["success"] and r["floodgate"]["success"], r)
        self.assertEqual(["Geyser-Fabric.jar", "fabric-api-9.jar", "floodgate-fabric.jar"],
                         sorted(os.listdir(self.mods)))
        with open(os.path.join(self.mods, "floodgate-fabric.jar")) as f:
            self.assertEqual("https://cdn/floodgate", f.read())

    def test_a_floodgate_already_there_is_replaced_not_doubled(self):
        have = "Floodgate-Fabric-2.2.6-b63.jar"
        open(os.path.join(self.mods, have), "w").close()
        self.assertTrue(self.install()["floodgate"]["success"])
        self.assertEqual([have], [n for n in os.listdir(self.mods) if "floodgate" in n.lower()])
        self.assertGreater(os.path.getsize(os.path.join(self.mods, have)), 0)

    def test_a_second_copy_is_found_by_what_it_is_and_turned_off(self):
        for name, ident in (("bedrock-login.jar", "floodgate"), ("Floodgate-Fabric-2.2.7-b69.jar", "floodgate"),
                            ("floodgate-extras.jar", "extras")):
            with zipfile.ZipFile(os.path.join(self.mods, name), "w") as z:
                z.writestr("fabric.mod.json", json.dumps({"id": ident}))
        self.assertTrue(self.install()["floodgate"]["success"])
        names = os.listdir(self.mods)
        self.assertEqual(1, sum(n in names for n in ("bedrock-login.jar", "Floodgate-Fabric-2.2.7-b69.jar")))
        self.assertEqual(1, sum(n.endswith(".jar.disabled") for n in names))
        self.assertIn("floodgate-extras.jar", names)        # another mod with a similar name
        self.assertNotIn("floodgate-fabric.jar", names)

    def test_a_failed_download_leaves_both_copies_alone(self):
        have = ["Floodgate-a.jar", "Floodgate-b.jar"]
        for name in have:
            open(os.path.join(self.mods, name), "w").close()
        self.assertFalse(self.install(missing=("floodgate",))["floodgate"]["success"])
        self.assertEqual(have, sorted(n for n in os.listdir(self.mods) if "loodgate" in n))

    def test_geyser_still_installs_without_a_floodgate(self):
        r = self.install(missing=("floodgate",))
        self.assertTrue(r["success"])
        self.assertIn("No floodgate found on Modrinth for MC 26.3", r["floodgate"]["error"])


if __name__ == "__main__":
    unittest.main()
