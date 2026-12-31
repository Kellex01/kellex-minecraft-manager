"""Keys and the API for other programs, the nightly backup, one server at a time,
and bringing a server over. Uses a stand-in server, never a real one."""

import datetime
import json
import os
import socket
import sys
import tempfile
import time
import unittest
import zipfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import api_v1  # noqa: E402
import auth  # noqa: E402
import browser_gui  # noqa: E402
import core_v10  # noqa: E402
import import_server  # noqa: E402
import rotation  # noqa: E402
import scheduler_v10  # noqa: E402
import server_types  # noqa: E402

PW = "correct horse battery"
# Like Bedrock: owns its allowlist while it runs, and saves only when told "stop".
SERVER = f"""#!{sys.executable}
import json, re, sys
print("Server started.", flush=True)
for line in sys.stdin:
    open("heard", "a").write(line)
    m = re.fullmatch(r'allowlist (add|remove) "(.+)"', line.strip())
    if m:
        now = [e for e in json.load(open("allowlist.json")) or [] if e["name"] != m[2]]
        with open("allowlist.json", "w") as f:
            json.dump(now + ([{{"name": m[2]}}] if m[1] == "add" else []) or None, f)
    if line.strip() == "stop":
        open("saved", "a").write("x")
        break
"""


@unittest.skipIf(os.name == "nt", "the stand-in server is a Unix script")
class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        at = lambda n: os.path.join(d.name, n)
        for thing, name, value in ((auth, "AUTH_FILE", at("accounts.json")), (core_v10, "APP_SETTINGS_FILE", at("settings.json")),
                                   (core_v10, "RUNNING_FILE", at("running.json")),
                                   (core_v10, "_RUNNING_FILE", at("processes.json")), (core_v10, "ACTIVE_PROFILE_FILE", at("active.json")),
                                   (scheduler_v10, "_STATE_FILE", at("schedule.json"))):
            p = mock.patch.object(thing, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.stop_all)
        core_v10.set_workspace(at("ws"))
        with socket.socket() as s:
            s.bind(("", 0))
            self.port = s.getsockname()[1]
        self.web = browser_gui.app.test_client()

    def stop_all(self):
        for i in core_v10.list_profile_ids():
            if core_v10.is_v10_server_running(i):
                core_v10.stop_v10_server(i)

    def folder(self, where, **props):
        os.makedirs(os.path.join(where, "worlds", "Home"))
        for name, text in {"bedrock_server": SERVER, "allowlist.json": '[{"name": "Sam"}]', "worlds/Home/level.dat": "x",
                           "server.properties": "".join(f"{k}={v}\n" for k, v in {"level-name": "Home", "server-port": self.port, "allow-list": "true",
                                                                                   **{k.replace("_", "-"): v for k, v in props.items()}}.items())}.items():
            with open(os.path.join(where, name), "w") as f:
                f.write(text)
        return where

    def server(self, name, **props):
        core_v10.create_profile_folder(core_v10.make_profile_dict(name, name.title(), "bedrock"))
        self.folder(core_v10._server_dir_for(name), **props)
        return name

    def heard(self, name):
        try:
            with open(os.path.join(core_v10._server_dir_for(name), "heard")) as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def props(self, name):
        return core_v10.get_v10_server_properties(name)["props"]

    def job(self, name):
        for _ in range(300):
            if not scheduler_v10.maintaining(name):
                return scheduler_v10.last_maintenance(name)
            time.sleep(0.1)
        self.fail("it never finished")


class Sealed(Base):
    def test_nothing_is_written_to_the_real_settings(self):
        """test_java_updates uses the same Base."""
        self.assertTrue(core_v10.start_v10_server(self.server("one"))["success"])
        for path in (core_v10.RUNNING_FILE, core_v10._RUNNING_FILE):
            self.assertEqual(os.path.dirname(path), self.dir)
            self.assertIn("one", core_v10._read_json(path, None))


class Keys(Base):
    def setUp(self):
        super().setUp()
        self.assertTrue(self.web.post("/auth/users", json={"username": "josh", "password": PW}).json["success"])
        self.server("one")

    def key(self, role):
        r = self.web.post("/auth/keys", json={"name": role, "role": role}).json
        self.assertTrue(r["success"], r)
        return {"Authorization": "Bearer " + r["key"]}

    def test_each_kind_of_key_does_no_more_than_it_says(self):
        program = browser_gui.app.test_client()
        look, players, manage = self.key("look"), self.key("players"), self.key("manage")
        add = "/api/v1/servers/one/allowlist/add"
        for headers, read, change, start in ((look, 200, 403, 403), (players, 200, 200, 403), (manage, 200, 200, 200)):
            self.assertEqual(program.get("/api/v1/servers", headers=headers).status_code, read)
            self.assertEqual(program.post(add, json={"name": "Kim"}, headers=headers).status_code, change)
            self.assertEqual(program.post("/api/v1/servers/one/start", headers=headers).status_code, start)
            for elsewhere in ("/", "/api/status", "/auth/users", "/api/v10/profiles", "/api/v10/rotation", "/api/view"):
                self.assertEqual(program.get(elsewhere, headers=headers).status_code, 403, elsewhere)
        self.assertEqual(program.get("/api/v1/servers").status_code, 401)

    def test_a_wrong_or_removed_key_is_refused(self):
        good = self.key("look")
        listed = self.web.get("/auth/users").json["keys"]
        self.assertEqual([(k["name"], k["role"]) for k in listed], [("look", "look")])
        with open(auth.AUTH_FILE) as f:
            self.assertNotIn(good["Authorization"][20:], f.read())
        # A key beats a signed-in browser, so a page cannot lend its sign-in to one.
        for wrong in ("", "x", "ksm_", good["Authorization"][7:-1] + "~", "ksm_00000000_" + "a" * 43, good["Authorization"][7:-2] + "zz"):
            self.assertEqual(self.web.get("/api/v1/servers", headers={"Authorization": "Bearer " + wrong + " "}).status_code, 401, wrong)
        self.assertTrue(self.web.post("/auth/keys/remove", json={"id": listed[0]["id"]}).json["success"])
        self.assertEqual(browser_gui.app.test_client().get("/api/v1/servers", headers=good).status_code, 401)

    def test_viewers_cannot_make_keys(self):
        self.web.post("/auth/users", json={"username": "kid", "password": PW, "role": "viewer", "new": True})
        kid = browser_gui.app.test_client()
        kid.post("/auth/login", json={"username": "kid", "password": PW})
        self.assertEqual(kid.post("/auth/keys", json={"name": "x", "role": "manage"}).status_code, 403)
        self.assertEqual(kid.get("/api/v1/servers").status_code, 403)

    def test_allowlist_with_the_server_off_and_on(self):
        k = {"headers": self.key("players")}
        call = lambda what, name: self.web.post(f"/api/v1/servers/one/allowlist/{what}", json={"name": name}, **k)
        self.assertEqual(call("add", "Kim Lee").json["players"], ["Kim Lee", "Sam"])
        core_v10.start_v10_server("one")
        self.assertEqual(call("add", "Zoë_1").json["players"], ["Kim Lee", "Sam", "Zoë_1"])
        self.assertEqual(call("add", "zoë_1").json["changed"], False)
        self.assertEqual(call("remove", "sam").json["players"], ["Kim Lee", "Zoë_1"])
        self.assertIn('allowlist add "Zoë_1"\n', self.heard("one"))
        for left in (["Zoë_1"], []):
            self.assertEqual(call("remove", "kim lee" if left else "Zoë_1").json["players"], left)
        self.assertEqual(call("add", "Sam").json["players"], ["Sam"])
        before = self.heard("one")
        for bad in ("", " ", 'x"\nstop', "x\nstop", 'a"b', "a;b", "x" * 33, None, ["x"]):
            self.assertEqual(call("add", bad).status_code, 400, bad)
        self.assertEqual(self.heard("one"), before)
        self.assertEqual(self.web.get("/api/v1/servers/none/allowlist", **k).status_code, 404)

    def test_a_list_being_written_is_not_an_empty_list(self):
        p = core_v10.load_profile("one")
        with open(api_v1._list_file(p), "w"):
            pass
        on_list = lambda writing=False: "Sam" in api_v1._names(p, writing)
        self.assertIsNone(api_v1._written(p, on_list))
        self.assertIs(on_list(), False)
        os.remove(api_v1._list_file(p))
        self.assertIs(api_v1._written(p, on_list), False)

    def test_a_damaged_allowlist_is_never_replaced(self):
        path = os.path.join(core_v10._server_dir_for("one"), "allowlist.json")
        with open(path, "w") as f:
            f.write('[{"name": "Sam"')
        r = self.web.post("/api/v1/servers/one/allowlist/add", json={"name": "Kim"}, headers=self.key("players"))
        self.assertEqual(r.status_code, 500)
        with open(path) as f:
            self.assertEqual(f.read(), '[{"name": "Sam"')

    def test_backup_through_the_api(self):
        k = self.key("manage")
        core_v10.start_v10_server("one")
        self.assertEqual(self.web.post("/api/v1/servers/one/backup", headers=k).status_code, 202)
        self.assertEqual(self.web.post("/api/v1/servers/one/stop", headers=k).status_code, 409)
        self.assertTrue(self.job("one")["ok"])
        s = self.web.get("/api/v1/servers/one", headers=k).json["server"]
        self.assertTrue(s["running"] and s["last_backup"] and not s["busy"], s)


class PlayersPage(Base):
    """The Players page on a Bedrock server, which has other files than Java and no bans."""
    def setUp(self):
        super().setUp()
        self.server("one")
        core_v10.set_active_profile_id("one")
        self.say = lambda path, **body: self.web.post("/api/players/" + path, json=body).json

    def test_the_allowlist_is_the_one_bedrock_reads(self):
        names = lambda: [e["name"] for e in self.web.get("/api/players/whitelist").json]
        self.assertEqual(names(), ["Sam"])
        self.assertTrue(self.say("whitelist/add", username="Kim Lee")["success"])
        core_v10.start_v10_server("one")
        self.assertTrue(self.say("whitelist/remove", name="Sam")["success"])
        self.assertEqual(names(), ["Kim Lee"])
        self.assertIn('allowlist remove "Sam"', self.heard("one"))
        self.assertFalse(self.say("whitelist/add", username="x\nstop")["success"])

    def test_operators(self):
        folder = core_v10._server_dir_for("one")
        for name, data in (("allowlist.json", [{"name": "Sam", "xuid": "11"}]),
                           ("permissions.json", [{"permission": "operator", "xuid": "11"}, {"permission": "operator", "xuid": "22"}])):
            with open(os.path.join(folder, name), "w") as f:
                json.dump(data, f)
        self.assertEqual([o["name"] for o in self.web.get("/api/players/ops").json], ["Sam", "Player 22"])
        self.assertTrue(self.say("ops/remove", name="Sam")["success"])
        self.assertEqual([o["name"] for o in self.web.get("/api/players/ops").json], ["Player 22"])
        core_v10.start_v10_server("one")
        self.assertIn("has to be in the game", self.say("ops/add", username="Sam")["reason"])
        with mock.patch.object(core_v10, "get_v10_online_players", lambda _: ["Sam"]):
            self.assertTrue(self.say("ops/add", username="Sam")["success"])
        time.sleep(0.3)
        self.assertIn('op "Sam"\n', self.heard("one"))


class Nightly(Base):
    def test_when_it_is_due(self):
        at = datetime.datetime.fromisoformat
        due = lambda now, last=None, t="23:55": scheduler_v10._nightly_due(
            {"id": "p", "runtime": {"nightly_time": t}}, {"p": {"last_nightly": last}} if last else {}, at(now))
        self.assertFalse(due("2026-12-01T23:54:00"))
        self.assertTrue(due("2026-12-01T23:55:00", "2026-11-30T23:55:10"))
        self.assertTrue(due("2026-12-02T00:01:00", "2026-11-30T23:55:10"), "past midnight")
        self.assertFalse(due("2026-12-02T00:01:00", "2026-12-01T23:55:10"), "already done")
        self.assertFalse(due("2026-12-02T08:00:00", "2026-11-30T23:55:10"), "the manager was off all night")
        for bad in ("", "24:00", "1:30", "x", None):
            self.assertFalse(due("2026-12-01T23:55:00", t=bad), bad)

    def test_setting_it_waits_for_the_next_one(self):
        self.server("one")
        now = datetime.datetime.now().strftime("%H:%M")
        r = self.web.post("/api/backups/schedule/set", json={"profile_id": "one", "retention": 3, "nightly_time": now}).json
        self.assertTrue(r["success"], r)
        self.assertEqual(r["status"]["nightly_time"], now)
        self.assertFalse(scheduler_v10._nightly_due(core_v10.load_profile("one"), scheduler_v10._load_state()))
        self.assertFalse(self.web.post("/api/backups/schedule/set", json={"profile_id": "one", "nightly_time": "25:00"}).json["success"])

    def test_a_running_server_comes_back_and_a_stopped_one_stays_off(self):
        self.server("one")
        self.assertEqual(scheduler_v10.maintain("one"), (True, "Backed up"))
        self.assertFalse(core_v10.is_v10_server_running("one"))
        self.assertEqual(scheduler_v10.maintain("one"), (True, "Nothing changed since the last backup"))
        time.sleep(1.1)     # backup names go by the second
        core_v10.start_v10_server("one")
        self.assertEqual(scheduler_v10.maintain("one"), (True, "Backed up"))
        self.assertTrue(core_v10.is_v10_server_running("one"))
        self.assertIn("say Server restarting NOW.\nstop\n", self.heard("one"))
        with zipfile.ZipFile(core_v10.list_v10_backups("one")[0]["path"]) as z:
            self.assertIn("saved", z.namelist(), "the copy was made after the server saved")

    def test_it_comes_back_even_when_the_backup_or_update_fails(self):
        self.server("one")
        core_v10.start_v10_server("one")
        with mock.patch.object(scheduler_v10, "_run_backup_for", return_value=(False, "disk full")):
            self.assertEqual(scheduler_v10.maintain("one"), (False, "disk full"))
        self.assertTrue(core_v10.is_v10_server_running("one"))
        with mock.patch.object(server_types, "latest_bedrock", side_effect=OSError("no internet")):
            ok, said = scheduler_v10.maintain("one", update=True)
        self.assertFalse(ok)
        self.assertEqual(said, "Backed up. The update failed: no internet")
        self.assertTrue(core_v10.is_v10_server_running("one"))

    def test_never_back_to_an_older_bedrock(self):
        self.server("one")
        p = core_v10.load_profile("one")
        p["runtime"]["mc_version"] = "1.26.70.3"
        core_v10.save_profile(p)
        with mock.patch.object(server_types, "latest_bedrock", return_value="1.26.9.1"), mock.patch.object(server_types, "bedrock_async") as install:
            self.assertEqual(scheduler_v10.maintain("one", update=True), (True, "Backed up"))
        install.assert_not_called()

    def test_an_update_moves_the_public_address(self):
        d = core_v10._server_dir_for(self.server("one", server_udp_ports="203.0.113.25:46557:46557"))
        core_v10.set_v10_server_properties("one", {"server-public-ip": ""})      # new Bedrock's own file has it, empty
        server_types._split_public_address(d, "1.26.60.5")
        self.assertEqual(self.props("one")["server-udp-ports"], "203.0.113.25:46557:46557")
        for _ in range(2):
            server_types._split_public_address(d, "1.26.71.1")
            self.assertEqual((self.props("one")["server-udp-ports"], self.props("one")["server-public-ip"]), ("46557:46557", "203.0.113.25"))


class OneAtATime(Base):
    def setUp(self):
        super().setUp()
        self.server("one", server_udp_ports="41234:19001", server_public_ip="203.0.113.25")
        self.server("two", server_udp_ports="555:666", server_ip="127.0.0.1")

    def test_starting_a_second_is_refused_and_switching_works(self):
        rotation.save(True, "one")
        self.assertTrue(core_v10.start_v10_server("one")["success"])
        r = self.web.post("/api/v10/profiles/two/start", json={}).json
        self.assertEqual((r["success"], r["running"]["name"]), (False, "One"))
        self.assertTrue(self.web.post("/api/v10/profiles/two/switch", json={}).json["success"])
        self.assertEqual(self.job("two")["said"], "Switched")
        self.assertEqual(rotation.running(), ["two"])
        self.assertIn("say Switching to Two NOW.\nstop\n", self.heard("one"))
        p = self.props("two")
        self.assertEqual((p["server-udp-ports"], p["server-public-ip"], p["server-ip"], p["level-name"]), ("41234:19001", "203.0.113.25", "", "Home"))
        self.assertEqual(core_v10._read_json(core_v10.RUNNING_FILE), ["two"], "after a restart, only this one returns")
        self.assertIn("already running", rotation.switch_async("two"))

    def test_the_shared_public_address_is_written_the_way_each_version_reads_it(self):
        rotation.save(True, "one")
        two = core_v10.load_profile("two")
        for has, version, want in (("1.2.3.4:5:6", "1.26.71.1", ("5:6", "1.2.3.4")), ("5:6", "1.26.60.1", ("1.2.3.4:5:6", "")),
                                   ("1.2.3.4:5:6", None, ("1.2.3.4:5:6", ""))):
            core_v10.set_v10_server_properties("one", {"server-udp-ports": has, "server-public-ip": "1.2.3.4" if has == "5:6" else ""})
            two["runtime"]["mc_version"] = version
            self.assertIsNone(rotation.use_shared_address(two))
            self.assertEqual((self.props("two")["server-udp-ports"], self.props("two")["server-public-ip"]), want)

    def test_the_old_one_returns_when_the_new_one_cannot_start(self):
        rotation.save(True, "")
        core_v10.start_v10_server("one")
        os.remove(os.path.join(core_v10._server_dir_for("two"), "bedrock_server"))
        self.assertIsNone(rotation.switch_async("two"))
        job = self.job("two")
        self.assertFalse(job["ok"])
        self.assertTrue(job["said"].endswith("One is on again"), job)
        self.assertEqual(rotation.running(), ["one"])

    def test_with_it_off_only_servers_on_the_same_port_take_turns(self):
        self.server("three")
        with socket.socket() as s:
            s.bind(("", 0))
            core_v10.set_v10_server_properties("three", {"server-port": s.getsockname()[1]})
        for i in ("one", "three"):
            self.assertTrue(core_v10.start_v10_server(i)["success"])
        r = core_v10.start_v10_server("two")
        self.assertEqual((r["success"], r["running"]["id"]), (False, "one"))
        self.assertIn("same port", r["reason"])
        self.assertIsNone(rotation.switch_async("two"))
        self.assertEqual(self.job("two")["said"], "Switched")
        self.assertEqual(sorted(rotation.running()), ["three", "two"])
        self.assertEqual(self.props("two")["server-udp-ports"], "555:666")

    def test_off_changes_nothing(self):
        with socket.socket() as s:
            s.bind(("", 0))
            core_v10.set_v10_server_properties("two", {"server-port": s.getsockname()[1]})
        rotation.save(False, "one")
        self.assertTrue(core_v10.start_v10_server("one")["success"] and core_v10.start_v10_server("two")["success"])
        self.assertEqual(self.props("two")["server-udp-ports"], "555:666")
        with self.assertRaises(ValueError):
            rotation.save(True, "")
        with self.assertRaises(ValueError):
            rotation.save(False, "../one")


class Saving(Base):
    def test_a_file_that_windows_is_reading_is_tried_again(self):
        path, real, refused = os.path.join(self.dir, "x.json"), os.replace, []

        def busy(a, b):
            if len(refused) < 3:
                refused.append(1)
                raise PermissionError(5, "Access denied")
            real(a, b)
        with mock.patch.object(core_v10.os, "replace", busy):
            core_v10._atomic_write_json(path, {"a": 1})
        self.assertEqual(core_v10._read_json(path), {"a": 1})


class OneName(Base):
    def setUp(self):
        super().setUp()
        self.bed = self.server("one")

    def seen(self, pid, key="server-name"):
        return core_v10.get_v10_server_properties(pid)["props"].get(key)

    def rename(self, pid, name):
        return self.web.post(f"/api/v10/profiles/{pid}/rename", json={"name": name}).json["in_game"]

    def test_players_see_the_new_name_after_a_restart_if_it_runs(self):
        core_v10.set_v10_server_properties(self.bed, {"server-name": "Dedicated Server"})
        self.assertTrue(core_v10.start_v10_server(self.bed)["success"])
        self.assertEqual([self.rename(self.bed, n) for n in ("Castle", "Castle; two")], ["restart", "restart"])
        self.assertEqual(self.seen(self.bed), "Dedicated Server")
        self.stop_all()
        self.assertTrue(core_v10.start_v10_server(self.bed)["success"])
        self.assertEqual(self.seen(self.bed), "Castle, two")
        self.stop_all()
        self.assertEqual((self.rename(self.bed, "Moat"), self.seen(self.bed)), ("now", "Moat"))

    def test_the_other_way_round_only_when_the_name_changed(self):
        core_v10.set_v10_server_properties(self.bed, {"server-name": "Fort"})
        self.assertEqual(core_v10.load_profile(self.bed)["name"], "Fort")
        p = core_v10.load_profile(self.bed)
        p["name"] = "Mine"
        core_v10.save_profile(p)
        core_v10.set_v10_server_properties(self.bed, {"server-name": "Fort", "max-players": "5"})
        self.assertEqual(core_v10.load_profile(self.bed)["name"], "Mine")

    def test_a_copy_has_its_own_name(self):
        core_v10.set_v10_server_properties(self.bed, {"server-name": "Fort"})
        core_v10._copy_profile_worker(self.bed, "Second", True, False)
        copy = next(p for p in core_v10.list_profiles() if p["name"] == "Second")
        self.assertEqual((self.seen(copy["id"]), self.seen(self.bed)), ("Second", "Fort"))

    def test_java_keeps_a_message_someone_wrote(self):
        p = core_v10.make_profile_dict(core_v10.generate_profile_id("Java"), "Java", "java-fabric")
        core_v10.create_profile_folder(p)
        for motd, new, then in (("A Minecraft Server", "One", "One"), ("One", "Two", "Two"), ("Be kind!", "Three", "Be kind!")):
            core_v10.set_v10_server_properties(p["id"], {"motd": motd})
            self.assertEqual(self.rename(p["id"], new), "own" if then == motd else "now")
            self.assertEqual(self.seen(p["id"], "motd"), then)


class BringOver(Base):
    def test_a_folder_and_a_zip(self):
        src = self.folder(os.path.join(self.dir, "crafty", "abc"), server_ip="203.0.113.9", server_udp_ports="1.2.3.4:5:5")
        os.symlink("/etc/passwd", os.path.join(src, "worlds", "link"))
        profile, notes = import_server.import_server(os.path.dirname(src), "Survival")
        new = core_v10._server_dir_for(profile["id"])
        self.assertEqual(sorted(os.listdir(new)), sorted(os.listdir(src)))
        self.assertFalse(os.path.lexists(os.path.join(new, "worlds", "link")))
        self.assertNotEqual(self.props(profile["id"])["server-ip"], "203.0.113.9")
        self.assertEqual(self.props(profile["id"])["server-udp-ports"], "1.2.3.4:5:5")
        self.assertIn("203.0.113.9", notes[0])
        self.assertEqual(self.props(profile["id"])["server-name"], "Survival")
        os.remove(os.path.join(src, "worlds", "link"))
        path = os.path.join(self.dir, "s.zip")
        with zipfile.ZipFile(path, "w") as z:
            for root, _, files in os.walk(src):
                for f in files:
                    z.write(os.path.join(root, f), os.path.relpath(os.path.join(root, f), os.path.dirname(src)))
        with open(path, "rb") as f:
            r = self.web.post("/api/v10/import", data={"name": "From zip", "file": (f, "s.zip")}).json
        self.assertTrue(r["success"], r)
        core_v10.set_v10_server_properties(r["profile"]["id"], {"server-ip": ""})
        self.assertTrue(core_v10.start_v10_server(r["profile"]["id"])["success"], "unzip drops the executable mark")

    def test_what_it_refuses_leaves_nothing_behind(self):
        for name, props in (("no world", {"level_name": "Gone"}), ("", {})):
            with self.assertRaises(ValueError):
                import_server.import_server(self.folder(os.path.join(self.dir, "src" + name), **props), name)
        empty = os.path.join(self.dir, "empty")
        os.mkdir(empty)
        with self.assertRaises(ValueError):
            import_server.import_server(empty, "x")
        self.assertEqual(core_v10.list_profile_ids(), [])


if __name__ == "__main__":
    unittest.main()
