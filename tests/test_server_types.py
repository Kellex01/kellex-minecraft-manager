"""Server types besides Fabric: names, folders, start file, rule names, wizard checks."""

import json
import os
import sys
import tempfile
import time
import unittest
import zipfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import browser_gui  # noqa: E402
import core  # noqa: E402
import core_v10  # noqa: E402
import mods_modrinth  # noqa: E402
import server_types as st  # noqa: E402


def profile(loader=None, ptype="java-fabric"):
    return {"id": "x", "type": ptype, "runtime": {"loader": loader} if loader else {}}


class Names(unittest.TestCase):
    def test_old_profiles_are_fabric_and_bedrock_has_no_loader(self):
        self.assertEqual(st.loader_of(profile()), "fabric")
        self.assertEqual(st.loader_of(profile("nonsense")), "fabric")
        self.assertEqual(st.loader_of(profile(ptype="bedrock")), "")

    def test_only_paper_and_purpur_use_plugins(self):
        self.assertEqual({k for k in st.LOADERS if st.mods_folder(profile(k)) == "plugins"}, {"paper", "purpur"})
        self.assertEqual(st.mods_folder(profile(ptype="bedrock")), "mods")

    def test_page_and_python_agree(self):
        with open(os.path.join(ROOT, "_app.html"), encoding="utf-8") as f:
            page = f.read()
        block = page.split("const V10_LOADERS = {")[1].split("};")[0]
        for key, label in st.LOADERS.items():
            self.assertRegex(block, rf"\b{key}:\s+\['{label}'")
        self.assertIn("const V10_GEYSER_LOADERS = " + str(list(st.GEYSER_LOADERS)), page)
        self.assertEqual(set(st.GEYSER_LOADERS), set(core_v10.GEYSER_BUILDS))

    def test_the_newest_quilt_is_found_in_a_list_without_order(self):
        found = [{"loader": {"version": v}} for v in ("0.20.0-beta.9", "0.24.0", "0.30.2", "0.31.0-beta.1", "0.9.1")]
        with mock.patch.object(st, "_get", return_value=json.dumps(found)):
            self.assertEqual(st.newest_build("quilt", "26.2"), ("0.30.2", True))

    def test_quilt_takes_fabric_mods_but_fabric_does_not_take_quilt(self):
        self.assertTrue(mods_modrinth._loads("quilt", {"loaders": ["fabric"]}))
        self.assertFalse(mods_modrinth._loads("fabric", {"loaders": ["quilt"]}))
        self.assertTrue(mods_modrinth._loads("purpur", {"loaders": ["bukkit"]}))
        self.assertFalse(mods_modrinth._loads("paper", {"loaders": ["fabric"]}))


class Versions(unittest.TestCase):
    def test_neoforge_numbers(self):
        for given, want in {"21.1.66": "1.21.1", "21.0.10-beta": "1.21", "20.4.80": "1.20.4",
                            "26.1.2.130": "26.1.2", "26.1.0.5-beta": "26.1",
                            "0.25w14craftmine.3-beta": None}.items():
            self.assertEqual(st._neoforge_mc(given), want, given)

    def test_lists_are_newest_first_without_snapshots(self):
        xml = "".join(f"<version>{v}</version>" for v in
                      ("1.7.10-10.13.4.1614", "1.20.1-47.1.0", "1.20.1-47.4.32", "26.1-62.0.9", "1.21.11-61.0.1"))
        with mock.patch.object(st, "_get", return_value=xml):
            self.assertEqual(st.list_versions("forge"), ["26.1", "1.21.11", "1.20.1"])
        listed = json.dumps({"versions": {"26.1": ["26.1.2", "26.1-rc-1"], "1.21": ["1.21.11", "1.21.4"]}})
        with mock.patch.object(st, "_get", return_value=listed):
            self.assertEqual(st.list_versions("paper"), ["26.1.2", "1.21.11", "1.21.4"])

    def test_java_too_old_is_said_before_installing(self):
        run = mock.Mock(stdout="", stderr='openjdk version "17.0.9" 2023-10-17')
        with mock.patch.object(st.subprocess, "run", return_value=run), \
             mock.patch.object(st, "_mojang", return_value={"javaVersion": {"majorVersion": 21}}):
            self.assertIn("needs Java 21", st.java_problem("java", "1.21.4"))
            run.stderr = 'openjdk version "21.0.1"'
            self.assertIsNone(st.java_problem("java", "1.21.4"))
        self.assertIn("Could not run Java", st.java_problem(os.path.join(ROOT, "no-java"), "1.21.4"))


class Rules(unittest.TestCase):
    def test_new_versions_get_the_new_names(self):
        for old, new in {"gamerule keepInventory true": "gamerule keep_inventory true",
                         "/gamerule doDaylightCycle": "/gamerule advance_time",
                         "gamerule disableRaids true": "gamerule raids false",
                         "gamerule doFireTick false": "gamerule fire_spread_radius_around_player 0",
                         "gamerule keep_inventory true": "gamerule keep_inventory true",
                         "say gamerule keepInventory": "say gamerule keepInventory"}.items():
            self.assertEqual(st.translate_command(old, "26.1.2"), new)
            self.assertEqual(st.translate_command(old, "1.21.11"), new)

    def test_old_versions_are_left_alone(self):
        for v in ("1.21.10", "1.20.1", "", None):
            self.assertEqual(st.translate_command("gamerule keepInventory true", v), "gamerule keepInventory true")

    def test_every_rule_button_has_a_new_name(self):
        rules = next(c["field_options"]["rule"] for g in core.get_smart_command_registry() for c in g["commands"]
                     if c["name"] == "Game Rule")
        self.assertEqual([r for r in rules if r not in st.RENAMED_RULES and r not in ("pvp", "doFireTick")], [])


class Wizard(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.TemporaryDirectory()
        self.addCleanup(self.ws.cleanup)
        for p in (mock.patch.object(core_v10, "get_profiles_dir", return_value=self.ws.name),
                  mock.patch.object(core_v10, "is_workspace_configured", return_value=True)):
            p.start()
            self.addCleanup(p.stop)
        self.web = browser_gui.app.test_client()

    def finalize(self, **body):
        return self.web.post("/api/v10/wizard/finalize", json={"name": "T", "type": "java-fabric", **body}).json

    def test_unknown_type_is_refused(self):
        self.assertEqual(self.finalize(loader="../x")["reason"], "Invalid server type")

    def test_type_is_saved_and_the_right_file_is_started(self):
        for loader, want in (("quilt", "quilt-server-launch.jar"), ("paper", "server.jar"),
                             ("fabric", "fabric-server-launch.jar")):
            r = self.finalize(loader=loader, install_jar=False, java_path=sys.executable)
            self.assertTrue(r["success"], r)
            self.assertEqual(r["profile"]["runtime"]["loader"], loader)
            for f in ("server.jar", want):
                open(os.path.join(r["profile_folder"], "server", f), "w").close()
            with mock.patch("subprocess.Popen", side_effect=OSError("stop here")) as popen:
                core_v10.start_v10_server(r["profile"]["id"])
            self.assertEqual(os.path.basename(popen.call_args[0][0][-2]), want)

    def test_bad_java_leaves_no_folder_behind(self):
        r = self.finalize(loader="paper", mc_version="26.1.2", java_path="/no/java")
        self.assertIn("Could not run Java", r["reason"])
        self.assertEqual(os.listdir(self.ws.name), [])

    def test_fabric_installer_never_runs_on_another_type(self):
        import features_v10
        r = self.finalize(loader="paper", install_jar=False)
        with mock.patch.object(features_v10, "_profile_or_none", return_value=r["profile"]), \
             mock.patch.object(features_v10._subprocess, "run") as run:
            features_v10._rebuild_worker(r["profile"]["id"], "26.1", "0.20.1", False)
        run.assert_not_called()
        self.assertIn("not a Fabric server", features_v10.get_rebuild_status()["error"])

    def test_a_slow_first_java_is_still_found(self):
        java = [{"path": "java", "version": "25"}]
        with mock.patch.object(core, "detect_java_installs", side_effect=[[], java]):
            self.assertEqual(browser_gui.app.test_client().get("/api/setup/detect_java").json["javas"], java)

    def test_geyser_on_fabric_needs_its_own_version(self):
        with mock.patch.object(st, "_get", return_value='[{"game_versions": ["26.3"]}, {"game_versions": ["26.1"]}]'):
            self.assertIsNone(st.geyser_problem("fabric", "26.3"))
            self.assertIn("needs Minecraft 26.3, not 26.1", st.geyser_problem("fabric", "26.1"))
            self.assertIsNone(st.geyser_problem("paper", "1.21.11"))
            with mock.patch.object(st, "newest_build", return_value=("26.3.0.7-beta", False)):
                self.assertIn("still a beta", st.geyser_problem("neoforge", "26.3"))
                self.assertIsNone(st.geyser_problem("neoforge", "26.3", installed=True))
                self.assertIsNone(st.geyser_problem("fabric", "26.3"))
            with mock.patch.object(st, "newest_build", return_value=("26.3.0.9", True)):
                self.assertIsNone(st.geyser_problem("neoforge", "26.3"))
            with mock.patch.object(st, "java_problem", return_value=None):
                r = self.finalize(loader="fabric", mc_version="26.1", java_path="java", install_geyser=True)
        self.assertIn("needs Minecraft 26.3", r["reason"])
        self.assertEqual(os.listdir(self.ws.name), [])

    def test_geyser_is_refused_where_it_does_not_exist(self):
        pid = self.finalize(loader="forge", install_jar=False)["profile"]["id"]
        r = self.web.post(f"/api/v10/profiles/{pid}/install_geyser", json={}).json
        self.assertIn("no Geyser", r["reason"])


class FabricApi(unittest.TestCase):
    def install(self, loader, slug, have=()):
        import mods_modrinth as mm
        with tempfile.TemporaryDirectory() as mods:
            for f in have:
                open(os.path.join(mods, f), "w").close()

            def get(path, params=None):
                s = path.split("/")[2]
                return [{"game_versions": ["26.1"], "loaders": st.modrinth_loaders(loader),
                         "files": [{"filename": s + "-1.jar", "url": "x"}]}] if s != "missing" else None
            with mock.patch.object(mm, "_profile_mods_dir", return_value=mods), \
                 mock.patch.object(mm, "_profile_mc_loader", return_value=("26.1", loader)), \
                 mock.patch.object(mm, "invalidate_scan_cache"), mock.patch.object(mm, "modrinth_get", get), \
                 mock.patch.object(mm.urllib.request, "urlretrieve", lambda u, d: open(d, "w").close()):
                return [x["slug"] for x in mm.install_mod({}, slug)["installed"]]

    def test_a_mod_brings_fabric_api_when_it_is_missing(self):
        self.assertEqual(self.install("fabric", "spark"), ["spark", "fabric-api"])
        self.assertEqual(self.install("quilt", "spark"), ["spark", "fabric-api"])
        self.assertEqual(self.install("fabric", "spark", ["fabric-api-0.1.jar"]), ["spark"])
        self.assertEqual(self.install("fabric", "fabric-api"), ["fabric-api"])
        self.assertEqual(self.install("fabric", "missing"), [])
        self.assertEqual(self.install("paper", "luckperms"), ["luckperms"])


class Bedrock(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.TemporaryDirectory()
        self.addCleanup(self.ws.cleanup)
        p = mock.patch.object(core_v10, "get_profiles_dir", return_value=os.path.join(self.ws.name, "profiles"))
        p.start()
        self.addCleanup(p.stop)
        profile = core_v10.make_profile_dict("bed", "Bed", "bedrock")
        self.server = os.path.join(core_v10.create_profile_folder(profile), "server")
        os.makedirs(self.server, exist_ok=True)
        for m in (mock.patch.object(st, "bedrock_problem", return_value=None), mock.patch.object(st, "_get", self.download)):
            m.start()
            self.addCleanup(m.stop)
        self.files = {st.BEDROCK_FILE: "new", "server.properties": "server-name=Mojang\nmax-players=10\nview-distance=32\n",
                      "allowlist.json": "[]", "behavior_packs/vanilla/manifest.json": "new"}

    def download(self, url, to=None):
        self.url = url
        with zipfile.ZipFile(to, "w") as z:
            for name, text in self.files.items():
                z.writestr(name, text)

    def put(self, name, text):
        path = os.path.join(self.server, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def read(self, name):
        with open(os.path.join(self.server, name)) as f:
            return f.read()

    def run_install(self, **options):
        st.bedrock_async("bed", self.server, "1.26.70.3", **options)
        for _ in range(200):
            if core.get_setup_progress()["done"] and "bed" not in st.updating:
                return core.get_setup_progress()
            time.sleep(0.05)
        self.fail("never finished")

    def test_a_new_server_gets_mojangs_settings_with_the_wizards_answers(self):
        self.put("server.properties", "server-name=Kids\nmax-players=4\n")
        self.assertIsNone(self.run_install(is_new=True)["error"])
        props = core_v10.get_v10_server_properties("bed")["props"]
        self.assertEqual((props["server-name"], props["max-players"], props["view-distance"]), ("Kids", "4", "32"))
        self.assertIn(f"bin-{st.BEDROCK_SYSTEM}/bedrock-server-1.26.70.3.zip", self.url)
        self.assertEqual(core_v10.load_profile("bed")["runtime"]["mc_version"], "1.26.70.3")
        self.assertTrue(os.access(os.path.join(self.server, st.BEDROCK_FILE), os.X_OK))

    def test_an_update_backs_up_and_keeps_the_familys_files(self):
        mine = {"server.properties": "server-name=Kids\n", "allowlist.json": "[1]", "worlds/Home/level.dat": "world",
                "behavior_packs/ours/manifest.json": "ours", "behavior_packs/vanilla/manifest.json": "old", st.BEDROCK_FILE: "old"}
        for name, text in mine.items():
            self.put(name, text)
        self.assertIsNone(self.run_install()["error"])
        for name in ("server.properties", "allowlist.json", "worlds/Home/level.dat", "behavior_packs/ours/manifest.json"):
            self.assertEqual(self.read(name), mine[name])
        self.assertEqual((self.read(st.BEDROCK_FILE), self.read("behavior_packs/vanilla/manifest.json")), ("new", "new"))
        self.assertEqual(len(core_v10.list_v10_backups("bed")), 1)
        self.assertEqual(os.listdir(os.path.dirname(self.server)).count("server"), 1)

    def test_restoring_the_backup_brings_back_the_old_version(self):
        self.assertIsNone(self.run_install(is_new=True)["error"])
        self.put("worlds/Home/level.dat", "before")
        self.files[st.BEDROCK_FILE] = "newer"
        st.bedrock_async("bed", self.server, "1.26.71.1")
        while "bed" in st.updating:
            time.sleep(0.05)
        self.put("worlds/Home/level.dat", "after")
        self.assertEqual(core_v10.load_profile("bed")["runtime"]["mc_version"], "1.26.71.1")
        r = core_v10.restore_v10_backup("bed", core_v10.list_v10_backups("bed")[0]["name"])
        self.assertTrue(r["success"], r)
        self.assertEqual((self.read("worlds/Home/level.dat"), self.read(st.BEDROCK_FILE)), ("before", "new"))
        self.assertEqual(core_v10.load_profile("bed")["runtime"]["mc_version"], "1.26.70.3")

    def test_a_restore_waits_for_windows_to_let_go(self):
        self.put("worlds/Home/level.dat", "old")
        self.assertIsNone(self.run_install()["error"])
        name, rename, held = core_v10.list_v10_backups("bed")[0]["name"], os.rename, [PermissionError(), PermissionError()]

        def windows(a, b):
            if held:
                raise held.pop()
            rename(a, b)
        self.put("worlds/Home/level.dat", "new")
        clock = mock.Mock(wraps=time, sleep=lambda s: None)
        with mock.patch.object(core_v10, "time", clock), mock.patch.object(core_v10.os, "rename", windows):
            self.assertTrue(core_v10.restore_v10_backup("bed", name)["success"])
            self.assertEqual(self.read("worlds/Home/level.dat"), "old")
            held.extend([PermissionError()] * 9)
            clock.monotonic.side_effect = range(0, 1000, 5)
            self.assertIn("nothing was changed", core_v10.restore_v10_backup("bed", name)["reason"])
        self.assertEqual(self.read("worlds/Home/level.dat"), "old")

    def test_a_bad_download_or_backup_changes_nothing(self):
        self.put(st.BEDROCK_FILE, "old")
        self.files = {"readme.txt": "oops"}
        self.assertIn("has no", self.run_install()["error"])
        self.assertEqual(self.read(st.BEDROCK_FILE), "old")
        self.assertFalse(os.path.exists(os.path.join(self.server, "readme.txt")))
        with mock.patch.object(core_v10, "create_v10_backup_async", return_value={"started": False, "reason": "disk full"}):
            self.assertIn("disk full", self.run_install()["error"])

    def test_not_while_it_runs_and_no_start_during_an_update(self):
        with mock.patch.object(core_v10, "is_v10_server_running", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "Stop the server"):
                st.bedrock_async("bed", self.server, "1.26.70.3")
        self.assertFalse(core.get_setup_progress()["running"])
        with mock.patch.object(st, "updating", {"bed"}):
            self.assertIn("installed or updated", core_v10.start_v10_server("bed")["reason"])
        for bad in ("../../x", "1.2", "latest"):
            with self.assertRaisesRegex(RuntimeError, "not a Bedrock version"):
                st.bedrock_async("bed", self.server, bad)

    def test_newest_version_is_the_stable_one_for_this_system(self):
        link = "https://www.minecraft.net/bedrockdedicatedserver/bin-{}/bedrock-server-{}.zip"
        links = [{"downloadType": "x", "downloadUrl": link.format(s, v)} for s, v in (
            ("win-preview", "1.27.0.1"), ("linux-preview", "1.27.0.1"), ("win", "1.26.80.2"), ("linux", "1.26.80.2"))]
        with mock.patch.object(st, "_get", return_value=json.dumps({"result": {"links": links}})):
            self.assertEqual(st.latest_bedrock(), "1.26.80.2")


if __name__ == "__main__":
    unittest.main()
