"""Run a real Minecraft server through the manager and have a player join it.

    python tools/realserver/real_server_test.py bedrock
    python tools/realserver/real_server_test.py fabric|paper|... [MINECRAFT VERSION [geyser|update]]

"update" also installs Geyser on Paper and Purpur, and has the nightly update move the server to a newer Minecraft.
"newest geyser" takes the newest version that Geyser runs on, which changes every few weeks.

Downloads the server, so running this accepts Minecraft's EULA
(https://aka.ms/MinecraftEULA). Everything happens in a temporary folder; it
refuses to run if something already answers on the manager's port. Needs Node
26+ and `npm ci` in this folder for bedrock; Java and `npm ci` in tools/rehearse
for the others.
"""

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
URL = "http://127.0.0.1:8765"
WINDOWS = sys.platform == "win32"

# The newest versions the scripted player can speak.
BEDROCK = "1.26.70.3"
sys.path.insert(0, ROOT)
sys.stdout.reconfigure(encoding="utf-8")     # Windows runners cannot print every character
import server_types  # noqa: E402

JAVA_TYPES = list(server_types.LOADERS)
JAVA_MC = "26.1"
PORT = {"bedrock": 19250, **dict.fromkeys(JAVA_TYPES, 25650)}
READY = {"bedrock": r"Accepting clients[\s\S]*Server started", **dict.fromkeys(JAVA_TYPES, r"Done \(")}
# One mod or plugin per type, installed with the manager's own mod browser.
MOD = {"fabric": "spark", "neoforge": "spark", "forge": "spark", "quilt": "spark",
       "paper": "luckperms", "purpur": "luckperms"}
PLAYER = {"bedrock": ["--experimental-ffi", os.path.join(HERE, "player.js")],
          **dict.fromkeys(JAVA_TYPES, [os.path.join(ROOT, "tools", "rehearse", "java.js")])}


def api(path, body=None, method=None):
    q = urllib.request.Request(URL + path, None if body is None else json.dumps(body).encode(),
                               {"Content-Type": "application/json"}, method=method)
    with urllib.request.urlopen(q, timeout=120) as r:
        return json.load(r)


def must(path, body):
    r = api(path, body)
    assert r.get("success"), f"{path}: {r}"
    return r


def up():
    try:
        urllib.request.urlopen(URL + "/api/v10/profiles", timeout=5).close()
        return True
    except OSError:
        return False


def wait(what, check, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        got = check()
        if got:
            return got
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for {what}")


class Run:
    def __init__(self, kind, mc, geyser, home):
        self.geyser = geyser
        self.kind, self.mc, self.home, self.manager, self.pid = kind, mc, home, None, None
        self.env = {**os.environ, "PYTHONUTF8": "1"}
        for k in ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME", "XDG_CONFIG_HOME"):
            self.env[k] = home

    def start_manager(self, *args):
        self.log = open(os.path.join(self.home, "manager.log"), "a", encoding="utf-8")
        self.manager = subprocess.Popen([sys.executable, "browser_gui.py", "--no-browser", *args], cwd=ROOT,
                                        env=self.env, stdout=self.log, stderr=subprocess.STDOUT)
        wait("the manager to answer", up, 30)

    def console(self):
        return "\n".join(api(f"/api/v10/profiles/{self.pid}/console?max_lines=2000")["lines"])

    def ready(self):
        def started():
            alive = api(f"/api/v10/profiles/{self.pid}/status")["state"] == "running"
            done = re.search(READY[self.kind], self.console())
            assert done or alive, "the server stopped while starting"
            return done
        wait("the server to finish starting", started, 300)

    def ask(self, command, answer, seconds=10):
        """Type a console command; return the first new line matching `answer`, or None."""
        before = self.console().count("\n")
        must(f"/api/v10/profiles/{self.pid}/console_input", {"command": command})
        try:
            return wait(command, lambda: re.search(
                answer, "\n".join(x for x in self.console().split("\n")[before + 1:] if "[v10] >" not in x), re.I),
                seconds)
        except AssertionError:
            return None

    def join(self, kind=None, port=None):
        for _ in range(3):
            r = subprocess.run(["node", *PLAYER[kind or self.kind], "127.0.0.1", str(port or PORT[self.kind]), "10"],
                               capture_output=True, text=True, encoding="utf-8", timeout=120)
            # Minecraft hangs up on pings in the second before its first tick.
            if "no answer to ping" not in r.stdout:
                break
            time.sleep(2)
        print(r.stdout.strip() or r.stderr[-2000:], flush=True)
        assert r.returncode == 0, "the player could not join and stay\n" + r.stderr[-1500:]

    def create(self):
        must("/api/v10/workspace", {"path": os.path.join(self.home, "ws")})
        body = {"name": "real test", "type": "bedrock" if self.kind == "bedrock" else "java-fabric",
                "auto_restart": False, "ram_min": "1G", "ram_max": "2G"}
        if self.kind == "bedrock":
            body.update(mc_version=BEDROCK, server_properties={"motd": "Real test", "max-players": "7"})
        else:
            javas = api("/api/setup/detect_java")["javas"]
            assert javas, "the wizard found no Java"
            offered = api(f"/api/setup/mc_versions?loader={self.kind}")["versions"]
            print(f"the wizard offers {self.kind} for {len(offered)} versions: {', '.join(offered[:4])} ...", flush=True)
            fits = next((v for v in offered if v == self.mc or v.startswith(self.mc + ".")
                         or self.mc == "newest" and not server_types.geyser_problem(self.kind, v)), None)
            if not fits and self.mc == "newest":
                print(f"SKIP {server_types.geyser_problem(self.kind, offered[0])}")
                raise SystemExit(0)
            assert fits, f"no {self.kind} for Minecraft {self.mc}"
            self.mc = fits
            body.update(loader=self.kind, mc_version=self.mc, java_path=javas[0]["path"])
        r = must("/api/v10/wizard/finalize", body)
        self.pid = r["profile"]["id"]
        server = self.server = os.path.join(r["profile_folder"], "server")
        p = self.installed()
        if self.kind != "bedrock":
            print(f"installed {self.kind} {self.mc} ({p['result'].get('loader_version')})", flush=True)
            must("/api/profiles/activate", {"name": "real test"})
            self.add_mods()
            props = {"server-port": PORT[self.kind], "online-mode": "false", "white-list": "false"}
        else:
            print(f"PASS the wizard installed Bedrock {p['result']['mc_version']}", flush=True)
            props = {"server-port": PORT["bedrock"], "server-udp-ports": PORT["bedrock"] + 1,
                     "online-mode": "false", "allow-list": "false"}
        must(f"/api/v10/profiles/{self.pid}/server_properties", {"updates": props})

    def installed(self):
        p = wait("the server to install", lambda: (lambda x: x if x.get("done") else None)(
            api("/api/setup/install_progress")), 600)
        assert not p.get("error"), p
        return p

    def update_bedrock(self):
        """To the newest version, which the scripted player may not know yet, so nobody joins."""
        must(f"/api/v10/profiles/{self.pid}/stop", {"timeout": 60})
        path = f"/api/v10/profiles/{self.pid}/bedrock_update"
        offered = api(path)
        assert offered["success"] and offered["current"] == BEDROCK, offered
        must(path, {})
        self.installed()
        after = api(path)
        assert not after["has_update"], after
        must(f"/api/v10/profiles/{self.pid}/start", {})
        self.ready()
        assert f"Version: {offered['latest']}" in self.console(), self.console()[-2000:]
        props = api(f"/api/v10/profiles/{self.pid}/server_properties")["props"]
        assert (props["server-name"], props["max-players"]) == ("Real test", "7"), props
        assert self.ask("gamerule keepInventory", r"keepInventory.*(true|false)"), "the world is gone"
        print(f"PASS updated Bedrock {BEDROCK} to {offered['latest']}, keeping the world and settings", flush=True)

        must(f"/api/v10/profiles/{self.pid}/stop", {"timeout": 60})
        backups = api(f"/api/v10/profiles/{self.pid}/backups")["backups"]
        assert backups, "no backup was made"
        began = time.monotonic()
        must(f"/api/v10/profiles/{self.pid}/backup_restore", {"backup_name": backups[0]["name"]})
        print(f"restoring took {time.monotonic() - began:.1f}s", flush=True)
        assert api(path)["current"] == BEDROCK, api(path)
        must(f"/api/v10/profiles/{self.pid}/start", {})
        self.ready()
        self.join()
        print(f"PASS restoring the backup brought back Bedrock {BEDROCK}, and a player joined", flush=True)

    def beside(self):
        """A second Bedrock server: not on the same port, not over the limit, and then really playable."""
        r = must("/api/v10/wizard/finalize", {"name": "second", "type": "bedrock", "mc_version": BEDROCK,
                                              "auto_restart": False, "server_properties": {"server-port": PORT["bedrock"]}})
        first, self.pid = self.pid, r["profile"]["id"]
        self.installed()
        path = f"/api/v10/profiles/{self.pid}"
        port = int(api(f"{path}/server_properties")["props"]["server-port"])
        assert port != PORT["bedrock"], "a new server was given a port that is taken"
        props = {"online-mode": "false", "allow-list": "false"}
        must(f"{path}/server_properties", {"updates": {**props, "server-port": PORT["bedrock"]}})
        no = api(f"{path}/start", {})
        assert not no["success"] and "Real test is running, and both use the same port" in no["reason"], no
        must(f"{path}/server_properties", {"updates": {"server-port": port}})
        must("/api/v10/rotation", {"most": 1})
        no = api(f"{path}/start", {})
        assert not no["success"] and "only one server runs at a time" in no["reason"], no
        must("/api/v10/rotation", {"most": 2})
        must(f"{path}/start", {})
        self.ready()
        self.join("bedrock", port)
        self.join()
        print(f"PASS two Bedrock servers side by side, on {PORT['bedrock']} and {port}, and a player joined each", flush=True)
        must(f"{path}/stop", {"timeout": 60})
        must("/api/v10/rotation", {"most": 0})
        self.pid = first

    def nightly_update(self):
        """The nightly update, from an older Minecraft to the newest that everything here is ready for."""
        assert self.ask("gamerule keepInventory true", r"true"), "could not set a rule"
        soon = time.strftime("%H:%M", time.localtime(time.time() + 61))
        must("/api/backups/schedule/set", {"profile_id": self.pid, "retention": 3, "nightly_time": soon, "nightly_update": True})
        job = f"/api/v10/profiles/{self.pid}/job"
        done = wait("the nightly update", lambda: (lambda x: x if x["last_job"] and not x["busy"] else None)(api(job)), 900)["last_job"]
        print("the manager says:", done["said"], flush=True)
        assert done["ok"] and re.search(rf"{self.mc} to [\d.]+", done["said"]), done
        assert api(f"/api/v10/profiles/{self.pid}/status")["state"] == "running", "it did not stay on"
        self.mc = re.search(r" to ([\d.]+\d)", done["said"])[1]
        assert f"version {self.mc}" in self.console() or f"Minecraft {self.mc}" in self.console(), self.console()[:2000]
        assert self.ask("gamerule keepInventory", r"true"), "the world was not kept"
        for x in self.loaded:
            assert re.search(x, self.console(), re.I), f"{x} is gone"
        print(f"PASS the nightly update moved it to {self.mc}, with its world and plugins", flush=True)

    def add_mods(self):
        self.loaded = []
        if self.kind in MOD:
            r = api("/api/mods/install", {"slug": MOD[self.kind]})
            assert r["installed"] and not r["failed"], r
            print("mod browser installed", [x["filename"] for x in r["installed"]], flush=True)
            scan = api("/api/mods/scan")
            fits = [m["slug"] for m in scan["compatible"] + scan["has_update"]]
            assert MOD[self.kind] in fits, f"the mod list does not know its own mod: {scan}"
            self.loaded.append(MOD[self.kind])
        if self.geyser:
            must(f"/api/v10/profiles/{self.pid}/install_geyser", {})
            p = wait("Geyser to install", lambda: (lambda x: x if x.get("done") else None)(
                api("/api/v10/wizard/geyser_progress")), 200)
            assert not p.get("error") and p["components"]["floodgate"]["success"], p
            self.loaded += [r"Done \(.*Run /geyser help", "floodgate"]

    def crossplay(self):
        """A Bedrock player joins the Java server through Geyser."""
        must(f"/api/v10/profiles/{self.pid}/stop", {"timeout": 60})
        # The scripted player has no Xbox account. Floodgate cannot do without one, and has
        # been seen loading, so it goes; Geyser is told not to ask.
        for d, _, files in os.walk(self.server):
            for f in files:
                if f.lower().startswith("floodgate") and f.endswith(".jar"):
                    os.remove(os.path.join(d, f))
        path = next(os.path.join(d, "config.yml") for d, _, f in os.walk(self.server)
                    if "config.yml" in f and os.path.basename(d).startswith("Geyser"))
        with open(path, encoding="utf-8") as f:
            text = f.read()
        text, a = re.subn(r"(?m)^(\s*auth-type:).*", r"\1 offline", text)
        text, b = re.subn(r"(?m)^(\s*validate-bedrock-login:).*", r"\1 false", text)
        assert a and b, "Geyser's settings changed names\n" + text[:3000]
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        must(f"/api/v10/profiles/{self.pid}/start", {})
        self.ready()
        wait("Geyser", lambda: re.search(r"Done \(.*Run /geyser help", self.console()), 60)
        self.join("bedrock", 19132)
        assert re.search(r"TestPlayer.* joined the game", self.console()), self.console()[-3000:]
        print("PASS a Bedrock player joined the Java server through Geyser", flush=True)

    def rule(self, name):
        """The name this version answers with when the manager sends the old one."""
        if self.kind == "bedrock":
            return name
        return server_types.translate_command(f"gamerule {name}", self.mc).split()[1]

    def check_rules(self):
        """Which of the manager's game rule buttons work here."""
        groups = api("/api/commands/registry")
        rules = next(c["field_options"]["rule"] for g in groups for c in g["commands"] if c["name"] == "Game Rule")
        for r in rules:
            must(f"/api/v10/profiles/{self.pid}/console_input", {"command": f"gamerule {r}"})
        time.sleep(3)
        said = self.console().split("\n")
        known = [r for r in rules if any(re.search(rf"\b{self.rule(r)}\b.*(=|set to|true|false|\d)", x, re.I)
                                         and not re.search(r"\[v10\] >|error|incorrect|unknown|<--", x, re.I)
                                         for x in said)]
        lost = [r for r in rules if r not in known]
        print(f"NOTE {len(known)} of {len(rules)} game rule buttons work here. Not accepted: {', '.join(lost) or 'none'}",
              flush=True)
        # pvp only became a game rule in 1.21.9. Bedrock never had some of these.
        assert self.kind == "bedrock" or set(lost) <= {"pvp"}, self.console()[-3000:]

    def test(self):
        self.start_manager()
        self.create()
        must(f"/api/v10/profiles/{self.pid}/start", {})
        self.ready()
        print(f"PASS the manager created and started a real {self.kind} server", flush=True)
        for x in getattr(self, "loaded", []):
            wait(f"{x} in the console", lambda: re.search(x, self.console(), re.I), 30)
            print(f"PASS loaded: {x}", flush=True)
        if self.update:
            self.nightly_update()
        if self.geyser:
            return self.crossplay()
        if self.update:
            return      # to a version that the scripted player may not know yet
        self.join()
        seen = api("/api/view")["servers"]
        assert len(seen) == 1 and seen[0]["running"] and int(seen[0]["room"]) > 0, seen
        print(f"PASS the read-only dashboard shows it as {seen[0]['kind']}", flush=True)
        rule, button = self.rule("keepInventory"), "keepInventory"
        assert self.ask(f"gamerule {button} true", rf"{rule}.*true"), "could not set a rule\n" + self.console()[-1500:]
        self.check_rules()
        if self.kind == "bedrock":
            self.beside()

        r = must(f"/api/v10/profiles/{self.pid}/stop", {"timeout": 60})
        assert r.get("return_code") == 0 and "method" not in r, f"Stop had to force it: {r}"
        print("PASS Stop saved and exited cleanly", flush=True)
        if WINDOWS:     # Windows has no polite "please shut down" signal to test
            if self.kind == "bedrock":
                must(f"/api/v10/profiles/{self.pid}/start", {})
                self.ready()
                self.update_bedrock()
            return

        must(f"/api/v10/profiles/{self.pid}/start", {})
        self.ready()
        assert self.ask(f"gamerule {button}", rf"{rule}.*true"), "the world was not saved by Stop"
        assert self.ask(f"gamerule {button} false", rf"{rule}.*false")
        self.manager.send_signal(signal.SIGTERM)
        assert self.manager.wait(100) == 0, "the manager did not shut down cleanly"
        self.start_manager("--resume")
        self.ready()
        assert self.ask(f"gamerule {button}", rf"{rule}.*false"), "the change was lost when the manager shut down"
        print("PASS shutting the manager down saved the world, and --resume brought it back", flush=True)
        self.join()
        if self.kind == "bedrock":
            self.update_bedrock()

    def close(self, failed):
        if failed and self.pid and up():
            print("--- server console\n" + self.console()[-4500:])
        if self.pid and up():
            api(f"/api/v10/profiles/{self.pid}/stop", {})
        if self.manager and self.manager.poll() is None:
            self.manager.terminate()
            self.manager.wait(30)
        self.log.close()
        if failed:
            with open(self.log.name, encoding="utf-8", errors="replace") as f:
                print("--- manager log\n" + f.read()[-3000:])


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3, 4) or sys.argv[1] not in PORT:
        sys.exit(__doc__)
    if up():
        sys.exit("REFUSED: a manager is already running on port 8765")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as home:
        run, failed = Run(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else JAVA_MC,
                          sys.argv[3:] == ["geyser"] or sys.argv[3:] == ["update"] and sys.argv[1] in ("paper", "purpur"), home), True
        run.update = sys.argv[3:] == ["update"]
        try:
            run.test()
            failed = False
        finally:
            run.close(failed)
