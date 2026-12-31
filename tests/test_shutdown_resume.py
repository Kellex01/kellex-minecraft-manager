"""Shutting the manager down must save every world, and --resume must bring
the same servers back. Uses a stand-in server, never a real one."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Behaves like bedrock_server: saves only when it is told "stop".
FAKE_SERVER = f"""#!{sys.executable}
import signal, sys
signal.signal(signal.SIGINT, signal.SIG_IGN)
print("Server started.", flush=True)
for line in sys.stdin:
    if line.strip() == "stop":
        open("saved", "a").write("x")
        break
"""

# The real main(), minus the web server and the browser.
MANAGER = """
import sys, time
import browser_gui, core_v10
def serve(**kw):
    exec(sys.stdin.readline())
    print("ready", flush=True)
    time.sleep(60)
browser_gui.app.run = serve
browser_gui.main()
"""


@unittest.skipIf(os.name == "nt", "the stand-in server is a Unix script")
class ShutdownAndResume(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home = t.name
        self.env = {**os.environ, "HOME": self.home, "XDG_CONFIG_HOME": os.path.join(self.home, "cfg")}
        self.run_python("""
            import os, core_v10
            core_v10.set_workspace(os.path.expanduser("~/ws"))
            for name in ("one", "two"):
                core_v10.create_profile_folder(core_v10.make_profile_dict(name, name, "bedrock"))
                core_v10.set_v10_server_properties(name, {"server-port": {"one": 19132, "two": 19134}[name]})
        """)
        for name in ("one", "two"):
            d = self.server_dir(name)
            os.makedirs(d, exist_ok=True)
            for exe in ("bedrock_server", "bedrock_server.exe"):    # a folder copied from Windows has both
                with open(os.path.join(d, exe), "w") as f:
                    f.write(FAKE_SERVER if exe == "bedrock_server" else "not for this system")
            os.chmod(os.path.join(d, "bedrock_server"), 0o644)     # as Python's unzip leaves it

    def run_python(self, code):
        import textwrap
        r = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], cwd=ROOT, env=self.env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def server_dir(self, name):
        if not hasattr(self, "folders"):
            self.folders = json.loads(self.run_python(
                "import json, core_v10; print(json.dumps({n: core_v10.profile_folder(n) for n in ('one', 'two')}))"
            ).splitlines()[-1])
        return os.path.join(self.folders[name], "server")

    def manager(self, once_up, *args):
        """Start the manager, run a line of code inside it, then ask it to stop."""
        p = subprocess.Popen([sys.executable, "-c", MANAGER, "--no-browser", *args], cwd=ROOT, env=self.env,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (p.kill(), p.communicate()) if p.poll() is None else None)
        p.stdin.write(once_up + "\n")
        p.stdin.flush()
        for line in p.stdout:
            if "ready" in line:     # another thread can print on the same line
                break
        time.sleep(1)       # let the stand-in servers print and settle
        t0 = time.monotonic()
        p.send_signal(signal.SIGTERM)
        out, err = p.communicate(timeout=25)
        self.assertEqual(p.returncode, 0, out + err)
        self.assertLess(time.monotonic() - t0, 10, "servers must stop together and promptly")

    def saves(self, name):
        try:
            with open(os.path.join(self.server_dir(name), "saved")) as f:
                return len(f.read())
        except FileNotFoundError:
            return 0

    START = "[print(core_v10.start_v10_server(n)) for n in ('one', 'two')]"

    def test_shutdown_saves_every_world(self):
        self.manager(self.START)
        self.assertEqual((self.saves("one"), self.saves("two")), (1, 1))

    def test_resume_brings_back_only_what_was_running(self):
        self.manager(self.START + "; core_v10.stop_v10_server('two')")
        self.manager("pass", "--resume")
        self.assertEqual((self.saves("one"), self.saves("two")), (2, 1))
        # still remembered after a second restart
        self.manager("pass", "--resume")
        self.assertEqual((self.saves("one"), self.saves("two")), (3, 1))

    def test_nothing_starts_without_resume(self):
        self.manager(self.START)
        self.manager("pass")
        self.assertEqual((self.saves("one"), self.saves("two")), (1, 1))

    def test_a_server_that_cannot_start_does_not_stop_the_others(self):
        self.manager(self.START)
        os.rename(self.server_dir("one"), self.server_dir("one") + ".away")
        self.manager("pass", "--resume")
        self.assertEqual(self.saves("two"), 2)

    def test_bedrock_waits_for_a_port_that_is_still_held(self):
        """After a stop, Linux holds the port for a minute. Bedrock gives up on it
        silently, so it must not be launched until the port is free."""
        out = self.run_python("""
            import os, socket, threading, time, core_v10
            busy = socket.create_server(("", 0))
            port = busy.getsockname()[1]
            props = os.path.join(core_v10.profile_folder("one"), "server", "server.properties")
            open(props, "w").write(f"server-port={port}\\n")
            def start_in(results):
                t = threading.Thread(target=lambda: results.append(core_v10.start_v10_server("one")))
                t.start()
                time.sleep(1)
                return t

            r = []
            t = start_in(r)
            print("waiting", r == [], core_v10.start_v10_server("one")["success"])
            busy.close(); t.join()
            print("started", r[0]["success"], core_v10.stop_v10_server("one")["success"])

            busy = socket.create_server(("", port))
            r = []
            t = start_in(r)
            core_v10.stop_v10_server("one"); t.join()
            print("cancelled", r[0]["success"], core_v10._read_json(core_v10.RUNNING_FILE))

            core_v10.PORT_WAIT = 1
            r = core_v10.start_v10_server("one")
            print("gave up", r["success"], str(port) in r["reason"], core_v10._read_json(core_v10.RUNNING_FILE))
        """)
        self.assertEqual([x for x in out.splitlines() if x.split()[0] in ("waiting", "started", "cancelled", "gave")],
                         ["waiting True False", "started True True", "cancelled False []", "gave up False True []"])


if __name__ == "__main__":
    unittest.main()
