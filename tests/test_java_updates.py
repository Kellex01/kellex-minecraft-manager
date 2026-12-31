"""Nightly updates of a Java server, with a stand-in for Java, Paper, Modrinth and GeyserMC."""

import hashlib
import io
import json
import os
import sys
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_homelab import Base  # noqa: E402

import core_v10  # noqa: E402
import java_updates  # noqa: E402
import scheduler_v10  # noqa: E402
import server_types  # noqa: E402

# Reads the jars like a server would: one that says "crash" stops it, one that says "broken" does not load.
JAVA = f"""#!{sys.executable}
import os, sys, zipfile
said = lambda jar: zipfile.ZipFile(jar).read("what").decode()
os.makedirs("logs", exist_ok=True)
log = open("logs/latest.log", "w")
def say(x):
    print(x, flush=True)
    print(x, file=log, flush=True)
if "crash" in said("server.jar"):
    sys.exit(1)
open("world", "w").write(said("server.jar"))
for f in sorted(os.listdir("plugins")):
    if f.endswith(".jar") and "broken" in said("plugins/" + f):
        say(f"[ERROR]: Could not load plugin '{{f}}' in folder 'plugins'")
if os.path.exists("plugins/Geyser-Spigot.jar") and "dead" not in said("plugins/Geyser-Spigot.jar"):
    say("[Geyser-Spigot] Done (0.5s)! Run /geyser help for help!")
say('Done (1.2s)! For help, type "help"')
for line in sys.stdin:
    if line.strip() == "stop":
        break
"""


def jar(what):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("what", what)
    return b.getvalue()


def sha(data, kind="sha512"):
    return hashlib.new(kind, data).hexdigest()


@unittest.skipIf(os.name == "nt", "the stand-in server is a Unix script")
class Nightly(Base):
    def setUp(self):
        super().setUp()
        self.java = os.path.join(self.dir, "java")
        with open(self.java, "w") as f:
            f.write(JAVA)
        os.chmod(self.java, 0o755)
        p = core_v10.make_profile_dict("java", "Java", "java-fabric")
        p["runtime"].update(loader="paper", mc_version="26.2", server_build="10", java_path=self.java)
        core_v10.create_profile_folder(p)
        self.where = core_v10._server_dir_for("java")
        os.makedirs(os.path.join(self.where, "plugins"))
        self.builds = {"26.2": [("10", "STABLE", "server 26.2 10")]}
        self.versions, self.geyser = [], jar("geyser 1")
        self.put("server.jar", jar("server 26.2 10"))
        self.put("plugins/Lucky-1.jar", self.plugin("Lucky", 1, ["26.2"]))
        for thing, name, value in ((server_types, "_get", self.get), (java_updates, "_modrinth", self.modrinth),
                                   (server_types, "java_problem", lambda *_: None)):
            m = mock.patch.object(thing, name, value)
            m.start()
            self.addCleanup(m.stop)

    def put(self, name, data):
        with open(os.path.join(self.where, name), "wb") as f:
            f.write(data)

    def plugin(self, name, n, games, kind="release", what=""):
        data = jar(f"{name} {n} {what}")
        self.versions.append({"project": name, "version_type": kind, "game_versions": games, "date_published": f"2026-01-{n:02d}",
                              "files": [{"primary": True, "filename": f"{name}-{n}.jar", "url": f"mod:{name}-{n}", "hashes": {"sha512": sha(data)}}],
                              "data": data})
        return data

    def get(self, url, to=None):
        if url == server_types.PAPER:
            return json.dumps({"versions": {"26": list(self.builds)}})
        if url.startswith(server_types.PAPER):
            found = self.builds[url.split("/")[-2]]
            return json.dumps([{"id": int(b), "channel": c, "downloads": {"server:default": {"url": "paper:" + what}}} for b, c, what in found])
        if url.endswith("builds/latest"):
            return json.dumps({"downloads": {"spigot": {"sha256": sha(self.geyser, "sha256")}}})
        data = (jar(url[6:]) if url.startswith("paper:") else self.geyser if "geysermc" in url
                else next(v["data"] for v in self.versions if v["files"][0]["url"] == url))
        with open(to, "wb") as f:
            f.write(data)

    def modrinth(self, path, body):
        by = {v["files"][0]["hashes"]["sha512"]: v for v in self.versions}
        have = {h: by[h] for h in body["hashes"] if h in by}
        if not path:
            return have
        out = {}
        for h, v in have.items():
            fits = [x for x in self.versions if x["project"] == v["project"] and body["game_versions"][0] in x["game_versions"]
                    and x["version_type"] in body["version_types"]]
            if fits:
                out[h] = max(fits, key=lambda x: x["date_published"])
        return out

    def night(self):
        return scheduler_v10.maintain("java", update=True)

    def has(self):
        with zipfile.ZipFile(os.path.join(self.where, "server.jar")) as z:
            return z.read("what").decode(), sorted(os.listdir(os.path.join(self.where, "plugins")))

    def runtime(self):
        r = core_v10.load_profile("java")["runtime"]
        return r["mc_version"], r.get("server_build")

    def test_nothing_newer_is_only_a_backup(self):
        self.assertEqual(self.night(), (True, "Backed up"))
        self.assertFalse(core_v10.is_v10_server_running("java"))

    def test_newer_files_for_the_same_minecraft(self):
        self.put("plugins/Geyser-Spigot.jar", jar("geyser 0"))
        self.builds["26.2"].insert(0, ("11", "STABLE", "server 26.2 11"))
        self.plugin("Lucky", 2, ["26.2"])
        self.plugin("Lucky", 3, ["26.2"], "beta")
        core_v10.start_v10_server("java")
        self.assertEqual(self.night(), (True, "Backed up and updated Paper build 11, Lucky-2.jar, Geyser-Spigot.jar"))
        self.assertEqual(self.has(), ("server 26.2 11", ["Geyser-Spigot.jar", "Lucky-2.jar"]))
        self.assertTrue(core_v10.is_v10_server_running("java"))
        self.assertEqual(core_v10._read_json(core_v10.RUNNING_FILE), ["java"], "it returns after a restart")
        self.assertEqual(self.runtime(), ("26.2", "11"))

    def test_a_new_minecraft_waits_for_everything(self):
        self.builds["26.3"] = [("5", "BETA", "server 26.3 5")]
        self.assertEqual(self.night(), (True, "Backed up. Minecraft 26.3 waits for a stable Paper"))
        self.builds["26.3"] = [("6", "STABLE", "server 26.3 6")]
        self.assertIn("26.3 waits for Lucky-1.jar", self.night()[1])
        self.put("plugins/Own.jar", jar("nobody knows it"))
        self.plugin("Lucky", 2, ["26.3"])
        self.assertIn("26.3 waits for Own.jar", self.night()[1])
        os.remove(os.path.join(self.where, "plugins", "Own.jar"))
        self.put("plugins/Geyser-Spigot.jar", self.geyser)
        self.assertIn("26.3 waits for ViaBackwards", self.night()[1])
        self.assertEqual(self.has()[0], "server 26.2 10")
        self.put("plugins/ViaBackwards-1.jar", self.plugin("ViaBackwards", 1, ["26.2", "26.3"]))
        self.assertEqual(self.night(), (True, "Backed up and updated Paper 26.2 to 26.3, Lucky-2.jar"))
        self.assertEqual((self.has()[0], self.runtime()), ("server 26.3 6", ("26.3", "6")))
        self.assertFalse(core_v10.is_v10_server_running("java"), "it was off before")

    def test_what_does_not_start_is_undone_and_not_tried_again(self):
        self.builds["26.3"] = [("6", "STABLE", "crash")]
        self.plugin("Lucky", 2, ["26.3"])
        self.put("world", b"home")
        core_v10.start_v10_server("java")
        ok, said = self.night()
        self.assertEqual((ok, said), (False, "Backed up. The update failed: it stopped while starting. The server is back as it was"))
        self.assertEqual((self.has(), self.runtime()), (("server 26.2 10", ["Lucky-1.jar"]), ("26.2", "10")))
        self.assertTrue(core_v10.is_v10_server_running("java"))
        self.assertEqual([d for d in os.listdir(os.path.dirname(self.where)) if "replaced" in d], [])
        self.assertEqual(len(core_v10.list_v10_backups("java")), 1)
        with mock.patch.object(server_types, "_install") as install:
            ok, said = self.night()
        install.assert_not_called()
        self.assertIn("26.3 waits for newer files", said)
        self.builds["26.3"].insert(0, ("7", "STABLE", "server 26.3 7"))
        self.assertIn("updated Paper 26.2 to 26.3", self.night()[1])

    def test_a_plugin_that_stops_loading_undoes_it_but_one_already_broken_does_not(self):
        self.plugin("Lucky", 2, ["26.2"], what="broken")
        ok, said = self.night()
        self.assertFalse(ok)
        self.assertIn("these no longer load: lucky", said)
        self.assertEqual(self.has()[1], ["Lucky-1.jar"])
        self.put("plugins/Old.jar", jar("broken"))
        core_v10.start_v10_server("java")
        java_updates._start_and_wait("java", self.where, (set(), False))
        self.plugin("Lucky", 3, ["26.2"])
        self.assertEqual(self.night(), (True, "Backed up and updated Lucky-3.jar"))

    def test_geyser_has_to_come_up_again(self):
        self.put("plugins/Geyser-Spigot.jar", self.geyser)
        core_v10.start_v10_server("java")
        java_updates._start_and_wait("java", self.where, (set(), True))
        self.geyser = jar("geyser 2 dead")
        with mock.patch.object(java_updates, "GEYSER_TIMEOUT", 2):
            self.assertIn("Geyser no longer starts. The server is back as it was", self.night()[1])
        self.geyser = jar("geyser 3")
        self.assertEqual(self.night(), (True, "Backed up and updated Geyser-Spigot.jar"))

    def test_a_download_that_fails_changes_nothing_and_is_tried_again(self):
        self.plugin("Lucky", 2, ["26.2"])
        self.versions[-1]["files"][0]["hashes"]["sha512"] = "0" * 128
        self.assertEqual(self.night(), (False, "Backed up. The update failed: The download of Lucky-2.jar was damaged"))
        self.assertEqual(self.has()[1], ["Lucky-1.jar"])
        self.versions.pop()
        self.builds["26.2"].insert(0, ("11", "STABLE", "server 26.2 11"))
        with mock.patch.object(server_types, "_install", side_effect=OSError("no internet")):
            self.assertIn("no internet. The server is back as it was", self.night()[1])
        self.assertEqual(self.night(), (True, "Backed up and updated Paper build 11"))

    def test_no_backup_no_update_and_none_while_another_has_its_place(self):
        self.plugin("Lucky", 2, ["26.2"])
        with mock.patch.object(scheduler_v10, "_run_backup_for", return_value=(False, "disk full")):
            self.assertFalse(self.night()[0])
        self.server("one")
        core_v10.set_max_running(1)
        core_v10.start_v10_server("one")
        self.assertIn("only one server runs at a time", self.night()[1])
        self.assertEqual(self.has()[1], ["Lucky-1.jar"])

    def test_restoring_an_older_backup_brings_back_its_version(self):
        self.builds["26.3"] = [("6", "STABLE", "server 26.3 6")]
        self.plugin("Lucky", 2, ["26.3"])
        self.night()
        self.assertEqual(self.runtime(), ("26.3", "6"))
        self.assertTrue(core_v10.restore_v10_backup("java", core_v10.list_v10_backups("java")[-1]["name"])["success"])
        self.assertEqual(self.runtime(), ("26.2", "10"))


if __name__ == "__main__":
    unittest.main()
