"""Restarted managers, safe stop, world-only restore and Bedrock allowlists.

Each of these reported success, or "stopped", while doing something else.
Real child processes stand in for the server; everything lives in a temp folder.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import browser_gui        # noqa: E402
import core               # noqa: E402
import core_v10           # noqa: E402
import running_servers    # noqa: E402
import scheduler_v10      # noqa: E402

# Prints what it is told, and ends on "stop", like a server console.
FAKE = ("import sys\nfor l in sys.stdin:\n open(sys.argv[1],'a').write(l)\n"
        " if l.strip()=='stop': sys.exit(0)\nimport time; time.sleep(60)")


class Base(unittest.TestCase):
    kind = "java-fabric"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ksm_run_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.server = os.path.join(self.tmp, "server")
        self.backups = os.path.join(self.tmp, "backups")
        os.makedirs(self.server)
        os.makedirs(self.backups)
        self.heard = os.path.join(self.tmp, "heard.txt")
        self.profile = {"id": "p", "name": "P", "type": self.kind, "server_relative": "server",
                        "created_at": "2026-01-01T00:00:00",
                        "runtime": {"java_path": sys.executable, "auto_restart": False}}
        self.notes = os.path.join(self.tmp, "cfg", "running.json")
        for target, name, value in (
                (core_v10, "RUNNING_FILE", os.path.join(self.tmp, "resume.json")),
                (core_v10, "_RUNNING_FILE", self.notes),
                (core_v10, "profile_folder", lambda _pid: self.tmp),
                (core_v10, "load_profile", lambda pid: self.profile if pid == "p" else None),
                (core_v10, "get_active_profile", lambda: self.profile),
                (core_v10, "_v10_backup_dir_for", lambda _p: self.backups)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(core_v10._v10_processes.pop, "p", None)
        self.web = browser_gui.app.test_client()

    def write(self, rel, text):
        path = os.path.join(self.server, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def read(self, rel):
        with open(os.path.join(self.server, rel), encoding="utf-8") as fh:
            return fh.read()

    def start(self, fake=FAKE):
        """Start through the manager, with the fake in place of Java."""
        self.write("fabric-server-launch.jar", "")
        real = subprocess.Popen
        with mock.patch.object(subprocess, "Popen", lambda cmd, **kw: real(
                [sys.executable, "-c", fake, self.heard], **kw)):
            r = core_v10.start_v10_server("p")
        self.assertTrue(r["success"], r)
        proc = core_v10._v10_processes["p"]

        def end():
            if proc.poll() is None:
                proc.kill()
            proc.wait(10)
        self.addCleanup(end)
        return proc

    def manager_restarts(self):
        core_v10._v10_processes.pop("p", None)

    def said(self):
        if not os.path.exists(self.heard):
            return ""
        with open(self.heard, encoding="utf-8") as fh:
            return fh.read()

    def wait(self, test, seconds=10):
        end = time.time() + seconds
        while time.time() < end and not test():
            time.sleep(0.05)
        self.assertTrue(test())


class TestManagerRestart(Base):
    def test_a_running_server_is_still_known(self):
        proc = self.start()
        self.manager_restarts()
        s = core_v10.get_v10_server_status("p")
        self.assertEqual(("running", proc.pid, True), (s["state"], s["pid"], s["detached"]))
        self.assertIn("stood_down", s["auto_restart"])      # the page reads this in every state

    def test_a_second_copy_is_refused_and_it_still_takes_up_room(self):
        self.start()
        self.manager_restarts()
        with mock.patch.object(core_v10, "_start_v10_server") as go:
            r = core_v10.start_v10_server("p")
            self.assertFalse(r["success"])
            self.assertIn("already running", r["reason"])
            with mock.patch.object(core_v10, "list_profile_ids", lambda: ["p", "q"]), \
                    mock.patch.object(core_v10, "_no_room", return_value={"reason": "full"}) as room:
                self.assertFalse(core_v10.start_v10_server("q")["success"])
            room.assert_called_once_with("q", ["p"])
        go.assert_not_called()

    def test_nothing_touches_its_world(self):
        self.start()
        self.manager_restarts()
        self.assertFalse(core_v10.create_v10_backup_async("p")["started"])
        self.assertFalse(core_v10.restore_v10_backup("p", "x.zip")["success"])
        r = core_v10.start_v10_server("p")
        self.assertFalse(r["success"])
        self.assertIn("already running", r["reason"])
        self.assertFalse(scheduler_v10._run_scheduled_restart(self.profile)[0])

    def test_stop_says_why_and_only_kill_ends_it(self):
        proc = self.start()
        self.manager_restarts()
        r = self.web.post("/api/server/stop").get_json()
        self.assertFalse(r["success"])
        self.assertIn("/stop", r["reason"])
        self.assertIsNone(proc.poll())
        self.assertTrue(self.web.post("/api/server/kill").get_json()["success"])
        self.wait(lambda: proc.poll() is not None)
        self.assertEqual("stopped", core_v10.get_v10_server_status("p")["state"])

    def test_a_refused_stop_does_not_forget_that_it_should_run(self):
        """--resume reads this list after a reboot, and the server is still running."""
        wanted = lambda: core_v10._read_json(core_v10.RUNNING_FILE, None)
        self.start()
        self.manager_restarts()
        self.assertFalse(core_v10.stop_v10_server("p")["success"])
        self.assertEqual(["p"], wanted())
        self.assertTrue(core_v10.stop_v10_server("p", force=True)["success"])
        self.assertEqual([], wanted())

    def test_a_normal_stop_leaves_no_note(self):
        self.start()
        self.assertTrue(core_v10.stop_v10_server("p")["success"])
        self.wait(lambda: "p" not in running_servers._load(self.notes))
        self.assertEqual("stopped", core_v10.get_v10_server_status("p")["state"])

    def test_a_server_whose_output_closes_before_it_ends(self):
        self.start("import os, sys, time\nsys.stdin.readline()\nos.close(1); os.close(2)\ntime.sleep(1)\nos._exit(0)")
        self.assertTrue(core_v10.stop_v10_server("p")["success"])
        self.wait(lambda: "p" not in running_servers._load(self.notes), 5)

    def test_a_reused_process_id_is_not_mistaken_for_the_server(self):
        running_servers._save(self.notes, {"p": {"pid": os.getpid(), "started": 12345}})
        self.assertEqual("stopped", core_v10.get_v10_server_status("p")["state"])
        self.assertFalse(running_servers.end(self.notes, "p"))

    def test_a_note_is_saved_even_while_the_file_is_being_read(self):
        running_servers.remember(self.notes, "other", os.getpid())
        with open(self.notes, encoding="utf-8") as fh:
            t = threading.Timer(0.4, fh.close)
            t.start()
            running_servers.remember(self.notes, "p", os.getpid())
            t.join()
        self.assertEqual(os.getpid(), running_servers.find(self.notes, "p"))

    def test_a_damaged_note_does_not_break_the_manager(self):
        os.makedirs(os.path.dirname(self.notes))
        for bad in ("{", "[]", '{"p": 3}', '{"p": {"pid": 0}}'):
            with open(self.notes, "w", encoding="utf-8") as fh:
                fh.write(bad)
            self.assertEqual("stopped", core_v10.get_v10_server_status("p")["state"])

    def test_a_port_in_use_is_refused_by_name(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            self.write("server.properties", f"server-port={s.getsockname()[1]}\n")
            r = core_v10.start_v10_server("p")
        self.assertFalse(r["success"])
        self.assertIn("already using port", r["reason"])


class TestSafeStop(Base):
    def test_the_button_warns_and_stops_the_server(self):
        proc = self.start()
        r = self.web.post("/api/server/safe_stop", json={"warning_minutes": 0}).get_json()
        self.assertTrue(r["success"], r)
        self.wait(lambda: proc.poll() is not None)
        self.assertIn("say Server stopping now.", self.said())
        self.wait(lambda: not self.web.get("/api/server/safe_stop/status").get_json()["in_progress"])

    def test_it_counts_down_first(self):
        proc = self.start()
        core_v10._v10_safe_stop_worker("p", proc, 2, minute=0.2)
        self.assertRegex(self.said(), r"in 2 minutes!\n(.*\n)*.*in 1 minute!\n(.*\n)*stop")

    def test_a_server_started_during_the_countdown_is_left_alone(self):
        old = self.start()
        core_v10.stop_v10_server("p")
        new = self.start()
        core_v10._v10_safe_stop_worker("p", old, 1, minute=0.2)
        self.assertIsNone(new.poll())

    def test_a_stopped_server_says_so(self):
        r = self.web.post("/api/server/safe_stop", json={}).get_json()
        self.assertEqual("Server is not running", r["reason"])


class TestRestore(Base):
    def setUp(self):
        super().setUp()
        self.write("world/level.dat", "new")
        self.write("mods/new.jar", "new")
        self.write("server.properties", "level-name=world\ndifficulty=hard\n")

    def backup(self, files):
        with zipfile.ZipFile(os.path.join(self.backups, "b.zip"), "w") as zf:
            for name, text in files.items():
                zf.writestr(name, text)

    def restore(self, **body):
        return self.web.post("/api/backups/restore",
                             json={"path": os.path.join(self.backups, "b.zip"), **body}).get_json()

    def test_world_only_keeps_mods_and_settings(self):
        self.backup({"world/level.dat": "old", "mods/old.jar": "old", "server.properties": "difficulty=easy"})
        r = self.restore(mode="world_only")
        self.assertTrue(r["success"], r)
        self.assertEqual("old", self.read("world/level.dat"))
        self.assertEqual(["new.jar"], os.listdir(os.path.join(self.server, "mods")))
        self.assertIn("difficulty=hard", self.read("server.properties"))
        with open(os.path.join(r["safety_backup"], "world", "level.dat"), encoding="utf-8") as fh:
            self.assertEqual("new", fh.read())
        self.assertFalse(os.path.exists(self.server + ".restoring"))

    def test_full_still_replaces_everything(self):
        self.backup({"world/level.dat": "old", "mods/old.jar": "old"})
        self.assertTrue(self.restore(mode="full")["success"])
        self.assertEqual(["old.jar"], os.listdir(os.path.join(self.server, "mods")))

    def test_a_backup_without_this_world_changes_nothing(self):
        self.backup({"other/level.dat": "old"})
        r = self.restore(mode="world_only")
        self.assertFalse(r["success"])
        self.assertEqual("new", self.read("world/level.dat"))
        self.assertFalse([d for d in os.listdir(self.tmp) if "replaced" in d])

    @unittest.skipUnless(sys.platform == "win32", "only Windows holds on to open files")
    def test_a_restore_waits_for_windows_to_let_go(self):
        for mode in ("full", "world_only"):
            with self.subTest(mode):
                self.write("world/level.dat", "new")
                self.backup({"world/level.dat": "old"})
                held = open(os.path.join(self.server, "world", "level.dat"), encoding="utf-8")
                self.addCleanup(held.close)
                with mock.patch.object(core_v10, "RELEASE_WAIT", 0):
                    r = self.restore(mode=mode)
                self.assertFalse(r["success"])
                self.assertIn("nothing was changed: Another program is using", r["reason"])
                self.assertEqual("new", self.read("world/level.dat"))
                self.assertFalse([d for d in os.listdir(self.tmp) if "replaced" in d])
                threading.Timer(1, held.close).start()
                r = self.restore(mode=mode)
                self.assertTrue(r["success"], r)
                self.assertEqual("old", self.read("world/level.dat"))
                shutil.rmtree(r["safety_backup"])       # named by the second; the next mode may share it

    def test_a_failure_half_way_puts_the_world_back(self):
        self.backup({"world/level.dat": "old", "world_nether/x": "old"})
        real, calls = os.rename, []

        def rename(a, b):
            calls.append(a)
            if len(calls) == 3:         # world out, world in, then this
                raise OSError("disk trouble")
            real(a, b)
        with mock.patch.object(os, "rename", rename):
            r = self.restore(mode="world_only")
        self.assertFalse(r["success"])
        self.assertEqual("new", self.read("world/level.dat"))
        self.assertFalse(os.path.exists(os.path.join(self.server, "world_nether")))


class TestJavaPlayers(Base):
    def add(self, **body):
        return self.web.post("/api/players/whitelist/add", json=body).get_json()

    def test_a_java_player_gets_a_uuid(self):
        with mock.patch.object(core, "lookup_java_uuid", lambda n: "u-1"):
            self.assertTrue(self.add(username="Kid")["success"])
        self.assertEqual([{"name": "Kid", "uuid": "u-1"}], json.loads(self.read("whitelist.json")))

    def test_an_unknown_java_player_is_not_reported_as_added(self):
        with mock.patch.object(core, "lookup_java_uuid", lambda n: None):
            self.assertFalse(self.add(username="Kdi")["success"])
        self.assertFalse(os.path.exists(os.path.join(self.server, "whitelist.json")))

    def test_a_tablet_player_gets_geysers_dot(self):
        self.assertTrue(self.add(username="Kid", uuid="u-2", is_bedrock=True)["success"])
        self.assertEqual(".Kid", json.loads(self.read("whitelist.json"))[0]["name"])


class TestBedrockPlayers(Base):
    kind = "bedrock"

    def test_the_file_the_server_reads_is_the_one_edited(self):
        r = self.web.post("/api/players/whitelist/add", json={"username": ".Kid One", "is_bedrock": True})
        self.assertTrue(r.get_json()["success"])
        self.assertEqual([{"ignoresPlayerLimit": False, "name": "Kid One"}],
                         json.loads(self.read("allowlist.json")))
        self.assertFalse(os.path.exists(os.path.join(self.server, "whitelist.json")))
        self.assertEqual("Kid One", self.web.get("/api/players/whitelist").get_json()[0]["name"])
        self.web.post("/api/players/whitelist/remove", json={"name": "Kid One"})
        self.assertEqual([], json.loads(self.read("allowlist.json")))

    def test_world_only_restore_brings_back_worlds(self):
        self.write("worlds/A/level.dat", "new")
        self.write("server.properties", "level-name=A\n")
        with zipfile.ZipFile(os.path.join(self.backups, "b.zip"), "w") as zf:
            zf.writestr("worlds/A/level.dat", "old")
            zf.writestr("server.properties", "level-name=B")
        self.assertTrue(core_v10.restore_v10_backup("p", "b.zip", "world_only")["success"])
        self.assertEqual(("old", "level-name=A\n"), (self.read("worlds/A/level.dat"), self.read("server.properties")))


if __name__ == "__main__":
    unittest.main()
