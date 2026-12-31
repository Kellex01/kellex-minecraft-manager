"""The setup file on a computer that has never run it, with the real updater.

Plays Prism 12's part. The order is the point: Prism works out INST_JAVA when Play
is pressed, runs Pre-Load, then finds or downloads Java, then runs Pre-Launch with
the INST_JAVA from the start. On a new computer that is a folder, not a Java. This
stopped a real first launch on 2026-12-23.
"""
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import client_pack as cp
import pack_host
from tests.test_client_pack import jar_bytes


def find_java():
    homes = [os.environ.get("JAVA_HOME", "")]
    homes += glob.glob(os.path.expandvars(r"%ProgramFiles%\Eclipse Adoptium\*"))
    homes += glob.glob(os.path.expandvars(r"%APPDATA%\PrismLauncher\java\*"))
    return next((h for h in homes if h and os.path.isfile(os.path.join(h, "bin", "javaw.exe"))), None)


@unittest.skipUnless(sys.platform == "win32", "clients are Windows")
class FirstLaunch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.java = find_java()
        if not cls.java:
            if os.environ.get("CI"):
                raise AssertionError("no Java on the runner, so first launch was not tested")
            raise unittest.SkipTest("needs a Java; the GitHub runner has one")
        t = tempfile.TemporaryDirectory()
        cls.addClassCleanup(t.cleanup)
        cls.jar = os.path.join(t.name, "updater.jar")
        with urllib.request.urlopen(cp.UPDATER_URL, timeout=60) as r, open(cls.jar, "wb") as f:
            shutil.copyfileobj(r, f)

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        # A space, brackets and an ampersand: all legal in a Windows user name.
        self.data = os.path.join(t.name, "Tom & Jo (PC)", "PrismLauncher")
        self.inst = os.path.join(self.data, "instances", "Kellex-Setup")
        self.mc = os.path.join(self.inst, "minecraft")
        mods, site = os.path.join(t.name, "server"), os.path.join(t.name, "site")
        os.makedirs(mods)
        with open(os.path.join(mods, "homemade.jar"), "wb") as f:
            f.write(jar_bytes("homemade"))
        cp.publish(cp.scan(mods), "26.3", "0.20.1", site, lookup=lambda path, body=None: {} if body else [])
        quiet = mock.patch.object(pack_host.Handler, "log_message")
        quiet.start()
        self.addCleanup(quiet.stop)
        srv = pack_host.make_server(site, "127.0.0.1", 0)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        setup = os.path.join(t.name, "setup.zip")
        cp.prism_zip("26.3", "0.20.1", f"http://127.0.0.1:{srv.server_port}/pack.toml", setup,
                     updater_jar=self.jar)
        with zipfile.ZipFile(setup) as z:
            z.extractall(self.inst)
        with open(os.path.join(self.inst, "instance.cfg"), encoding="utf-8") as f:
            self.commands = dict(line.strip().split("=", 1) for line in f if "Command=" in line)

    def run_step(self, name, inst_java):
        windows = os.environ["SystemRoot"]
        env = {k: v for k, v in os.environ.items()
               if not k.upper().startswith("JAVA") and k.upper() != "NODEFAULTCURRENTDIRECTORYINEXEPATH"}
        env.update(PATH=rf"{windows}\System32;{windows}", INST_JAVA=inst_java)     # no Java on PATH
        r = subprocess.run(self.commands[name], cwd=self.mc, env=env, capture_output=True,
                           text=True, errors="replace", timeout=60)
        return r.returncode, r.stdout + r.stderr

    def play(self, inst_java, between=lambda: None):
        code, out = self.run_step("PreLoadCommand", inst_java)
        self.assertEqual(code, 0, out)
        between()
        return self.run_step("PreLaunchCommand", inst_java)

    def installed(self):
        return os.path.isfile(os.path.join(self.mc, "mods", "homemade.jar"))

    def link_java(self, folder):
        os.makedirs(os.path.dirname(folder), exist_ok=True)
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        "New-Item -ItemType Junction -Path $env:TO -Target $env:FROM | Out-Null"],
                       env={**os.environ, "TO": folder, "FROM": self.java}, check=True)
        self.addCleanup(os.rmdir, folder)       # the link only, never what it points at

    def test_new_computer_prism_downloads_java_during_the_launch(self):
        folder = os.path.join(self.data, "java", "java-runtime-epsilon")
        code, out = self.play(self.mc, lambda: self.link_java(folder))
        self.assertEqual(code, 0, out)
        self.assertTrue(self.installed(), out)

    def test_prism_picks_a_java_installed_elsewhere_during_the_launch(self):
        folder = os.path.join(os.path.dirname(self.data), "Java 25")

        def choose():
            self.link_java(folder)
            with open(os.path.join(self.inst, "instance.cfg"), "a", encoding="utf-8") as f:
                f.write("JavaPath=" + folder.replace("\\", "/") + "/bin/javaw.exe\n")
        code, out = self.play(os.path.join(self.mc, "javaw"), choose)
        self.assertEqual(code, 0, out)
        self.assertTrue(self.installed(), out)

    def test_no_java_anywhere_says_what_to_do_and_recovers(self):
        code, out = self.play(self.mc)
        self.assertEqual(code, 1, out)
        self.assertIn("Press Play again", out)
        self.assertIn("Auto-download Mojang Java", out)
        self.assertFalse(self.installed())
        code, out = self.play(os.path.join(self.java, "bin", "javaw.exe"))
        self.assertEqual(code, 0, out)
        self.assertTrue(self.installed(), out)
        with open(os.path.join(self.inst, "mmc-pack.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["components"][0]["version"], "26.3")


if __name__ == "__main__":
    unittest.main()
