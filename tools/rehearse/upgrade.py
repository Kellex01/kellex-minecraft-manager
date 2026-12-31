"""Move one server profile to a tested Minecraft version, or put it back.

    python upgrade.py apply <profile folder>     back up, then switch the files
    python upgrade.py undo  <profile folder>     put the backup back
    python upgrade.py check <profile folder>     compare with the backup; changes nothing

Uses the exact files in "tested" beside this script: they are what the rehearsal ran.
The backup is a plain copy in "backup" beside this script, every file checked by hash.
apply never deletes the world; undo keeps the upgraded server under another name.
"""
import datetime
import hashlib
import json
import os
import re
import shutil
import socket
import sys
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
TESTED, BACKUP = os.path.join(HERE, "tested"), os.path.join(HERE, "backup")
GEYSER = os.path.join("config", "Geyser-Fabric", "config.yml")


def tree(root):
    files = [os.path.join(d, f) for d, _, fs in os.walk(root) for f in fs]

    def one(p):
        with open(p, "rb") as f:
            return os.path.relpath(p, root).replace("\\", "/"), hashlib.sha256(f.read()).hexdigest()
    with ThreadPoolExecutor(8) as pool:
        return dict(pool.map(one, files))


def stop(msg):
    sys.exit("STOPPED, nothing more was changed: " + msg)


def not_running(server):
    with open(os.path.join(server, "server.properties"), encoding="utf-8") as f:
        port = int(re.search(r"^server-port=(\d+)", f.read(), re.M)[1])
    with socket.socket() as s:
        try:
            s.bind(("0.0.0.0", port))
        except OSError:
            stop(f"port {port} is in use. Stop the server first.")
    lock = os.path.join(server, "world", "session.lock")
    try:
        if os.path.exists(lock):
            with open(lock, "r+b") as f:
                f.read(1)
    except OSError:
        stop("the world is open. Stop the server first.")


def write(path, data):
    with open(path + ".new", "wb") as f:
        f.write(data)
    os.replace(path + ".new", path)


def apply(profile):
    server, pj = os.path.join(profile, "server"), os.path.join(profile, "profile.json")
    with open(os.path.join(TESTED, "versions.json")) as f:
        want = json.load(f)
    if tree(TESTED + "/mods") != want["mods"]:
        stop("the tested files are not the ones that were tested")
    not_running(server)
    with open(pj, encoding="utf-8") as f:
        prof = json.load(f)
    if prof["runtime"]["mc_version"] != want["from"]:
        stop(f"the profile is on {prof['runtime']['mc_version']}, not {want['from']}")
    if os.path.exists(BACKUP):
        stop(f"{BACKUP} already exists")

    print("Backing up...", flush=True)
    before = tree(server)
    shutil.copytree(server, BACKUP + ".part/server")
    shutil.copy2(pj, BACKUP + ".part/profile.json")
    if tree(BACKUP + ".part/server") != before or tree(server) != before:
        stop("the backup does not match the server folder")
    with open(BACKUP + ".part/files.json", "w") as f:
        json.dump(before, f)
    os.rename(BACKUP + ".part", BACKUP)
    print(f"Backup checked: {len(before)} files, all identical.", flush=True)

    # Geyser's newer settings, keeping this server's own port.
    with open(os.path.join(server, GEYSER), encoding="utf-8") as f:
        port = int(re.search(r"^  port: (\d+)", f.read(), re.M)[1])
    with open(os.path.join(TESTED, "geyser-config.yml"), encoding="utf-8") as f:
        conf = f.read()
    for key, value in (("port", port), ("webrtc-port", port + 1)):
        conf, n = re.subn(rf"^  {key}: \d+", f"  {key}: {value}", conf, flags=re.M)
        if n != 1:
            stop(f"unexpected Geyser settings file ({key})")

    os.rename(os.path.join(server, "mods"), os.path.join(server, "mods.old"))
    shutil.copytree(TESTED + "/mods", os.path.join(server, "mods"))
    with open(TESTED + "/fabric-server-launch.jar", "rb") as f:
        write(os.path.join(server, "fabric-server-launch.jar"), f.read())
    write(os.path.join(server, GEYSER), conf.encode())
    prof["runtime"].update(mc_version=want["to"], fabric_loader_version=want["loader"])
    write(pj, json.dumps(prof, indent=2, ensure_ascii=False).encode())
    if tree(os.path.join(server, "mods")) != want["mods"]:
        stop("the mods folder is not what was tested; run undo")
    shutil.rmtree(os.path.join(server, "mods.old"))
    print(f"Switched to {want['to']}. The world converts the first time the server starts.")


def undo(profile):
    server = os.path.join(profile, "server")
    with open(os.path.join(BACKUP, "files.json")) as f:
        files = json.load(f)
    if tree(BACKUP + "/server") != files:
        stop("the backup is damaged")
    not_running(server)
    shutil.copytree(BACKUP + "/server", server + ".restoring")
    if tree(server + ".restoring") != files:
        stop("the restored copy does not match the backup")
    kept = f"{server}.undone-{datetime.datetime.now():%Y-%m-%d_%H-%M-%S}"
    os.rename(server, kept)
    os.rename(server + ".restoring", server)
    shutil.copy2(BACKUP + "/profile.json", os.path.join(profile, "profile.json"))
    print(f"Put back: {len(files)} files, all identical to the backup. The upgraded server is kept in {kept}")


def check(profile):
    with open(os.path.join(BACKUP, "files.json")) as f:
        a, b = json.load(f), tree(os.path.join(profile, "server"))
    print("identical to the backup" if a == b else f"{sum(a.get(k) != b.get(k) for k in a | b)} files differ from the backup")


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("apply", "undo", "check"):
        sys.exit(__doc__)
    {"apply": apply, "undo": undo, "check": check}[sys.argv[1]](sys.argv[2])
