"""Can players join? Tested on a COPY of the server, never the real one.

    cd tools/rehearse && npm install          (once)
    python tools/rehearse/rehearse.py --profile <profile folder> --work <new folder>
    python tools/rehearse/rehearse.py --profile ... --work ... --to 26.3

Copies the profile's server folder, turns sign-in and the whitelist off IN THE
COPY, binds it to this PC only, boots it, joins as an unmodded Java player and
as a Bedrock player, stops it, and proves the real folder did not change.
    python tools/rehearse/rehearse.py --profile ... --work ... --update
--to first moves the copy to another Minecraft version with matching mods.
--update stays on this version and takes the newest release of each mod.

Exit code: 0 all joined, 1 something was refused, 2 the rehearsal could not run,
3 nothing failed but a check could not be made.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))
import client_pack  # noqa: E402

JAVA_PORT, BEDROCK_PORT, WEBRTC_PORT = 25665, 19232, 19233
GEYSER = "config/Geyser-Fabric/config.yml"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class CannotRun(Exception):
    pass


def tree(root):
    """{relative path: sha256} for every file."""
    out = {}
    for d, _, files in os.walk(root):
        for fn in files:
            p = os.path.join(d, fn)
            with open(p, "rb") as f:
                out[os.path.relpath(p, root)] = hashlib.sha256(f.read()).hexdigest()
    return out


def edit(path, pairs):
    """Replace whole lines. Every pattern must match exactly once, or nothing is trusted."""
    with open(path, encoding="utf-8") as f:
        s = f.read()
    for pattern, new in pairs:
        s, n = re.subn(pattern, lambda m: new, s, flags=re.M)
        if n != 1:
            raise CannotRun(f"{os.path.basename(path)}: expected one line like {pattern!r}, found {n}")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(s)


def isolate(server):
    """Copy only: this PC only, spare ports, no sign-in, no whitelist."""
    edit(os.path.join(server, "server.properties"), [
        (r"^server-ip=.*$", "server-ip=127.0.0.1"),
        (r"^server-port=.*$", f"server-port={JAVA_PORT}"),
        (r"^online-mode=.*$", "online-mode=false"),
        (r"^white-list=.*$", "white-list=false"),
        (r"^enforce-secure-profile=.*$", "enforce-secure-profile=false"),
        (r"^enable-rcon=.*$", "enable-rcon=false"),
    ])
    edit(os.path.join(server, GEYSER), [
        (r"^  address: .*$", "  address: 127.0.0.1"),
        (r"^  port: .*$", f"  port: {BEDROCK_PORT}"),
        (r"^  auth-type: .*$", "  auth-type: offline"),
        (r"^    validate-bedrock-login: .*$", "    validate-bedrock-login: false"),
    ])
    # Only newer Geyser has these. Left alone, the copy would use the real server's
    # port and ask the internet for this PC's public address.
    path = os.path.join(server, GEYSER)
    with open(path, encoding="utf-8") as f:
        s = f.read()
    edit(path, [(p, new) for p, new in (
        (r"^  webrtc-port: .*$", f"  webrtc-port: {WEBRTC_PORT}"),
        (r"^    stun-discovery: .*$", "    stun-discovery: false")) if re.search(p, s, re.M)])


def allow_old_bedrock(server):
    """Newer Geyser defaults to NetherNet, which cannot work on 127.0.0.1.
    Accept the old method too. True if the config needed changing."""
    path = os.path.join(server, GEYSER)
    with open(path, encoding="utf-8") as f:
        if not re.search(r"^  transport: nethernet\s*$", f.read(), re.M):
            return False
    edit(path, [(r"^  transport: nethernet\s*$", "  transport: both"),
                (r"^  webrtc-port: .*$", f"  webrtc-port: {WEBRTC_PORT}"),
                (r"^    stun-discovery: .*$", "    stun-discovery: false")])
    return True


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "KellexServerManager"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def lookup(mods, mc):
    """What Modrinth has for these mods on this Minecraft version: (known, release, newest) by sha1."""
    ask = {"hashes": [m["sha1"] for m in mods.values()], "algorithm": "sha1",
           "loaders": ["fabric"], "game_versions": [mc]}
    return (client_pack.modrinth("version_files", {"hashes": ask["hashes"], "algorithm": "sha1"}),
            client_pack.modrinth("version_files/update", {**ask, "version_types": ["release"]}),
            client_pack.modrinth("version_files/update", ask))


def newer(mods, known, release, newest):
    """{mod id: version} worth taking without changing Minecraft. Never a step back,
    and a beta only for a mod that is already on one."""
    out = {}
    for m in mods.values():
        have = known.get(m["sha1"])
        if not have:
            continue
        found = [release.get(m["sha1"])]
        if have["version_type"] != "release":
            found.append(newest.get(m["sha1"]))
        found = [v for v in found if v and v["id"] != have["id"] and v["date_published"] > have["date_published"]]
        if found:
            out[m["id"]] = max(found, key=lambda v: v["date_published"])
    return out


def newest_loader(mc):
    found = json.loads(fetch("https://meta.fabricmc.net/v2/versions/loader/" + mc))
    if not found:
        raise CannotRun(f"Fabric does not support {mc}")
    return next((x["loader"]["version"] for x in found if x["loader"]["stable"]), found[0]["loader"]["version"])


def upgrade(server, mc, parked, same=False, only=None):
    """Move the copy to another Minecraft version. Returns (launch jar, loader, notes)."""
    mods_dir = os.path.join(server, "mods")
    mods = client_pack.scan(mods_dir)
    known, release, newest = lookup(mods, mc)
    notes, chosen = [], newer(mods, known, release, newest) if same else {}
    if only:
        chosen = {k: v for k, v in chosen.items() if k in only}
    if same:
        notes = [f"{mods[k]['name']}: {known[mods[k]['sha1']]['version_number']} to {v['version_number']}"
                 for k, v in chosen.items()]
    for m in ([] if same else mods.values()):
        v = release.get(m["sha1"]) or newest.get(m["sha1"])
        if not v and m["sha1"] not in known:
            try:    # a jar Modrinth does not recognise may still be listed under its mod id
                v = next((x for x in client_pack.modrinth(f"project/{client_pack.quote(m['id'])}/version")
                          if mc in x["game_versions"] and "fabric" in x["loaders"]), None)
            except OSError:
                v = None
            if v:
                notes.append(f"{m['name']}: matched by name only, check it is the right mod")
        if v:
            chosen[m["id"]] = v
        else:
            notes.append(f"{m['name']}: no {mc} version, left out")

    os.makedirs(parked, exist_ok=True)
    for m in ([mods[k] for k in chosen] if same else mods.values()):
        shutil.move(m["path"], os.path.join(parked, m["file"]))

    def get(v):
        f = next((x for x in v["files"] if x["primary"]), v["files"][0])
        data = fetch(f["url"])
        if hashlib.sha512(data).hexdigest() != f["hashes"]["sha512"]:
            raise CannotRun(f"{f['filename']}: download does not match its published hash")
        with open(os.path.join(mods_dir, os.path.basename(f["filename"])), "wb") as out:
            out.write(data)
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(get, chosen.values()))

    if only:        # nothing else changes, Fabric Loader included
        return None, None, notes
    meta = "https://meta.fabricmc.net/v2/versions/"
    loader = newest_loader(mc)
    inst = next(x["version"] for x in json.loads(fetch(meta + "installer")) if x["stable"])
    jar = f"fabric-server-{mc}.jar"
    with open(os.path.join(server, jar), "wb") as out:
        out.write(fetch(f"{meta}loader/{mc}/{loader}/{inst}/server/jar"))
    return jar, loader, notes


class Server:
    """The copy, running. Always stopped on exit, and only ever this process."""

    def __init__(self, java, folder, jar, log):
        self.cmd = [java, "-Xms2G", "-Xmx5G", "-jar", jar, "nogui"]
        self.folder, self.log = folder, log

    def __enter__(self):
        self.out = open(self.log, "wb")
        self.p = subprocess.Popen(self.cmd, cwd=self.folder, stdin=subprocess.PIPE,
                                  stdout=self.out, stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
        try:
            deadline = time.time() + 180
            while time.time() < deadline:
                with open(self.log, encoding="utf-8", errors="replace") as f:
                    if "Run /geyser help" in f.read():
                        return self
                if self.p.poll() is not None:
                    raise CannotRun(f"the copy stopped while starting, see {self.log}")
                time.sleep(1)
            raise CannotRun(f"the copy did not finish starting in 3 minutes, see {self.log}")
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *_):
        if self.p.poll() is None:
            try:
                self.p.stdin.write(b"stop\n")
                self.p.stdin.flush()
                self.p.wait(60)
            except (OSError, subprocess.TimeoutExpired):
                self.p.kill()
                self.p.wait()
        self.out.close()


def port_free(port, kind):
    with socket.socket(socket.AF_INET, kind) as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def join(script, *args):
    r = subprocess.run(["node", os.path.join(HERE, script), "127.0.0.1", *map(str, args)],
                       cwd=HERE, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=90, creationflags=NO_WINDOW)
    lines = [x for x in r.stdout.splitlines() if re.match(r"PASS|FAIL|UNKNOWN", x)]
    return lines[-1] if lines else "UNKNOWN test player crashed: " + (r.stderr.strip() or "no output")[-300:]


def bedrock_limit(port=BEDROCK_PORT):
    """The newest Bedrock version the running copy says it accepts, or None."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(5)
        try:
            s.sendto(b"\1" + bytes(8) + bytes.fromhex("00ffff00fefefefefdfdfdfd12345678") + bytes(8), ("127.0.0.1", port))
            # The server's own text is quoted if it holds a semicolon, so count from the protocol number.
            m = re.search(r";(\d+);(\d+(?:\.\d+)+);\d+;\d+;", s.recv(2048).decode("utf-8", "replace"))
            return m[2] if m else None
        except OSError:
            return None


def running(profile):
    """Is the real server on? Its port says so."""
    with open(os.path.join(profile, "server", "server.properties"), encoding="utf-8") as f:
        return not port_free(int(re.search(r"^server-port=(\d+)", f.read(), re.M)[1]), socket.SOCK_STREAM)


def rehearse(profile, work, to=None, update=False, bedrock=("newest",), say=print, only=None):
    """One rehearsal; only= limits an update to these mod ids. Raises CannotRun, or returns what happened."""
    with open(os.path.join(profile, "profile.json"), encoding="utf-8") as f:
        rt = json.load(f)["runtime"]
    live, copy = os.path.join(profile, "server"), os.path.join(work, "server")
    if os.path.exists(work):
        raise CannotRun(f"{work} already exists; give a new folder")
    if not os.path.isdir(os.path.join(HERE, "node_modules")):
        raise CannotRun("run npm install in tools/rehearse first")
    if running(profile):
        raise CannotRun("the real server is running; stop it first so the copy is complete")
    for port, kind in ((JAVA_PORT, socket.SOCK_STREAM), (BEDROCK_PORT, socket.SOCK_DGRAM)):
        if not port_free(port, kind):
            raise CannotRun(f"port {port} is in use")

    before = tree(live)
    shutil.copytree(live, copy, ignore=shutil.ignore_patterns("logs", ".mixin.out"))
    isolate(copy)
    jar, mc, loader, notes = "fabric-server-launch.jar", rt["mc_version"], rt["fabric_loader_version"], []
    if to or update:
        mc = to or mc
        got = upgrade(copy, mc, os.path.join(work, "left-out-or-replaced"), same=not to, only=only)
        jar, loader, notes = got[0] or jar, got[1] or loader, got[2]
        for n in notes:
            say("NOTE " + n)
    say(f"Testing Minecraft {mc}, Fabric Loader {loader}")

    log, results, limit = os.path.join(work, "console.log"), {}, None
    for attempt in (1, 2):
        with Server(rt["java_path"], copy, jar, log):
            if attempt == 1 and allow_old_bedrock(copy):
                say("NOTE this Geyser defaults to Bedrock's new connection method, which is "
                    "NOT tested here; testing the old one")
                continue    # leaves the with block: stops, then boots again
            limit = bedrock_limit()
            with ThreadPoolExecutor() as pool:
                jobs = {"Java, no mods": pool.submit(join, "java.js", JAVA_PORT)}
                for v in bedrock:
                    jobs["Bedrock " + v] = pool.submit(join, "bedrock.js", BEDROCK_PORT, v)
                results = {k: j.result() for k, j in jobs.items()}
        break
    if tree(live) != before:
        raise CannotRun("the REAL server folder changed during the rehearsal; find out why")
    return {"mc": mc, "loader": loader, "notes": notes, "results": results, "bedrock_limit": limit,
            "mods": os.path.join(copy, "mods")}


def main(argv=None):
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--profile", required=True)
    a.add_argument("--work", required=True, help="a folder that does not exist yet")
    a.add_argument("--to", metavar="MC", help="rehearse moving to this Minecraft version")
    a.add_argument("--update", action="store_true", help="rehearse the newest mods for this Minecraft version")
    a.add_argument("--bedrock", nargs="*", default=["newest"], help="Bedrock versions to try, e.g. 1.26.30")
    o = a.parse_args(argv)
    try:
        if o.to and o.update:
            raise CannotRun("use --to or --update, not both")
        results = rehearse(o.profile, o.work, o.to, o.update, o.bedrock, lambda x: print(x, flush=True))["results"]
        for k, v in results.items():
            print(f"{k}: {v}")
        print("The real server folder is unchanged.")
        print("Not tested: sign-in, the whitelist, other devices, modded clients.")
    except (CannotRun, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as e:
        print(f"COULD NOT RUN: {e}")
        return 2
    if any(v.startswith("FAIL") for v in results.values()):
        return 1
    return 3 if any(v.startswith("UNKNOWN") for v in results.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
