"""Nightly updates for Java servers: the server itself, its mods or plugins, and Geyser.

A new Minecraft version waits until everything on the server has a version for it. After an
update the server has to start with all it had before, or the backup made just before returns.
"""

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import urllib.request

import core_v10
import mods_modrinth
import rotation
import server_types
from server_types import LOADERS, _key

MODRINTH = "https://api.modrinth.com/v2/version_files"
GEYSER = "https://download.geysermc.org/v2/projects/{}/versions/latest/builds/latest"
READY = r"Done \(.*\)! For help"     # Geyser says "Done" too, but goes on differently
GEYSER_READY = "Run /geyser help"
START_TIMEOUT = 900                  # a new Minecraft version first converts the world
GEYSER_TIMEOUT = 60
NOT_LOADED = r"(?:Could not load|Error occurred while enabling) (?:plugin )?'?(?:plugins[/\\])?([\w .+-]+)"


class RolledBack(Exception):
    """The update was undone. Trying the same one again is of no use."""


def _hash(path, kind):
    with open(path, "rb") as f:
        return hashlib.new(kind, f.read()).hexdigest()


def _modrinth(path, body):
    q = urllib.request.Request(MODRINTH + path, json.dumps(body).encode(),
                               {"User-Agent": "KellexServerManager/1.0", "Content-Type": "application/json"})
    with urllib.request.urlopen(q, timeout=60) as r:
        return json.load(r)


def _geyser_build(project, platform):
    """(address, sha256) of the newest build."""
    base = GEYSER.format(project)
    return f"{base}/downloads/{platform}", json.loads(server_types._get(base))["downloads"][platform]["sha256"]


class _Mods:
    """The mods or plugins in a server's folder, and what Modrinth has for them."""

    def __init__(self, profile):
        self.loader = server_types.loader_of(profile)
        self.folder = mods_modrinth._profile_mods_dir(profile)
        jars = sorted(f for f in os.listdir(self.folder) if f.endswith(".jar")) if os.path.isdir(self.folder) else []
        self.platform = core_v10.GEYSER_BUILDS.get(self.loader, ("",))[0]
        # These come from GeyserMC itself.
        self.geyser = {f: p for f in jars for p in ("geyser", "floodgate")
                       if re.match(rf"{p}-{self.platform or '-'}\b", f, re.I) and (p, self.platform) not in
                       (("floodgate", "fabric"), ("floodgate", "neoforge"))}
        self.hashes = {f: _hash(os.path.join(self.folder, f), "sha512") for f in jars if f not in self.geyser}
        self.known = _modrinth("", {"hashes": list(self.hashes.values()), "algorithm": "sha512"}) if self.hashes else {}

    def newer(self, mc):
        """{jar: Modrinth version} of those with a newer version for this Minecraft. A stable one never becomes a beta."""
        found = {}
        for types in (["release"], ["release", "beta", "alpha"]):
            ask = {f: h for f, h in self.hashes.items()
                   if h in self.known and (self.known[h]["version_type"] == "release") == (types == ["release"])}
            if not ask:
                continue
            got = _modrinth("/update", {"hashes": list(ask.values()), "algorithm": "sha512", "game_versions": [mc],
                                        "loaders": server_types.modrinth_loaders(self.loader), "version_types": types})
            for f, h in ask.items():
                v = got.get(h)
                if (v and v["version_type"] in types and mc in v["game_versions"] and v["files"]
                        and v["date_published"] > self.known[h]["date_published"]):
                    found[f] = v
        return found

    def without(self, mc, newer):
        """The jars nobody says work on this Minecraft."""
        lost = [f for f, h in self.hashes.items()
                if f not in newer and mc not in self.known.get(h, {}).get("game_versions", [])]
        # On Paper these two let Geyser join a newer Minecraft than it was made for.
        if self.platform == "spigot" and "geyser" in self.geyser.values() and not any("viabackwards" in f.lower() for f in self.hashes):
            lost.append("ViaBackwards")
        return lost


def _plan_for(mods, mc, build):
    """{mc, build, files: [{old, new, url, kind, hash}]}"""
    files = []
    for old, v in mods.newer(mc).items():
        f = next((x for x in v["files"] if x.get("primary")), v["files"][0])
        files.append({"old": old, "new": os.path.basename(f["filename"]), "url": f["url"], "kind": "sha512", "hash": f["hashes"]["sha512"]})
    if mods.geyser and not server_types.geyser_problem(mods.loader, mc, installed=True):
        for old, project in mods.geyser.items():
            url, sha = _geyser_build(project, mods.platform)
            if sha != _hash(os.path.join(mods.folder, old), "sha256"):
                files.append({"old": old, "new": old, "url": url, "kind": "sha256", "hash": sha})
    return {"mc": mc, "build": build, "files": files}


def _mark(todo):
    return hashlib.sha256(json.dumps([todo["mc"], todo["build"], sorted(f["hash"] for f in todo["files"])]).encode()).hexdigest()


def plan(profile, failed=()):
    """(what to update or None, why the newest Minecraft has to wait or "")."""
    loader, runtime = server_types.loader_of(profile), profile.get("runtime") or {}
    mc = mods_modrinth._detect_versions_from_log(profile)["mc_version"] or runtime.get("mc_version")
    if not mc:
        raise RuntimeError("The manager does not know which Minecraft version this server has")
    mods, waits = _Mods(profile), ""
    for target in [v for v in server_types.list_versions(loader) if _key(v) > _key(mc)]:
        why, todo = "", None
        build, stable = server_types.newest_build(loader, target)
        if not stable:
            why = f"a stable {LOADERS[loader]}"
        elif problem := server_types.java_problem(runtime.get("java_path") or "java", target):
            why = f"a newer Java ({problem})"
        elif "geyser" in mods.geyser.values() and server_types.geyser_problem(loader, target):
            why = "Geyser"
        else:
            todo = _plan_for(mods, target, build)
            why = ", ".join(mods.without(target, {f["old"] for f in todo["files"]}))
            if not why and _mark(todo) in failed:
                why = "newer files, because it did not start with these"
        if not why:
            return {**todo, "from": mc}, waits
        waits = waits or f"Minecraft {target} waits for {why}"
    build, _ = server_types.newest_build(loader, mc)
    todo = {**_plan_for(mods, mc, build), "from": mc}
    if _mark(todo) in failed:
        return None, waits or "The newest files did not start, so it waits for newer ones"
    return (todo if todo["files"] or build != runtime.get("server_build") else None), waits


def _describe(profile, todo):
    name = LOADERS[server_types.loader_of(profile)]
    parts = [f"{name} {todo['from']} to {todo['mc']}"] if todo["mc"] != todo["from"] else \
            [f"{name} build {todo['build']}"] if todo["build"] != profile["runtime"].get("server_build") else []
    parts += [f["new"] for f in todo["files"]]
    return ", ".join(parts[:5]) + (f" and {len(parts) - 5} more" if len(parts) > 5 else "")


def _last_start(server_dir):
    """(plugins the server's last start complained about, without their version; did Geyser come up)"""
    try:
        with open(os.path.join(server_dir, "logs", "latest.log"), encoding="utf-8", errors="replace") as f:
            log = f.read()
    except OSError:
        log = ""
    return {re.sub(r"[\d.]+.*", "", m).strip(" -").lower() for m in re.findall(NOT_LOADED, log)}, GEYSER_READY in log


def _start_and_wait(pid, server_dir, before):
    """Start the server. Returns what is wrong, or None once it runs with everything it had."""
    # Without the wish to keep it running, a crash is not answered with restarts.
    r = core_v10.start_v10_server(pid, _internal_keep_intent=True)
    if not r["success"]:
        return r["reason"]
    end = time.monotonic() + START_TIMEOUT
    while not re.search(READY, "\n".join(core_v10.get_v10_console_lines(pid, 5000))):
        if not core_v10.is_v10_server_running(pid):
            return "it stopped while starting"
        if time.monotonic() > end:
            return f"it was not ready after {START_TIMEOUT // 60} minutes"
        time.sleep(1)
    # Without Geyser the server runs on, but nobody on Bedrock can join.
    end = time.monotonic() + GEYSER_TIMEOUT
    while before[1] and not _last_start(server_dir)[1]:
        if time.monotonic() > end:
            return "Geyser no longer starts"
        time.sleep(1)
    broken = _last_start(server_dir)[0] - before[0]
    return f"these no longer load: {', '.join(sorted(broken))}" if broken else None


def update(profile, todo, back_up, keep_running):
    """Do what plan() said. back_up() must return (ok, message). Returns what was done, or raises with a reason."""
    pid, loader = profile["id"], server_types.loader_of(profile)
    server_dir, mods_dir = core_v10._server_dir_for(pid), mods_modrinth._profile_mods_dir(profile)
    # It has to start to prove itself, so there must be room for it.
    if problem := core_v10._no_room(pid, [i for i in rotation.running() if i != pid]):
        raise RuntimeError(problem["reason"])
    with tempfile.TemporaryDirectory(dir=os.path.dirname(server_dir)) as tmp:
        for i, f in enumerate(todo["files"]):
            if not re.fullmatch(r"[^/\\]+\.jar", f["new"]):
                raise RuntimeError(f"{f['new']} is not a mod or plugin")
            server_types._get(f["url"], os.path.join(tmp, str(i)))
            if _hash(os.path.join(tmp, str(i)), f["kind"]) != f["hash"]:
                raise RuntimeError(f"The download of {f['new']} was damaged")
        server_types.updating.add(pid)      # nobody may start it from here on
        try:
            if core_v10.is_v10_server_running(pid):
                raise RuntimeError("Somebody started the server")
            server_types.note_java(pid, todo["from"], profile["runtime"].get("server_build"))     # so that the backup says what it holds
            ok, said = back_up()
            if not ok:
                raise RuntimeError(f"Nothing was changed, because the backup failed: {said}")
            done = core_v10.get_v10_backup_progress()
            before, tried = _last_start(server_dir), False
            try:
                if todo["mc"] != todo["from"] or todo["build"] != profile["runtime"].get("server_build"):
                    build = server_types._install(loader, server_dir, todo["mc"], profile["runtime"].get("java_path") or "java")
                    server_types.note_java(pid, todo["mc"], build or todo["build"])
                for f in todo["files"]:
                    if os.path.exists(os.path.join(mods_dir, f["old"])):
                        os.remove(os.path.join(mods_dir, f["old"]))
                for i, f in enumerate(todo["files"]):
                    if os.path.exists(os.path.join(tmp, str(i))):
                        os.replace(os.path.join(tmp, str(i)), os.path.join(mods_dir, f["new"]))
                mods_modrinth.invalidate_scan_cache(profile)
                server_types.updating.discard(pid)
                tried = True
                problem = _start_and_wait(pid, server_dir, before)
            except Exception as e:
                problem = str(e)
            if problem:
                _undo(pid, os.path.basename(done["backup_path"]), done["messages"], problem, tried)
        finally:
            server_types.updating.discard(pid)
    if keep_running:
        core_v10._v10_set_intent(pid, True)
    else:
        core_v10.stop_v10_server(pid, timeout=60.0)
    return _describe(profile, todo)


def _undo(pid, backup, messages, problem, tried):
    if core_v10._v10_shutting_down.is_set():        # it stopped because the manager does, which proves nothing
        raise RuntimeError("the manager was shut down before the updated server had started")
    if core_v10.is_v10_server_running(pid):
        core_v10.stop_v10_server(pid, timeout=60.0)
    server_types.updating.discard(pid)
    r = core_v10.restore_v10_backup(pid, backup)
    if not r["success"]:
        raise RuntimeError(f"{problem}. Putting {backup} back failed too: {r['reason']}")
    # The folder set aside holds only the failed try. Kept if the backup had to leave anything out.
    if r["replaced_path"] and not any("skipped" in m for m in messages):
        shutil.rmtree(r["replaced_path"], ignore_errors=True)
    # A download that broke off can work tomorrow. A server that did not start will not.
    raise (RolledBack if tried else RuntimeError)(f"{problem}. The server is back as it was")
