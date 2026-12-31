"""client_pack: the pack must match the server's exact jars and be startable."""
import hashlib
import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import client_pack as cp
import pack_host


def jar_bytes(mod_id, version="1", env="*", depends=(), nested=(), breaks=()):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        meta = {"id": mod_id, "name": mod_id.title(), "version": version, "environment": env,
                "depends": dict(depends) if isinstance(depends, dict) else {d: "*" for d in depends},
                "breaks": dict(breaks),
                "jars": [{"file": f"META-INF/jars/{n}.jar"} for n in nested]}
        z.writestr("fabric.mod.json", json.dumps(meta))
        for n in nested:
            z.writestr(f"META-INF/jars/{n}.jar", jar_bytes(n))
    return buf.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = t.name

    def folder(self, name, **mods):
        d = os.path.join(self.dir, name)
        os.makedirs(d)
        for mod_id, kw in mods.items():
            with open(os.path.join(d, mod_id + ".jar"), "wb") as f:
                f.write(jar_bytes(mod_id, **kw))
        return cp.scan(d)

    def lookup(self, mods, unknown=(), unsupported=()):
        def fake(path, body=None):
            if path == "version_files":
                return {m["sha1"]: {"project_id": "P" + k, "files": [
                    {"hashes": {"sha1": m["sha1"]}, "url": f"https://cdn/{k}-{m['version']}.jar"}]}
                    for k, m in mods.items() if k not in unknown}
            return [{"id": "P" + k, "client_side": "unsupported" if k in unsupported else "required"}
                    for k in mods]
        return fake


class ClientPack(Base):
    def build(self, mods, **kw):
        out = os.path.join(self.dir, "x.mrpack")
        r = cp.build(mods, "26.1.2", "0.20.1", out, lookup=self.lookup(mods, **kw))
        with zipfile.ZipFile(out) as z:
            return r, json.loads(z.read("modrinth.index.json")), z.namelist()

    def test_uses_the_servers_exact_file_and_pins_the_loader(self):
        mods = self.folder("s", sodium={"version": "7"})
        _, index, _ = self.build(mods)
        self.assertEqual(index["files"][0]["downloads"], ["https://cdn/sodium-7.jar"])
        self.assertEqual(index["files"][0]["hashes"]["sha512"], mods["sodium"]["sha512"])
        self.assertEqual(index["dependencies"], {"minecraft": "26.1.2", "fabric-loader": "0.20.1"})

    def test_a_jar_modrinth_does_not_know_ships_inside_the_pack(self):
        r, index, names = self.build(self.folder("s", homemade={}), unknown=("homemade",))
        self.assertEqual(index["files"], [])
        self.assertIn("overrides/mods/homemade.jar", names)

    def test_server_only_mods_are_left_out_unless_something_needs_them(self):
        mods = self.folder("s", floodgate={}, sleep={}, lib={}, world={"depends": ("lib",)})
        r, _, _ = self.build(mods, unsupported=("sleep", "lib"))
        self.assertEqual(sorted(r["linked"]), ["lib.jar", "world.jar"])

    def test_a_client_addon_missing_its_requirement_is_left_out_and_named(self):
        r, _, _ = self.build(self.folder("s", addon={"env": "client", "depends": ("waystones",)}, ok={}))
        self.assertEqual(r["linked"], ["ok.jar"])
        self.assertEqual(r["unusable"], {"Addon": ["waystones"]})
        self.assertEqual(r["unmet"], {})

    def test_a_missing_requirement_of_a_shared_mod_is_reported(self):
        r, _, _ = self.build(self.folder("s", big={"depends": ("ghost",)}))
        self.assertEqual(r["unmet"], {"Big": ["ghost"]})

    def test_a_client_addon_wanting_another_version_is_left_out_and_named(self):
        # Reese's Sodium Options beside a newer Sodium: the server runs, no client starts.
        r, _, _ = self.build(self.folder(
            "s", sodium={"env": "client", "version": "0.9.4+mc26.1.2"},
            reeses={"env": "client", "depends": {"sodium": "=0.9.4-beta.1+mc26.1.2"}}))
        self.assertEqual(r["linked"], ["sodium.jar"])
        self.assertEqual(r["unmet"], {})
        self.assertIn("0.9.4+mc26.1.2", r["unusable"]["Reeses"][0])

    def test_a_client_addon_that_breaks_a_present_mod_is_left_out(self):
        r, _, _ = self.build(self.folder("s", api={"version": "0.8.0"}, other={},
                                         addon={"env": "client", "breaks": {"api": "<0.8.9"}},
                                         fine={"env": "client", "breaks": {"api": "<0.5"}}))
        self.assertEqual(sorted(r["linked"]), ["api.jar", "fine.jar", "other.jar"])

    def test_a_shared_mod_needing_another_minecraft_is_not_published(self):
        with self.assertRaisesRegex(ValueError, "Big needs minecraft"):
            cp.publish(self.folder("s", big={"depends": {"minecraft": "~26.3"}}), "26.1.2", "0.20.1",
                       os.path.join(self.dir, "p"), lookup=lambda *a: {} if a[0] == "version_files" else [])

    def test_version_rules(self):
        for rule, version, want in [
                ("*", "x", True), (">=0.18", "0.20.1", True), (">=0.21", "0.20.1", False),
                (">=26.1 <26.2", "26.1.2", True), (">=26.1 <26.2", "26.3", False),
                ("~26.1-", "26.1.2", True), ("~26.1", "26.2", False), ("^1.2", "1.9", True),
                ("^1.2", "2.0", False), ("26.1.x", "26.1.2", True), ("26.1.x", "26.3", False),
                ("=0.9.4-beta.1+a", "0.9.4+a", False), ("=26.1.2", "26.1.2+build", True),
                ("<1.0", "1.0-beta.2", True), (">=1.0-beta.10", "1.0-beta.2", False),
                (">1.26-", "26.1.2", True), ("1.0", "1.0.0", True),
                (["1.x", "3.x"], "3.1", True), (["1.x", "3.x"], "2.1", False),
                (">=2", "2.5.5n", True), (">=${broken}", "1", True)]:
            self.assertIs(cp.allows(rule, version), want, (rule, version))

    def test_requirements_bundled_inside_a_jar_count(self):
        r, _, _ = self.build(self.folder("s", api={"nested": ("api-part",)}, a={"depends": ("api-part",)}))
        self.assertEqual(r["unmet"], {})

    def test_what_fabric_loader_bundles_is_not_a_missing_requirement(self):
        r, _, _ = self.build(self.folder("s", lithium={"depends": ("mixinextras", "fabricloader")}))
        self.assertEqual(r["unmet"], {})

    def test_compare(self):
        server = self.folder("s", a={"version": "2"}, b={}, floodgate={})
        client = self.folder("c", a={"version": "1"}, minimap={})
        r = cp.compare(server, client, skip={"floodgate"})
        self.assertEqual(r["missing"], ["B 1"])
        self.assertEqual(r["different"], ["A: has 1, server has 2"])
        self.assertEqual(r["extra"], ["Minimap"])

    def test_the_version_changes_when_a_jar_does(self):
        self.assertNotEqual(cp.fingerprint(self.folder("s", a={"version": "1"})),
                            cp.fingerprint(self.folder("c", a={"version": "2"})))

    def test_an_unreadable_jar_is_named(self):
        d = os.path.join(self.dir, "bad")
        os.makedirs(d)
        with open(os.path.join(d, "broken.jar"), "wb") as f:
            f.write(b"nope")
        with self.assertRaisesRegex(ValueError, "broken.jar"):
            cp.scan(d)


class SelfUpdate(Base):
    """What self-updating clients read."""

    def publish(self, mods, **kw):
        out = os.path.join(self.dir, "pub")
        cp.publish(mods, "26.1.2", "0.20.1", out, lookup=self.lookup(mods, **kw))
        def load(rel):
            with open(os.path.join(out, rel), "rb") as f:
                return f.read()
        pack, index = tomllib.loads(load("pack.toml").decode()), load("index.toml")
        self.assertEqual(pack["index"]["hash"], hashlib.sha256(index).hexdigest())
        files = {f["file"]: f for f in tomllib.loads(index.decode()).get("files", [])}
        for rel, f in files.items():
            self.assertEqual(f["hash"], hashlib.sha256(load(rel)).hexdigest())
        return out, pack, files, load

    def test_published_list_names_the_exact_files(self):
        mods = self.folder("s", sodium={"version": "7"}, homemade={}, floodgate={})
        _, pack, files, load = self.publish(mods, unknown=("homemade",))
        self.assertEqual(pack["versions"], {"fabric": "0.20.1", "minecraft": "26.1.2"})
        self.assertEqual(sorted(files), ["mods/homemade.jar", "mods/sodium.pw.toml"])
        entry = tomllib.loads(load("mods/sodium.pw.toml").decode())
        self.assertEqual(entry["download"], {"url": "https://cdn/sodium-7.jar", "hash-format": "sha512",
                                             "hash": mods["sodium"]["sha512"]})

    def test_republishing_drops_what_is_gone(self):
        mods = self.folder("s", a={}, b={})
        self.publish(mods)
        out, _, files, _ = self.publish({"a": mods["a"]})
        self.assertEqual(os.listdir(os.path.join(out, "mods")), ["a.pw.toml"])

    def test_a_list_that_would_not_start_is_not_published(self):
        with self.assertRaisesRegex(ValueError, "Big needs ghost"):
            self.publish(self.folder("s", big={"depends": ("ghost",)}))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "pub", "pack.toml")))

    @unittest.skipUnless(sys.platform == "win32", "clients are Windows")
    def test_a_new_minecraft_drops_the_libraries_prism_picked_for_the_old_one(self):
        inst = os.path.join(self.dir, "inst")
        os.makedirs(os.path.join(inst, "minecraft"))
        path = os.path.join(inst, "mmc-pack.json")

        def after(cached):
            pack = {"components": [{"uid": "net.minecraft", "version": "26.3", **cached},
                                   {"uid": "org.lwjgl3", "version": "3.4.1", "dependencyOnly": True},
                                   {"uid": "net.fabricmc.fabric-loader", "version": "0.20.1"}],
                    "formatVersion": 1}
            with open(path, "w", encoding="utf-8") as f:
                json.dump(pack, f)
            subprocess.run(["powershell", "-NoProfile", "-Command", cp.FORGET_PINS],
                           cwd=os.path.join(inst, "minecraft"), check=True)
            with open(path, encoding="utf-8") as f:
                return [c["uid"] for c in json.load(f)["components"]]
        self.assertTrue(after({}))
        with open(path, encoding="utf-8") as f:
            settled = f.read()
        subprocess.run(["powershell", "-NoProfile", "-Command", cp.FORGET_PINS],
                       cwd=os.path.join(inst, "minecraft"), check=True)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), settled)     # nothing to drop: not even reformatted
        self.assertEqual(after({}), ["net.minecraft", "net.fabricmc.fabric-loader"])
        self.assertNotIn("org.lwjgl3", after({"cachedVersion": "26.1.2"}))
        self.assertIn("org.lwjgl3", after({"cachedVersion": "26.3"}))

    def test_extras_reach_clients_and_a_misfit_is_left_out(self):
        server = self.folder("s", a={})
        self.folder("e", map={}, old={"depends": {"minecraft": "~26.3"}})
        mods = cp.add_extras(server, os.path.join(self.dir, "e"))
        r, _, _ = ClientPack.build(self, mods)
        self.assertEqual(sorted(r["linked"]), ["a.jar", "map.jar"])
        self.assertEqual(list(r["unusable"]), ["Old"])
        self.assertEqual(list(server), ["a"])
        with self.assertRaisesRegex(ValueError, "already in the server folder"):
            cp.add_extras(server, os.path.join(self.dir, "s"))

    def test_an_untested_updater_is_refused(self):
        jar = os.path.join(self.dir, "u.jar")
        with open(jar, "wb") as f:
            f.write(b"other")
        with self.assertRaisesRegex(ValueError, "not the tested version"):
            cp.prism_zip("26.1.2", "0.20.1", "http://x/pack.toml", os.path.join(self.dir, "z.zip"),
                         updater_jar=jar)

    def test_host_serves_files_and_nothing_else(self):
        out, *_ = self.publish(self.folder("s", a={}))
        with open(os.path.join(self.dir, "secret.txt"), "w") as f:
            f.write("no")
        srv = pack_host.make_server(out, "127.0.0.1", 0)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def status(method, path):
            c = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
            try:
                c.request(method, path)
                return c.getresponse().status
            finally:
                c.close()
        with mock.patch.object(pack_host.Handler, "log_message"):
            self.assertEqual(status("GET", "/pack.toml"), 200)
            for path in ("/", "/mods/", "/../secret.txt", "/%2e%2e/secret.txt", "/..%5csecret.txt"):
                self.assertIn(status("GET", path), (301, 404), path)
            self.assertEqual(status("POST", "/pack.toml"), 501)
        self.assertGreater(srv.request_queue_size, 100)


if __name__ == "__main__":
    unittest.main()
