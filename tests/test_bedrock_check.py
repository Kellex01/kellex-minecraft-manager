"""The weekly check on Bedrock servers: what is broken, what is trusted, and what may change."""
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "tools", "rehearse")]
import bedrock as bd  # noqa: E402
import weekly  # noqa: E402

A, B, R = ("aaaaaaaa-0000-0000-0000-00000000000%d" % i for i in (1, 2, 3))


def manifest(uuid, name, version=(1, 0, 0), kind="data", entry=None):
    mods = [{"type": kind, "uuid": "x"}] + ([{"type": "script", "entry": entry}] if entry else [])
    return {"header": {"uuid": uuid, "name": name, "version": list(version)}, "modules": mods}


def zipped(files):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for n, t in files.items():
            z.writestr(n, t if isinstance(t, (str, bytes)) else json.dumps(t))
    return b.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ksm_bd_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.profile = os.path.join(self.tmp, "profiles", "bed")
        self.server = os.path.join(self.profile, "server")
        self.put("server.properties", "level-name=My World\nserver-port=19132\nallow-list=false\n")
        self.put(bd.EXE, "exe")
        self.put("worlds/My World/level.dat", "level")
        self.put("worlds/My World/db/000001.ldb", "map")
        self.put("behavior_packs/Magic/manifest.json", json.dumps(manifest(A, "Magic Wands", entry="main.js")))
        self.put("behavior_packs/Magic/old.txt", "old")
        self.put("behavior_packs/Other/manifest.json", json.dumps(manifest(B, "Other [v1]", entry="main.js")))
        self.put("resource_packs/MagicRP/manifest.json", "// comment\n" + json.dumps(manifest(R, "Magic RP", kind="resources")))
        for k, ids in (("behavior", (A, B)), ("resource", (R,))):
            self.put(f"worlds/My World/world_{k}_packs.json",
                     json.dumps([{"pack_id": u.upper(), "version": [1, 0, 0]} for u in ids]))

    def put(self, rel, text):
        path = os.path.join(self.server, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def tree(self, root=None):
        out, root = {}, root or self.server
        for d, _, fs in os.walk(root):
            for f in fs:
                with open(os.path.join(d, f), "rb") as fh:
                    out[os.path.relpath(os.path.join(d, f), root).replace("\\", "/")] = fh.read()
        return out

    def newer(self, uuid=A, version=(2, 0, 0)):
        """The maker's new download, unpacked."""
        data = zipped({"BP/manifest.json": manifest(uuid, "Magic Wands", version, entry="main.js"), "BP/new.txt": "new",
                       "RP/manifest.json": manifest(R, "Magic RP", version, "resources")})
        dest = tempfile.mkdtemp(dir=self.tmp)
        return bd.unpack(data, dest)

    def log(self, *bad, version="1.26.71.1"):
        names = {A: "Magic Wands", B: "Other [v1]"}
        return [f"[t INFO] Version: {version}"] + [
            f"[t INFO] Pack Stack - [0{i}] {n} (id: {u}, version: 1.0.0) @ behavior_packs/x" for i, (u, n) in enumerate(names.items())
        ] + [f"[t ERROR] [Scripting] Plugin [{names[u]} - 1.0.0] - failed to create context." for u in bad] + ["Server started."]

    def check(self, logs, found=None, **kw):
        """check() with scripted server starts. Returns (result, what was looked up)."""
        logs, asked, self.started = list(logs), [], []

        def boot(copy):
            self.started.append({k: v for k, v in self.tree(copy).items() if "_packs" in k})
            return logs.pop(0)

        def find(_p, uuid, have, dest):
            asked.append(uuid)
            return (found or {}).get(uuid, (None, "not found on CurseForge"))
        with mock.patch.object(bd, "boot", boot), mock.patch.object(bd, "find_newer", find), \
                mock.patch.object(bd, "api_key", lambda: "k"):
            got = bd.check(self.profile, os.path.join(self.tmp, "work" + str(len(os.listdir(self.tmp)))), "26.71", say=lambda t: None, **kw)
        self.assertEqual([], logs)
        return got, asked


class Reading(Base):
    def test_errors_go_to_the_right_add_on(self):
        log = self.log(B)
        self.assertEqual({B: "its script does not start"}, bd.broken(log, self.server))
        for text, why in (("Plugin [Magic Wands] - module [Magic Wands - 1.0.0] requested invalid version [1] of [x].", "another Minecraft version"),
                          ("Plugin [Magic Wands - 1.0.0] - needs [x], but the Beta APIs experiment is not enabled.", "Beta APIs")):
            self.assertIn(why, bd.broken(self.log() + ["[t ERROR] [Scripting] " + text], self.server)[A])

    def test_an_empty_script_is_no_loss_but_a_missing_one_is(self):
        log = self.log() + ["[t ERROR] [Scripting] Plugin [Magic Wands - 1.0.0] - [main.js] could not load main."]
        self.assertIn(A, bd.broken(log, self.server))
        self.put("behavior_packs/Magic/main.js", "")
        self.assertEqual({}, bd.broken(log, self.server))

    def test_the_copy_is_closed_to_players_and_has_no_map(self):
        before, copy = self.tree(), os.path.join(self.tmp, "copy")
        bd.light_copy(self.server, copy)
        self.assertEqual("true", bd.setting(copy, "allow-list"))
        self.assertEqual(str(bd.PORT), bd.setting(copy, "server-port"))
        self.assertFalse(os.path.exists(os.path.join(copy, "worlds", "My World", "db")))
        self.assertEqual(before, self.tree())


    def test_names(self):
        for raw, want in (("\u00a7bNico's \u00a7lMobs", "Nico's Mobs"), ("pack.name", "Better on Bedrock v1")):
            self.assertEqual(want, bd.label({"folder": "Better_on_Bedrock_v1", "manifest": manifest(A, raw)}))


class Downloads(Base):
    def test_unsafe_names_are_refused(self):
        for bad in ("../evil.txt", "/evil.txt", "C:/evil.txt", "BP/..\\..\\evil.txt"):
            with self.assertRaises(ValueError):
                bd.unpack(zipped({"BP/manifest.json": manifest(A, "x"), bad: "x"}), tempfile.mkdtemp(dir=self.tmp))

    def test_a_zip_bomb_is_refused(self):
        with mock.patch.object(bd, "MAX_UNPACKED", 10), self.assertRaises(ValueError):
            bd.unpack(zipped({"a": "x" * 50}), self.tmp)

    def test_packs_inside_packs(self):
        inner = zipped({"manifest.json": manifest(A, "x"), "sub/manifest.json": "not an add-on", "f.txt": "1"})
        got = bd.unpack(zipped({"x.mcpack": inner}), tempfile.mkdtemp(dir=self.tmp))
        self.assertEqual([A], list(got))
        self.assertTrue(os.path.exists(os.path.join(got[A]["path"], "sub", "manifest.json")))

    def test_a_badly_made_add_on_is_skipped(self):
        got = bd.unpack(zipped({"A/manifest.json": "", "B/manifest.json": manifest(A, "x")}), tempfile.mkdtemp(dir=self.tmp))
        self.assertEqual([A], list(got))

    def find(self, data, sha=None, **file):
        f = {"releaseType": 1, "fileName": "m.mcaddon", "fileDate": "2026", "downloadUrl": "https://x/y",
             "hashes": [{"algo": 1, "value": sha or hashlib.sha1(data).hexdigest()}], **file}
        with mock.patch.object(bd, "candidates", lambda *a: [7]), mock.patch.object(bd, "curseforge", lambda *a, **k: [f]), \
                mock.patch.object(bd.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(data)):
            return bd.find_newer(self.profile, A, bd.packs(self.server), os.path.join(self.tmp, "dl"))

    def test_only_the_same_add_on_counts(self):
        good = zipped({"manifest.json": manifest(A, "Magic Wands", (2, 0, 0))})
        self.assertEqual([A], list(self.find(good)[0]))
        self.assertIsNone(self.find(zipped({"manifest.json": manifest("someone-else", "Magic Wands")}))[0])
        self.assertIn("no newer", self.find(zipped({"manifest.json": manifest(A, "Magic Wands", entry="main.js")}))[1])
        self.assertIn("by hand", self.find(good, downloadUrl=None)[1])
        self.assertEqual([A], list(self.find(good, releaseType=2)[0]))
        self.assertIsNone(self.find(good, releaseType=3)[0])
        with self.assertRaises(ValueError):
            self.find(good, sha="0" * 40)


class Changing(Base):
    def test_apply_can_be_undone_exactly(self):
        before = self.tree()
        keep = bd.apply(self.profile, self.newer())
        after = self.tree()
        self.assertIn("behavior_packs/Magic/new.txt", after)
        self.assertNotIn("behavior_packs/Magic/old.txt", after)
        self.assertEqual([[2, 0, 0], [1, 0, 0]], [e["version"] for e in json.loads(after["worlds/My World/world_behavior_packs.json"])])
        self.assertEqual(before["worlds/My World/db/000001.ldb"], after["worlds/My World/db/000001.ldb"])
        for d in ("behavior_packs", "resource_packs", "worlds"):       # what HOW TO UNDO.txt says
            for e in os.listdir(os.path.join(keep, d)):
                shutil.rmtree(os.path.join(self.server, d, e))
                shutil.copytree(os.path.join(keep, d, e), os.path.join(self.server, d, e))
        self.assertEqual(before, self.tree())

    def test_a_failure_at_any_step_changes_nothing(self):
        before, new = self.tree(), self.newer()
        real = os.rename
        for step in range(1, 5):
            calls = []

            def rename(a, b):
                calls.append(a)
                if len(calls) == step:
                    raise OSError("disk trouble")
                real(a, b)
            with mock.patch.object(os, "rename", rename), self.assertRaises(OSError):
                bd.apply(self.profile, new)
            self.assertEqual(before, self.tree(), f"step {step}")
        with mock.patch.object(os, "replace", side_effect=OSError("x")), self.assertRaises(OSError):
            bd.apply(self.profile, new)
        self.assertEqual({k: v for k, v in self.tree().items() if not k.endswith(".new")}, before)
        self.assertEqual(["server"], os.listdir(self.profile))

    def test_a_running_server_is_left_alone(self):
        before, real = self.tree(), open

        def locked(path, mode="r", *a, **k):
            if str(path).endswith(bd.EXE) and "+" in mode:
                raise PermissionError("in use")
            return real(path, mode, *a, **k)
        with mock.patch("builtins.open", locked), self.assertRaises(bd.CannotRun):
            bd.apply(self.profile, self.newer())
        self.assertEqual(before, self.tree())

    def test_a_full_disk_stops_it(self):
        with mock.patch.object(bd.shutil, "disk_usage", lambda p: mock.Mock(free=1 << 30)), self.assertRaises(bd.CannotRun):
            bd.apply(self.profile, self.newer())


class Deciding(Base):
    def test_broken_is_fixed_and_nothing_else_is_looked_up(self):
        got, asked = self.check([self.log(A), self.log()], {A: (self.newer(), "m2.mcaddon")}, fix=True)
        self.assertEqual([A], asked)
        self.assertEqual((["Magic Wands (m2.mcaddon)"], {}), (got["fixed"], got["broken"]))
        self.assertIn("behavior_packs/Magic/new.txt", self.tree())

    def test_without_fix_it_only_reports(self):
        before = self.tree()
        got, _ = self.check([self.log(A), self.log()], {A: (self.newer(), "m2")})
        self.assertEqual((["Magic Wands (m2)"], []), (got["ready"], got["fixed"]))
        self.assertEqual(before, self.tree())

    def test_an_update_that_breaks_another_add_on_is_not_used(self):
        before = self.tree()
        got, _ = self.check([self.log(A), self.log(B)], {A: (self.newer(), "m2")}, fix=True)
        self.assertIn("broke something else", got["broken"]["Magic Wands"])
        self.assertEqual(before, self.tree())

    def test_an_update_that_does_not_help_is_not_used(self):
        before = self.tree()
        for second in (self.log(A), self.log() + ["[t ERROR] [Scripting] [Magic Wands] TypeError: x"]):
            got, _ = self.check([self.log(A), second], {A: (self.newer(), "m2")}, fix=True)
            self.assertIn("does not start either", got["broken"]["Magic Wands"])
        self.assertEqual(before, self.tree())

    def test_what_goes_live_was_tested_as_a_set(self):
        both = {A: (self.newer(), "m2"), B: ({B: self.newer(B)[B]}, "o2")}
        got, _ = self.check([self.log(A, B), self.log(B), self.log(B)], both, fix=True)    # a third start, without B
        self.assertEqual(["Magic Wands (m2)"], got["fixed"])
        self.assertEqual(["Other [v1]"], list(got["broken"]))
        self.assertEqual(self.started[-1], {k: v for k, v in self.tree().items() if "_packs" in k})

    def test_an_old_server_is_reported_not_patched(self):
        got, asked = self.check([self.log(A, version="1.26.21.1")], fix=True)
        self.assertTrue(got["behind"])
        self.assertEqual([], asked)

    def test_a_setting_that_is_off_is_not_an_old_add_on(self):
        off = self.log() + ["[t ERROR] [Scripting] Plugin [Magic Wands - 1.0.0] - x, but the Beta APIs experiment is not enabled."]
        got, asked = self.check([off], fix=True)
        self.assertEqual([], asked)
        self.assertIn("Beta APIs", got["broken"]["Magic Wands"])


class Report(Base):
    def b(self, **kw):
        return weekly.judge_bedrock("Sky World", {"version": "1.26.71.1", "behind": False, "broken": {}, "fixed": [], "ready": [], **kw}, "26.71")

    def test_words(self):
        self.assertEqual("", self.b()[0])
        self.assertIn("cannot join", self.b(behind=True, broken={"X": "y"})[0])
        head, line = self.b(fixed=["X (x2)"], kept="addons.replaced-1", broken={"Y": "old"})
        self.assertEqual("Sky World: fixed X, 1 add-on does not work", head)
        self.assertIn("addons.replaced-1", line)
        self.assertIn("not tested", weekly.judge_bedrock("W", {"error": "x"}, "26.71")[0])

    def test_one_failing_server_does_not_hide_the_others(self):
        main, root = os.path.join(self.tmp, "profiles", "java"), os.path.join(self.tmp, "profiles")
        for d, kind in (("java", "java-fabric"), ("bed", "bedrock"), ("bed2", "bedrock"), ("old", "java-fabric")):
            os.makedirs(os.path.join(root, d), exist_ok=True)
            with open(os.path.join(root, d, "profile.json"), "w") as f:
                json.dump({"name": d.title(), "type": kind}, f)
        ok = {"version": "1.26.71.1", "behind": False, "broken": {}, "fixed": [], "ready": []}
        with mock.patch.object(weekly.bedrock, "check", side_effect=[bd.CannotRun("no world"), ok]) as check:
            got = weekly.others(main, "26.71", os.path.join(self.tmp, "copies"), True, lambda t: None)
        self.assertEqual(1, len({c.args[1] for c in check.call_args_list}))     # one path, one firewall alert
        self.assertEqual(["Bed: not tested this time", "", ""], [h for h, _ in got])

    def test_tablet_fix_swaps_only_those_two_and_can_fail_safely(self):
        live, tested = os.path.join(self.server, "mods"), os.path.join(self.tmp, "tested")
        os.makedirs(tested)
        for d, v in ((live, "1"), (tested, "2")):
            for m in ("geyser", "sodium"):
                self.put(os.path.join(d, f"{m}-{v}.jar"), m + v)
        ids = {"geyser": "geyser-fabric", "sodium": "sodium"}

        def scan(d):
            out = {}
            for f in os.listdir(d):
                if f.endswith(".jar"):
                    i = ids[f.split("-")[0]]
                    out[i] = {"id": i, "file": f, "path": os.path.join(d, f), "sha1": f}
            return out
        with mock.patch.object(weekly.client_pack, "scan", scan), mock.patch.object(weekly.rh, "running", lambda p: False):
            with mock.patch.object(weekly.os, "replace", side_effect=OSError("x")), self.assertRaises(OSError):
                weekly.fix_tablets(self.profile, tested)
            self.assertEqual(["geyser-1.jar", "sodium-1.jar"], sorted(os.listdir(live)))
            shutil.rmtree(next(os.path.join(self.profile, d) for d in os.listdir(self.profile) if d.startswith("mods.")))
            keep = weekly.fix_tablets(self.profile, tested)
        self.assertEqual(["geyser-2.jar", "sodium-1.jar"], sorted(os.listdir(live)))
        self.assertEqual(["geyser-1.jar"], os.listdir(keep))
        with mock.patch.object(weekly.rh, "running", lambda p: True), self.assertRaises(weekly.rh.CannotRun):
            weekly.fix_tablets(self.profile, tested)


if __name__ == "__main__":
    unittest.main()
