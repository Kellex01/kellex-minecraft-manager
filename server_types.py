"""Server types besides Fabric: which versions exist, and how to install them.

Every Java profile keeps type "java-fabric", the only Java type core.py knows.
Which server it really runs is profile["runtime"]["loader"], a key of LOADERS.
"""

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import zipfile

import core

LOADERS = {
    "fabric":   "Fabric",
    "paper":    "Paper",
    "purpur":   "Purpur",
    "neoforge": "NeoForge",
    "forge":    "Forge",
    "quilt":    "Quilt",
    "vanilla":  "Vanilla",
}
# The file that starts the server. Fabric's name varies; start_v10_server finds it.
SERVER_JAR = {k: "server.jar" for k in LOADERS if k != "fabric"} | {"quilt": "quilt-server-launch.jar"}
GEYSER_LOADERS = ("fabric", "neoforge", "paper", "purpur")

MOJANG = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
PAPER = "https://fill.papermc.io/v3/projects/paper"
PURPUR = "https://api.purpurmc.org/v2/purpur"
QUILT = "https://meta.quiltmc.org/v3/versions/game"
QUILT_INSTALLER = "https://maven.quiltmc.org/repository/release/org/quiltmc/quilt-installer/"
FABRIC = "https://meta.fabricmc.net/v2/versions/game"
FABRIC_LOADER = "https://meta.fabricmc.net/v2/versions/loader/"
QUILT_LOADER = "https://meta.quiltmc.org/v3/versions/loader/"
NEOFORGE = "https://maven.neoforged.net/releases/net/neoforged/neoforge/"
FORGE = "https://maven.minecraftforge.net/net/minecraftforge/forge/"
# Forge and NeoForge install as a start script; this jar runs that script's arguments.
STARTER = "https://github.com/neoforged/ServerStarterJar/releases/latest/download/server.jar"


def loader_of(profile):
    """The profile's server type, or "" for Bedrock."""
    if (profile or {}).get("type") == "bedrock":
        return ""
    loader = ((profile or {}).get("runtime") or {}).get("loader")
    return loader if loader in LOADERS else "fabric"


def mods_folder(profile):
    return "plugins" if loader_of(profile) in ("paper", "purpur") else "mods"


def modrinth_loaders(loader):
    """The Modrinth labels whose files this server can load, its own first."""
    return {"paper":  ["paper", "spigot", "bukkit"],
            "purpur": ["purpur", "paper", "spigot", "bukkit"],
            "quilt":  ["quilt", "fabric"]}.get(loader, [loader])


# ── Versions ─────────────────────────────────────────────────────────────────

def _key(version):
    return [int(n) for n in re.findall(r"\d+", version)]


def _get(url, to=None):
    # Paper refuses requests that do not name a client.
    # minecraft.net only answers browsers.
    agent = "Mozilla/5.0" if "minecraft" in urllib.parse.urlsplit(url).netloc else "KellexServerManager/1.0"
    q = urllib.request.Request(url, headers={"User-Agent": agent})
    with urllib.request.urlopen(q, timeout=60) as r:
        if to is None:
            return r.read().decode("utf-8")
        with open(to, "wb") as f:
            shutil.copyfileobj(r, f)
    if not zipfile.is_zipfile(to):      # a jar is a zip; its index is at the very end
        os.remove(to)
        raise RuntimeError(f"The download from {url} was incomplete")


def _maven_versions(base):
    return re.findall(r"<version>(.*?)</version>", _get(base + "maven-metadata.xml"))


def _neoforge_mc(version):
    """21.1.66 -> 1.21.1, 26.1.2.130 -> 26.1.2. None for anything else."""
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:\.\d+)?(?:-beta)?", version)
    if not m or int(m[1]) < 20:
        return None
    parts = [m[1], m[2], m[3]] if int(m[1]) >= 26 else ["1", m[1], m[2]]
    return ".".join(parts[:2] if parts[2] == "0" else parts)


def list_versions(loader):
    """Minecraft releases this server type exists for, newest first."""
    if loader == "vanilla":
        found = [v["id"] for v in json.loads(_get(MOJANG))["versions"] if v["type"] == "release"]
    elif loader == "paper":
        found = [v for group in json.loads(_get(PAPER))["versions"].values() for v in group]
    elif loader == "purpur":
        found = json.loads(_get(PURPUR))["versions"]
    elif loader in ("fabric", "quilt"):
        found = [v["version"] for v in json.loads(_get(FABRIC if loader == "fabric" else QUILT)) if v["stable"]]
    elif loader == "neoforge":
        found = [_neoforge_mc(v) for v in _maven_versions(NEOFORGE)]
    elif loader == "forge":
        # Forge before 1.17 installs differently and is not supported here.
        found = [v for v in (x.split("-")[0] for x in _maven_versions(FORGE)) if _key(v) >= [1, 17]]
    else:
        raise ValueError(f"Unknown server type: {loader}")
    return sorted({v for v in found if v and re.fullmatch(r"\d+(\.\d+)+", v)}, key=_key, reverse=True)


# ── Java ─────────────────────────────────────────────────────────────────────

def _mojang(mc_version):
    listed = json.loads(_get(MOJANG))["versions"]
    url = next((v["url"] for v in listed if v["id"] == mc_version), None)
    if not url:
        raise RuntimeError(f"Minecraft {mc_version} does not exist")
    return json.loads(_get(url))


def java_problem(java_path, mc_version):
    """Why this Java cannot run this Minecraft, or None."""
    try:
        r = subprocess.run([java_path, "-version"], capture_output=True, text=True, timeout=20)
        m = re.search(r'version "(?:1\.)?(\d+)', r.stderr + r.stdout)
    except (OSError, subprocess.TimeoutExpired):
        m = None
    if not m:
        return f"Could not run Java at {java_path}"
    try:
        need = _mojang(mc_version)["javaVersion"]["majorVersion"]
    except (OSError, KeyError, ValueError):
        return None     # cannot tell; the server says so itself when it starts
    except RuntimeError as e:
        return str(e)
    if int(m[1]) < need:
        return f"Minecraft {mc_version} needs Java {need} or newer, and this is Java {m[1]}"
    return None


def geyser_problem(loader, mc_version, installed=False):
    """Why the current Geyser cannot run on this server, or None.

    For Fabric and NeoForge each Geyser fits one Minecraft version. An older
    Geyser is no way out: phones and consoles update themselves past it."""
    if loader not in GEYSER_LOADERS:
        return "There is no Geyser for this server type"
    if loader in ("paper", "purpur"):
        return None
    query = urllib.parse.urlencode({"loaders": json.dumps([loader])})
    try:
        fits = json.loads(_get("https://api.modrinth.com/v2/project/geyser/version?" + query))[0]["game_versions"]
    except (OSError, ValueError, LookupError) as e:
        return f"Could not check which Minecraft version Geyser needs: {e}"
    if mc_version in fits:
        # NeoForge betas change under Geyser. With 26.4.1.4 to 26.4.1.7, the server crashed when a
        # Bedrock player joined. Who has it already still gets Geyser's updates, which are the cure.
        if loader == "neoforge" and not installed and not newest_build(loader, mc_version)[1]:
            return (f"NeoForge for Minecraft {mc_version} is still a beta, and Bedrock players can crash it. "
                    "Use Fabric or Paper for them until it is stable")
        return None
    return (f"Geyser for {LOADERS[loader]} needs Minecraft {' or '.join(fits)}, not {mc_version}. "
            "Pick that version, or use Paper, where Geyser works on any version")


def _paper_build(mc):
    """The newest stable build, or the newest of all if none is."""
    builds = json.loads(_get(f"{PAPER}/versions/{mc}/builds"))
    return next((b for b in builds if b["channel"] == "STABLE"), builds[0])


def _forge_version(loader, mc):
    if loader == "neoforge":
        found = [v for v in _maven_versions(NEOFORGE) if _neoforge_mc(v) == mc]
    else:
        found = [v for v in _maven_versions(FORGE) if v.split("-")[0] == mc]
    if not found:
        raise RuntimeError(f"There is no {LOADERS[loader]} for Minecraft {mc}")
    return max(found, key=lambda x: ("beta" not in x, _key(x)))


def newest_build(loader, mc):
    """(this server type's own newest version for that Minecraft, is it stable)"""
    if loader == "vanilla":
        return mc, True
    if loader in ("paper", "purpur"):
        paper = _paper_build(mc)        # Purpur is built on Paper, and does not say how ready it is
        build = str(paper["id"]) if loader == "paper" else json.loads(_get(f"{PURPUR}/{mc}"))["builds"]["latest"]
        return build, paper["channel"] == "STABLE"
    if loader in ("fabric", "quilt"):
        found = [x["loader"] for x in json.loads(_get((FABRIC_LOADER if loader == "fabric" else QUILT_LOADER) + mc))]
        good = [x["version"] for x in found if x.get("stable", "-" not in x["version"])]
        if not found:
            raise RuntimeError(f"There is no {LOADERS[loader]} for Minecraft {mc}")
        return max(good or [x["version"] for x in found], key=_key), bool(good)      # Quilt lists them in no order
    v = _forge_version(loader, mc)
    return v, "beta" not in v


# ── Install ──────────────────────────────────────────────────────────────────

def _run_installer(url, server_dir, java_path, *args):
    tool = os.path.join(server_dir, "kellex-installer.jar")
    core._setup_log(f"Downloading {url}")
    _get(url, tool)
    core._setup_log("Running the installer. This can take a few minutes.")
    try:
        r = subprocess.run([java_path, "-jar", tool, *args], cwd=server_dir, capture_output=True,
                           text=True, errors="replace", timeout=900)
    finally:
        os.remove(tool)
    for line in (r.stdout + r.stderr).splitlines()[-15:]:
        if line.strip():
            core._setup_log("[installer] " + line.strip()[:200])
    if r.returncode != 0:
        raise RuntimeError(f"The installer failed with code {r.returncode}")


def _install(loader, server_dir, mc, java_path):
    """Put the server in server_dir. Returns the server's own version."""
    jar = os.path.join(server_dir, "server.jar")
    if loader == "vanilla":
        _get(_mojang(mc)["downloads"]["server"]["url"], jar)
        return mc
    if loader == "paper":
        build = _paper_build(mc)
        if build["channel"] != "STABLE":
            core._setup_log(f"NOTE: Paper calls its {mc} builds {build['channel'].lower()}. Keep backups.")
        _get(build["downloads"]["server:default"]["url"], jar)
        return str(build["id"])
    if loader == "purpur":
        _get(f"{PURPUR}/{mc}/latest/download", jar)
        return json.loads(_get(f"{PURPUR}/{mc}"))["builds"]["latest"]
    if loader == "fabric":
        version = newest_build(loader, mc)[0]
        _run_installer(core.fetch_latest_fabric_installer()["url"], server_dir, java_path, "server",
                       "-mcversion", mc, "-loader", version, "-dir", server_dir, "-downloadMinecraft")
        return version
    if loader == "quilt":
        tool = re.search(r"<release>(.*?)</release>", _get(QUILT_INSTALLER + "maven-metadata.xml"))[1]
        _run_installer(f"{QUILT_INSTALLER}{tool}/quilt-installer-{tool}.jar", server_dir, java_path,
                       "install", "server", mc, "--download-server", f"--install-dir={server_dir}")
        return newest_build(loader, mc)[0]      # what the installer takes, but does not say
    base, name = (NEOFORGE, "neoforge") if loader == "neoforge" else (FORGE, "forge")
    v = _forge_version(loader, mc)
    core._setup_log(f"{LOADERS[loader]} {v}")
    _run_installer(f"{base}{v}/{name}-{v}-installer.jar", server_dir, java_path, "--installServer", server_dir)
    shim = [f for f in os.listdir(server_dir) if f == f"forge-{v}-shim.jar"]     # an update leaves the old one
    if shim:
        shutil.copy(os.path.join(server_dir, shim[0]), jar)
    else:
        _get(STARTER, jar)
    return v


def _install_worker(loader, server_dir, mc, java_path):
    """Install and report through the wizard's own progress, like core.install_fabric_server."""
    try:
        core._setup_log(f"Installing {LOADERS[loader]} for Minecraft {mc}")
        version = _install(loader, server_dir, mc, java_path)
        if not os.path.isfile(os.path.join(server_dir, SERVER_JAR[loader])):
            raise RuntimeError("The installer ran but made no server jar")
        core._setup_log(f"{LOADERS[loader]} installed")
        _progress(step="done", done=True, running=False, result={
            "server_dir": server_dir, "server_jar": SERVER_JAR[loader], "mc_version": mc, "loader_version": version})
    except Exception as e:
        core._setup_log(f"ERROR: {e}")
        _progress(step="failed", done=True, running=False, error=str(e))


def _progress(**values):
    with core._setup_lock:
        core._setup_progress.update(values)


def _claim():
    with core._setup_lock:
        if core._setup_progress["running"]:
            raise RuntimeError("Another install is already running")
        core._setup_progress.update(running=True, step="installing", done=False, error=None, result=None, messages=[])


def install_async(loader, server_dir, mc, java_path):
    _claim()
    threading.Thread(target=_install_worker, args=(loader, server_dir, mc, java_path), daemon=True).start()


JAVA_VERSION = "kellex-java-version.json"       # beside the server, so a backup knows which one it holds


def note_java(profile_id, mc, build):
    import core_v10
    with open(os.path.join(core_v10._server_dir_for(profile_id), JAVA_VERSION), "w") as f:
        json.dump({"mc_version": mc, "server_build": build}, f)
    _save_java(profile_id, mc, build)


def java_restored(profile_id, server_dir):
    """A restored backup can hold an older server. If it does not say, the build is unknown."""
    try:
        with open(os.path.join(server_dir, JAVA_VERSION)) as f:
            was = json.load(f)
        _save_java(profile_id, was["mc_version"], was["server_build"])
    except (OSError, ValueError, KeyError):
        _save_java(profile_id, None, None)


def _save_java(profile_id, mc, build):
    import core_v10
    profile = core_v10.load_profile(profile_id)
    profile["runtime"].update({"server_build": build, **({"mc_version": mc} if mc else {})})
    core_v10.save_profile(profile)


# ── Bedrock ──────────────────────────────────────────────────────────────────

BEDROCK_LINKS = "https://net-secondary.web.minecraft-services.net/api/v1.0/download/links"
BEDROCK_SYSTEM = "win" if sys.platform == "win32" else "linux"
BEDROCK_FILE = "bedrock_server.exe" if sys.platform == "win32" else "bedrock_server"
BEDROCK_KEEP = {"server.properties", "allowlist.json", "permissions.json"}    # the family's own settings
BEDROCK_VERSION = "kellex-bedrock-version.txt"      # beside the server, so a backup knows which one it holds
updating = set()        # profile ids whose files are being replaced; these must not start


def latest_bedrock():
    """The newest Bedrock server version Mojang offers for this system."""
    for link in json.loads(_get(BEDROCK_LINKS))["result"]["links"]:
        m = re.search(rf"/bin-{BEDROCK_SYSTEM}/bedrock-server-([\d.]+)\.zip$", link["downloadUrl"])
        if m:
            return m[1]
    raise RuntimeError("Mojang's download list has no Bedrock server for this system")


def bedrock_problem():
    """Why Bedrock cannot run on this computer, or None."""
    if platform.machine().lower() in ("x86_64", "amd64"):
        return None
    return f"Mojang makes the Bedrock server for Intel and AMD computers only, and this one is {platform.machine()}"


def _install_bedrock(server_dir, version):
    """Put Bedrock in server_dir. Worlds, added packs and BEDROCK_KEEP stay as they are."""
    url = f"https://www.minecraft.net/bedrockdedicatedserver/bin-{BEDROCK_SYSTEM}/bedrock-server-{version}.zip"
    # Unpacked beside the server first, so a broken download changes nothing.
    with tempfile.TemporaryDirectory(dir=os.path.dirname(server_dir)) as tmp:
        archive, new = os.path.join(tmp, "bedrock.zip"), os.path.join(tmp, "new")
        core._setup_log(f"Downloading Bedrock {version}")
        _get(url, archive)
        with zipfile.ZipFile(archive) as z:
            z.extractall(new)
        if not os.path.isfile(os.path.join(new, BEDROCK_FILE)):
            raise RuntimeError(f"The Bedrock {version} download has no {BEDROCK_FILE}")
        os.chmod(os.path.join(new, BEDROCK_FILE), 0o755)
        for folder, _, files in os.walk(new):
            to = os.path.join(server_dir, os.path.relpath(folder, new))
            os.makedirs(to, exist_ok=True)
            for f in files:
                dest = os.path.normpath(os.path.join(to, f))
                if not (os.path.relpath(dest, server_dir) in BEDROCK_KEEP and os.path.exists(dest)):
                    os.replace(os.path.join(folder, f), dest)
        with open(os.path.join(server_dir, BEDROCK_VERSION), "w") as f:
            f.write(version)
    _split_public_address(server_dir, version)


def public_address(ports, ip, version):
    """(server-udp-ports, server-public-ip) the way this Bedrock version reads them. Before 1.26.70
    the public address stood in front of the ports, and newer ones ignore that without a word."""
    m = re.fullmatch(r"(?:(\d+(?:\.\d+){3}):)?([\d-]+:[\d-]+)", ports.strip())
    if not m or not version:
        return ports, ip
    ip = m[1] or ip.strip()
    return (m[2], ip) if _key(version) >= [1, 26, 70] or not ip else (f"{ip}:{m[2]}", "")


def _split_public_address(server_dir, version):
    path = os.path.join(server_dir, "server.properties")
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    have = dict(re.findall(r"(?m)^(server-udp-ports|server-public-ip)=(.*)$", text))
    old = have.get("server-udp-ports", ""), have.get("server-public-ip", "")
    new = public_address(*old, version)
    if new != old:
        text = re.sub(r"(?m)^server-(udp-ports|public-ip)=.*\n?", "", text).rstrip("\n")
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"{text}\nserver-udp-ports={new[0]}\nserver-public-ip={new[1]}\n")


def bedrock_restored(profile_id, server_dir):
    """A restored backup can hold an older server. Record that one, or none if the backup does not say."""
    import core_v10
    version = None
    if os.path.isfile(os.path.join(server_dir, BEDROCK_VERSION)):
        with open(os.path.join(server_dir, BEDROCK_VERSION)) as f:
            version = f.read().strip()
    profile = core_v10.load_profile(profile_id)
    profile["runtime"]["mc_version"] = version
    core_v10.save_profile(profile)


def _backup_first(profile_id):
    import core_v10
    started = core_v10.create_v10_backup_async(profile_id)
    if not started["started"]:
        raise RuntimeError(started["reason"])
    core._setup_log("Backing up first")
    while not (p := core_v10.get_v10_backup_progress())["done"]:
        time.sleep(0.5)
    if p["error"]:
        raise RuntimeError(f"Nothing was changed, because the backup failed: {p['error']}")


def _bedrock_worker(profile_id, server_dir, version, is_new):
    import core_v10
    try:
        if is_new:
            # Start from Mojang's full settings file, then put the wizard's answers in it.
            wanted = core_v10.get_v10_server_properties(profile_id)["props"]
            if os.path.exists(os.path.join(server_dir, "server.properties")):
                os.remove(os.path.join(server_dir, "server.properties"))
        else:
            _backup_first(profile_id)
        _install_bedrock(server_dir, version)
        if is_new:
            core_v10.set_v10_server_properties(profile_id, wanted)
        profile = core_v10.load_profile(profile_id)
        profile["runtime"]["mc_version"] = version
        core_v10.save_profile(profile)
        core._setup_log(f"Bedrock {version} installed")
        _progress(step="done", done=True, running=False, result={"server_dir": server_dir, "mc_version": version})
    except Exception as e:
        core._setup_log(f"ERROR: {e}")
        _progress(step="failed", done=True, running=False, error=str(e))
    finally:
        updating.discard(profile_id)


def bedrock_async(profile_id, server_dir, version, is_new=False):
    """Install Bedrock, or update it after a backup. Refuses while the server runs."""
    import core_v10
    if not re.fullmatch(r"\d+(\.\d+){2,3}", version):
        raise RuntimeError(f"{version} is not a Bedrock version")
    if bedrock_problem():
        raise RuntimeError(bedrock_problem())
    _claim()
    updating.add(profile_id)
    if core_v10.is_v10_server_running(profile_id):
        updating.discard(profile_id)
        _progress(running=False)
        raise RuntimeError("Stop the server first")
    threading.Thread(target=_bedrock_worker, args=(profile_id, server_dir, version, is_new), daemon=True).start()


# ── Game rules ───────────────────────────────────────────────────────────────

# Minecraft 1.21.11 renamed every rule. "!" marks one whose meaning was also turned around.
RENAMED_RULES = {
    "announceAdvancements": "show_advancement_messages",
    "commandBlockOutput": "command_block_output",
    "disableElytraMovementCheck": "!elytra_movement_check",
    "disableRaids": "!raids",
    "doDaylightCycle": "advance_time",
    "doEntityDrops": "entity_drops",
    "doImmediateRespawn": "immediate_respawn",
    "doInsomnia": "spawn_phantoms",
    "doMobLoot": "mob_drops",
    "doMobSpawning": "spawn_mobs",
    "doPatrolSpawning": "spawn_patrols",
    "doTileDrops": "block_drops",
    "doTraderSpawning": "spawn_wandering_traders",
    "doWardenSpawning": "spawn_wardens",
    "doWeatherCycle": "advance_weather",
    "drowningDamage": "drowning_damage",
    "fallDamage": "fall_damage",
    "fireDamage": "fire_damage",
    "freezeDamage": "freeze_damage",
    "keepInventory": "keep_inventory",
    "logAdminCommands": "log_admin_commands",
    "maxCommandChainLength": "max_command_sequence_length",
    "maxEntityCramming": "max_entity_cramming",
    "mobGriefing": "mob_griefing",
    "naturalRegeneration": "natural_health_regeneration",
    "playersSleepingPercentage": "players_sleeping_percentage",
    "randomTickSpeed": "random_tick_speed",
    "reducedDebugInfo": "reduced_debug_info",
    "sendCommandFeedback": "send_command_feedback",
    "showDeathMessages": "show_death_messages",
    "spawnRadius": "respawn_radius",
    "spectatorsGenerateChunks": "spectators_generate_chunks",
}


def translate_command(command, mc_version):
    """Rewrite a `gamerule` command from the old rule names to the ones this version knows."""
    m = re.fullmatch(r"(/?gamerule\s+)(\w+)(?:\s+(\S+))?\s*", command)
    if not m or _key(mc_version or "") < [1, 21, 11]:
        return command
    start, rule, value = m.groups()
    if rule == "doFireTick":        # was on/off, is now a distance in blocks
        rule, value = "fire_spread_radius_around_player", {"true": "128", "false": "0"}.get(value, value)
    elif rule in RENAMED_RULES:
        rule = RENAMED_RULES[rule]
        if rule.startswith("!"):
            rule, value = rule[1:], {"true": "false", "false": "true"}.get(value, value)
    return start + rule + (f" {value}" if value else "")
