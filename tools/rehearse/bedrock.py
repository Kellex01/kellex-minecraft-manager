"""Bedrock servers: which add-ons are broken, and does a newer version fix them?

    python bedrock.py --profile <profile folder> --work <new folder> [--fix]

Starts a COPY of the server (its world's settings, not its map) and reads which
add-ons Minecraft could not start. For those it looks for the maker's newest file on
CurseForge and tests it on the copy. --fix then puts what passed on the real server:
only while that server is off, only add-ons that did not work at all, and with the
world and the old add-ons kept in addons.replaced-<date> next to the server folder.

"Starts" is all this can see. Whether an add-on plays well needs a person.
"""
import argparse
import datetime
import hashlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
EXE, GAME, PORT = "bedrock_server.exe", 78022, 19432     # GAME: "Minecraft Bedrock" on CurseForge
KINDS = ("behavior", "resource")
MAX_UNPACKED = 1 << 30


class CannotRun(Exception):
    pass


# ---- reading a server ------------------------------------------------------

def read_manifest(data):
    """Add-on manifests are JSON with comments and sometimes a byte order mark."""
    m = json.loads(re.sub(r"(?m)^\s*//.*$", "", data.decode("utf-8-sig")))
    return m if isinstance(m, dict) and isinstance(m.get("header"), dict) and "uuid" in m["header"] else None


def kind_of(manifest):
    types = {m.get("type") for m in manifest.get("modules", [])}
    return "resource" if "resources" in types else "behavior" if types & {"data", "script"} else None


def setting(server, key):
    with open(os.path.join(server, "server.properties"), encoding="utf-8") as f:
        m = re.search(rf"(?m)^{re.escape(key)}=(.*?)\s*$", f.read())
    return m[1] if m else ""


def world_of(server):
    w = os.path.join(server, "worlds", setting(server, "level-name"))
    if not os.path.isfile(os.path.join(w, "level.dat")):
        raise CannotRun("its world was not found")
    return w


def packs(server):
    """{uuid: {kind, folder, manifest}} for every add-on installed."""
    out = {}
    for kind in KINDS:
        root = os.path.join(server, kind + "_packs")
        for folder in sorted(os.listdir(root)) if os.path.isdir(root) else []:
            try:
                with open(os.path.join(root, folder, "manifest.json"), "rb") as f:
                    m = read_manifest(f.read())
            except (OSError, ValueError):
                continue
            if m:
                out[m["header"]["uuid"].lower()] = {"kind": kind, "folder": folder, "manifest": m}
    return out


# ---- the copy --------------------------------------------------------------

def light_copy(server, dest):
    """Everything but the map and logs. The map is not needed to start add-ons."""
    world = world_of(server)
    if os.path.exists(dest):
        raise CannotRun(f"{dest} already exists")
    jobs = []
    with ThreadPoolExecutor(8) as pool:     # thousands of small files
        shutil.copytree(server, dest, copy_function=lambda a, b: jobs.append(pool.submit(shutil.copy2, a, b)),
                        ignore=lambda d, names: ([n for n in names if n in ("worlds", "logs")]
                                                 if os.path.samefile(d, server) else []))
    for j in jobs:
        j.result()
    w = os.path.join(dest, "worlds", os.path.basename(world))
    os.makedirs(w)
    for e in os.listdir(world):
        if os.path.isfile(os.path.join(world, e)):
            shutil.copy2(os.path.join(world, e), w)
    path = os.path.join(dest, "server.properties")
    with open(path, encoding="utf-8") as f:
        s = f.read()
    for k, v in (("server-port", PORT), ("server-portv6", PORT + 1), ("enable-lan-visibility", "false"),
                 ("allow-list", "true"), ("content-log-console-output-enabled", "true")):
        s, n = re.subn(rf"(?m)^{k}=.*$", f"{k}={v}", s)
        if not n and k != "server-portv6":
            s += f"\n{k}={v}\n"
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(s)
    with open(os.path.join(dest, "allowlist.json"), "w") as f:
        f.write("[]")       # nobody can join the copy


def boot(server, timeout=120):
    """Start the copy, wait until it is up, stop it, and return what it said."""
    for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
        with socket.socket(socket.AF_INET, kind) as s:
            try:
                s.bind(("0.0.0.0", PORT))
            except OSError:
                raise CannotRun(f"port {PORT} is in use")
    lines = []
    p = subprocess.Popen([os.path.join(server, EXE)], cwd=server, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
    reader = threading.Thread(target=lambda: [lines.append(x.decode("utf-8", "replace").rstrip()) for x in p.stdout],
                              daemon=True)
    reader.start()
    try:
        end = time.time() + timeout
        while not any("Server started" in x for x in list(lines)):
            if p.poll() is not None or time.time() > end:
                raise CannotRun("the copy did not start: " + " / ".join(lines[-3:])[-300:])
            time.sleep(0.3)
        time.sleep(4)       # scripts report just after "Server started"
    finally:
        if p.poll() is None:
            try:
                p.stdin.write(b"stop\n")
                p.stdin.flush()
                p.wait(20)
            except (OSError, subprocess.TimeoutExpired):
                p.kill()
                p.wait()
        reader.join(5)
    return lines


def version_of(lines):
    return next((m[1] for x in lines if (m := re.search(r"\] Version:? ([\d.]+)", x))), None)


def broken(lines, server):
    """{uuid: why} for add-ons whose script did not start. A script file that is empty is no loss."""
    names, out = {}, {}
    for x in lines:
        m = re.search(r"Pack Stack - \[\d+\] (.*) \(id: ([0-9a-f-]{36}), version: .*@ behavior_packs", x)
        if m:
            names[m[1]] = m[2].lower()
    have = packs(server)
    for x in lines:
        _, found, said = x.partition("[Scripting] ")
        if not found or "ERROR]" not in x:
            continue
        name = max((n for n in names if said.startswith((f"Plugin [{n}]", f"Plugin [{n} - ", f"[{n}] "))),
                   key=len, default=None)
        if name is None:
            continue
        u = names[name]
        if said.startswith("["):        # an error from a script that is running
            out.setdefault("running:" + u, said[:200])
        elif "Beta APIs experiment is not enabled" in said:
            out[u] = 'the world\'s "Beta APIs" setting is off'
        elif "invalid version" in said:
            out[u] = "made for another Minecraft version"
        elif "could not load main" in said and _empty_script(server, have.get(u)):
            continue
        else:
            out.setdefault(u, "its script does not start")
    return out


def _empty_script(server, pack):
    entry = next((m.get("entry") for m in (pack or {"manifest": {}})["manifest"].get("modules", []) if m.get("entry")), None)
    if not entry:
        return False
    path = os.path.join(server, "behavior_packs", pack["folder"], entry)
    return os.path.isfile(path) and os.path.getsize(path) == 0


def plain(name):
    """An add-on's name without colour codes, versions and brackets."""
    s = re.sub("\u00a7.", "", name)
    s = re.sub(r"[\[(].*?[\])]|\bv?\d+(\.\d+)*\b", " ", s)
    s = re.sub(r"(?i)\b(behaviou?r|resource)[ _-]*packs?\b|\b[BR]P\b", " ", s)
    return " ".join(re.findall(r"(?:[^\W_]|')+", s))


def squash(text):
    return "".join(re.findall(r"[^\W_]", text)).lower()


def label(pack):
    """What people call it. Some manifests hold only a placeholder, so use the folder's name then."""
    name = re.sub("\u00a7.", "", pack["manifest"]["header"].get("name", "")).strip(" !")
    return pack["folder"].replace("_", " ") if not name or re.fullmatch(r"\w+(\.\w+)+", name) else name


def title(pack):
    return plain(label(pack))


# ---- finding a newer file --------------------------------------------------

def api_key():
    try:
        with open(os.path.join(os.environ.get("APPDATA", ""), "KellexServerManager", "app_settings.json"),
                  encoding="utf-8") as f:
            return (json.load(f).get("curseforge_api_key") or "").strip()
    except (OSError, ValueError):
        return ""


def curseforge(path, **params):
    url = f"https://api.curseforge.com/v1/{path}?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"x-api-key": api_key(), "User-Agent": "KellexServerManager",
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["data"]


def linked(profile, uuid):
    """The CurseForge page chosen in the manager (Packs page), if any."""
    try:
        with open(os.path.join(profile, "bedrock_packs.json"), encoding="utf-8") as f:
            return (json.load(f)["packs"][uuid].get("curseforge") or {}).get("mod_id")
    except (OSError, ValueError, KeyError, AttributeError):
        return None


def candidates(profile, uuid, pack):
    """CurseForge projects that may be this add-on. Only a guess: the file's own id decides."""
    mod = linked(profile, uuid)
    if mod:
        return [mod]
    words = title(pack).split()
    want = squash("".join(words))
    exact = [m["id"] for m in curseforge("mods/search", gameId=GAME, slug="-".join(map(squash, words)))] if words else []
    for n in (len(words), 2):
        if n < 1 or len("".join(words[:n])) < 5:
            break
        found = curseforge("mods/search", gameId=GAME, searchFilter=" ".join(words[:n]), pageSize=50,
                           sortField=6, sortOrder="desc")      # most downloaded first
        near = []
        for m in found:
            got = squash(plain(m["name"]))
            if got and (got in want or want in got) and min(len(got), len(want)) >= 5:
                near.append((abs(len(got) - len(want)), m["id"]))
        if near:
            return list(dict.fromkeys(exact + [i for _, i in sorted(near, key=lambda x: x[0])]))[:3]
    return exact


def unpack(data, dest, budget=None):
    """Every add-on inside a .mcaddon/.mcpack, as {uuid: {kind, path, manifest}}. The file is not trusted."""
    out, budget = {}, budget if budget is not None else [MAX_UNPACKED]
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        items = [i for i in z.infolist() if not i.is_dir()]
        budget[0] -= sum(i.file_size for i in items)
        if budget[0] < 0:
            raise ValueError("the download is far too large when unpacked")
        for i in items:
            n = i.filename.replace("\\", "/")
            if n.startswith("/") or ":" in n or ".." in n.split("/"):
                raise ValueError("the download holds an unsafe file name")
        for i in items:
            if i.filename.lower().endswith((".mcpack", ".mcaddon")):
                out.update(unpack(z.read(i), dest, budget))
        roots = []
        for i in sorted(items, key=lambda i: i.filename.count("/")):
            root, _, base = i.filename.rpartition("/")
            if base != "manifest.json" or any(root == r or root.startswith(r + "/") or not r for r in roots):
                continue
            try:
                m = read_manifest(z.read(i))
            except ValueError:      # someone else's badly made add-on must not end the search
                continue
            kind = kind_of(m) if m else None
            if not kind:
                continue
            roots.append(root)
            path = os.path.join(dest, str(len(os.listdir(dest))))
            for f in items:
                if not root or f.filename.startswith(root + "/"):
                    to = os.path.join(path, *f.filename[len(root) + 1 if root else 0:].split("/"))
                    os.makedirs(os.path.dirname(to), exist_ok=True)
                    with open(to, "wb") as fh:
                        fh.write(z.read(f))
            out[m["header"]["uuid"].lower()] = {"kind": kind, "path": path, "manifest": m}
    return out


def download(file):
    url = file.get("downloadUrl") or ""
    if urllib.parse.urlparse(url).scheme != "https" or file.get("fileLength", 0) > 300 << 20:
        return None
    req = urllib.request.Request(urllib.parse.quote(url, safe=":/%?=&"), headers={"User-Agent": "KellexServerManager"})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = r.read()
    sha = next((h["value"] for h in file.get("hashes", []) if h["algo"] == 1), None)
    if not sha or hashlib.sha1(data).hexdigest() != sha.lower():
        raise ValueError("the download does not match its published hash")
    return data


def find_newer(profile, uuid, have, dest):
    """({uuid: new pack} for this add-on and its other half, file name), or (None, why not)."""
    pack, blocked = have[uuid], False
    for mod in candidates(profile, uuid, pack):
        files = sorted(curseforge(f"mods/{mod}/files", pageSize=50), key=lambda f: f.get("fileDate", ""), reverse=True)
        # Some makers mark everything "beta" (2). Take one only from a maker with no full release (1).
        files = [f for f in files if f.get("releaseType") == 1] or [f for f in files if f.get("releaseType") == 2]
        for f in files[:3]:
            data = download(f)
            if data is None:
                blocked = True
                continue
            os.makedirs(dest, exist_ok=True)
            got = unpack(data, dest)
            if uuid not in got:
                continue        # another add-on, or another edition of this one
            if got[uuid]["manifest"] == pack["manifest"]:
                return None, "the maker has no newer version"
            # Halves that are not installed are left out; every installed half must match its kind.
            return {u: p for u, p in got.items() if u in have and have[u]["kind"] == p["kind"]}, f["fileName"]
    return None, "its maker allows downloads only by hand" if blocked else "not found on CurseForge"


# ---- changing a server -----------------------------------------------------

def _set_versions(world, new):
    """The world names each add-on by id and version, so it must name the new version."""
    for kind in KINDS:
        path = os.path.join(world, f"world_{kind}_packs.json")
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8-sig") as f:
            entries = json.load(f)
        for e in entries:
            p = new.get(e["pack_id"].lower())
            if p:
                e["version"] = p["manifest"]["header"]["version"]
        with open(path + ".new", "w", encoding="utf-8", newline="\n") as f:
            json.dump(entries, f, indent=2)
        os.replace(path + ".new", path)


def install(server, new, keep):
    """Swap add-on folders. What was there moves into keep. All of it, or none of it."""
    have, world, done = packs(server), world_of(server), []
    lists = {}
    for n in (f"world_{k}_packs.json" for k in KINDS):
        if os.path.exists(os.path.join(world, n)):
            with open(os.path.join(world, n), "rb") as f:
                lists[n] = f.read()
    try:
        for uuid, p in new.items():
            live = os.path.join(server, p["kind"] + "_packs", have[uuid]["folder"])
            staged, old = live + ".new", os.path.join(keep, p["kind"] + "_packs", have[uuid]["folder"])
            shutil.rmtree(staged, ignore_errors=True)
            shutil.copytree(p["path"], staged)
            os.makedirs(os.path.dirname(old), exist_ok=True)
            os.rename(live, old)
            done.append((live, old))
            os.rename(staged, live)
        _set_versions(world, new)
    except BaseException:
        for live, old in reversed(done):
            shutil.rmtree(live, ignore_errors=True)
            os.rename(old, live)
        for uuid, p in new.items():
            shutil.rmtree(os.path.join(server, p["kind"] + "_packs", have[uuid]["folder"]) + ".new", ignore_errors=True)
        for n, data in lists.items():
            with open(os.path.join(world, n), "wb") as f:
                f.write(data)
        raise


def apply(profile, new, today=None):
    """Put tested add-ons on the real server. Returns the folder that undoes it."""
    server = os.path.join(profile, "server")
    world = world_of(server)
    try:    # Windows refuses this while the server runs, and refuses to start it while we hold it
        lock = open(os.path.join(server, EXE), "r+b")
    except OSError:
        raise CannotRun("the server is running")
    with lock:
        size = sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(world) for f in fs)
        if shutil.disk_usage(profile).free < size * 2 + (5 << 30):
            raise CannotRun("the disk is too full to keep a copy of the world first")
        keep = os.path.join(profile, f"addons.replaced-{today or datetime.datetime.now():%Y-%m-%d_%H-%M-%S}")
        os.makedirs(keep)
        try:
            shutil.copytree(world, os.path.join(keep, "worlds", os.path.basename(world)))
            with open(os.path.join(keep, "HOW TO UNDO.txt"), "w", encoding="utf-8") as f:
                f.write("The weekly check replaced add-ons that did not work.\nTo undo it: stop the server. For each "
                        "folder inside behavior_packs,\nresource_packs and worlds here, delete the one with the same name "
                        "in the server folder,\nthen copy this one there. Do not merge them: that can damage the world.\n"
                        "This also takes the world back to this moment.\n")
            install(server, new, keep)
        except BaseException:
            shutil.rmtree(keep, ignore_errors=True)     # install() has already moved the old add-ons back
            raise
    return keep


# ---- one server ------------------------------------------------------------

def check(profile, work, newest=None, fix=False, say=print):
    """{version, behind, broken: {name: why}, fixed: [..], ready: [..], kept, error}"""
    from weekly import ver
    server, have = os.path.join(profile, "server"), packs(os.path.join(profile, "server"))
    out = {"broken": {}, "fixed": [], "ready": []}

    copy, swaps = os.path.join(work, "copy"), []
    shutil.rmtree(copy, ignore_errors=True)
    light_copy(server, copy)

    def swap(new):
        """Install in the copy. Returns the folder holding what was there."""
        swaps.append(os.path.join(work, f"old-{len(swaps)}"))
        install(copy, new, swaps[-1])
        return swaps[-1]

    def start():
        lines = boot(copy)
        return version_of(lines), broken(lines, copy)
    out["version"], before = start()
    bad = {u: why for u, why in before.items() if not u.startswith("running:")}
    name = {u: label(have[u]) for u in bad}
    out["broken"] = {name[u]: why for u, why in bad.items()}
    say(f"Bedrock {out['version']}, broken: {out['broken']}")
    out["behind"] = bool(newest and out["version"] and ver(out["version"]) < ver(newest))
    if out["behind"] or not bad:
        return out          # on an old server, add-ons for the new one would only break more
    if not api_key():
        out["note"] = "no CurseForge key is saved in the manager, so newer add-ons could not be looked up"
        return out

    new, files = {}, {}
    for u, why in bad.items():
        if "setting is off" in why:
            continue
        try:
            got, info = find_newer(profile, u, have, os.path.join(work, "new", u))
        except (OSError, ValueError, KeyError, zipfile.BadZipFile) as e:
            got, info = None, f"could not get a newer version ({str(e)[:100]})"
        if got:
            new[u], files[u] = got, info
        else:
            out["broken"][name[u]] += "; " + info
        say(f"{name[u]}: {info}")
    old = swap({k: p for g in new.values() for k, p in g.items()}) if new else None
    while new:
        _, after = start()
        worse = [u for u in after if u not in before and u.removeprefix("running:") not in new]
        still = [u for u in new if u in after or "running:" + u in after]
        if worse:
            for u in new:
                out["broken"][name[u]] += f"; {files[u]} was tested and broke something else"
            return out
        if not still:
            break
        for u in still:     # put these back and test again: what goes live is exactly what passed
            out["broken"][name[u]] += f"; the newest file ({files[u]}) does not start either"
            swap({k: {**have[k], "path": os.path.join(old, have[k]["kind"] + "_packs", have[k]["folder"])} for k in new.pop(u)})
    if not new:
        return out
    done = [f"{name[u]} ({files[u]})" for u in new]
    out["ready"] = done
    if fix:
        try:
            out["kept"] = os.path.basename(apply(profile, {k: p for g in new.values() for k, p in g.items()}))
            out["fixed"], out["ready"] = done, []
            for u in new:
                del out["broken"][name[u]]
        except (CannotRun, OSError) as e:
            out["note"] = f"the tested fix was not applied: {str(e)[:200]}"
    return out


def main(argv=None):
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--profile", required=True)
    a.add_argument("--work", required=True, help="a folder for the copy; delete it afterwards")
    a.add_argument("--fix", action="store_true", help="put what passed on the real server")
    o = a.parse_args(argv)
    try:
        print(json.dumps(check(o.profile, o.work, fix=o.fix), indent=2))
    except (CannotRun, OSError, ValueError) as e:
        print(f"COULD NOT RUN: {e}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
