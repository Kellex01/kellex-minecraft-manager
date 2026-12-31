"""The packs that the Modpack Builder makes for players."""

import hashlib
import json
import os
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import browser_gui  # noqa: E402
import client_pack  # noqa: E402
import core_v10  # noqa: E402
import mods_modrinth  # noqa: E402

# name: the mods it needs
MODS = {"pets": ["lib"], "lib": [], "map": ["lib", "gone"], "backups": [], "secret": []}


def version(name, content):
    return {"project_id": "id-" + name, "dependencies": [
                {"project_id": "id-" + d, "dependency_type": "required"} for d in MODS.get(name, [])],
            "files": [{"filename": name + ".jar", "url": "https://example.com/" + name, "size": 1, "primary": True,
                       "hashes": {"sha1": "1", "sha512": hashlib.sha512(content).hexdigest()}}]}


class Packs(unittest.TestCase):
    def setUp(self):
        ws = tempfile.TemporaryDirectory()
        self.addCleanup(ws.cleanup)
        for name, value in (("get_workspace", ws.name), ("get_active_profile", None)):
            m = mock.patch.object(core_v10, name, return_value=value)
            m.start()
            self.addCleanup(m.stop)
        self.web = browser_gui.app.test_client()

    def server(self, loader, build):
        p = core_v10.make_profile_dict("t", "T", "java-fabric")
        p["runtime"].update(loader=loader, mc_version="1.21.1", server_build=build)
        folder = core_v10.create_profile_folder(p)
        core_v10.get_active_profile.return_value = p
        mods = mods_modrinth._profile_mods_dir(p)
        os.makedirs(mods, exist_ok=True)
        for m in MODS:
            with open(os.path.join(mods, m + ".jar"), "wb") as f:
                f.write(m.encode())
        mods_modrinth.save_scan_cache(p, {"compatible": [{"slug": m, "jar": m + ".jar"} for m in MODS],
                                          "not_on_modrinth": ["homemade.jar"]})
        return folder

    def build(self, kind, buckets):
        known = {hashlib.sha512(m.encode()).hexdigest(): version(m, m.encode()) for m in MODS}
        with mock.patch.object(client_pack, "modrinth", return_value=known), \
             mock.patch.object(mods_modrinth, "modrinth_get", side_effect=lambda path, q=None: (
                 [version("sodium", b"new")] if "/sodium/" in path else None)):
            r = self.web.post("/api/modpacks/build", json={"type": kind, "config": {"buckets": buckets}}).json
        if not r["success"]:
            return r, None
        with zipfile.ZipFile(r["path"]) as z:
            m = json.loads(z.read("modrinth.index.json"))
        return r, {**m, "files": {os.path.basename(f["path"]): f["env"]["client"] for f in m["files"]}}

    BUCKETS = {"required": ["pets"], "optional": ["map", "sodium"], "server_only": ["backups", "lib"], "excluded": ["secret"]}

    def test_each_button_makes_its_own_pack(self):
        self.server("fabric", "0.20.1")
        r, m = self.build("required", self.BUCKETS)
        self.assertEqual(m["files"], {"pets.jar": "required", "lib.jar": "required"})     # a needed mod comes along
        self.assertEqual((r["also"], r["not_on_modrinth"]), (["lib.jar"], ["homemade.jar"]))
        self.assertEqual(m["dependencies"], {"minecraft": "1.21.1", "fabric-loader": "0.20.1"})
        _, m = self.build("optional", self.BUCKETS)
        self.assertEqual(m["files"], {"pets.jar": "required", "lib.jar": "required", "map.jar": "optional", "sodium.jar": "optional"})
        _, m = self.build("server", self.BUCKETS)
        self.assertEqual(m["files"], {"pets.jar": "required", "lib.jar": "required", "backups.jar": "unsupported"})
        _, m = self.build("full", self.BUCKETS)
        self.assertEqual(len(m["files"]), 5)

    def test_launchers_know_the_name_of_the_loader(self):
        self.server("forge", "1.21.1-52.1.0")
        self.assertEqual(self.build("required", self.BUCKETS)[1]["dependencies"], {"minecraft": "1.21.1", "forge": "52.1.0"})

    def test_says_why_there_is_no_pack(self):
        self.assertIn("No active", self.build("required", {})[0]["reason"])
        self.server("fabric", "0.20.1")
        self.assertIn("no mods", self.build("required", {})[0]["reason"])

    def test_only_the_mod_itself_can_say_that_players_do_not_need_it(self):
        with tempfile.TemporaryDirectory() as d:
            for env, answer in (("server", True), ("*", False), ("client", False)):
                jar = os.path.join(d, "a.jar")
                with zipfile.ZipFile(jar, "w") as z:
                    z.writestr("fabric.mod.json", json.dumps({"id": "a", "environment": env}))
                self.assertIs(mods_modrinth._server_only(jar, "a"), answer)
            with open(jar, "w") as f:
                f.write("not a zip")
            self.assertFalse(mods_modrinth._server_only(jar, "a"))
            self.assertTrue(mods_modrinth._server_only(jar, "geyser"))

    def test_what_modrinth_calls_server_only_is_a_guess_to_check(self):
        with tempfile.TemporaryDirectory() as d:
            def jar(name, **meta):
                with zipfile.ZipFile(os.path.join(d, name + ".jar"), "w") as z:
                    z.writestr("fabric.mod.json", json.dumps({"id": name, **meta}))
            jar("chunks")
            jar("lib")
            jar("pets", depends={"lib": "*"})
            jar("sure", environment="server")
            with open(os.path.join(d, "broken.jar"), "w") as f:
                f.write("not a zip")
            entries = [{"jar": n + ".jar", "client_side": side, "server_only": n == "sure"} for n, side in (
                ("chunks", "unsupported"), ("lib", "unsupported"), ("pets", "required"),
                ("sure", "unsupported"), ("broken", "unsupported"))]
            mods_modrinth._guess_server_only(d, entries)
        # lib is needed by pets, sure says so itself, and broken cannot be read
        self.assertEqual(["chunks.jar"], [e["jar"] for e in entries if e["server_only_guess"]])

    def test_plugin_servers_need_no_pack(self):
        self.server("paper", "9")
        self.assertIn("no pack", self.build("required", self.BUCKETS)[0]["reason"])

    def test_download_stays_in_its_folder(self):
        folder = self.server("fabric", "0.20.1")
        r, _ = self.build("required", self.BUCKETS)
        with self.web.get("/api/modpacks/download?filename=" + r["filename"]) as x:
            self.assertEqual(x.status_code, 200)
        os.rename(r["path"], os.path.join(folder, "x.mrpack"))
        for name in ("../x.mrpack", "nothing.mrpack", "../profile.json", ""):
            self.assertEqual(self.web.get("/api/modpacks/download?filename=" + name).status_code, 404, name)


if __name__ == "__main__":
    unittest.main()
