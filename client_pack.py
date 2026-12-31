"""Build a Prism pack that matches the server exactly, and say how a client differs.

    python client_pack.py --mods <server mods folder> --mc 26.1.2 --loader 0.20.1 --out Kellex.mrpack
    python client_pack.py --profile <profile folder> --compare <Prism instance folder>

    python client_pack.py --profile <profile folder> --publish <folder pack_host.py serves>
    python client_pack.py --profile <profile folder> --prism-zip Kellex.zip --url http://<this pc>:8766/pack.toml

--out is a one-off pack. --publish and --prism-zip are the self-updating kind:
import the zip once per computer, and Prism then follows what is published.
Importing always makes a NEW instance; nothing here writes to an existing one.

This looks every jar up by its own hash, so clients get the exact files the
server runs, with the loader version pinned.
"""

import argparse
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import urllib.request
import zipfile
from urllib.parse import quote

API = "https://api.modrinth.com/v2/"
# Bedrock bridge. Both declare environment "*", so the jar cannot tell us.
SERVER_ONLY_IDS = {"geyser-fabric", "floodgate"}
# Always present: the game, Java, and what Fabric Loader itself bundles.
BUILT_IN = {"minecraft", "java", "fabricloader", "mixinextras"}


def modrinth(path, body=None):
    req = urllib.request.Request(
        API + path, json.dumps(body).encode() if body is not None else None,
        {"Content-Type": "application/json", "User-Agent": "KellexServerManager"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.load(r)


def _offers(meta):
    return [(i, str(meta.get("version", "?"))) for i in [meta["id"], *(meta.get("provides") or [])]]


def _nested_ids(z, meta):
    """[(id, version)] of the mods bundled inside a jar (Fabric's jar-in-jar), at any depth."""
    ids = []
    for j in meta.get("jars") or []:
        with zipfile.ZipFile(io.BytesIO(z.read(j["file"]))) as inner:
            m = json.loads(inner.read("fabric.mod.json"), strict=False)
            ids += _offers(m) + _nested_ids(inner, m)
    return ids


def scan(mods_dir, skip_bad=False):
    """Every jar in a mods folder: {mod_id: details}. A bad jar raises, naming itself,
    or is left out with `skip_bad`."""
    out = {}
    for fn in sorted(os.listdir(mods_dir)):
        path = os.path.join(mods_dir, fn)
        if not (fn.lower().endswith(".jar") and os.path.isfile(path)):
            continue
        with open(path, "rb") as f:
            data = f.read()
        try:
            with zipfile.ZipFile(path) as z:
                meta = json.loads(z.read("fabric.mod.json"), strict=False)
            mod_id = meta["id"]
            with zipfile.ZipFile(path) as z:
                offers = _offers(meta) + _nested_ids(z, meta)
        except (KeyError, ValueError, zipfile.BadZipFile) as e:
            if skip_bad:
                continue
            raise ValueError(f"{fn} is not a readable Fabric mod: {e}") from e
        out[mod_id] = {
            "id": mod_id, "name": meta.get("name") or mod_id,
            "version": str(meta.get("version", "?")), "file": fn, "path": path,
            "env": meta.get("environment") or "*", "size": len(data),
            "depends": dict(meta.get("depends") or {}), "breaks": dict(meta.get("breaks") or {}),
            "provides": [i for i, _ in offers], "offers": offers,
            "sha1": hashlib.sha1(data).hexdigest(),
            "sha512": hashlib.sha512(data).hexdigest(),
        }
    return out


def server_only(mods, known, projects):
    """Mod ids a client can leave out. Anything a kept mod depends on is kept,
    whatever its Modrinth page says: a missing dependency stops the game starting."""
    side = {p["id"] for p in projects if p.get("client_side") == "unsupported"}
    skip = {k for k, m in mods.items()
            if k in SERVER_ONLY_IDS or m["env"] == "server"
            or known.get(m["sha1"], {}).get("project_id") in side}
    provider = {name: k for k, m in mods.items() for name in m["provides"]}
    todo = [k for k in mods if k not in skip]
    while todo:
        for dep in mods[todo.pop()]["depends"]:
            k = provider.get(dep)
            if k in skip:
                skip.discard(k)
                todo.append(k)
    return skip


def _parse(version):
    """Sortable form of a version, or None if it is not one Fabric can order."""
    m = re.fullmatch(r"v?(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]*))?(?:\+.*)?", version.strip())
    if not m:
        return None
    core = [int(x) for x in m[1].split(".")]
    while core and core[-1] == 0:
        core.pop()
    pre = None if m[2] is None else [x for x in m[2].split(".") if x]
    # a pre-release sorts below its release; within one, numbers sort below words
    return core, pre is None, [(0, int(x), "") if x.isdigit() else (1, 0, x) for x in pre or []]


def allows(rule, version):
    """Does a fabric.mod.json version rule accept this version? A rule or version
    this cannot read counts as accepted: only claim a conflict that is certain."""
    if isinstance(rule, list):
        return any(allows(x, version) for x in rule)
    have = _parse(version)
    for term in str(rule).split():
        op, want = re.fullmatch(r"(>=|<=|>|<|=|~|\^)?(.*)", term).groups()
        if want in ("", "*") or have is None:
            continue
        if re.search(r"\.[xX*]", want):
            fixed = [int(x) for x in re.split(r"\.[xX*]", want)[0].split(".") if x.isdigit()]
            if (have[0] + [0] * len(fixed))[:len(fixed)] != fixed:
                return False
            continue
        w = _parse(want)
        if w is None:
            continue
        keep = {"~": 2, "^": 1}.get(op, 0)
        same = (have[0] + [0, 0])[:keep] == (w[0] + [0, 0])[:keep]
        if not {">=": have >= w, "<=": have <= w, ">": have > w, "<": have < w,
                "~": same and have >= w, "^": same and have >= w}.get(op, have == w):
            return False
    return True


def unmet(mods, skip, mc, loader):
    """{mod name: [reasons the game would refuse to start]}: a requirement that is
    absent or the wrong version, or a mod it says it cannot run with. The server
    never notices these for client-only mods, because it does not load them."""
    have = {x: [] for x in BUILT_IN}
    have["minecraft"], have["fabricloader"] = [mc], [loader]
    for k, m in mods.items():
        if k not in skip:
            for i, v in m["offers"]:
                have.setdefault(i, []).append(v)

    def show(rule):
        return " or ".join(rule) if isinstance(rule, list) else str(rule)
    out = {}
    for k, m in mods.items():
        if k in skip:
            continue
        why = []
        for dep, rule in m["depends"].items():
            if dep not in have:
                why.append(dep)
            elif have[dep] and not any(allows(rule, v) for v in have[dep]):
                why.append(f"{dep} {show(rule)} (the server folder has {have[dep][0]})")
        why += [f"{dep} not to be {show(rule)} (the server folder has {have[dep][0]})"
                for dep, rule in m["breaks"].items()
                if have.get(dep) and all(_parse(v) or rule == "*" for v in have[dep])
                and all(allows(rule, v) for v in have[dep])]
        if why:
            out[m["name"]] = why
    return out


def unusable(mods, skip, mc, loader):
    """{client-only mod left out: why}. Judged as if it alone were put back."""
    out = {}
    for k in skip:
        if mods[k]["env"] == "client":
            why = unmet(mods, skip - {k}, mc, loader).get(mods[k]["name"])
            if why:
                out[mods[k]["name"]] = why
    return out


def resolve(mods, mc, loader, lookup=modrinth):
    """Ask Modrinth about every jar: ({sha1: version}, ids a client can skip)."""
    known = lookup("version_files", {"hashes": [m["sha1"] for m in mods.values()],
                                     "algorithm": "sha1"})
    ids = sorted({v["project_id"] for v in known.values()})
    projects = lookup("projects?ids=" + quote(json.dumps(ids))) if ids else []
    skip = server_only(mods, known, projects)
    # A client-only add-on whose requirements are not met would stop the game
    # starting, and the server never notices because it does not load it.
    while True:
        bad = unmet(mods, skip, mc, loader)
        broken = {k for k, m in mods.items()
                  if m["env"] == "client" and k not in skip and m["name"] in bad}
        if not broken:
            return known, skip
        skip |= broken


def build(mods, mc, loader, out_path, name="Kellex", version=None, lookup=modrinth):
    """Write the .mrpack. Returns {linked, embedded, skipped} lists of mod names."""
    known, skip = resolve(mods, mc, loader, lookup)
    files, embedded, skipped = [], [], []
    for m in sorted(mods.values(), key=lambda x: x["id"]):
        v = known.get(m["sha1"])
        if m["id"] in skip:
            skipped.append(m)
            continue
        src = next((f for f in v["files"] if f["hashes"]["sha1"] == m["sha1"]), None) if v else None
        if not src:
            embedded.append(m)      # not on Modrinth: ship the jar inside the pack
            continue
        files.append({"path": "mods/" + m["file"], "downloads": [src["url"]],
                      "hashes": {"sha1": m["sha1"], "sha512": m["sha512"]},
                      "env": {"client": "required", "server": "required"},
                      "fileSize": m["size"]})
    index = {"formatVersion": 1, "game": "minecraft", "name": name,
             "versionId": version or f"{mc}-{fingerprint(mods)}",
             "summary": "Matches the Kellex server exactly.", "files": files,
             "dependencies": {"minecraft": mc, "fabric-loader": loader}}
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("modrinth.index.json", json.dumps(index, indent=2))
        for m in embedded:
            z.write(m["path"], "overrides/mods/" + m["file"])
    return {"linked": [f["path"][5:] for f in files],
            "embedded": [m["file"] for m in embedded],
            "skipped": [m["name"] for m in skipped],
            "unusable": unusable(mods, skip, mc, loader),
            "unmet": unmet(mods, skip, mc, loader), "version": index["versionId"]}


def _toml(value):
    return json.dumps(str(value), ensure_ascii=False)   # a JSON string is a valid TOML string


def publish(mods, mc, loader, folder, name="Kellex", lookup=modrinth):
    """Write the folder clients update from (packwiz format). Returns its version.

    pack.toml is replaced last, and it carries the index's hash: a client that
    reads mid-publish sees a mismatch and stops, rather than a mixture."""
    known, skip = resolve(mods, mc, loader, lookup)
    problems = unmet(mods, skip, mc, loader)
    if problems:
        raise ValueError("not published, the game would not start: " + "; ".join(
            f"{k} needs {', '.join(v)}" for k, v in problems.items()))
    os.makedirs(os.path.join(folder, "mods"), exist_ok=True)
    entries, wanted = [], set()
    for mod_id in sorted(set(mods) - skip):
        m = mods[mod_id]
        v = known.get(m["sha1"])
        src = next((f for f in v["files"] if f["hashes"]["sha1"] == m["sha1"]), None) if v else None
        if src:
            rel = f"mods/{mod_id}.pw.toml"
            data = (f"name = {_toml(m['name'])}\nfilename = {_toml(m['file'])}\nside = \"both\"\n\n"
                    f"[download]\nurl = {_toml(src['url'])}\nhash-format = \"sha512\"\n"
                    f"hash = \"{m['sha512']}\"\n").encode()
        else:
            rel = "mods/" + m["file"]
            with open(m["path"], "rb") as f:
                data = f.read()
        _replace(os.path.join(folder, rel), data)
        wanted.add(os.path.basename(rel))
        entries.append(f"[[files]]\nfile = {_toml(rel)}\nhash = \"{hashlib.sha256(data).hexdigest()}\"\n"
                       + ("metafile = true\n" if src else ""))
    index = ("hash-format = \"sha256\"\n\n" + "\n".join(entries)).encode()
    version = f"{mc}-{fingerprint(mods)}"
    _replace(os.path.join(folder, "index.toml"), index)
    _replace(os.path.join(folder, "pack.toml"), (
        f"name = {_toml(name)}\nversion = {_toml(version)}\npack-format = \"packwiz:1.1.0\"\n\n"
        f"[index]\nfile = \"index.toml\"\nhash-format = \"sha256\"\n"
        f"hash = \"{hashlib.sha256(index).hexdigest()}\"\n\n"
        f"[versions]\nfabric = {_toml(loader)}\nminecraft = {_toml(mc)}\n").encode())
    for old in os.listdir(os.path.join(folder, "mods")):
        if old not in wanted and old.endswith((".pw.toml", ".jar")):
            os.remove(os.path.join(folder, "mods", old))
    return version


def _replace(path, data):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


# packwiz-installer, MIT, https://github.com/packwiz/packwiz-installer
UPDATER_URL = ("https://github.com/packwiz/packwiz-installer/releases/download/"
               "v0.5.14/packwiz-installer.jar")
UPDATER_SHA256 = "c9f646908d340d84773948a9a7d98bc1dae250d35e1016dc6e2b8459760b5598"

# Prism runs this twice. "load" (Prism 12+) is before it reads the Minecraft
# version, so a version change takes effect at once, but a brand new instance may
# have no Java yet. "launch" is after that in Prism 12, and before it in 11.
#
# The updater treats an unreachable list as an error, which makes Prism refuse
# to launch, so look first: no list, no update, play anyway. A FAILED update
# does stop the launch, and stays stopped until one finishes: it may have changed
# the Minecraft version but not yet the mods.
#
# INST_JAVA is wrong on a computer's first launch: Prism 12 fills it in before it
# picks or downloads Java, and does not refresh it. So also look where Prism saves
# its choice (instance.cfg), where it downloads Java, and on PATH.
#
# -g: no windows. With them it asks before a Minecraft change, and "Continue
# anyways" starts the old Minecraft with the new mods.
#
# FORGET_PINS: Prism remembers the graphics library (LWJGL) it picked for the old
# Minecraft and keeps it, and the new one then does not start. Dropping what Prism
# itself added makes it pick again. "cachedVersion" is what Prism last loaded;
# the updater deletes it when it changes the version.
FORGET_PINS = (
    "$ErrorActionPreference='Stop'; $f=(Resolve-Path '..\\mmc-pack.json').Path; "
    "$p=[IO.File]::ReadAllText($f) | ConvertFrom-Json; "
    "$m=$p.components | Where-Object {$_.uid -eq 'net.minecraft'}; "
    "$keep=@($p.components | Where-Object {-not $_.dependencyOnly}); "
    "if ($m.cachedVersion -ne $m.version -and $keep.Count -lt @($p.components).Count) { "
    "$p.components=$keep; "
    "[IO.File]::WriteAllText($f, ($p | ConvertTo-Json -Depth 20)) }")
UPDATE_CMD = r"""@echo off
setlocal
set "URL=%s"
set "MARK=kellex-prism12.tmp"
if "%%1"=="load" echo.>"%%MARK%%"
"%%SystemRoot%%\System32\curl.exe" -sf -m 5 -o NUL "%%URL%%"
if errorlevel 1 (
  if exist kellex-unfinished.txt (
    echo Kellex: the last update did not finish and the update list is not reachable.
    goto fail
  )
  echo Kellex: the update list is not reachable, starting with the mods already here.
  goto ok
)
set "JAVA="
call :try "%%INST_JAVA%%"
if exist ..\instance.cfg for /f "usebackq tokens=1,* delims==" %%%%A in ("..\instance.cfg") do if /i "%%%%A"=="JavaPath" call :try "%%%%~B"
for /d %%%%D in ("..\..\..\java\*") do call :try "%%%%~fD\bin\javaw.exe"
call :try javaw.exe
if not defined JAVA (
  if "%%1"=="load" exit /b 0
  if not exist "%%MARK%%" (
    rem Prism 11 picks Java after this step, so failing here would fail forever.
    echo Kellex: no Java chosen yet, so nothing was updated. Close the game and press Play again.
    goto ok
  )
  echo Kellex: Prism has no working Java yet. Press Play again.
  echo Kellex: if this repeats, open Settings, Java in Prism and tick Auto-detect Java version and Auto-download Mojang Java.
  goto fail
)
copy /y ..\mmc-pack.json kellex-before.tmp >NUL
echo An update started and has not finished.>kellex-unfinished.txt
"%%JAVA%%" -cp packwiz-installer.jar link.infra.packwiz.installer.Main -g "%%URL%%"
if errorlevel 1 (
  echo Kellex: the update did not finish. Press Play to try again.
  goto fail
)
"%%SystemRoot%%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -Command "%s"
if errorlevel 1 (
  echo Kellex: could not finish changing the Minecraft version. Press Play to try again.
  goto fail
)
del /q kellex-unfinished.txt
if "%%1"=="load" goto ok
if not exist "%%MARK%%" goto ok
fc /b ..\mmc-pack.json kellex-before.tmp >NUL
if not errorlevel 1 goto ok
echo Kellex: Minecraft was updated. Press Play again to start the new version.
goto fail
:ok
del /q kellex-before.tmp 2>NUL
if not "%%1"=="load" del /q "%%MARK%%" 2>NUL
exit /b 0
:fail
del /q kellex-before.tmp "%%MARK%%" 2>NUL
exit /b 1
:try
if defined JAVA exit /b 0
"%%~1" -version >NUL 2>&1 && set "JAVA=%%~1"
exit /b 0
"""


def prism_zip(mc, loader, url, out_path, name="Kellex", updater_jar=None):
    """An instance to import once per computer. It holds no mods: they arrive on
    first launch, so the updater knows it owns them and can later remove them."""
    if updater_jar:
        with open(updater_jar, "rb") as f:
            jar = f.read()
    else:
        with urllib.request.urlopen(UPDATER_URL, timeout=60) as r:
            jar = r.read()
    if hashlib.sha256(jar).hexdigest() != UPDATER_SHA256:
        raise ValueError("packwiz-installer.jar is not the tested version")
    pack = {"formatVersion": 1, "components": [
        {"uid": "net.minecraft", "version": mc, "important": True},
        {"uid": "net.fabricmc.fabric-loader", "version": loader}]}
    cfg = ("[General]\nConfigVersion=1.2\nInstanceType=OneSix\niconKey=default\n"
           f"name={name}\nOverrideCommands=true\nPreLaunchCommand=cmd /c kellex-update.cmd launch\n"
           "PreLoadCommand=cmd /c kellex-update.cmd load\n")
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("instance.cfg", cfg)
        z.writestr("mmc-pack.json", json.dumps(pack, indent=4))
        z.writestr("minecraft/kellex-update.cmd", (UPDATE_CMD % (url, FORGET_PINS)).replace("\n", "\r\n"))
        z.writestr("minecraft/packwiz-installer.jar", jar)


def add_extras(server, folder):
    """Mods for clients that the server must not have. Some map mods, put on the
    server, make it refuse every player without them, Bedrock included. Treated as
    client-only: one that does not fit is left out rather than stopping the list."""
    extras = scan(folder)
    both = sorted(set(extras) & set(server))
    if both:
        raise ValueError(f"already in the server folder, remove from {folder}: {', '.join(both)}")
    return {**server, **{k: {**m, "env": "client"} for k, m in extras.items()}}


def fingerprint(mods):
    """Short id that changes whenever any server jar changes."""
    return hashlib.sha256("".join(sorted(m["sha1"] for m in mods.values())).encode()).hexdigest()[:8]


def compare(server, client, skip=()):
    """What a client must change. Client-only extras are listed, not condemned."""
    need = {k: m for k, m in server.items() if k not in skip}
    return {
        "missing": [m["name"] + " " + m["version"] for k, m in need.items() if k not in client],
        "different": [f'{m["name"]}: has {client[k]["version"]}, server has {m["version"]}'
                      for k, m in need.items() if k in client and client[k]["sha1"] != m["sha1"]],
        "extra": [m["name"] for k, m in client.items() if k not in server],
    }


def instance_info(folder):
    """(mods folder, Minecraft version, Fabric Loader version) of a Prism instance."""
    with open(os.path.join(folder, "mmc-pack.json"), encoding="utf-8") as f:
        comp = {c["uid"]: c.get("version") for c in json.load(f)["components"]}
    for sub in ("minecraft", ".minecraft"):
        mods = os.path.join(folder, sub, "mods")
        if os.path.isdir(mods):
            return mods, comp.get("net.minecraft"), comp.get("net.fabricmc.fabric-loader")
    raise FileNotFoundError("no mods folder in " + folder)


def main(argv=None):
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--profile", help="server profile folder (supplies mods, versions)")
    a.add_argument("--mods")
    a.add_argument("--mc")
    a.add_argument("--loader")
    a.add_argument("--name", default="Kellex")
    a.add_argument("--out", help="write a .mrpack here")
    a.add_argument("--compare", metavar="INSTANCE", help="Prism instance folder to check")
    a.add_argument("--publish", metavar="FOLDER", help="write the list self-updating clients follow")
    a.add_argument("--extra", metavar="FOLDER", help="mods for clients only, never the server "
                   "(default: extra-mods beside the --publish folder, if there is one)")
    a.add_argument("--prism-zip", metavar="ZIP", help="write the one-time setup file for a computer")
    a.add_argument("--url", help="where clients will find pack.toml (with --prism-zip)")
    a.add_argument("--updater-jar", help="use this packwiz-installer.jar instead of downloading it")
    o = a.parse_args(argv)
    if o.profile:
        with open(os.path.join(o.profile, "profile.json"), encoding="utf-8") as f:
            rt = json.load(f)["runtime"]
        o.mods = o.mods or os.path.join(o.profile, "server", "mods")
        o.mc, o.loader = o.mc or rt["mc_version"], o.loader or rt["fabric_loader_version"]
    if not (o.mods and o.mc and o.loader and (o.out or o.compare or o.publish or o.prism_zip)):
        a.error("need --profile (or --mods, --mc and --loader), plus something to do")
    if o.prism_zip and not o.url:
        a.error("--prism-zip needs --url")
    server = scan(o.mods)
    if o.publish and not o.extra:
        beside = os.path.join(os.path.dirname(os.path.abspath(o.publish)), "extra-mods")
        o.extra = beside if os.path.isdir(beside) else None
    if o.extra:
        before = set(server)
        server = add_extras(server, o.extra)
        print("Extra, for clients only: " + (", ".join(server[k]["name"] for k in server if k not in before) or "none"))
    same = True
    if o.compare:
        mods, mc, loader = instance_info(o.compare)
        r = compare(server, scan(mods), resolve(server, o.mc, o.loader)[1])
        print(f"Minecraft: client {mc}, server {o.mc}\nFabric Loader: client {loader}, server {o.loader}")
        for key, title in (("missing", "Missing on the client"), ("different", "Different version"),
                           ("extra", "Only on the client (may be fine)")):
            print(f"\n{title} ({len(r[key])})")
            for line in sorted(r[key], key=str.lower):
                print("  " + line)
        same = (mc, loader) == (o.mc, o.loader) and not (r["missing"] or r["different"])
        print("\nMATCHES THE SERVER" if same else "\nDOES NOT MATCH THE SERVER")
    if o.out:
        r = build(server, o.mc, o.loader, o.out, o.name)
        print(f"Wrote {o.out} ({r['version']}): {len(r['linked'])} mods to download, "
              f"{len(r['embedded'])} included {r['embedded']}, "
              f"{len(r['skipped'])} server-only left out {r['skipped']}")
        for mod, deps in r["unusable"].items():
            print(f"NOTE left out {mod}: it needs {', '.join(deps)}")
        for mod, deps in r["unmet"].items():
            print(f"PROBLEM {mod} needs {', '.join(deps)}. "
                  "The game will not start until that is fixed or the mod is removed.")
        same = same and not r["unmet"]
    if o.publish:
        print(f"Published {publish(server, o.mc, o.loader, o.publish, o.name)} to {o.publish}")
        skip = resolve(server, o.mc, o.loader)[1]
        for mod, deps in unusable(server, skip, o.mc, o.loader).items():
            print(f"NOTE left out {mod}: it needs {', '.join(deps)}")
    if o.prism_zip:
        prism_zip(o.mc, o.loader, o.url, o.prism_zip, o.name, o.updater_jar)
        print(f"Wrote {o.prism_zip}, following {o.url}")
    return 0 if same else 1


if __name__ == "__main__":
    sys.exit(main())
