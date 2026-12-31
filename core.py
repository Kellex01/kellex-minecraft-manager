"""
Kellex's Server Manager — Core v3
Full server process management for Minecraft Java + Bedrock.
Multi-server profiles, version auto-detection,
operators, bans, modpack generation.
"""

import os
import sys
import json
import hashlib
import shutil
import subprocess
import urllib.request
import urllib.parse
import re
import glob
import time
import datetime
import threading
import platform
import zipfile
import queue
from pathlib import Path

APP_NAME    = "Kellex's Server Manager"
# ── APP VERSION — bump this string per release. Single source of truth.       #
# Read by /api/app/version → displayed in top-right of UI header.              #
APP_VERSION = "1.0.0"
MODRINTH_API = "https://api.modrinth.com/v2"
LOADER       = "fabric"
SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))

# User data goes in a "data" subfolder next to the app code so it survives
# zip upgrades that overwrite the install folder. On first run we migrate any
# legacy files (sitting directly in SCRIPT_DIR) into this folder.
def _platform_user_data_dir():
    """Return the stable per-user data directory for this app.
    Windows: %APPDATA%\\KellexServerManager
    macOS:   ~/Library/Application Support/KellexServerManager
    Linux/other: ~/.config/kellex-server-manager (or $XDG_CONFIG_HOME)
    """
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "KellexServerManager")
    if sys.platform == "darwin":
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support",
                           "KellexServerManager")
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "kellex-server-manager")


# Resolve USER_DATA_DIR to the stable per-user location. Older installs kept
# data in <install>/data — that folder is now treated as a migration source.
# The cascade is: stable location -> install/data (v9.2.2+) -> loose legacy files.
USER_DATA_DIR = _platform_user_data_dir()
_LEGACY_DATA_DIR = os.path.join(SCRIPT_DIR, "data")
os.makedirs(USER_DATA_DIR, exist_ok=True)


def _looks_like_kellex_install(folder):
    """Heuristic: does this folder look like a Kellex install?"""
    return os.path.isdir(folder) and            os.path.exists(os.path.join(folder, "core.py")) and            os.path.exists(os.path.join(folder, "browser_gui.py"))


def _find_data_files_in(folder):
    """Return a list of data filenames found in `folder` (in its data/ subfolder
    first, then loose at the top level). Empty list means nothing importable."""
    data_files = []
    data_sub = os.path.join(folder, "data")
    if os.path.isdir(data_sub):
        data_files = [f for f in os.listdir(data_sub) if f.endswith(".json")]
    if not data_files:
        for legacy in ["profiles.json", "active_profile.json",
                       "mod_commands_user.json", "modpack_config.json",
                       "discord_config.json", "player_history.json"]:
            if os.path.exists(os.path.join(folder, legacy)):
                data_files.append(legacy + " (legacy)")
    return data_files


def _candidate_install_dirs():
    """Generate folders to search for previous Kellex installs.
    Walks several common locations on Windows + Linux.
    """
    seen = set()
    def emit(path):
        if not path: return
        try:
            ap = os.path.abspath(path)
            if ap in seen: return
            seen.add(ap)
        except Exception:
            return
        if os.path.isdir(path):
            yield path

    # 1. Direct parent of our install
    parent = os.path.dirname(SCRIPT_DIR)
    yield from emit(parent)

    # 2. Grandparent (handles the "extract to nested folder" case)
    grandparent = os.path.dirname(parent) if parent else None
    yield from emit(grandparent)

    # 3. Common Windows locations
    home = os.path.expanduser("~")
    if home:
        for sub in ("Downloads", "Desktop", "Documents",
                    "OneDrive\\Downloads", "OneDrive\\Desktop", "OneDrive\\Documents"):
            yield from emit(os.path.join(home, sub))

    # 4. Windows drive roots
    if sys.platform == "win32":
        import string as _s
        for letter in _s.ascii_uppercase:
            yield from emit(letter + ":\\")


def scan_for_previous_installs():
    """Look in several locations for other kellex_v9 folders that might contain
    importable data. Returns a list of {path, name, data_files, mtime} dicts,
    most recently modified first."""
    import sys as _sys
    candidates = []
    visited_paths = set()

    for search_dir in _candidate_install_dirs():
        try:
            entries = os.listdir(search_dir)
        except (PermissionError, OSError):
            continue
        for entry in entries:
            full = os.path.join(search_dir, entry)
            if not os.path.isdir(full):
                continue
            try:
                full_abs = os.path.abspath(full)
            except Exception:
                continue
            if full_abs in visited_paths:
                continue
            visited_paths.add(full_abs)
            if full_abs == os.path.abspath(SCRIPT_DIR):
                continue

            # Two patterns to handle:
            #  A) `full` IS a kellex install (has core.py)
            #  B) `full` CONTAINS a kellex install one level down
            #     (e.g. KellexServerManager_v9.2.3_xyz/kellex_v9/core.py)
            check_dirs = []
            if _looks_like_kellex_install(full):
                check_dirs.append(full)
            else:
                try:
                    for sub in os.listdir(full):
                        candidate = os.path.join(full, sub)
                        if _looks_like_kellex_install(candidate):
                            check_dirs.append(candidate)
                except (PermissionError, OSError):
                    continue

            for inst in check_dirs:
                if os.path.abspath(inst) == os.path.abspath(SCRIPT_DIR):
                    continue
                data_files = _find_data_files_in(inst)
                if not data_files:
                    continue
                mtime = 0
                try:
                    # Use newest-modified data file as the mtime
                    data_sub = os.path.join(inst, "data")
                    candidates_for_mtime = []
                    if os.path.isdir(data_sub):
                        for f in os.listdir(data_sub):
                            p = os.path.join(data_sub, f)
                            if os.path.isfile(p):
                                candidates_for_mtime.append(os.path.getmtime(p))
                    if not candidates_for_mtime:
                        candidates_for_mtime.append(os.path.getmtime(inst))
                    mtime = max(candidates_for_mtime)
                except Exception:
                    pass
                candidates.append({
                    "path":       inst,
                    "name":       os.path.basename(inst) or inst,
                    "parent":     os.path.dirname(inst),
                    "data_files": data_files,
                    "mtime":      mtime,
                })

    return sorted(candidates, key=lambda c: -c["mtime"])


def inspect_install_folder(folder):
    """Check a user-provided folder for importable data. The folder can be
    either a Kellex install root (e.g. .../kellex_v9/) or a data/ folder
    directly. Returns {valid: bool, reason, data_files, path}."""
    if not folder:
        return {"valid": False, "reason": "No folder provided"}
    folder = os.path.expandvars(os.path.expanduser(folder.strip()))
    if not os.path.isdir(folder):
        return {"valid": False, "reason": f"Folder not found: {folder}"}

    # Three cases:
    # 1. User pointed at the install root itself
    # 2. User pointed at the install root's parent (the unzipped wrapper)
    # 3. User pointed directly at a data/ folder
    candidates = [folder]
    # If it contains a kellex install, prefer that
    try:
        for sub in os.listdir(folder):
            cand = os.path.join(folder, sub)
            if _looks_like_kellex_install(cand):
                candidates.insert(0, cand)
    except (PermissionError, OSError):
        pass

    for c in candidates:
        files = _find_data_files_in(c)
        if files:
            return {"valid": True, "path": c, "data_files": files}

    # Maybe the user pointed straight at a data/ folder
    if os.path.basename(folder.rstrip(os.sep)) == "data":
        json_files = [f for f in os.listdir(folder) if f.endswith(".json")]
        if json_files:
            # Treat the parent as the "install" for import purposes
            return {"valid": True, "path": os.path.dirname(folder), "data_files": json_files}

    return {"valid": False, "reason": "No Kellex data files found in that folder"}


def import_data_from(source_path, overwrite=False):
    """Copy user data files from another install's folder into our data/ folder.
    Source can be either <install>/data/ or just <install>/ (legacy loose files).

    By default, skips files that already exist locally. With overwrite=True,
    replaces existing files (caller should have confirmed with the user).

    Returns a result dict listing which files were imported and which were
    skipped (with the reason).
    """
    import shutil as _shutil
    if not source_path or not os.path.isdir(source_path):
        return {"success": False, "reason": "Source folder not found"}

    # Decide which folder to read from
    src_data = os.path.join(source_path, "data")
    if not os.path.isdir(src_data):
        src_data = source_path

    files_to_copy = [
        "profiles.json", "active_profile.json", "dev_tracker.json",
        "mod_commands_user.json", "modpack_config.json",
        "player_history.json", "discord_config.json", "last_scan_cache.json",
    ]
    imported = []
    skipped  = []
    for fname in files_to_copy:
        src_file = os.path.join(src_data, fname)
        if not os.path.exists(src_file):
            continue
        dest_file = os.path.join(USER_DATA_DIR, fname)
        if os.path.exists(dest_file) and not overwrite:
            skipped.append(fname + " (already exists)")
            continue
        try:
            _shutil.copy2(src_file, dest_file)
            imported.append(fname)
        except Exception as e:
            skipped.append(f"{fname} ({e})")
    return {"success": True, "imported": imported, "skipped": skipped}


KELLEX_DATA_FILES = [
    "profiles.json",
    "active_profile.json",
    "mod_commands_user.json",
    "modpack_config.json",
    "player_history.json",
    "discord_config.json",
    "last_scan_cache.json",
]


def _migrate_user_data():
    """One-time migration. Cascade order:
      1. Stable location (USER_DATA_DIR) — if data is already here, do nothing.
      2. <install>/data/ — if any v9.2.2+ install has data here, copy to stable.
      3. <install>/<file>.json loose legacy files — copy to stable.

    Safe to call on every startup. Copies, doesn't move, so the old location
    keeps a backup until the user is comfortable.
    """
    import shutil

    # If the stable location already has profiles, nothing to migrate.
    stable_profiles = os.path.join(USER_DATA_DIR, "profiles.json")
    if os.path.exists(stable_profiles):
        return

    migrated = []

    # Case 2: <install>/data/ — v9.2.2 through v9.3.3 used this layout
    if os.path.isdir(_LEGACY_DATA_DIR):
        for fname in KELLEX_DATA_FILES:
            src = os.path.join(_LEGACY_DATA_DIR, fname)
            dst = os.path.join(USER_DATA_DIR, fname)
            if os.path.exists(src) and not os.path.exists(dst):
                try:
                    shutil.copy2(src, dst)
                    migrated.append(fname)
                except Exception as e:
                    print(f"[migrate] Failed to copy {fname}: {e}")

    # Case 3: pre-v9.2.2 loose files in install root
    for fname in KELLEX_DATA_FILES:
        loose = os.path.join(SCRIPT_DIR, fname)
        dst   = os.path.join(USER_DATA_DIR, fname)
        if os.path.exists(loose) and not os.path.exists(dst):
            try:
                shutil.copy2(loose, dst)
                migrated.append(fname + " (loose)")
            except Exception as e:
                print(f"[migrate] Failed to copy loose {fname}: {e}")

    if migrated:
        print(f"[migrate] Imported into stable user data: {', '.join(migrated)}")
        print(f"[migrate] Source files left in place as backup.")


# ── PROFILE MANAGEMENT ────────────────────────────────────────────────────────

PROFILES_FILE = os.path.join(USER_DATA_DIR, "profiles.json")
ACTIVE_PROFILE_FILE = os.path.join(USER_DATA_DIR, "active_profile.json")

DEFAULT_PROFILE = {
    "name":         "FoS Kellex",
    "type":         "java-fabric",   # one of: java-fabric, bedrock
    "server_dir":   r"E:\Minecraft Server\servers\fabric-server-launch",
    "server_jar":   "fabric-server-launch.jar",
    "java_path":    r"C:\Program Files\Eclipse Adoptium\jdk-25.0.3.9-hotspot\bin\java.exe",
    "ram_min":      "2G",
    "ram_max":      "8G",
    "jvm_args":     "-XX:+UseG1GC -XX:+ParallelRefProcEnabled -XX:MaxGCPauseMillis=200 -XX:+UnlockExperimentalVMOptions -XX:+DisableExplicitGC -XX:+AlwaysPreTouch -XX:G1NewSizePercent=30 -XX:G1MaxNewSizePercent=40 -XX:G1HeapRegionSize=8M -XX:G1ReservePercent=20 -XX:InitiatingHeapOccupancyPercent=15 -XX:SurvivorRatio=32 -XX:+PerfDisableSharedMem -XX:MaxTenuringThreshold=1",
    "backup_dir":   r"E:\Minecraft Server\Backups",
    "auto_restart": True,
    "restart_delay": 10,
}

# Default values used when creating a new Bedrock profile through the UI.
# Bedrock servers are native binaries, no Java/JVM args needed.
DEFAULT_PROFILE_BEDROCK = {
    "name":         "Bedrock Server",
    "type":         "bedrock",
    "server_dir":   "",
    "server_exe":   "bedrock_server.exe",
    "backup_dir":   "",
    "auto_restart": True,
    "restart_delay": 10,
}


def load_profiles():
    """Load profiles from disk. Returns [] if no profiles file exists — the
    caller should treat that as a 'fresh install, needs setup' state.
    The DEFAULT_PROFILE is NO LONGER auto-created — first-time setup runs
    through the /setup wizard instead.
    """
    if not os.path.exists(PROFILES_FILE):
        return []
    try:
        with open(PROFILES_FILE) as f:
            return json.load(f)
    except Exception:
        return []


SETUP_SKIPPED_FILE = os.path.join(USER_DATA_DIR, "setup_skipped.json")


def mark_setup_skipped():
    """Write a marker file so /setup won't auto-redirect even though no
    profiles exist yet. The user can still visit /setup manually."""
    try:
        with open(SETUP_SKIPPED_FILE, "w", encoding="utf-8") as f:
            json.dump({"skipped_at": datetime.datetime.now().isoformat()}, f)
        return True
    except Exception as e:
        print(f"[setup] Could not write skip marker: {e}")
        return False


def is_fresh_install():
    """True if no profiles configured yet AND the user hasn't explicitly
    skipped the setup wizard.

    A 'skipped' install behaves like a configured one for the purpose of
    route redirects, but the user can still go to /setup directly to add
    their first profile later.
    """
    if len(load_profiles()) > 0:
        return False
    # No profiles, but did they explicitly skip the wizard?
    if os.path.exists(SETUP_SKIPPED_FILE):
        return False
    return True


def save_profiles(profiles):
    with open(PROFILES_FILE, "w") as f:
        json.dump(profiles, f, indent=2)


def get_active_profile():
    """Return the currently active profile dict.
    Returns DEFAULT_PROFILE as a last-resort fallback when no profiles
    configured — but in practice the app should send the user to /setup
    before calling this. We keep the fallback so calls during fresh-install
    bootstrap don't crash.
    """
    if os.path.exists(ACTIVE_PROFILE_FILE):
        try:
            with open(ACTIVE_PROFILE_FILE) as f:
                data = json.load(f)
            profiles = load_profiles()
            name = data.get("name")
            for p in profiles:
                if p["name"] == name:
                    return p
        except Exception:
            pass
    profiles = load_profiles()
    if profiles:
        return profiles[0]
    # Fresh install — return DEFAULT_PROFILE so paths like SERVER_DIR() don't
    # crash. The frontend should have routed to /setup before now.
    return DEFAULT_PROFILE.copy()


def get_profile_type(profile=None):
    """Return the profile's server type, defaulting to 'java-fabric' for
    profiles that pre-date the type field (backward compatibility)."""
    if profile is None:
        profile = get_active_profile()
    return profile.get("type", "java-fabric")


def is_bedrock_profile(profile=None):
    return get_profile_type(profile) == "bedrock"




def set_active_profile(name):
    with open(ACTIVE_PROFILE_FILE, "w") as f:
        json.dump({"name": name}, f)


def get_profile_attr(key, default=None):
    return get_active_profile().get(key, default)


# ── SHORTCUTS FOR ACTIVE PROFILE PATHS ───────────────────────────────────────

def SERVER_DIR():   return get_profile_attr("server_dir", DEFAULT_PROFILE["server_dir"])
def MODS_DIR():     return os.path.join(SERVER_DIR(), "mods")
def LOGS_DIR():     return os.path.join(SERVER_DIR(), "logs")
def CONFIG_DIR():   return os.path.join(SERVER_DIR(), "config")
def SERVER_JAR():   return os.path.join(SERVER_DIR(), get_profile_attr("server_jar", "fabric-server-launch.jar"))
def JAVA_PATH():    return get_profile_attr("java_path", DEFAULT_PROFILE["java_path"])


def _safe_profile_folder_name(name):
    """Sanitize a profile name for use as a folder name. Same rules as
    _safe_pack_folder_name — alphanumerics, dash, underscore only. Falls
    back to 'profile' for pathological cases."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", (name or "").strip())
    cleaned = cleaned.strip("_") or "profile"
    return cleaned[:64]


def _default_backup_parent():
    """Where backups go when a profile has no configured backup_dir.

    Returns an absolute path. Chosen to be predictable across reinstalls —
    sits next to the manager install so it travels with the user's data
    setup rather than getting stranded in tmp or a CWD."""
    return os.path.join(SCRIPT_DIR, "Backups")


def _resolve_backup_root(profile=None):
    """Resolve the absolute per-profile backup folder.

    - If profile not given, uses the active profile.
    - If the profile's backup_dir is empty/missing, falls back to
      <install_dir>/Backups/. This rescues profiles created by the setup
      wizard (which set backup_dir='') and Bedrock profiles (whose default
      was '').
    - The returned path is always <parent>/<safe_profile_name>/, so each
      profile gets its own subfolder. This keeps retention scoped per-profile
      automatically (the retention glob only sees that one profile's backups).
    - Always returns an absolute path. Relative configured paths get joined
      to the install folder rather than the CWD (which is volatile and was
      causing the 'backup folder appears in install dir' bug).
    """
    if profile is None:
        profile = get_active_profile()

    configured = (profile.get("backup_dir") or "").strip()
    parent = configured if configured else _default_backup_parent()

    # Ensure absolute. A bare 'Backups' or relative path becomes
    # <install>/Backups/ rather than depending on CWD.
    if not os.path.isabs(parent):
        parent = os.path.join(SCRIPT_DIR, parent)

    safe_name = _safe_profile_folder_name(profile.get("name", "profile"))
    return os.path.join(parent, safe_name)


def BACKUP_ROOT():
    """The per-profile backup folder for the active profile. Absolute path.
    See _resolve_backup_root for the resolution rules."""
    return _resolve_backup_root()


def BACKUP_PARENT():
    """The PARENT folder for the active profile's backups (i.e. the folder
    that contains the per-profile subfolder). Useful for legacy migration
    and the 'open backup folder' action when users want to see all profiles
    at once."""
    profile = get_active_profile()
    configured = (profile.get("backup_dir") or "").strip()
    parent = configured if configured else _default_backup_parent()
    if not os.path.isabs(parent):
        parent = os.path.join(SCRIPT_DIR, parent)
    return parent


# ── VERSION AUTO-DETECTION ───────────────────────────────────────────────────

_detected_mc      = "26.1.2"
_detected_fabric  = "0.19.2"
_version_lock     = threading.Lock()


def detect_versions():
    global _detected_mc, _detected_fabric
    log_path = os.path.join(LOGS_DIR(), "latest.log")
    if not os.path.exists(log_path):
        return _detected_mc, _detected_fabric
    pattern = re.compile(r"Loading Minecraft ([\d.]+) with Fabric Loader ([\d.]+)")
    try:
        with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                m = pattern.search(line)
                if m:
                    with _version_lock:
                        _detected_mc     = m.group(1)
                        _detected_fabric = m.group(2)
                    return _detected_mc, _detected_fabric
    except Exception:
        pass
    return _detected_mc, _detected_fabric


def MC_VERSION():
    return _detected_mc


def FABRIC_VERSION():
    return _detected_fabric


# ── SERVER VERSION CHECK ──────────────────────────────────────────────────────

_update_check_cache = {}


def check_fabric_update():
    """Check if a newer Fabric loader is available."""
    try:
        url = "https://meta.fabricmc.net/v2/versions/loader"
        with urllib.request.urlopen(url, timeout=10) as r:
            versions = json.loads(r.read())
            stable = [v for v in versions if not v.get("version", "").startswith("0.0")]
            if stable:
                latest = stable[0]["version"]
                current = FABRIC_VERSION()
                return {
                    "current":   current,
                    "latest":    latest,
                    "has_update": latest != current,
                }
    except Exception:
        pass
    return {"current": FABRIC_VERSION(), "latest": None, "has_update": False}


def check_mc_update():
    """Check if a newer Minecraft version has Fabric support."""
    try:
        mc = MC_VERSION()
        url = f"https://meta.fabricmc.net/v2/versions/game"
        with urllib.request.urlopen(url, timeout=10) as r:
            versions = json.loads(r.read())
            stable = [v["version"] for v in versions if v.get("stable", False)]
            if stable:
                latest = stable[0]
                return {
                    "current":   mc,
                    "latest":    latest,
                    "has_update": latest != mc,
                }
    except Exception:
        pass
    return {"current": MC_VERSION(), "latest": None, "has_update": False}


def check_all_updates():
    """Check for Fabric and MC updates. Returns combined result."""
    detect_versions()
    fabric = check_fabric_update()
    mc     = check_mc_update()
    return {
        "fabric":       fabric,
        "mc":           mc,
        "any_updates":  fabric["has_update"] or mc["has_update"],
        "checked_at":   now_str(),
    }


# ── SERVER PROCESS MANAGEMENT ─────────────────────────────────────────────────

# Per-profile process table — keys are profile names, values are process objects.
# This allows multiple servers to run simultaneously.
_processes         = {}        # {profile_name: subprocess.Popen}
_stop_events       = {}        # {profile_name: threading.Event}
_process_start_times = {}      # {profile_name: datetime when server started}
_last_console_seen = {}        # {profile_name: datetime of last stdout line}
_server_lock       = threading.Lock()
_console_log       = []        # append-only list, shared across all profiles
_console_log_lock  = threading.Lock()
_console_listeners = []
_server_thread     = None      # kept for legacy compatibility, unused

def _get_proc():
    """Return the process for the currently active profile, or None."""
    return _processes.get(get_active_profile().get("name"))

def _get_stop_event():
    """Return (creating if needed) the stop event for the active profile."""
    name = get_active_profile().get("name")
    if name not in _stop_events:
        _stop_events[name] = threading.Event()
    return _stop_events[name]


def _log_console(line, level="info", profile=""):
    """Append a line to the console log, tagged with profile name.

    Includes a dedup pass that collapses runs of identical lines. When the
    incoming line is IDENTICAL (after stripping) to the previous line on
    the same profile, we increment a counter on the previous entry rather
    than appending a new one. This keeps the buffer manageable during
    error storms (e.g. Geyser's MissingFormatArgumentException loop seen
    during multi-player Bedrock sessions).

    Dedup only triggers at level=warn or error; informational and chat
    lines are always logged individually (repeated identical chat is rare
    and useful to see).
    """
    if not profile:
        try:
            profile = get_active_profile().get("name", "")
        except Exception:
            profile = ""

    line_stripped = line.rstrip()

    entry = {
        "time":    datetime.datetime.now().strftime("%H:%M:%S"),
        "line":    line_stripped,
        "level":   level,
        "profile": profile,
        "idx":     0,  # filled below
    }
    notify_listeners = True

    with _console_log_lock:
        # Dedup: only for warn/error and only against the immediately
        # preceding entry on the same profile. We compare by stripped
        # content so leading/trailing whitespace doesn't break the match.
        if level in ("warn", "error") and _console_log:
            prev = _console_log[-1]
            if (prev.get("profile") == profile and
                prev.get("level")   == level   and
                prev.get("line")    == line_stripped):
                prev["repeat"] = prev.get("repeat", 1) + 1
                prev["time"]   = entry["time"]   # bump timestamp
                # Don't notify listeners on dedup; they already have the
                # entry. The UI can poll if it wants live repeat counts.
                notify_listeners = False
                entry = prev
            else:
                entry["idx"] = len(_console_log)
                _console_log.append(entry)
        else:
            entry["idx"] = len(_console_log)
            _console_log.append(entry)

        # Keep last 5000 lines max
        if len(_console_log) > 5000:
            del _console_log[:500]

    if notify_listeners:
        for cb in _console_listeners:
            try:
                cb(entry)
            except Exception:
                pass


def add_console_listener(callback):
    _console_listeners.append(callback)


def remove_console_listener(callback):
    if callback in _console_listeners:
        _console_listeners.remove(callback)


def get_console_history(since=0, max_lines=500, profile=None):
    """Return console lines whose idx is greater than `since`.

    `since` is a high-water-mark of the highest idx the caller has already
    received — NOT an array index. This is critical because _console_log
    gets trimmed from the front when it grows past 5000 entries, which
    used to invalidate array-based slicing and made the console feed stop
    refreshing during high-traffic sessions (Geyser error storms could
    push the buffer past 5000 lines in minutes).

    The `profile` parameter is accepted for API compatibility but does
    not filter yet — the console shows a unified feed of all servers,
    with each entry tagged by profile so the UI can color/prefix as needed.
    """
    with _console_log_lock:
        # Filter by idx rather than slicing. Since the log is append-only
        # and idx is monotonically increasing, we can binary-search for
        # the first entry with idx > since, but a linear scan is fine
        # for 5000 entries and far simpler to reason about.
        result = []
        max_idx_in_buffer = 0
        for entry in _console_log:
            ent_idx = entry.get("idx", 0)
            if ent_idx > max_idx_in_buffer:
                max_idx_in_buffer = ent_idx
            if ent_idx > since:
                result.append(entry)
                if len(result) >= max_lines:
                    break
        # If the buffer has no entries at all, max_idx_in_buffer is 0;
        # use the caller's `since` as next so we don't appear to roll
        # backwards.
        next_since = max(since, result[-1]["idx"]) if result else since
        return {
            "lines":  result,
            "total":  len(_console_log),
            "next":   next_since,
        }


def _stream_output(proc, profile_name=""):
    """Read server stdout/stderr and feed to console, tagged with profile.
    Also tracks last-seen-output time for health monitoring and updates
    the per-profile online-players set on join/leave events."""
    for line in iter(proc.stdout.readline, b''):
        decoded = line.decode("utf-8", errors="replace")
        level   = "info"
        if "[WARN]"  in decoded or "WARN"  in decoded: level = "warn"
        if "[ERROR]" in decoded or "ERROR" in decoded: level = "error"
        if "Done ("  in decoded:                        level = "success"
        _log_console(decoded, level, profile=profile_name)
        if profile_name:
            _last_console_seen[profile_name] = datetime.datetime.now()
            # Update per-profile online players on join/leave/disconnect.
            # This is the authoritative source — it sees every event as
            # it streams in, immune to log-buffer trimming.
            _update_online_players_from_line(decoded, profile_name)
    proc.stdout.close()


def start_server():
    profile  = get_active_profile()
    name     = profile.get("name", "")
    ptype    = get_profile_type(profile)
    with _server_lock:
        proc = _processes.get(name)
        if proc and proc.poll() is None:
            return {"success": False, "reason": f"'{name}' is already running"}

        server_d = SERVER_DIR()
        if not server_d or not os.path.exists(server_d):
            return {"success": False, "reason": f"Server directory not found: {server_d}"}

        # ─── Build launch command based on profile type ─────────────────────
        if ptype == "bedrock":
            # Bedrock: native executable, no Java/JVM. Just run the .exe.
            exe_name = profile.get("server_exe", "bedrock_server.exe")
            exe_path = exe_name if os.path.isabs(exe_name) else os.path.join(server_d, exe_name)
            if not os.path.exists(exe_path):
                return {"success": False, "reason": f"Bedrock executable not found: {exe_path}"}
            cmd = [exe_path]
        else:
            # Java/Fabric (default): classic java -jar with G1GC args
            java     = profile.get("java_path", JAVA_PATH())
            jar      = SERVER_JAR()
            ram_min  = profile.get("ram_min", "2G")
            ram_max  = profile.get("ram_max", "8G")
            jvm      = profile.get("jvm_args", DEFAULT_PROFILE["jvm_args"])

            if not os.path.exists(jar):
                return {"success": False, "reason": f"Server jar not found: {jar}"}
            if not os.path.exists(java):
                return {"success": False, "reason": f"Java not found: {java}"}

            cmd = [java, f"-Xms{ram_min}", f"-Xmx{ram_max}"] + jvm.split() + ["-jar", jar, "nogui"]

        _log_console(f"Starting '{name}': {' '.join(cmd[:3])} ...", "info")
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=server_d,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.PIPE,
                bufsize=1,
            )
        except Exception as e:
            return {"success": False, "reason": str(e)}

        _processes[name] = proc
        _stop_events[name] = threading.Event()
        _process_start_times[name] = datetime.datetime.now()
        _last_console_seen[name]   = datetime.datetime.now()

        # Stream output in background thread
        t = threading.Thread(target=_stream_output, args=(proc, name), daemon=True)
        t.start()

        start_mod_watcher()  # Start mod folder watcher
        if profile.get("auto_restart", True):
            delay = profile.get("restart_delay", 10)
            threading.Thread(target=_restart_watcher, args=(name, delay), daemon=True).start()

        return {"success": True, "pid": proc.pid}


def stop_server(timeout=30):
    name = get_active_profile().get("name", "")
    ev   = _get_stop_event()
    with _server_lock:
        proc = _processes.get(name)
        if not proc or proc.poll() is not None:
            return {"success": False, "reason": "Server is not running"}
        ev.set()   # Tell watcher not to restart
        _log_console("Sending stop command...", "warn")
        try:
            send_command("stop")
            proc.wait(timeout=timeout)
            _log_console("Server stopped gracefully.", "success")
            _maybe_discord("server_stop", "Server has stopped.", "FoS Kellex — Server Stopped", 0xef4444)
            _clear_online_players_for_profile(name)
            return {"success": True}
        except subprocess.TimeoutExpired:
            _log_console("Stop timed out — killing process.", "error")
            try: proc.kill()
            except Exception: pass
            ev.clear()
            _clear_online_players_for_profile(name)
            return {"success": True, "forced": True}


def kill_server():
    name = get_active_profile().get("name", "")
    ev   = _get_stop_event()
    ev.set()           # Signal watcher FIRST
    time.sleep(0.05)
    with _server_lock:
        proc = _processes.get(name)
        if not proc or proc.poll() is not None:
            ev.clear()
            return {"success": False, "reason": "Server is not running"}
        try:
            proc.kill()
            _log_console("Server process killed.", "error")
        except Exception as e:
            ev.clear()
            return {"success": False, "reason": str(e)}
    ev.clear()
    _clear_online_players_for_profile(name)
    return {"success": True}


def send_command(cmd):
    proc = _get_proc()
    if not proc or proc.poll() is not None:
        return {"success": False, "reason": "Server not running"}
    try:
        proc.stdin.write((cmd + "\n").encode("utf-8"))
        proc.stdin.flush()
        _log_console(f"> {cmd}", "info")
        # If user typed a stop/shutdown command, signal the restart watcher
        # so the server stays stopped instead of being auto-restarted.
        cmd_lower = cmd.strip().lower()
        if cmd_lower in ("stop", "shutdown", "/stop", "/shutdown"):
            ev = _get_stop_event()
            ev.set()
            _log_console("Stop command detected — auto-restart suppressed.", "warn")
        return {"success": True}
    except Exception as e:
        return {"success": False, "reason": str(e)}


def _restart_watcher(profile_name, delay):
    """Background thread — per-profile, watches for unexpected exits."""
    while True:
        time.sleep(1)
        ev = _stop_events.get(profile_name)
        if ev and ev.is_set():
            _log_console(f"Watcher ({profile_name}): intentional stop — no restart.", "info")
            return
        with _server_lock:
            proc = _processes.get(profile_name)
        if proc is None:
            return
        if proc.poll() is not None:
            ev = _stop_events.get(profile_name)
            if ev and ev.is_set():
                _log_console(f"Server '{profile_name}' stopped cleanly.", "info")
                return
            # Look up THIS profile's auto_restart setting, not just the active one
            profiles = load_profiles()
            pdata = next((p for p in profiles if p.get("name") == profile_name), {})
            if not pdata.get("auto_restart", True):
                _log_console(f"Server '{profile_name}' exited. Auto-restart disabled.", "warn")
                return
            _log_console(
                f"Server '{profile_name}' exited unexpectedly (code {proc.returncode}). "
                f"Restarting in {delay}s...", "warn")
            for i in range(delay, 0, -1):
                ev = _stop_events.get(profile_name)
                if ev and ev.is_set():
                    _log_console(f"Restart of '{profile_name}' cancelled.", "info")
                    return
                _log_console(f"'{profile_name}' restart in {i}s...", "warn")
                time.sleep(1)
            ev = _stop_events.get(profile_name)
            if ev and ev.is_set():
                return
            # Restart: temporarily make this the active profile if it isn't already
            current_active = get_active_profile().get("name")
            try:
                if current_active != profile_name:
                    set_active_profile(profile_name)
                start_server()
            finally:
                if current_active != profile_name:
                    set_active_profile(current_active)
            return


def is_server_running():
    """True if the ACTIVE profile's server is running."""
    proc = _get_proc()
    return bool(proc and proc.poll() is None)

def is_profile_running(name):
    """True if the named profile's server is running."""
    with _server_lock:
        proc = _processes.get(name)
    return bool(proc and proc.poll() is None)

def get_running_profiles():
    """List of profile names with live processes."""
    with _server_lock:
        return [n for n, p in _processes.items() if p and p.poll() is None]


def get_server_pid():
    proc = _get_proc()
    if proc and proc.poll() is None:
        return proc.pid
    return None


# ── UTILITIES ─────────────────────────────────────────────────────────────────

def now_str():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def sha512_hash(filepath):
    h = hashlib.sha512()
    with open(filepath, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def modrinth_get(path, params=None):
    url = f"{MODRINTH_API}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=15) as r:
            return json.loads(r.read())
    except Exception:
        return None


def get_disk_usage():
    """Return disk usage stats for the partition where the server lives.
    On Windows we resolve the drive letter; on Linux/Mac we use the server dir
    directly. Falls back to the install folder if SERVER_DIR is invalid."""
    target = SERVER_DIR() or SCRIPT_DIR
    if not os.path.exists(target):
        target = SCRIPT_DIR

    if sys.platform == "win32":
        drive = os.path.splitdrive(target)[0]
        if drive:
            target = drive + "\\"

    try:
        total, used, free = shutil.disk_usage(target)
        return {
            "total_gb": round(total / 1e9, 1),
            "used_gb":  round(used  / 1e9, 1),
            "free_gb":  round(free  / 1e9, 1),
            "pct":      round(used  / total * 100, 1),
        }
    except Exception:
        return None


def get_server_size():
    total = 0
    for dp, _, fns in os.walk(SERVER_DIR()):
        for f in fns:
            try:
                total += os.path.getsize(os.path.join(dp, f))
            except Exception:
                pass
    return round(total / 1e9, 2)


# ── MOD SCANNING ─────────────────────────────────────────────────────────────

def scan_mods(progress_callback=None):
    detect_versions()
    mods_dir = MODS_DIR()
    if not os.path.exists(mods_dir):
        return {"error": f"Mods folder not found: {mods_dir}"}

    # Include disabled mods too
    all_files = []
    for f in os.listdir(mods_dir):
        if f.endswith(".jar") or f.endswith(".jar.disabled"):
            all_files.append(f)
    all_files.sort()

    results = {
        "compatible":      [],
        "has_update":      [],
        "wrong_version":   [],
        "not_on_modrinth": [],
        "disabled":        [],
        "errors":          [],
        "total":           len(all_files),
        "mc_version":      MC_VERSION(),
        "fabric_version":  FABRIC_VERSION(),
        "generated_at":    now_str(),
    }

    for i, jar in enumerate(all_files):
        if progress_callback:
            progress_callback(i + 1, len(all_files), jar)

        is_disabled = jar.endswith(".jar.disabled")
        filepath    = os.path.join(mods_dir, jar)

        if is_disabled:
            results["disabled"].append(jar)
            continue

        try:
            file_hash = sha512_hash(filepath)
        except Exception as e:
            results["errors"].append({"jar": jar, "error": str(e)})
            continue

        data = modrinth_get(f"/version_file/{file_hash}?algorithm=sha512")
        if not data:
            results["not_on_modrinth"].append(jar)
            continue

        project_id    = data.get("project_id")
        installed_ver = data.get("version_number")
        game_versions = data.get("game_versions", [])
        loaders       = data.get("loaders", [])

        proj  = modrinth_get(f"/project/{project_id}")
        name  = proj.get("title", "Unknown") if proj else "Unknown"
        slug  = proj.get("slug", project_id)  if proj else project_id

        latest_data = modrinth_get(f"/project/{project_id}/version", {
            "game_versions": json.dumps([MC_VERSION()]),
            "loaders":       json.dumps([LOADER])
        })

        latest_ver = dl_url = dl_filename = None
        has_target = False

        if latest_data:
            for v in latest_data:
                if MC_VERSION() in v.get("game_versions", []) and LOADER in v.get("loaders", []):
                    latest_ver  = v.get("version_number")
                    files       = [f for f in v.get("files", []) if f.get("primary", False)] or v.get("files", [])
                    dl_filename = files[0]["filename"] if files else None
                    dl_url      = files[0]["url"]      if files else None
                    has_target  = True
                    break

        # Capture client/server side info
        client_side = proj.get("client_side", "unknown") if proj else "unknown"
        server_side = proj.get("server_side", "unknown") if proj else "unknown"

        # Summarise into a simple label
        if client_side == "required" and server_side in ("required","optional"):
            side = "both"
        elif client_side in ("required","optional") and server_side == "unsupported":
            side = "client"
        elif client_side == "unsupported" and server_side in ("required","optional"):
            side = "server"
        elif client_side == "optional":
            side = "client/optional"
        else:
            side = "both"   # safe default

        # File date
        try:
            mtime    = os.path.getmtime(filepath)
            file_date = datetime.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d")
        except Exception:
            file_date = "—"

        entry = {
            "jar": jar, "name": name, "slug": slug,
            "installed_ver": installed_ver, "latest_ver": latest_ver,
            "dl_url": dl_url, "dl_filename": dl_filename,
            "modrinth_url": f"https://modrinth.com/mod/{slug}",
            "client_side": client_side,
            "server_side": server_side,
            "side": side,
            "file_date": file_date,
            "disabled": False,
        }

        is_correct_mc     = MC_VERSION() in game_versions
        is_correct_loader = LOADER in loaders

        if is_correct_mc and is_correct_loader:
            if has_target and latest_ver and latest_ver != installed_ver:
                results["has_update"].append(entry)
            else:
                results["compatible"].append(entry)
        else:
            entry["installed_for"] = ", ".join(game_versions[:2]) if game_versions else "?"
            if has_target:
                results["has_update"].append(entry)
            else:
                results["wrong_version"].append(entry)

    save_scan_cache(results)
    return results


def toggle_mod(jar_filename):
    """Enable or disable a mod by renaming .jar <-> .jar.disabled.
    Accepts either the .jar or .jar.disabled filename, and falls back to a
    case-insensitive search if the exact name isn't present (Windows-safe).
    """
    mods_dir = MODS_DIR()

    # Strip any path components for safety
    jar_filename = os.path.basename(jar_filename or "")
    if not jar_filename:
        return {"success": False, "reason": "Empty filename"}

    # Normalise — strip .disabled if present to get base name
    if jar_filename.endswith(".jar.disabled"):
        base = jar_filename[:-len(".disabled")]
    else:
        base = jar_filename
        if not base.endswith(".jar"):
            base = base + ".jar"

    jar_path      = os.path.join(mods_dir, base)
    disabled_path = os.path.join(mods_dir, base + ".disabled")

    # Case-insensitive fallback if exact match not present
    if not os.path.exists(jar_path) and not os.path.exists(disabled_path):
        try:
            actual_files = os.listdir(mods_dir)
        except Exception:
            actual_files = []
        base_lower = base.lower()
        match_jar      = next((f for f in actual_files if f.lower() == base_lower), None)
        match_disabled = next((f for f in actual_files if f.lower() == base_lower + ".disabled"), None)
        if match_jar:
            base = match_jar
            jar_path      = os.path.join(mods_dir, base)
            disabled_path = os.path.join(mods_dir, base + ".disabled")
        elif match_disabled:
            base = match_disabled[:-len(".disabled")]
            jar_path      = os.path.join(mods_dir, base)
            disabled_path = os.path.join(mods_dir, base + ".disabled")

    if os.path.exists(disabled_path):
        # Currently disabled — enable it
        try:
            os.rename(disabled_path, jar_path)
            return {"success": True, "action": "enabled",
                    "new_name": base, "old_name": base + ".disabled"}
        except Exception as e:
            return {"success": False, "reason": f"Rename failed: {e}"}
    elif os.path.exists(jar_path):
        # Currently enabled — disable it
        try:
            os.rename(jar_path, disabled_path)
            return {"success": True, "action": "disabled",
                    "new_name": base + ".disabled", "old_name": base}
        except Exception as e:
            return {"success": False, "reason": f"Rename failed: {e}"}
    else:
        return {"success": False,
                "reason": f"File not found: {base} (checked both .jar and .jar.disabled in {mods_dir})"}


def remove_mod(jar_filename):
    path = os.path.join(MODS_DIR(), jar_filename)
    if os.path.exists(path):
        os.remove(path)
        return True
    return False


def update_mod(slug, dl_url, dl_filename, old_jar):
    """Download new version alongside old one.
    If server is running the old jar is locked — rename old to .jar.delete
    so it gets cleaned up on next startup without needing file access now.
    """
    mods     = MODS_DIR()
    dest     = os.path.join(mods, dl_filename)
    old_path = os.path.join(mods, old_jar)
    try:
        _log_console(f"Updating {slug} → {dl_filename}...", "info")
        # Download new version
        urllib.request.urlretrieve(dl_url, dest)
        # Try to remove old file — may be locked if server is running
        if os.path.exists(old_path) and old_jar != dl_filename:
            try:
                os.remove(old_path)
                _log_console(f"Removed old {old_jar}", "info")
            except OSError:
                # File is locked (server running) — mark for cleanup on restart
                delete_marker = old_path + ".delete"
                try:
                    os.rename(old_path, delete_marker)
                    _log_console(
                        f"Old {old_jar} is locked — marked for cleanup on restart "
                        f"(renamed to .delete)", "warn")
                except OSError:
                    # Can't even rename — just leave it, new version is already downloaded
                    _log_console(
                        f"Note: Old {old_jar} is locked by server. "
                        f"New version downloaded. Remove old file after restarting server.", "warn")
        _log_console(f"Updated {slug} successfully.", "success")
        # Invalidate the cached scan so the UI re-fetches fresh data
        try:
            if os.path.exists(_scan_cache_file):
                os.remove(_scan_cache_file)
        except Exception:
            pass
        return True
    except Exception as e:
        _log_console(f"Update failed for {slug}: {e}", "error")
        # Clean up partial download
        if os.path.exists(dest) and dest != old_path:
            try: os.remove(dest)
            except: pass
        return False


def cleanup_delete_markers():
    """Called on server start — removes any .jar.delete files left from updates."""
    mods = MODS_DIR()
    if not os.path.exists(mods):
        return
    cleaned = []
    for fn in os.listdir(mods):
        if fn.endswith(".jar.delete"):
            path = os.path.join(mods, fn)
            try:
                os.remove(path)
                cleaned.append(fn)
                _log_console(f"Cleaned up: {fn}", "info")
            except Exception as e:
                _log_console(f"Could not clean {fn}: {e}", "warn")
    if cleaned:
        _log_console(f"Cleaned up {len(cleaned)} pending update file(s).", "success")


def update_all_mods(mods_list):
    """Update multiple mods at once. mods_list is [{slug,dl_url,dl_filename,old_jar}]"""
    results = {"success": [], "failed": []}
    for m in mods_list:
        ok = update_mod(m["slug"], m["dl_url"], m["dl_filename"], m["old_jar"])
        if ok:
            results["success"].append(m["slug"])
        else:
            results["failed"].append(m["slug"])
    return results


# ── MOD SEARCH + INSTALL ──────────────────────────────────────────────────────

def search_mods(query, limit=30, categories=None, sort="relevance",
               loader=None, version=None, env=None, offset=0):
    detect_versions()
    use_loader  = loader  or LOADER
    use_version = version or MC_VERSION()

    facets = [
        [f"versions:{use_version}"],
        ["project_type:mod"],
        [f"categories:{use_loader}"],
    ]
    if categories:
        for cat in categories:
            facets.append([f"categories:{cat}"])

    # Environment filter
    if env == "client":
        facets.append(["client_side:required", "client_side:optional"])
    elif env == "server":
        facets.append(["server_side:required", "server_side:optional"])
    elif env == "both":
        facets.append(["client_side:required", "client_side:optional"])
        facets.append(["server_side:required", "server_side:optional"])

    params = {
        "query":  query,
        "facets": json.dumps(facets),
        "limit":  min(limit, 100),
        "offset": offset,
        "index":  sort,
    }
    data = modrinth_get("/search", params)
    if not data:
        return []
    return [{
        "slug":        h.get("slug"),
        "name":        h.get("title"),
        "description": h.get("description"),
        "downloads":   h.get("downloads", 0),
        "follows":     h.get("follows", 0),
        "icon":        h.get("icon_url"),
        "url":         f"https://modrinth.com/mod/{h.get('slug')}",
        "categories":  h.get("categories", []),
        "updated":     h.get("date_modified", ""),
    } for h in data.get("hits", [])]


def get_mod_dependencies(slug):
    detect_versions()
    data = modrinth_get(f"/project/{slug}/version", {
        "game_versions": json.dumps([MC_VERSION()]),
        "loaders":       json.dumps([LOADER])
    })
    if not data:
        return []
    deps = []
    for v in data:
        if MC_VERSION() in v.get("game_versions", []) and LOADER in v.get("loaders", []):
            for dep in v.get("dependencies", []):
                if dep.get("dependency_type") == "required":
                    dep_id = dep.get("project_id")
                    if dep_id:
                        proj = modrinth_get(f"/project/{dep_id}")
                        if proj:
                            deps.append({
                                "slug": proj.get("slug"),
                                "name": proj.get("title"),
                                "url":  f"https://modrinth.com/mod/{proj.get('slug')}"
                            })
            break
    return deps


def get_update_digest():
    """Return a summary of available mod updates for the active profile.

    - Java/Fabric: reads the cached scan_mods() result and summarizes.
      Returns None if no scan has ever been run.
    - Bedrock: returns None (no equivalent for pack updates).

    The cache is the existing last_scan_cache.json — the user can refresh it
    with a normal scan from the Mods page.
    """
    ptype = get_profile_type()
    if ptype != "java-fabric":
        return None

    if not os.path.exists(_scan_cache_file):
        return None

    try:
        with open(_scan_cache_file) as f:
            scan = json.load(f)
    except Exception:
        return None

    has_update    = scan.get("has_update", []) or []
    wrong_version = scan.get("wrong_version", []) or []
    compatible    = scan.get("compatible", []) or []
    scanned_at    = scan.get("generated_at")

    # Compute "days since last scan"
    days_since = None
    if scanned_at:
        try:
            scan_dt = datetime.datetime.strptime(scanned_at, "%Y-%m-%d %H:%M:%S")
            days_since = (datetime.datetime.now() - scan_dt).total_seconds() / 86400.0
        except Exception:
            pass

    return {
        "type":            "java-fabric",
        "updates_count":   len(has_update),
        "wrong_count":     len(wrong_version),
        "ok_count":        len(compatible),
        "total_scanned":   scan.get("total", 0),
        "scanned_at":      scanned_at,
        "days_since_scan": round(days_since, 1) if days_since is not None else None,
        "stale":           days_since is not None and days_since > 7,
    }


def install_mod(slug, include_deps=True):
    detect_versions()
    installed = []
    failed    = []

    def _install(s):
        data = modrinth_get(f"/project/{s}/version", {
            "game_versions": json.dumps([MC_VERSION()]),
            "loaders":       json.dumps([LOADER])
        })
        if not data:
            failed.append({"slug": s, "reason": f"Not found for {MC_VERSION()}/{LOADER}"}); return
        for v in data:
            if MC_VERSION() in v.get("game_versions", []) and LOADER in v.get("loaders", []):
                files    = [f for f in v.get("files", []) if f.get("primary", False)] or v.get("files", [])
                filename = files[0]["filename"] if files else None
                if not filename:
                    failed.append({"slug": s, "reason": "No files"}); return
                dest = os.path.join(MODS_DIR(), filename)
                if os.path.exists(dest):
                    installed.append({"slug": s, "filename": filename, "status": "already_installed"}); return
                try:
                    urllib.request.urlretrieve(files[0]["url"], dest)
                    installed.append({"slug": s, "filename": filename, "status": "downloaded"})
                except Exception as e:
                    failed.append({"slug": s, "reason": str(e)})
                return
        failed.append({"slug": s, "reason": f"No {MC_VERSION()} version"})

    _install(slug)
    if include_deps:
        for dep in get_mod_dependencies(slug):
            dep_slug = dep.get("slug")
            if dep_slug:
                exists = any(dep_slug.lower() in f.lower() for f in os.listdir(MODS_DIR()))
                if not exists:
                    _install(dep_slug)

    return {"installed": installed, "failed": failed}


# ── MODPACK GENERATION ────────────────────────────────────────────────────────

REQUIRED_MODS = [
    ("fabric-api",              "Fabric API",               "Core mod loader API — required to connect"),
    ("client-recipe-fix",       "Client Recipe Fix",        "Prevents recipe crashes on mismatched servers"),
    ("appleskin",               "AppleSkin",                "Shows hunger and saturation values"),
    ("xaeros-minimap",          "Xaero's Minimap",          "In-game minimap for navigation"),
    ("xaeros-world-map",        "Xaero's World Map",        "Full world map"),
    ("waystones-x-xaeros-maps", "Xaero's Maps x Waystones","Links waypoints to your map"),
    ("travelersbackpack",       "Traveler's Backpack",      "Required to see and use backpack items"),
    ("modmenu",                 "Mod Menu",                 "See and configure installed mods"),
    ("spawn-animations",        "Spawn Animations",         "Mobs have animations when they spawn"),
]

RECOMMENDED_MODS = [
    ("sodium",                       "Sodium",                  "Massive performance boost"),
    ("reeses-sodium-options",        "Reese's Sodium Options",  "Better settings UI for Sodium"),
    ("jade",                         "Jade",                    "Shows what you're looking at"),
    ("betterf3",                     "BetterF3",                "Color-coded readable debug screen"),
    ("inventory-profiles-next",      "Inventory Profiles Next", "Auto-sort inventory"),
    ("libipn",                       "libIPN",                  "Required for Inventory Profiles Next"),
    ("continuity",                   "Continuity",              "Connected textures"),
    ("yacl",                         "YetAnotherConfigLib",     "Config UI library"),
    ("explorers-compass",            "Explorer's Compass",      "Locate any biome"),
    ("natures-compass",              "Nature's Compass",        "Locate any structure"),
    ("playeranimator",               "Player Animation Library","Smooth player animations"),
    ("cloth-config",                 "Cloth Config API",        "Config library"),
    ("farmers-delight-refabricated", "Farmer's Delight",        "See new food items properly"),
]


def get_latest_version_for_slug(slug):
    detect_versions()
    data = modrinth_get(f"/project/{slug}/version", {
        "game_versions": json.dumps([MC_VERSION()]),
        "loaders":       json.dumps([LOADER])
    })
    if not data:
        return None
    for v in data:
        if MC_VERSION() in v.get("game_versions", []) and LOADER in v.get("loaders", []):
            proj    = modrinth_get(f"/project/{slug}")
            proj_id = proj.get("id") if proj else slug
            files   = [f for f in v.get("files", []) if f.get("primary", False)] or v.get("files", [])
            return {
                "project_id":     proj_id,
                "version_id":     v.get("id"),
                "version_number": v.get("version_number"),
                "filename":       files[0]["filename"] if files else None,
                "url":            files[0]["url"]      if files else None,
                "hash":           files[0].get("hashes", {}).get("sha512") if files else None,
                "size":           files[0].get("size", 0) if files else 0,
            }
    return None


def generate_mrpack(pack_type="required", output_dir=None):
    detect_versions()
    output_dir = output_dir or SCRIPT_DIR
    mod_list   = REQUIRED_MODS if pack_type == "required" else REQUIRED_MODS + RECOMMENDED_MODS
    pack_name  = f"FoS Kellex — {'Required' if pack_type == 'required' else 'Full'} Pack"
    filename   = f"FoSKellex-{'Required' if pack_type == 'required' else 'Full'}-{MC_VERSION()}.mrpack"
    out_path   = os.path.join(output_dir, filename)

    files  = []
    failed = []

    for slug, name, desc in mod_list:
        v = get_latest_version_for_slug(slug)
        if not v:
            failed.append(name)
            continue
        files.append({
            "path":      f"mods/{v['filename']}",
            "hashes":    {"sha512": v["hash"] or ""},
            "env":       {"client": "required", "server": "unsupported"},
            "downloads": [v["url"]],
            "fileSize":  v["size"],
        })

    index = {
        "formatVersion": 1,
        "game":          "minecraft",
        "versionId":     MC_VERSION(),
        "name":          pack_name,
        "summary":       f"Client modpack for FoS Kellex — MC {MC_VERSION()} / Fabric {FABRIC_VERSION()}. Generated {now_str()}.",
        "files":         files,
        "dependencies":  {"minecraft": MC_VERSION(), "fabric-loader": FABRIC_VERSION()},
    }

    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("modrinth.index.json", json.dumps(index, indent=2))
        zf.writestr("overrides/.gitkeep", "")

    return {
        "success":      True,
        "path":         out_path,
        "filename":     filename,
        "pack_name":    pack_name,
        "mod_count":    len(files),
        "failed":       failed,
        "generated_at": now_str(),
    }


def get_modpack_diff():
    state_path = os.path.join(SCRIPT_DIR, "last_modpack_state.json")
    current    = {}
    if os.path.exists(MODS_DIR()):
        for jar in os.listdir(MODS_DIR()):
            if jar.endswith(".jar"):
                current[jar] = sha512_hash(os.path.join(MODS_DIR(), jar))

    if not os.path.exists(state_path):
        return {"added": list(current.keys()), "removed": [], "updated": [],
                "unchanged": [], "is_first_run": True, "generated_at": now_str()}

    with open(state_path) as f:
        previous = json.load(f)

    return {
        "added":        [k for k in current  if k not in previous],
        "removed":      [k for k in previous if k not in current],
        "updated":      [k for k in current  if k in previous and current[k] != previous[k]],
        "unchanged":    [k for k in current  if k in previous and current[k] == previous[k]],
        "is_first_run": False,
        "generated_at": now_str(),
    }


def save_modpack_state():
    state_path = os.path.join(SCRIPT_DIR, "last_modpack_state.json")
    state      = {}
    if os.path.exists(MODS_DIR()):
        for jar in os.listdir(MODS_DIR()):
            if jar.endswith(".jar"):
                state[jar] = sha512_hash(os.path.join(MODS_DIR(), jar))
    with open(state_path, "w") as f:
        json.dump(state, f, indent=2)
    return state_path


# ── BACKUP ────────────────────────────────────────────────────────────────────

DEFAULT_BACKUP_RETENTION = 7  # number of backups to keep per profile


def get_backup_retention():
    """How many backups to keep for the current profile. Configurable per-profile,
    defaults to DEFAULT_BACKUP_RETENTION."""
    profile = get_active_profile()
    try:
        n = int(profile.get("backup_retention", DEFAULT_BACKUP_RETENTION))
        return max(1, min(n, 50))  # clamp to sane range
    except Exception:
        return DEFAULT_BACKUP_RETENTION


def _run_backup_java(backup_dir, progress_callback):
    """Java/Fabric backup: world folders + key files + mods list."""
    for name in ["world", "world_nether", "world_the_end"]:
        src = os.path.join(SERVER_DIR(), name)
        if os.path.exists(src):
            if progress_callback: progress_callback(f"Backing up {name}...")
            shutil.copytree(src, os.path.join(backup_dir, name))

    for fname in ["server.properties", "whitelist.json", "ops.json",
                  "banned-players.json", "banned-ips.json", "eula.txt"]:
        src = os.path.join(SERVER_DIR(), fname)
        if os.path.exists(src):
            shutil.copy2(src, backup_dir)

    geyser_src = os.path.join(CONFIG_DIR(), "geyser-fabric")
    if os.path.exists(geyser_src):
        shutil.copytree(geyser_src, os.path.join(backup_dir, "geyser-config"))

    if os.path.isdir(MODS_DIR()):
        mods = sorted([f for f in os.listdir(MODS_DIR()) if f.endswith(".jar")])
        with open(os.path.join(backup_dir, "installed_mods.txt"), "w") as f:
            f.write(f"Generated: {now_str()}\nMC: {MC_VERSION()} / Fabric: {FABRIC_VERSION()}\n\n")
            f.write("\n".join(mods))


def _run_backup_bedrock(backup_dir, progress_callback):
    """Bedrock backup: active world folder + properties + allowlist + packs list."""
    if progress_callback: progress_callback("Backing up active world...")

    # The world lives at <server>/worlds/<level-name>/
    worlds_root = os.path.join(SERVER_DIR(), "worlds")
    if os.path.isdir(worlds_root):
        target_worlds = os.path.join(backup_dir, "worlds")
        os.makedirs(target_worlds, exist_ok=True)
        for entry in os.listdir(worlds_root):
            src = os.path.join(worlds_root, entry)
            if os.path.isdir(src):
                if progress_callback: progress_callback(f"Backing up world {entry}...")
                shutil.copytree(src, os.path.join(target_worlds, entry))

    for fname in ["server.properties", "allowlist.json", "permissions.json",
                  "Dedicated_Server.txt"]:
        src = os.path.join(SERVER_DIR(), fname)
        if os.path.exists(src):
            shutil.copy2(src, backup_dir)

    # Snapshot installed packs (file list, not the actual pack data — that's
    # part of the install and the user can reinstall them.)
    try:
        info = list_bedrock_packs()
        with open(os.path.join(backup_dir, "installed_packs.txt"), "w") as f:
            f.write(f"Generated: {now_str()}\n")
            f.write(f"Server version: {detect_bedrock_version() or _bedrock_version_from_folder() or 'unknown'}\n\n")
            for kind in ("resource", "behavior"):
                packs = info.get(kind, [])
                if not packs: continue
                f.write(f"=== {kind.upper()} PACKS ===\n")
                for p in packs:
                    name = p.get("alias") or p.get("name") or p.get("folder")
                    state = "enabled" if p.get("enabled") else "disabled"
                    f.write(f"  - {name} v{'.'.join(map(str, p.get('version', [])))} [{state}] {p.get('uuid','')}\n")
                f.write("\n")
    except Exception as e:
        print(f"[backup] Could not snapshot packs: {e}")


def run_backup(progress_callback=None):
    """Type-aware backup. Calls the Java or Bedrock helper based on profile type."""
    timestamp  = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = os.path.join(BACKUP_ROOT(), f"backup_{timestamp}")
    os.makedirs(backup_dir, exist_ok=True)

    ptype = get_profile_type()
    profile = get_active_profile()
    if ptype == "bedrock":
        _run_backup_bedrock(backup_dir, progress_callback)
    else:
        _run_backup_java(backup_dir, progress_callback)

    # Write metadata so restore can verify type and origin without inferring
    try:
        meta = {
            "profile_name":  profile.get("name", "Unknown"),
            "profile_type":  ptype,
            "server_dir":    SERVER_DIR(),
            "timestamp":     timestamp,
            "generated_at":  now_str(),
            "mc_version":    MC_VERSION() if ptype == "java-fabric" else None,
            "fabric_version": FABRIC_VERSION() if ptype == "java-fabric" else None,
            "bedrock_version": (detect_bedrock_version() or _bedrock_version_from_folder()) if ptype == "bedrock" else None,
        }
        with open(os.path.join(backup_dir, "backup_info.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2)
    except Exception as e:
        print(f"[backup] Could not write metadata: {e}")

    # Rotation — keep last N backups
    retention = get_backup_retention()
    all_backups = sorted(glob.glob(os.path.join(BACKUP_ROOT(), "backup_*")))
    while len(all_backups) > retention:
        try:
            shutil.rmtree(all_backups.pop(0))
        except Exception as e:
            print(f"[backup] Could not remove old backup: {e}")
            break

    profile_name = get_active_profile().get("name", "FoS Kellex")
    _maybe_discord("backup_done",
                   f"Backup complete: {os.path.basename(backup_dir)}",
                   f"{profile_name} — Backup Done", 0x3282ff)
    return {"success":      True,
            "location":     backup_dir,
            "timestamp":    timestamp,
            "type":         ptype,
            "retention":    retention,
            "generated_at": now_str()}


def detect_backup_type(backup_path):
    """Detect whether a backup folder is Java or Bedrock by examining its
    contents. Prefers backup_info.json metadata when present; falls back to
    folder structure inspection for old backups that don't have metadata.

    Returns: "java-fabric", "bedrock", or "unknown".
    """
    if not backup_path or not os.path.isdir(backup_path):
        return "unknown"

    # New backups have explicit metadata
    meta_path = os.path.join(backup_path, "backup_info.json")
    if os.path.exists(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            t = meta.get("profile_type")
            if t in ("java-fabric", "bedrock"):
                return t
        except Exception:
            pass

    # Fall back to folder structure inspection
    has_java_worlds    = any(os.path.isdir(os.path.join(backup_path, w))
                             for w in ("world", "world_nether", "world_the_end"))
    has_bedrock_worlds = os.path.isdir(os.path.join(backup_path, "worlds"))
    if has_java_worlds and not has_bedrock_worlds:
        return "java-fabric"
    if has_bedrock_worlds and not has_java_worlds:
        return "bedrock"
    return "unknown"


def read_backup_metadata(backup_path):
    """Read backup_info.json if present. Returns dict or None.
    Always-present fields are filled in even for old backups."""
    info = {
        "profile_name":  None,
        "profile_type":  detect_backup_type(backup_path),
        "timestamp":     os.path.basename(backup_path).replace("backup_", ""),
        "generated_at":  None,
        "has_metadata":  False,
    }
    meta_path = os.path.join(backup_path, "backup_info.json")
    if os.path.exists(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            info.update(meta)
            info["has_metadata"] = True
        except Exception:
            pass
    return info


def _restore_java_world_only(backup_path, server_dir, progress_callback):
    """Move current world folders aside, copy backup world folders in."""
    moved = []
    restored = []
    skipped = []

    for name in ["world", "world_nether", "world_the_end"]:
        src = os.path.join(backup_path, name)
        if not os.path.isdir(src):
            skipped.append({"name": name, "reason": "Not in backup"})
            continue
        dst = os.path.join(server_dir, name)
        if progress_callback: progress_callback(f"Restoring {name}...")
        try:
            shutil.copytree(src, dst)
            restored.append(name)
        except Exception as e:
            return {"success": False, "reason": f"Failed to restore {name}: {e}",
                    "moved": moved, "restored": restored}
    return {"success": True, "restored": restored, "skipped": skipped}


def _restore_java_full(backup_path, server_dir, progress_callback):
    """Restore world folders + config files (server.properties, whitelist, etc.)."""
    result = _restore_java_world_only(backup_path, server_dir, progress_callback)
    if not result.get("success"):
        return result
    restored_files = []
    for fname in ["server.properties", "whitelist.json", "ops.json",
                  "banned-players.json", "banned-ips.json", "eula.txt"]:
        src = os.path.join(backup_path, fname)
        if not os.path.exists(src):
            continue
        try:
            if progress_callback: progress_callback(f"Restoring {fname}...")
            shutil.copy2(src, os.path.join(server_dir, fname))
            restored_files.append(fname)
        except Exception as e:
            print(f"[restore] Could not restore {fname}: {e}")

    geyser_src = os.path.join(backup_path, "geyser-config")
    if os.path.isdir(geyser_src):
        geyser_dst = os.path.join(CONFIG_DIR(), "geyser-fabric")
        try:
            if progress_callback: progress_callback("Restoring Geyser config...")
            # Remove existing first since copytree wants empty target
            if os.path.exists(geyser_dst):
                shutil.rmtree(geyser_dst, ignore_errors=True)
            shutil.copytree(geyser_src, geyser_dst)
            restored_files.append("geyser-fabric/")
        except Exception as e:
            print(f"[restore] Could not restore geyser config: {e}")

    result["restored_files"] = restored_files
    return result


def _restore_bedrock_world_only(backup_path, server_dir, progress_callback):
    """Restore Bedrock worlds/ folder. Backup may have multiple worlds inside."""
    src_worlds = os.path.join(backup_path, "worlds")
    if not os.path.isdir(src_worlds):
        return {"success": False, "reason": "Backup has no worlds/ folder"}

    dst_worlds = os.path.join(server_dir, "worlds")
    restored = []
    try:
        os.makedirs(dst_worlds, exist_ok=True)
        for world_name in os.listdir(src_worlds):
            src = os.path.join(src_worlds, world_name)
            if not os.path.isdir(src):
                continue
            dst = os.path.join(dst_worlds, world_name)
            if progress_callback: progress_callback(f"Restoring world {world_name}...")
            shutil.copytree(src, dst)
            restored.append(world_name)
        return {"success": True, "restored": restored, "skipped": []}
    except Exception as e:
        return {"success": False, "reason": f"Failed: {e}", "restored": restored}


def _restore_bedrock_full(backup_path, server_dir, progress_callback):
    """Restore worlds/ + config files (server.properties, allowlist, etc.)."""
    result = _restore_bedrock_world_only(backup_path, server_dir, progress_callback)
    if not result.get("success"):
        return result
    restored_files = []
    for fname in ["server.properties", "allowlist.json", "permissions.json",
                  "Dedicated_Server.txt"]:
        src = os.path.join(backup_path, fname)
        if not os.path.exists(src):
            continue
        try:
            if progress_callback: progress_callback(f"Restoring {fname}...")
            shutil.copy2(src, os.path.join(server_dir, fname))
            restored_files.append(fname)
        except Exception as e:
            print(f"[restore] Could not restore {fname}: {e}")
    result["restored_files"] = restored_files
    return result


def _make_pre_restore_safety_backup(server_dir, profile_type, progress_callback):
    """Before overwriting world files, move the current world(s) aside to a
    timestamped folder. Lets the user roll back manually if the restore reveals
    something wrong. Returns the safety folder path.
    """
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    safety_dir = os.path.join(server_dir, f".kellex_pre_restore_{ts}")
    os.makedirs(safety_dir, exist_ok=True)

    if profile_type == "bedrock":
        worlds_root = os.path.join(server_dir, "worlds")
        if os.path.isdir(worlds_root):
            if progress_callback: progress_callback("Backing up current world(s) for safety...")
            shutil.move(worlds_root, os.path.join(safety_dir, "worlds"))
    else:
        for name in ["world", "world_nether", "world_the_end"]:
            src = os.path.join(server_dir, name)
            if os.path.isdir(src):
                if progress_callback: progress_callback(f"Saving current {name} for safety...")
                shutil.move(src, os.path.join(safety_dir, name))

    return safety_dir


def restore_backup(backup_path, mode="world_only", skip_safety_backup=False, progress_callback=None):
    """Restore a backup into the live server folder.

    Critical safety constraints:
    - Server must NOT be running for the active profile
    - Backup's profile_type must match the active profile's type
    - Current world is moved to a .kellex_pre_restore_<timestamp>/ safety
      folder (unless skip_safety_backup=True; not recommended)

    mode: "world_only" (default) restores just world folders.
          "full" also restores server.properties, whitelist, ops, etc.

    Returns: {"success", "reason", "safety_backup", "restored", "skipped",
              "restored_files"}.
    """
    # Validate inputs
    if not backup_path or not os.path.isdir(backup_path):
        return {"success": False, "reason": "Backup folder not found: " + str(backup_path)}

    backup_type = detect_backup_type(backup_path)
    if backup_type == "unknown":
        return {"success": False, "reason": "Could not identify backup type (no world folders found)"}

    server_dir = SERVER_DIR()
    if not server_dir or not os.path.isdir(server_dir):
        return {"success": False, "reason": "Active server directory not found"}

    active_type = get_profile_type()
    if active_type != backup_type:
        return {"success": False,
                "reason": f"Backup is {backup_type} but active profile is {active_type}. Switch profiles first."}

    if is_server_running():
        return {"success": False,
                "reason": "Server is running. Stop it first, then retry the restore."}

    # Safety guard: refuse if backup_path isn't under BACKUP_ROOT or its parent.
    # We allow the parent so legacy backups (flat layout, pre-v9.11.0) can still
    # be restored. The parent itself is just the user's configured backup folder
    # — there's nothing more privileged about it. We still refuse anything
    # arbitrary outside the configured backup area.
    try:
        real_backup = os.path.realpath(backup_path)
        real_root   = os.path.realpath(BACKUP_ROOT())   if BACKUP_ROOT()   else None
        real_parent = os.path.realpath(BACKUP_PARENT()) if BACKUP_PARENT() else None
        in_root   = real_root   and real_backup.startswith(real_root)
        in_parent = real_parent and real_backup.startswith(real_parent)
        if not (in_root or in_parent):
            return {"success": False, "reason": "Backup path is outside the configured backup folder"}
    except Exception:
        pass

    # Make safety backup of current world
    safety_dir = None
    if not skip_safety_backup:
        try:
            safety_dir = _make_pre_restore_safety_backup(
                server_dir, active_type, progress_callback)
        except Exception as e:
            return {"success": False,
                    "reason": f"Could not create safety backup of current state: {e}"}

    # Run the restore
    try:
        if active_type == "bedrock":
            if mode == "full":
                result = _restore_bedrock_full(backup_path, server_dir, progress_callback)
            else:
                result = _restore_bedrock_world_only(backup_path, server_dir, progress_callback)
        else:
            if mode == "full":
                result = _restore_java_full(backup_path, server_dir, progress_callback)
            else:
                result = _restore_java_world_only(backup_path, server_dir, progress_callback)
    except Exception as e:
        result = {"success": False, "reason": "Restore failed: " + str(e)}

    result["safety_backup"] = safety_dir
    result["backup_path"]   = backup_path
    result["mode"]          = mode
    result["type"]          = active_type
    return result


def list_pre_restore_safety_backups():
    """List .kellex_pre_restore_* folders in the server dir.
    These are the per-restore safety backups, lets the UI offer manual rollback."""
    server_dir = SERVER_DIR()
    if not server_dir or not os.path.isdir(server_dir):
        return []
    out = []
    for entry in sorted(os.listdir(server_dir), reverse=True):
        if not entry.startswith(".kellex_pre_restore_"):
            continue
        full = os.path.join(server_dir, entry)
        if not os.path.isdir(full):
            continue
        try:
            ts = entry.replace(".kellex_pre_restore_", "")
            size_bytes = 0
            for dp, _, fns in os.walk(full):
                for f in fns:
                    try:
                        size_bytes += os.path.getsize(os.path.join(dp, f))
                    except OSError:
                        pass
            out.append({
                "name":      entry,
                "path":      full,
                "timestamp": ts,
                "size_mb":   round(size_bytes / 1e6, 1),
            })
        except Exception:
            pass
    return out


def reveal_safety_backup(path):
    """Open a .kellex_pre_restore_* folder in the OS file manager.

    Refuses anything that isn't inside the active profile's server_dir and
    doesn't have the expected prefix. We're stricter here than for normal
    backups because these folders hold the literal state right before a
    restore — opening or moving the wrong one could lose data.
    """
    if not path:
        return {"success": False, "reason": "Path required"}
    server_dir = SERVER_DIR()
    if not server_dir:
        return {"success": False, "reason": "No active server directory"}
    try:
        real_path = os.path.realpath(path)
        real_server = os.path.realpath(server_dir)
        if not real_path.startswith(real_server):
            return {"success": False, "reason": "Path is outside the server directory"}
    except Exception:
        return {"success": False, "reason": "Could not validate path"}
    if not os.path.basename(real_path).startswith(".kellex_pre_restore_"):
        return {"success": False, "reason": "Not a pre-restore safety folder"}
    if not os.path.isdir(real_path):
        return {"success": False, "reason": "Folder doesn't exist"}
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", os.path.normpath(real_path)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", real_path])
        else:
            subprocess.Popen(["xdg-open", real_path])
        return {"success": True, "path": real_path}
    except Exception as e:
        return {"success": False, "reason": str(e)}



def list_backups():
    """List backups for the active profile.

    Scans the per-profile subfolder first (BACKUP_ROOT). For backwards
    compatibility with backups created before per-profile subfolders existed,
    also scans the parent folder for backup_* entries that aren't a
    profile subfolder themselves — these legacy backups remain visible and
    restorable until retention rotates them out.
    """
    backups = []
    seen_paths = set()

    # Per-profile subfolder (current layout)
    root = BACKUP_ROOT()
    if os.path.isdir(root):
        for d in glob.glob(os.path.join(root, "backup_*")):
            seen_paths.add(os.path.realpath(d))

    # Parent folder (legacy flat layout). Only include entries that look
    # like backup_* AND aren't directories that contain other backups
    # (i.e. not themselves a per-profile subfolder).
    parent = BACKUP_PARENT()
    if os.path.isdir(parent) and parent != root:
        for d in glob.glob(os.path.join(parent, "backup_*")):
            real = os.path.realpath(d)
            if real in seen_paths:
                continue
            seen_paths.add(real)

    for d in sorted(seen_paths, reverse=True):
        try:
            size      = sum(os.path.getsize(os.path.join(dp, f))
                            for dp, dn, fns in os.walk(d) for f in fns)
            mods_file = os.path.join(d, "installed_mods.txt")
            lines     = open(mods_file).readlines() if os.path.exists(mods_file) else []
            mod_count = max(0, len(lines) - 3)

            # Read metadata if available — surfaces origin profile/type in the UI
            meta_path = os.path.join(d, "backup_info.json")
            profile_name = None
            profile_type = None
            if os.path.exists(meta_path):
                try:
                    with open(meta_path) as f:
                        meta = json.load(f)
                    profile_name = meta.get("profile_name")
                    profile_type = meta.get("profile_type")
                except Exception:
                    pass

            # Flag legacy backups that aren't in the per-profile subfolder
            is_legacy = root and not os.path.realpath(d).startswith(os.path.realpath(root))

            backups.append({
                "name":         os.path.basename(d),
                "path":         d,
                "size_mb":      round(size / 1e6, 1),
                "mod_count":    mod_count,
                "date":         os.path.basename(d).replace("backup_", ""),
                "profile_name": profile_name,
                "profile_type": profile_type,
                "is_legacy":    is_legacy,
            })
        except Exception:
            pass
    return backups


# ── PLAYER MANAGEMENT ─────────────────────────────────────────────────────────

def _load_json_file(filename):
    path = os.path.join(SERVER_DIR(), filename)
    if not os.path.exists(path):
        return []
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return []


def _save_json_file(filename, data):
    path = os.path.join(SERVER_DIR(), filename)
    with open(path, "w") as f:
        json.dump(data, f, indent=2)


def lookup_java_uuid(username):
    try:
        url = f"https://api.mojang.com/users/profiles/minecraft/{username}"
        with urllib.request.urlopen(url, timeout=10) as r:
            data = json.loads(r.read())
            raw  = data.get("id", "")
            if len(raw) == 32:
                return f"{raw[:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:]}"
    except Exception:
        pass
    return None


# Whitelist
def _list_filename():
    """Return the correct list filename based on the active profile's type.
    Java uses 'whitelist.json'; Bedrock uses 'allowlist.json'."""
    return "allowlist.json" if get_profile_type() == "bedrock" else "whitelist.json"

def get_whitelist():    return _load_json_file(_list_filename())
def save_whitelist(e):  _save_json_file(_list_filename(), e)

def add_to_whitelist(username, uuid=None, is_bedrock=False):
    """Add a player to the active profile's allow/whitelist file.

    For a Bedrock SERVER profile (server type), the file is allowlist.json
    with Bedrock-shaped entries. The `is_bedrock` parameter here historically
    referred to whether the *player* is a Bedrock client connecting to a
    *Java* server (via Floodgate) and gets a leading dot in the name. We keep
    that behaviour but ALSO write Bedrock-server-shaped JSON when the active
    profile is itself a Bedrock server.
    """
    is_bedrock_server = get_profile_type() == "bedrock"
    entries = get_whitelist()
    if is_bedrock_server:
        # Bedrock server: name only (no leading dot), allowlist.json shape
        name = username
        if any(e.get("name", "").lower() == name.lower() for e in entries):
            return {"success": False, "reason": "Already on allowlist"}
        entries.append({"ignoresPlayerLimit": False, "name": name, "xuid": ""})
        save_whitelist(entries)
        return {"success": True, "name": name}
    # Java server (existing behaviour)
    name = f".{username.lstrip('.')}" if is_bedrock else username
    if any(e.get("name", "").lower() == name.lower() for e in entries):
        return {"success": False, "reason": "Already whitelisted"}
    if not is_bedrock and not uuid:
        uuid = lookup_java_uuid(username)
    entries.append({"uuid": uuid or "", "name": name})
    save_whitelist(entries)
    return {"success": True, "name": name, "uuid": uuid}

def remove_from_whitelist(name):
    entries = get_whitelist()
    new     = [e for e in entries if e.get("name", "").lower() != name.lower()]
    if len(new) == len(entries):
        return {"success": False, "reason": "Not found"}
    save_whitelist(new)
    return {"success": True}


# Operators
def get_ops():    return _load_json_file("ops.json")
def save_ops(e):  _save_json_file("ops.json", e)

def add_op(username, level=4):
    ops  = get_ops()
    uuid = lookup_java_uuid(username)
    if any(o.get("name", "").lower() == username.lower() for o in ops):
        return {"success": False, "reason": "Already an operator"}
    ops.append({"uuid": uuid or "", "name": username, "level": level, "bypassesPlayerLimit": False})
    save_ops(ops)
    if is_server_running():
        send_command(f"op {username}")
    return {"success": True, "name": username}

def remove_op(username):
    ops = get_ops()
    new = [o for o in ops if o.get("name", "").lower() != username.lower()]
    if len(new) == len(ops):
        return {"success": False, "reason": "Not found"}
    save_ops(new)
    if is_server_running():
        send_command(f"deop {username}")
    return {"success": True}


# Banned Players
def get_banned_players():    return _load_json_file("banned-players.json")
def save_banned_players(e):  _save_json_file("banned-players.json", e)

def ban_player(username, reason="Banned by operator"):
    banned = get_banned_players()
    if any(b.get("name", "").lower() == username.lower() for b in banned):
        return {"success": False, "reason": "Already banned"}
    uuid = lookup_java_uuid(username)
    banned.append({
        "uuid":    uuid or "",
        "name":    username,
        "created": now_str(),
        "source":  "Kellex Manager",
        "expires": "forever",
        "reason":  reason,
    })
    save_banned_players(banned)
    if is_server_running():
        send_command(f"ban {username} {reason}")
    return {"success": True}

def unban_player(username):
    banned = get_banned_players()
    new    = [b for b in banned if b.get("name", "").lower() != username.lower()]
    if len(new) == len(banned):
        return {"success": False, "reason": "Not found"}
    save_banned_players(new)
    if is_server_running():
        send_command(f"pardon {username}")
    return {"success": True}


# Banned IPs
def get_banned_ips():    return _load_json_file("banned-ips.json")
def save_banned_ips(e):  _save_json_file("banned-ips.json", e)

def ban_ip(ip, reason="Banned by operator"):
    banned = get_banned_ips()
    if any(b.get("ip") == ip for b in banned):
        return {"success": False, "reason": "IP already banned"}
    banned.append({
        "ip":      ip,
        "created": now_str(),
        "source":  "Kellex Manager",
        "expires": "forever",
        "reason":  reason,
    })
    save_banned_ips(banned)
    if is_server_running():
        send_command(f"ban-ip {ip} {reason}")
    return {"success": True}

def unban_ip(ip):
    banned = get_banned_ips()
    new    = [b for b in banned if b.get("ip") != ip]
    if len(new) == len(banned):
        return {"success": False, "reason": "Not found"}
    save_banned_ips(new)
    if is_server_running():
        send_command(f"pardon-ip {ip}")
    return {"success": True}


# ── LOGS ──────────────────────────────────────────────────────────────────────

def get_log_stats():
    logs_dir = LOGS_DIR()
    if not os.path.exists(logs_dir):
        return {"total_mb": 0, "file_count": 0, "files": [], "generated_at": now_str()}
    files = []
    total = 0
    for f in sorted(os.listdir(logs_dir), reverse=True):
        path = os.path.join(logs_dir, f)
        size = os.path.getsize(path)
        total += size
        files.append({
            "name":     f,
            "size_kb":  round(size / 1024, 1),
            "modified": datetime.datetime.fromtimestamp(
                        os.path.getmtime(path)).strftime("%Y-%m-%d %H:%M"),
        })
    return {"total_mb": round(total / 1e6, 1), "file_count": len(files),
            "files": files[:20], "generated_at": now_str()}


def clean_logs(keep_days=14):
    logs_dir = LOGS_DIR()
    if not os.path.exists(logs_dir):
        return {"deleted": 0, "freed_mb": 0, "generated_at": now_str()}
    cutoff  = time.time() - (keep_days * 86400)
    deleted = freed = 0
    for f in os.listdir(logs_dir):
        if f == "latest.log": continue
        path = os.path.join(logs_dir, f)
        if os.path.getmtime(path) < cutoff:
            freed += os.path.getsize(path)
            os.remove(path)
            deleted += 1
    return {"deleted": deleted, "freed_mb": round(freed / 1e6, 1), "generated_at": now_str()}


def get_latest_log_tail(lines=200):
    log_path = os.path.join(LOGS_DIR(), "latest.log")
    try:
        with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
            all_lines = f.readlines()
            return "".join(all_lines[-lines:])
    except Exception:
        return ""


def get_player_activity():
    log_path = os.path.join(LOGS_DIR(), "latest.log")
    if not os.path.exists(log_path):
        return []
    events   = []
    join_re  = re.compile(r"\[(\d{2}:\d{2}:\d{2})\].*?(\w+) joined the game")
    leave_re = re.compile(r"\[(\d{2}:\d{2}:\d{2})\].*?(\w+) left the game")
    with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            jm = join_re.search(line)
            if jm: events.append({"player": jm.group(2), "event": "join",  "time": jm.group(1)})
            lm = leave_re.search(line)
            if lm: events.append({"player": lm.group(2), "event": "leave", "time": lm.group(1)})
    return events[-200:]


# ── SERVER PROPERTIES ─────────────────────────────────────────────────────────

def get_server_properties():
    props_path = os.path.join(SERVER_DIR(), "server.properties")
    props = {}
    if os.path.exists(props_path):
        with open(props_path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, _, v = line.partition("=")
                    props[k.strip()] = v.strip()
    return props


def save_server_properties(props):
    props_path = os.path.join(SERVER_DIR(), "server.properties")
    lines      = []
    remaining  = dict(props)
    if os.path.exists(props_path):
        with open(props_path) as f:
            for line in f:
                stripped = line.strip()
                if stripped and not stripped.startswith("#") and "=" in stripped:
                    k = stripped.split("=")[0].strip()
                    if k in remaining:
                        lines.append(f"{k}={remaining.pop(k)}\n")
                    else:
                        lines.append(line)
                else:
                    lines.append(line)
    for k, v in remaining.items():
        lines.append(f"{k}={v}\n")
    with open(props_path, "w") as f:
        f.writelines(lines)


# ── BEDROCK PACK MANAGEMENT ───────────────────────────────────────────────────
#
# Bedrock Dedicated Server has two pack types under the server directory:
#   <server_dir>/resource_packs/<folder>/  -- visual/audio assets
#   <server_dir>/behavior_packs/<folder>/  -- gameplay logic (entities, items, scripts)
#
# Each pack folder contains a manifest.json. The "type" key inside its first
# module entry tells us the pack kind:
#   "resources"   -> resource pack
#   "data" | "client_data" | "script" -> behavior pack
#
# Activation is per-world. The active world's folder contains:
#   worlds/<level-name>/world_resource_packs.json
#   worlds/<level-name>/world_behavior_packs.json
# Each is a list: [{"pack_id": "<uuid>", "version": [1, 0, 0]}, ...]

def get_active_world_path():
    """Return the path to the active world folder based on level-name in
    server.properties. Returns None if not found."""
    try:
        props = get_server_properties()
        level = props.get("level-name", "Bedrock level")
        worlds = os.path.join(SERVER_DIR(), "worlds", level)
        if os.path.isdir(worlds):
            return worlds
    except Exception:
        pass
    return None


def _pack_module_type_to_kind(module_type):
    return "resource" if module_type == "resources" else "behavior"


def _read_pack_manifest(pack_folder):
    """Read manifest.json from a pack folder and return a normalized summary."""
    manifest_path = os.path.join(pack_folder, "manifest.json")
    if not os.path.exists(manifest_path):
        return None
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        header  = manifest.get("header", {}) or {}
        modules = manifest.get("modules", []) or []
        deps    = manifest.get("dependencies", []) or []
        caps    = manifest.get("capabilities", []) or []
        module_type = (modules[0].get("type") if modules else "data") or "data"
        return {
            "name":               header.get("name") or os.path.basename(pack_folder),
            "description":        header.get("description") or "",
            "uuid":               header.get("uuid") or "",
            "version":            header.get("version") or [1, 0, 0],
            "min_engine_version": header.get("min_engine_version") or None,
            "module_type":        module_type,
            "kind":               _pack_module_type_to_kind(module_type),
            "folder":             os.path.basename(pack_folder),
            "path":               pack_folder,
            # Dependencies can reference other packs (by uuid) or just modules
            "dependencies":       [
                {"uuid": d.get("uuid"), "version": d.get("version")}
                for d in deps if isinstance(d, dict)
            ],
            # Capabilities flag experimental features needed (e.g. "experimental_custom_ui")
            "capabilities":       list(caps) if isinstance(caps, list) else [],
        }
    except Exception as e:
        return {
            "name":   os.path.basename(pack_folder),
            "error":  f"manifest parse failed: {e}",
            "folder": os.path.basename(pack_folder),
            "path":   pack_folder,
            "kind":   "unknown",
        }


def _parse_version(v):
    """Convert a version (list or string) to a comparable tuple of ints.
    Returns None if it can't be parsed."""
    try:
        if isinstance(v, list):
            return tuple(int(x) for x in v)
        if isinstance(v, str):
            return tuple(int(x) for x in re.findall(r"\d+", v))
        return None
    except Exception:
        return None


def _server_bedrock_version_tuple():
    """Best-effort: return the server's Bedrock version as a tuple of ints.
    Falls back to None if we can't determine it."""
    try:
        ver = detect_bedrock_version() or _bedrock_version_from_folder()
        return _parse_version(ver)
    except Exception:
        return None


def check_pack_compatibility(pack_info, server_version=None):
    """Compare a pack's manifest details against the server. Returns a dict:
       {compatible: bool, issues: [list of strings], details: {...}}.
    Used at upload time and to annotate pack cards in the listing.
    """
    issues = []
    details = {}
    if not pack_info:
        return {"compatible": False, "issues": ["No pack info"], "details": {}}

    if server_version is None:
        server_version = _server_bedrock_version_tuple()

    # Engine version check
    pack_min = _parse_version(pack_info.get("min_engine_version"))
    details["pack_min_engine"]   = pack_info.get("min_engine_version")
    details["server_version"]    = list(server_version) if server_version else None

    if pack_min and server_version:
        if pack_min > server_version:
            pack_min_str   = ".".join(str(x) for x in pack_min)
            server_str     = ".".join(str(x) for x in server_version)
            issues.append(
                f"Pack requires Bedrock {pack_min_str} but server is {server_str}. "
                f"Pack may not load correctly."
            )
    elif pack_min and not server_version:
        # We have a pack min but no server version; just inform.
        pack_min_str = ".".join(str(x) for x in pack_min)
        details["note"] = f"Pack targets Bedrock {pack_min_str}. Server version unknown."

    # Experimental capabilities
    caps = pack_info.get("capabilities") or []
    if caps:
        details["capabilities"] = caps
        issues.append(
            f"Pack uses experimental features ({', '.join(caps)}). "
            f"Enable matching experimental toggles in world settings."
        )

    # Dependencies
    deps = pack_info.get("dependencies") or []
    if deps:
        # Only flag dependencies that look like other packs (have uuid).
        # Pure module dependencies (between modules in the same pack) are fine.
        pack_deps = [d for d in deps if d.get("uuid")]
        if pack_deps:
            details["dependencies"] = pack_deps

    return {
        "compatible": len(issues) == 0,
        "issues":     issues,
        "details":    details,
    }


# Mojang's bundled Bedrock packs share well-known UUIDs across versions. We
# also fall back to name patterns to catch ones we don't have in the list.
BEDROCK_BUILTIN_UUIDS = {
    "0fba4063-dba1-4281-9b89-ff9390653530",  # Vanilla resource pack
    "66a863ab-ffec-4653-9ea3-bb1a08eaeb40",  # Vanilla 1.21
    "9d63985a-f1c2-4b66-a205-13bf7da8eaa1",  # Vanilla 1.20
    "5da89400-b08e-4c43-95da-7c1c30a3c2a4",  # Vanilla 1.19
    "0ddec5f5-3f1a-4d3f-8e1f-b46c0a3a4b6f",  # Older vanilla
    "f9a3c8de-2b1c-43a2-86c7-19b6e9be39b6",  # Vanilla behavior
    "b1c8c8a8-d92f-4f63-9e9a-7c8c8e6c0c33",  # Vanilla behavior alt
    "4a1ec5ec-cf01-11ec-9d64-0242ac120002",  # Chemistry (education)
    "0d471a17-3a3a-4d2b-9af4-eb1c89bfb6bd",  # Chemistry alt
    "0aaa3a4e-cb84-4bf7-89a8-71e4b66ca4d8",  # Education edition
    "86e7c1eb-c4d8-4c1d-9c1b-3c5d8b2c8a0b",  # Experimental cameras
}

# Name patterns (case-insensitive) for built-in packs
BEDROCK_BUILTIN_NAME_PATTERNS = [
    r"^vanilla(\s|_|$)",
    r"^chemistry(\s|_|$)",
    r"^experimental(\s|_|cameras|$)",
    r"^education(\s|_|edition|$)",
    r"^mursame(\s|$)",      # mob behavior pack shipped with server
]


def _is_builtin_pack(info):
    """Return True if this pack appears to be one of Mojang's bundled defaults."""
    uuid = (info.get("uuid") or "").lower()
    if uuid in BEDROCK_BUILTIN_UUIDS:
        return True
    name = (info.get("name") or "").strip().lower()
    folder = (info.get("folder") or "").strip().lower()
    for pat in BEDROCK_BUILTIN_NAME_PATTERNS:
        if re.match(pat, name) or re.match(pat, folder):
            return True
    return False


# Pack display-name aliases. Stored in the stable data folder so they survive
# updates. Keyed by pack UUID.
PACK_ALIASES_FILE = os.path.join(USER_DATA_DIR, "pack_aliases.json")


def load_pack_aliases():
    if not os.path.exists(PACK_ALIASES_FILE):
        return {}
    try:
        with open(PACK_ALIASES_FILE, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def save_pack_aliases(aliases):
    try:
        with open(PACK_ALIASES_FILE, "w", encoding="utf-8") as f:
            json.dump(aliases, f, indent=2)
        return True
    except Exception as e:
        print(f"[pack_aliases] Failed to save: {e}")
        return False


def set_pack_alias(uuid, alias):
    """Set or clear an alias for a given pack UUID. Empty alias removes it."""
    if not uuid:
        return {"success": False, "reason": "uuid required"}
    aliases = load_pack_aliases()
    alias = (alias or "").strip()
    if alias:
        aliases[uuid] = alias
    else:
        aliases.pop(uuid, None)
    return {"success": save_pack_aliases(aliases), "aliases": aliases}


def list_bedrock_packs():
    """List installed Bedrock packs and whether they're enabled in the active world."""
    server_dir = SERVER_DIR()
    out = {"resource": [], "behavior": [], "world": None, "errors": []}
    if not server_dir or not os.path.isdir(server_dir):
        out["errors"].append(f"Server directory not found: {server_dir}")
        return out

    for kind, sub in [("resource", "resource_packs"), ("behavior", "behavior_packs")]:
        root = os.path.join(server_dir, sub)
        if not os.path.isdir(root):
            continue
        for entry in sorted(os.listdir(root)):
            full = os.path.join(root, entry)
            if not os.path.isdir(full):
                continue
            info = _read_pack_manifest(full)
            if not info:
                continue
            # If the manifest parser couldn't determine the kind, fall back to
            # the folder type (resource_packs/ or behavior_packs/) so the pack
            # still shows up somewhere instead of triggering a KeyError below.
            inferred_kind = info.get("kind")
            if inferred_kind not in ("resource", "behavior"):
                inferred_kind = kind
                info["kind"] = kind
            out[inferred_kind].append(info)

    world = get_active_world_path()
    out["world"] = os.path.basename(world) if world else None
    enabled_uuids = {"resource": set(), "behavior": set()}
    if world:
        for kind, fname in [("resource", "world_resource_packs.json"),
                            ("behavior", "world_behavior_packs.json")]:
            path = os.path.join(world, fname)
            if not os.path.exists(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    entries = json.load(f) or []
                for e in entries:
                    pid = e.get("pack_id")
                    if pid:
                        enabled_uuids[kind].add(pid)
            except Exception as e:
                out["errors"].append(f"Failed to read {fname}: {e}")
    aliases = load_pack_aliases()
    server_v = _server_bedrock_version_tuple()
    for kind in ("resource", "behavior"):
        for pack in out[kind]:
            pack["enabled"] = pack.get("uuid") in enabled_uuids[kind]
            pack["builtin"] = _is_builtin_pack(pack)
            pack["alias"]   = aliases.get(pack.get("uuid") or "", "")
            # Compatibility flags — cheap to compute, useful to show
            compat = check_pack_compatibility(pack, server_version=server_v)
            pack["compatible"] = compat["compatible"]
            pack["compat_issues"] = compat["issues"]
            pack["compat_details"] = compat["details"]
    return out


def _safe_pack_folder_name(name, fallback):
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", (name or "").strip())
    cleaned = cleaned.strip("_") or fallback
    return cleaned[:64]


def install_bedrock_pack(uploaded_path, original_filename):
    """Extract a .mcpack file into the right pack folder under the server dir."""
    import zipfile, tempfile, shutil as _shutil

    server_dir = SERVER_DIR()
    if not server_dir or not os.path.isdir(server_dir):
        return {"success": False, "reason": f"Server directory not found: {server_dir}"}
    if not zipfile.is_zipfile(uploaded_path):
        return {"success": False, "reason": "Not a valid .mcpack file (not a ZIP)"}

    tmp = tempfile.mkdtemp(prefix="kellex_pack_")
    try:
        with zipfile.ZipFile(uploaded_path) as zf:
            zf.extractall(tmp)

        manifest_dir = None
        if os.path.exists(os.path.join(tmp, "manifest.json")):
            manifest_dir = tmp
        else:
            for entry in os.listdir(tmp):
                cand = os.path.join(tmp, entry)
                if os.path.isdir(cand) and os.path.exists(os.path.join(cand, "manifest.json")):
                    manifest_dir = cand
                    break
        if not manifest_dir:
            return {"success": False, "reason": "No manifest.json found in pack"}

        info = _read_pack_manifest(manifest_dir)
        if not info or info.get("error"):
            return {"success": False, "reason": info.get("error", "Could not read manifest")}

        target_root_name = "resource_packs" if info["kind"] == "resource" else "behavior_packs"
        target_root = os.path.join(server_dir, target_root_name)
        os.makedirs(target_root, exist_ok=True)

        base = _safe_pack_folder_name(info["name"], os.path.splitext(original_filename)[0])
        target = os.path.join(target_root, base)
        n = 1
        while os.path.exists(target):
            target = os.path.join(target_root, f"{base}_{n}")
            n += 1

        _shutil.move(manifest_dir, target)
        # Re-read manifest from new location and compute compatibility.
        installed_info = _read_pack_manifest(target) or info
        compat = check_pack_compatibility(installed_info)
        return {
            "success":       True,
            "kind":          info["kind"],
            "name":          info["name"],
            "uuid":          info["uuid"],
            "folder":        os.path.basename(target),
            "compatible":    compat["compatible"],
            "compat_issues": compat["issues"],
        }
    except Exception as e:
        return {"success": False, "reason": str(e)}
    finally:
        try: _shutil.rmtree(tmp, ignore_errors=True)
        except Exception: pass


def _find_pack_manifests_in_dir(root):
    """Recursively find all folders containing a manifest.json under root.

    Returns list of (manifest_dir_absolute, manifest_dir_relative_to_root).
    Used to handle .mcaddon bundles which contain multiple packs in subfolders,
    each with its own manifest.json. Limits recursion to 3 levels to avoid
    pathological zips.
    """
    found = []
    def _walk(d, depth):
        if depth > 3:
            return
        try:
            entries = os.listdir(d)
        except Exception:
            return
        if "manifest.json" in entries:
            found.append((d, os.path.relpath(d, root) if d != root else "."))
            # Don't recurse into a manifest-containing folder — that's the
            # pack root; subfolders inside are the pack's own structure.
            return
        for entry in entries:
            full = os.path.join(d, entry)
            if os.path.isdir(full):
                _walk(full, depth + 1)
    _walk(root, 0)
    return found


def validate_pack_file(uploaded_path, original_filename):
    """Extract a .mcpack or .mcaddon file to a tempdir, find all manifests
    inside, run compatibility checks against the current Bedrock server, and
    return a structured report. Does NOT install — caller can preview, then
    decide whether to call install_pack_file.

    The tempdir path is returned in the report so the caller can pass it back
    to install_pack_file to avoid re-extracting. Caller is responsible for
    invoking cleanup_pack_temp(tmpdir) when done (whether installing or
    cancelling).

    Returns:
        {
          "success":      True/False,
          "reason":       (on failure) error string,
          "tmpdir":       absolute path of extracted tempdir,
          "filename":     original filename,
          "is_addon":     True if multiple packs detected (.mcaddon style),
          "packs":        [
            {
              "name", "description", "uuid", "version", "kind",
              "module_type", "min_engine_version", "folder_rel",
              "manifest_dir",
              "compat": {"compatible": bool, "issues": [str], "details": {...}},
              "already_installed": bool,   # uuid already present in server
            },
            ...
          ],
          "any_compatible":     True if at least one contained pack is compatible,
          "all_compatible":     True if every contained pack is compatible,
        }
    """
    import zipfile, tempfile

    # Bedrock-only guard — refuse if active profile is Java.
    if not is_bedrock_profile():
        return {"success": False, "reason": "Pack import is for Bedrock profiles only. Switch to a Bedrock profile first."}

    server_dir = SERVER_DIR()
    if not server_dir or not os.path.isdir(server_dir):
        return {"success": False, "reason": "Server directory not found: " + str(server_dir)}

    if not os.path.exists(uploaded_path):
        return {"success": False, "reason": "Uploaded file not found on disk"}
    if not zipfile.is_zipfile(uploaded_path):
        return {"success": False, "reason": "Not a valid pack file (not a ZIP). Expected .mcpack or .mcaddon."}

    tmp = tempfile.mkdtemp(prefix="kellex_pack_validate_")
    try:
        with zipfile.ZipFile(uploaded_path) as zf:
            zf.extractall(tmp)
    except Exception as e:
        cleanup_pack_temp(tmp)
        return {"success": False, "reason": "Extraction failed: " + str(e)}

    manifest_dirs = _find_pack_manifests_in_dir(tmp)
    if not manifest_dirs:
        cleanup_pack_temp(tmp)
        return {"success": False, "reason": "No manifest.json found in pack (file may be corrupt or not a Bedrock pack)"}

    # Get the list of currently-installed packs for duplicate detection
    installed_uuids = set()
    try:
        existing = list_bedrock_packs()
        for kind in ("resource", "behavior"):
            for p in existing.get(kind, []):
                u = (p.get("uuid") or "").lower()
                if u:
                    installed_uuids.add(u)
    except Exception:
        pass

    server_version = _server_bedrock_version_tuple()

    packs = []
    for manifest_dir, rel in manifest_dirs:
        info = _read_pack_manifest(manifest_dir)
        if not info:
            packs.append({
                "name":       os.path.basename(manifest_dir),
                "folder_rel": rel,
                "error":      "Could not read manifest",
                "compat":     {"compatible": False, "issues": ["Manifest unreadable"], "details": {}},
                "already_installed": False,
            })
            continue
        if info.get("error"):
            packs.append({
                "name":       info.get("name") or os.path.basename(manifest_dir),
                "folder_rel": rel,
                "error":      info["error"],
                "compat":     {"compatible": False, "issues": [info["error"]], "details": {}},
                "already_installed": False,
            })
            continue

        compat = check_pack_compatibility(info, server_version=server_version)
        uuid_lower = (info.get("uuid") or "").lower()

        packs.append({
            "name":               info.get("name") or "Unknown pack",
            "description":        info.get("description", ""),
            "uuid":               info.get("uuid", ""),
            "version":            info.get("version", [1, 0, 0]),
            "kind":               info.get("kind", "unknown"),
            "module_type":        info.get("module_type", "data"),
            "min_engine_version": info.get("min_engine_version"),
            "folder_rel":         rel,
            "manifest_dir":       manifest_dir,
            "compat":             compat,
            "already_installed":  uuid_lower in installed_uuids if uuid_lower else False,
        })

    valid_packs = [p for p in packs if not p.get("error")]
    return {
        "success":         True,
        "tmpdir":          tmp,
        "filename":        original_filename,
        "is_addon":        len(manifest_dirs) > 1,
        "packs":           packs,
        "any_compatible":  any(p["compat"]["compatible"] for p in valid_packs),
        "all_compatible":  bool(valid_packs) and all(p["compat"]["compatible"] for p in valid_packs),
    }


def cleanup_pack_temp(tmpdir):
    """Remove a tempdir created by validate_pack_file. Safe to call multiple
    times; silently does nothing if the tempdir no longer exists. Only removes
    directories that look like our temp pattern, to avoid accidentally nuking
    something unrelated if callers pass the wrong path."""
    import shutil as _shutil
    if not tmpdir or not isinstance(tmpdir, str):
        return False
    base = os.path.basename(tmpdir.rstrip(os.sep))
    if not base.startswith("kellex_pack_"):
        return False
    if not os.path.isdir(tmpdir):
        return True
    try:
        _shutil.rmtree(tmpdir, ignore_errors=True)
        return True
    except Exception:
        return False


def install_pack_file(tmpdir, allow_warnings=False):
    """Install packs from a previously-validated tempdir.

    Caller must have first called validate_pack_file. Pass the tmpdir from
    its result. If allow_warnings is False, this refuses to install any pack
    with compat issues. If True, all packs in the bundle are installed
    regardless of compatibility (user has explicitly confirmed they want to
    proceed anyway).

    Always cleans up the tempdir on exit, success or failure.

    Returns:
        {
          "success":   True/False,
          "reason":    (on failure) error string,
          "installed": [
            {"name", "uuid", "kind", "folder", "compatible", "compat_issues"},
            ...
          ],
          "skipped":   [{"name", "reason"}, ...],
        }
    """
    import shutil as _shutil

    # Bedrock-only guard — refuse if active profile changed since validate.
    if not is_bedrock_profile():
        cleanup_pack_temp(tmpdir)
        return {"success": False, "reason": "Active profile is no longer Bedrock. Install aborted."}

    server_dir = SERVER_DIR()
    if not server_dir or not os.path.isdir(server_dir):
        cleanup_pack_temp(tmpdir)
        return {"success": False, "reason": "Server directory not found: " + str(server_dir)}

    if not tmpdir or not os.path.isdir(tmpdir):
        return {"success": False, "reason": "Validated temp folder not found. Re-upload and try again."}

    # Sanity check the tmpdir name matches our prefix — defence against being
    # called with a path the user/UI shouldn't have access to.
    if not os.path.basename(tmpdir.rstrip(os.sep)).startswith("kellex_pack_"):
        return {"success": False, "reason": "Invalid temp folder"}

    try:
        manifest_dirs = _find_pack_manifests_in_dir(tmpdir)
        if not manifest_dirs:
            return {"success": False, "reason": "No manifests found in validated folder (already cleaned up?)"}

        server_version = _server_bedrock_version_tuple()
        installed = []
        skipped   = []

        for manifest_dir, rel in manifest_dirs:
            info = _read_pack_manifest(manifest_dir)
            if not info or info.get("error"):
                skipped.append({
                    "name":   info.get("name", "Unknown") if info else "Unknown",
                    "reason": info.get("error", "Manifest unreadable") if info else "Manifest unreadable",
                })
                continue

            compat = check_pack_compatibility(info, server_version=server_version)
            if not compat["compatible"] and not allow_warnings:
                skipped.append({
                    "name":   info.get("name", "Unknown"),
                    "reason": "Compatibility check failed: " + "; ".join(compat["issues"]),
                })
                continue

            target_root_name = "resource_packs" if info["kind"] == "resource" else "behavior_packs"
            target_root = os.path.join(server_dir, target_root_name)
            os.makedirs(target_root, exist_ok=True)

            base = _safe_pack_folder_name(info["name"], "imported_pack")
            target = os.path.join(target_root, base)
            n = 1
            while os.path.exists(target):
                target = os.path.join(target_root, base + "_" + str(n))
                n += 1

            try:
                _shutil.move(manifest_dir, target)
            except Exception as e:
                skipped.append({
                    "name":   info.get("name", "Unknown"),
                    "reason": "Move failed: " + str(e),
                })
                continue

            installed_info = _read_pack_manifest(target) or info
            installed_compat = check_pack_compatibility(installed_info, server_version=server_version)
            installed.append({
                "name":          installed_info.get("name", info.get("name", "Unknown")),
                "uuid":          installed_info.get("uuid", ""),
                "kind":          installed_info.get("kind", info.get("kind", "unknown")),
                "folder":        os.path.basename(target),
                "compatible":    installed_compat["compatible"],
                "compat_issues": installed_compat["issues"],
            })

        return {
            "success":   True,
            "installed": installed,
            "skipped":   skipped,
        }
    finally:
        cleanup_pack_temp(tmpdir)

def set_bedrock_pack_enabled(uuid, kind, enabled):
    """Add or remove a pack from the active world's pack list."""
    world = get_active_world_path()
    if not world:
        return {"success": False, "reason": "Active world folder not found. Start the server once to generate it."}

    fname = "world_resource_packs.json" if kind == "resource" else "world_behavior_packs.json"
    path  = os.path.join(world, fname)

    entries = []
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                entries = json.load(f) or []
        except Exception:
            entries = []

    pack_version = [1, 0, 0]
    packs = list_bedrock_packs().get(kind, [])
    for p in packs:
        if p.get("uuid") == uuid:
            pack_version = p.get("version") or [1, 0, 0]
            break

    entries = [e for e in entries if e.get("pack_id") != uuid]
    if enabled:
        entries.append({"pack_id": uuid, "version": pack_version})

    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(entries, f, indent=2)
        return {"success": True, "enabled": bool(enabled)}
    except Exception as e:
        return {"success": False, "reason": str(e)}


def delete_bedrock_pack(uuid, kind):
    """Delete a pack folder and remove world references to it."""
    import shutil as _shutil

    server_dir = SERVER_DIR()
    sub = "resource_packs" if kind == "resource" else "behavior_packs"
    root = os.path.join(server_dir, sub)
    if not os.path.isdir(root):
        return {"success": False, "reason": f"{sub} folder not found"}

    target = None
    for entry in os.listdir(root):
        full = os.path.join(root, entry)
        if not os.path.isdir(full):
            continue
        info = _read_pack_manifest(full)
        if info and info.get("uuid") == uuid:
            target = full
            break
    if not target:
        return {"success": False, "reason": f"Pack with uuid {uuid} not found"}

    try:
        set_bedrock_pack_enabled(uuid, kind, False)
    except Exception:
        pass

    try:
        _shutil.rmtree(target)
        return {"success": True}
    except Exception as e:
        return {"success": False, "reason": str(e)}


# ── SETUP WIZARD HELPERS ──────────────────────────────────────────────────────
#
# These helpers power the first-time setup wizard at /setup. The wizard runs
# only when is_fresh_install() returns True. It walks the user through:
#   1. Picking server type (Java/Fabric or Bedrock)
#   2. Java detection (with link to Adoptium if missing)
#   3. Server source (download Fabric inline, or point at existing folder)
#   4. Profile details + first save
#
# Java install and Bedrock binary install are NOT automated — Java needs UAC
# and Bedrock has an EULA gate. We link out and let the user finish those.


def detect_java_installs():
    """Search common locations for installed Java executables. Returns a list
    of {path, version} dicts. Java is needed for the Java/Fabric server path."""
    candidates = []

    # 1. Try 'java -version' on PATH
    try:
        result = subprocess.run(
            ["java", "-version"],
            capture_output=True, text=True, timeout=5
        )
        # java prints version to stderr by convention
        output = (result.stderr or "") + (result.stdout or "")
        m = re.search(r'version "([\d._]+)"', output)
        if m:
            # Find the actual binary location
            try:
                which = subprocess.run(
                    ["where" if sys.platform == "win32" else "which", "java"],
                    capture_output=True, text=True, timeout=5
                )
                path = (which.stdout or "").strip().split("\n")[0].strip()
            except Exception:
                path = "java"  # on PATH but unknown location
            candidates.append({"path": path, "version": m.group(1), "source": "PATH"})
    except Exception:
        pass

    # 2. Common Windows Java install locations
    if sys.platform == "win32":
        common_roots = [
            r"C:\Program Files\Eclipse Adoptium",
            r"C:\Program Files\Java",
            r"C:\Program Files\Microsoft\jdk",
            r"C:\Program Files\Zulu",
            r"C:\Program Files\Amazon Corretto",
            r"C:\Program Files (x86)\Java",
        ]
        for root in common_roots:
            if not os.path.isdir(root):
                continue
            try:
                for entry in os.listdir(root):
                    candidate = os.path.join(root, entry, "bin", "java.exe")
                    if os.path.exists(candidate):
                        # Try to extract version from folder name
                        vm = re.search(r"(\d+\.[\d._]+)", entry)
                        version = vm.group(1) if vm else "unknown"
                        # Avoid duplicates
                        if not any(c["path"].lower() == candidate.lower() for c in candidates):
                            candidates.append({
                                "path": candidate, "version": version,
                                "source": "Program Files",
                            })
            except Exception:
                pass

    return candidates


def fetch_fabric_mc_versions(stable_only=True):
    """Get list of Minecraft versions that have Fabric support, newest first.
    Returns [{'version': '1.21.4', 'stable': True}, ...]. Falls back to a
    short cached list if Fabric's API is unreachable."""
    try:
        url = "https://meta.fabricmc.net/v2/versions/game"
        with urllib.request.urlopen(url, timeout=8) as r:
            versions = json.loads(r.read())
        if stable_only:
            return [v for v in versions if v.get("stable")][:20]
        return versions[:20]
    except Exception as e:
        print(f"[setup] Could not fetch MC versions: {e}")
        # Fallback to known recent versions
        return [{"version": "1.21.4", "stable": True}]


def fetch_latest_fabric_loader():
    """Get the latest stable Fabric loader version."""
    try:
        url = "https://meta.fabricmc.net/v2/versions/loader"
        with urllib.request.urlopen(url, timeout=8) as r:
            loaders = json.loads(r.read())
        for l in loaders:
            if l.get("stable"):
                return l.get("version")
        return loaders[0].get("version") if loaders else None
    except Exception as e:
        print(f"[setup] Could not fetch Fabric loader: {e}")
        return None


def fetch_latest_fabric_installer():
    """Get the latest stable Fabric installer URL + version."""
    try:
        url = "https://meta.fabricmc.net/v2/versions/installer"
        with urllib.request.urlopen(url, timeout=8) as r:
            installers = json.loads(r.read())
        for i in installers:
            if i.get("stable"):
                return {"version": i["version"], "url": i["url"]}
        if installers:
            return {"version": installers[0]["version"], "url": installers[0]["url"]}
    except Exception as e:
        print(f"[setup] Could not fetch Fabric installer: {e}")
    return None


# Setup wizard progress state — a single in-memory record. Only one install
# can run at a time; that's fine for a first-time setup flow.
_setup_progress = {
    "running":  False,
    "step":     "",
    "messages": [],
    "done":     False,
    "error":    None,
    "result":   None,
}
_setup_lock = threading.Lock()


def _setup_log(msg):
    """Append a progress message visible to the wizard's polling UI."""
    with _setup_lock:
        _setup_progress["messages"].append({
            "time": datetime.datetime.now().strftime("%H:%M:%S"),
            "text": msg,
        })
        # Keep last 100 messages
        if len(_setup_progress["messages"]) > 100:
            del _setup_progress["messages"][:20]
    print(f"[setup] {msg}")


def get_setup_progress():
    """Return current progress snapshot (for polling)."""
    with _setup_lock:
        return dict(_setup_progress)


def install_fabric_server(server_dir, mc_version, java_path, loader_version=None):
    """Run the Fabric server installer in the given directory.

    This is intended to run in a background thread. Progress is reported via
    _setup_log. Sets _setup_progress.done = True when finished (success or fail).
    """
    import tempfile, urllib.request as _ur

    try:
        with _setup_lock:
            _setup_progress["running"]  = True
            _setup_progress["step"]     = "starting"
            _setup_progress["done"]     = False
            _setup_progress["error"]    = None
            _setup_progress["result"]   = None
            _setup_progress["messages"] = []

        # 1. Validate inputs
        if not server_dir:
            raise RuntimeError("Server directory is required")
        if not mc_version:
            raise RuntimeError("Minecraft version is required")
        if not java_path or not os.path.exists(java_path):
            raise RuntimeError(f"Java executable not found: {java_path}")

        # 2. Create the server directory if needed
        os.makedirs(server_dir, exist_ok=True)
        _setup_log(f"Server directory: {server_dir}")

        # 3. Fetch the installer URL
        with _setup_lock:
            _setup_progress["step"] = "fetching installer info"
        installer_info = fetch_latest_fabric_installer()
        if not installer_info:
            raise RuntimeError("Could not fetch Fabric installer information")
        _setup_log(f"Fabric installer version: {installer_info['version']}")

        # 4. Pick a loader version if not given
        if not loader_version:
            loader_version = fetch_latest_fabric_loader()
            if not loader_version:
                raise RuntimeError("Could not fetch Fabric loader version")
        _setup_log(f"Fabric loader version: {loader_version}")
        _setup_log(f"Minecraft version: {mc_version}")

        # 5. Download the installer JAR
        with _setup_lock:
            _setup_progress["step"] = "downloading installer"
        installer_path = os.path.join(server_dir, "fabric-installer.jar")
        _setup_log(f"Downloading installer from {installer_info['url']} ...")
        _ur.urlretrieve(installer_info["url"], installer_path)
        size_mb = os.path.getsize(installer_path) / 1024 / 1024
        _setup_log(f"Downloaded installer ({size_mb:.1f} MB)")

        # 6. Write eula.txt = true so the installer can proceed
        eula_path = os.path.join(server_dir, "eula.txt")
        with open(eula_path, "w") as f:
            f.write("# Generated by Kellex Setup Wizard\n")
            f.write("# By setting this to true you accept the Minecraft EULA:\n")
            f.write("# https://aka.ms/MinecraftEULA\n")
            f.write("eula=true\n")
        _setup_log("EULA accepted (eula.txt written)")

        # 7. Run the installer:
        #    java -jar fabric-installer.jar server -mcversion X -loader Y -downloadMinecraft
        with _setup_lock:
            _setup_progress["step"] = "running installer"
        cmd = [
            java_path, "-jar", installer_path, "server",
            "-mcversion", mc_version,
            "-loader",    loader_version,
            "-downloadMinecraft",
        ]
        _setup_log(f"Running: {' '.join(cmd)}")
        try:
            result = subprocess.run(
                cmd, cwd=server_dir,
                capture_output=True, text=True, timeout=300
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("Installer timed out after 5 minutes")

        for line in (result.stdout or "").splitlines():
            if line.strip():
                _setup_log("[installer] " + line.strip()[:200])
        for line in (result.stderr or "").splitlines():
            if line.strip():
                _setup_log("[installer-err] " + line.strip()[:200])

        if result.returncode != 0:
            raise RuntimeError(f"Installer exited with code {result.returncode}")

        # 8. Verify the resulting jar
        launch_jar = "fabric-server-launch.jar"
        launch_path = os.path.join(server_dir, launch_jar)
        # Newer Fabric installers use fabric-server-mc.<version>-loader.<v>-<v>.jar
        if not os.path.exists(launch_path):
            for f in os.listdir(server_dir):
                if f.startswith("fabric-server") and f.endswith(".jar") and f != "fabric-installer.jar":
                    launch_jar = f
                    launch_path = os.path.join(server_dir, f)
                    break

        if not os.path.exists(launch_path):
            raise RuntimeError("Fabric installer ran but no server jar was produced")

        _setup_log(f"Server jar created: {launch_jar}")

        # 9. Clean up the installer JAR — it's not needed anymore
        try:
            os.remove(installer_path)
            _setup_log("Cleaned up installer JAR")
        except Exception:
            pass

        with _setup_lock:
            _setup_progress["step"]   = "done"
            _setup_progress["done"]   = True
            _setup_progress["result"] = {
                "server_dir":     server_dir,
                "server_jar":     launch_jar,
                "mc_version":     mc_version,
                "loader_version": loader_version,
            }
        _setup_log(f"Fabric server installed successfully")
        return True
    except Exception as e:
        _setup_log(f"ERROR: {e}")
        with _setup_lock:
            _setup_progress["step"]  = "failed"
            _setup_progress["done"]  = True
            _setup_progress["error"] = str(e)
        return False
    finally:
        with _setup_lock:
            _setup_progress["running"] = False


def install_fabric_server_async(server_dir, mc_version, java_path, loader_version=None):
    """Kick off install_fabric_server in a background thread."""
    t = threading.Thread(
        target=install_fabric_server,
        args=(server_dir, mc_version, java_path, loader_version),
        daemon=True,
    )
    t.start()
    return {"started": True}


def complete_setup(profile_data, set_active=True):
    """Save the first profile and mark setup as complete.
    profile_data should be a fully-formed profile dict matching DEFAULT_PROFILE
    or DEFAULT_PROFILE_BEDROCK shape."""
    profiles = load_profiles()
    if any(p.get("name") == profile_data.get("name") for p in profiles):
        return {"success": False, "reason": "A profile with that name already exists"}
    profiles.append(profile_data)
    save_profiles(profiles)
    if set_active:
        set_active_profile(profile_data["name"])
    # If they had previously skipped setup, clear that marker so the install
    # is now in a normal "has profiles" state.
    try:
        if os.path.exists(SETUP_SKIPPED_FILE):
            os.remove(SETUP_SKIPPED_FILE)
    except Exception:
        pass
    return {"success": True, "profile": profile_data}


PERFORMANCE_PRESETS = {
    "conservative": {"view-distance": "8",  "simulation-distance": "6",  "max-players": "10", "network-compression-threshold": "256", "max-tick-time": "60000"},
    "balanced":     {"view-distance": "10", "simulation-distance": "8",  "max-players": "20", "network-compression-threshold": "256", "max-tick-time": "60000"},
    "performance":  {"view-distance": "12", "simulation-distance": "10", "max-players": "20", "network-compression-threshold": "512", "max-tick-time": "90000"},
}


# ── ERROR ANALYSIS ────────────────────────────────────────────────────────────

KNOWN_ERRORS = {
    "UnsupportedClassVersionError": {
        "title":    "Wrong Java Version",
        "fix":      "The server jar requires a newer Java version. Check your Java installation and update to Java 25.",
        "severity": "critical",
    },
    "Could not find or load main class": {
        "title":    "Server JAR Not Found",
        "fix":      "The server .jar file path is wrong or the file is missing. Check Settings → Server JAR path.",
        "severity": "critical",
    },
    "Failed to bind to port": {
        "title":    "Port Already in Use",
        "fix":      "Port 25565 is already being used. Stop any other Minecraft servers or find the process using that port.",
        "severity": "critical",
    },
    "eula.txt": {
        "title":    "EULA Not Accepted",
        "fix":      "Create a file called eula.txt in the server folder containing: eula=true",
        "severity": "critical",
    },
    "Incompatible mods found": {
        "title":    "Mod Compatibility Error",
        "fix":      "One or more mods are incompatible. Run a Mod Scan to identify which mods need updating.",
        "severity": "critical",
    },
    "requires version": {
        "title":    "Mod Version Mismatch",
        "fix":      "A mod requires a different version of Fabric Loader or another mod. Check the error details and update the flagged mod.",
        "severity": "error",
    },
    "OutOfMemoryError": {
        "title":    "Out of Memory",
        "fix":      "The server ran out of RAM. Increase max RAM in Settings (currently set in -Xmx). Recommended: 8G for your modpack.",
        "severity": "critical",
    },
    "Connection refused": {
        "title":    "Connection Refused",
        "fix":      "The server isn't accepting connections. Check that the server is running and port 25565 is forwarded in your router.",
        "severity": "error",
    },
    "not white-listed": {
        "title":    "Player Not Whitelisted",
        "fix":      "Add the player in the Whitelist page. For Bedrock players, use their UUID from the log.",
        "severity": "warn",
    },
    "Failed to encode packet": {
        "title":    "Client Version Mismatch",
        "fix":      "The connecting client is using a different Minecraft version. They need to use MC 26.1.2 with Fabric.",
        "severity": "error",
    },
    "Can't keep up": {
        "title":    "Server Performance Warning",
        "fix":      "Server is falling behind. This is normal during world generation. If persistent, try reducing view-distance in Performance settings.",
        "severity": "warn",
    },
    "registry entry namespaces": {
        "title":    "Bedrock Client Registry Mismatch",
        "fix":      "A Bedrock player is being rejected because server mods add custom items the Bedrock client doesn't know about. Set enable-integrated-pack: false in Geyser config.",
        "severity": "error",
    },
}


# Expanded error patterns — more specific, regex-based
ERROR_PATTERNS = [
    # Java/JVM errors
    (re.compile(r"UnsupportedClassVersionError", re.I),
     "Wrong Java Version", "critical",
     "The server jar requires a newer Java version. You have Java 25 installed — check that the JAVA_PATH in Settings points to the correct Java executable."),
    (re.compile(r"Could not find or load main class", re.I),
     "Server JAR Not Found", "critical",
     "The server .jar path is wrong or the file is missing. Check Settings → Profiles → Server JAR path."),
    (re.compile(r"Failed to bind to port|Address already in use", re.I),
     "Port Already In Use", "critical",
     "Port 25565 is already occupied. Another Minecraft server or application is using it. Stop all other server instances and try again."),
    (re.compile(r"OutOfMemoryError|GC overhead limit exceeded", re.I),
     "Out of Memory", "critical",
     "Server ran out of RAM. Increase Max RAM in Settings → Profiles (currently 8G). Close other programs or consider upgrading RAM."),
    (re.compile(r"eula\.txt.*false|You need to agree to the EULA", re.I),
     "EULA Not Accepted", "critical",
     "Create eula.txt in your server folder containing: eula=true"),

    # Fabric/mod errors
    (re.compile(r"Incompatible mods found|ModResolutionException", re.I),
     "Mod Incompatibility", "critical",
     "One or more mods conflict or have missing dependencies. Run a Mod Scan to identify which mods need updating or removal."),
    (re.compile(r"requires version|depends on|missing dependency", re.I),
     "Missing Mod Dependency", "error",
     "A mod requires another mod or a specific version of a library. Run a Mod Scan — the required dependency will be flagged."),
    (re.compile(r"Mixin.*injection.*failed|MixinApplyError", re.I),
     "Mixin Injection Failed", "error",
     "A mod tried to patch the game code and failed. This usually means a mod is incompatible with the current Minecraft or Fabric version. Check your mod scan for version mismatches."),
    (re.compile(r"registry.*mismatch|unknown registry|not white-listed.*registry", re.I),
     "Registry Mismatch (Bedrock)", "error",
     "A Bedrock player is being rejected because server mods add custom items the Bedrock client doesn't have. Set enable-integrated-pack: false in your Geyser config file."),
    (re.compile(r"not white-listed|not whitelisted", re.I),
     "Player Not Whitelisted", "warn",
     "A player tried to connect but isn't on the whitelist. Add them in the Whitelist page. For Bedrock players, use their UUID from the console log."),
    (re.compile(r"Failed to load class|ClassNotFoundException|NoClassDefFoundError", re.I),
     "Missing Class (Corrupt or Incomplete Mod)", "error",
     "A mod file may be corrupt or missing a required library. Try re-downloading the mod via Mod Scan → Update, or remove and reinstall it."),
    (re.compile(r"NullPointerException", re.I),
     "Null Pointer Exception", "error",
     "A mod encountered an unexpected null value. This is usually a mod bug. Check the stack trace below for which mod caused it and report it to that mod's author."),
    (re.compile(r"StackOverflowError", re.I),
     "Stack Overflow", "error",
     "A mod has an infinite loop or infinite recursion. Usually a mod bug triggered by a specific world interaction. Check the stack trace for the mod responsible."),

    # Connection errors
    (re.compile(r"Connection refused|timed out|timeout", re.I),
     "Connection Refused / Timed Out", "error",
     "The server isn't accepting connections. Ensure the server is running, port 25565 is forwarded in your router, and Windows Firewall allows Java."),
    (re.compile(r"Failed to encode packet|disconnect.*incompatible", re.I),
     "Client Version Mismatch", "error",
     "A player is connecting with the wrong Minecraft version. They need MC 26.1.2 with Fabric. Direct them to your Player Resources page."),
    (re.compile(
        # Real network errors mention netty in a connection context: a
        # disconnect/connection-closed event, an IOException from netty,
        # or a Channel exception. The previous pattern `io\.netty` matched
        # ANY line containing the package path, which caught stack frames
        # from unrelated errors that happened to traverse netty internals.
        r"\b(?:io\.netty\..*(?:IOException|TimeoutException|ConnectionRefused)"
        r"|netty.*(?:Disconnected|connection.*(?:closed|reset))"
        r"|Connection.*reset.*by.*peer)",
        re.I),
     "Network / Netty Error", "warn",
     "A network error occurred — usually a player disconnected unexpectedly. If this is frequent, check your network settings or the player's connection quality."),

    # Performance
    (re.compile(r"Can't keep up|running \d+ms behind", re.I),
     "Server Performance Warning", "warn",
     "Server is running behind schedule. This is normal during chunk generation. If persistent, reduce view-distance in Settings → Performance (try 8-10)."),
    (re.compile(r"Ticking entity|ticking block entity", re.I),
     "Ticking Entity Error", "error",
     "An entity or block is causing the server to crash on tick. Usually means a corrupted chunk or a mod bug. The error will name the entity type and coordinates — go there and remove the problematic entity."),

    # World errors
    (re.compile(r"corrupt|corrupted|IOException.*level|Failed to load.*chunk", re.I),
     "World Corruption Detected", "critical",
     "World data may be corrupted. Restore from your most recent backup immediately. Do not continue playing on this world until you've verified or restored it."),
    (re.compile(r"Failed to load properties|server\.properties", re.I),
     "Server Properties Error", "error",
     "server.properties file has an error or is missing. Check the file for invalid values, or delete it and let the server regenerate defaults."),

    # ── New Java patterns (1.0) ───────────────────────────────────────────
    # These cover failure modes the original pattern set missed. Each fires
    # only when it can offer a meaningful fix; informational duplicates of
    # the generic patterns are avoided.

    (re.compile(
        r"Missing\s+registry\s+entries|"
        r"missing\s+the\s+following\s+entries\s+from\s+the\s+registry|"
        r"following\s+registries\s+are\s+missing|"
        r"world\s+was\s+saved\s+with.*missing\s+(?:mods|registries)",
        re.I),
     "Missing Registry Entries (World references removed mod)", "critical",
     "The world references blocks, items, or biomes from a mod that's no longer installed. "
     "Loading the world as-is would lose all those entities, possibly corrupting builds. "
     "Three fixes, in order of preference: "
     "(1) Reinstall the missing mod — fastest if you still have access to it. "
     "(2) Restore from a backup made before you removed the mod. "
     "(3) If you absolutely must continue, the server will offer to wipe missing entries — "
     "this loses world data permanently. Make a backup first."),

    (re.compile(
        r"world\s+was\s+(?:saved\s+in|last\s+(?:accessed|loaded|saved)\s+in|"
        r"created\s+in)\s+a\s+(?:more\s+recent|newer)\s+version|"
        r"Tried to load a world.*from a newer version|"
        r"unable to load level due to.*newer version",
        re.I),
     "World Version Downgrade Refused", "critical",
     "This world was last opened in a newer Minecraft version than the server is running. "
     "Minecraft does not safely support downgrading worlds — they may already contain blocks, "
     "items, or data formats this version doesn't understand.\n\n"
     "Fix: either upgrade the server to match the version the world was saved in, "
     "or restore from a backup taken before the world was upgraded. "
     "If you must downgrade, restore from backup — do not try to force-load this world."),

    (re.compile(
        r"Couldn't\s+parse\s+datapack|"
        r"Failed\s+to\s+load\s+datapack|"
        r"Datapack\s+\S+\s+failed\s+to\s+load|"
        r"Error\s+(?:loading|parsing).*\.mcfunction",
        re.I),
     "Datapack Loading Error", "error",
     "A datapack failed to parse. The log usually names the offending file and the line number. "
     "Common causes: malformed JSON (trailing commas, missing quotes), "
     "an .mcfunction command that doesn't exist in this MC version, "
     "or a datapack pack_format that doesn't match this MC version's expected format. "
     "Check the named file, or disable the datapack via /datapack disable <name> from console."),

    (re.compile(
        r"Failed\s+to\s+verify\s+username|"
        r"Authentication\s+servers?\s+(?:are\s+)?(?:down|unreachable|unavailable)|"
        r"authlib.*UserAuthenticationException|"
        r"Failed to (?:check|contact)\s+session\s+server",
        re.I),
     "Minecraft Authentication Failure", "warn",
     "The server tried to verify a player's Mojang/Microsoft account and couldn't reach the auth servers. "
     "Three causes, in order of likelihood: "
     "(1) Mojang's session servers are temporarily down — check status.mojang.com or just retry in a few minutes. "
     "(2) Your server's network can't reach api.mojang.com / sessionserver.mojang.com — check firewall/DNS. "
     "(3) The player is using a non-premium client — those can only join with online-mode=false (NOT recommended for public servers)."),

    (re.compile(
        r"net\.minecraftforge\..*\.exception|"
        r"FATAL\s+\[net\.minecraftforge|"
        r"FMLLoader.*FAILED|"
        r"NeoForge.*failed\s+to\s+(?:initialize|load)|"
        r"forge.*could\s+not\s+(?:initialize|start)",
        re.I),
     "Forge / NeoForge Bootstrap Failure", "critical",
     "The Forge or NeoForge mod loader failed to start. This is different from a single mod failing — "
     "the whole loader couldn't initialize. Most common causes: "
     "(1) Forge/NeoForge version doesn't match the Minecraft version (check installer version). "
     "(2) Java version mismatch — modern Forge needs Java 17+ for 1.18-1.20.4 or Java 21 for 1.20.5+. "
     "(3) Corrupted forge installation — re-run the installer. "
     "Note: Kellex's wizard installs Fabric, not Forge. If you swapped to Forge manually, "
     "you'll need to maintain the install yourself."),

    # ── Bedrock-specific patterns (1.0) ───────────────────────────────────
    # The script API errors are the most common pain point. Bedrock prints
    # these as INFO/WARN/ERROR depending on the version and what failed,
    # so the patterns try to be liberal in what they accept.

    (re.compile(r"Module\s*\[@minecraft/server\]\s*is\s*unrecognized", re.I),
     "Bedrock Script Module Not Found", "critical",
     "A behavior pack is trying to import the Bedrock script API but the runtime can't find the requested version. "
     "Three common causes: (1) Beta APIs experiment not enabled on the world — turn it on via Packs → World Setup. "
     "(2) The pack requests a -beta module version (like 2.8.0-beta) but Beta APIs is off. "
     "(3) The pack requests a module version your Bedrock server build doesn't ship (e.g. requesting @minecraft/server 1.x on a 1.26 server). "
     "Check each failing pack's manifest.json dependencies."),

    (re.compile(r"requesting dependency on beta APIs.*not enabled", re.I),
     "Beta APIs Experiment Not Enabled", "critical",
     "A pack needs Beta APIs but the world's experiments compound doesn't have it on. "
     "Open Packs → World Setup → enable Beta APIs → Save. "
     "Once any experiment is enabled, Bedrock treats the world as experimental — there's no rollback."),

    (re.compile(r"Pack Stack\s*-\s*None", re.I),
     "No Packs Active On World", "warn",
     "The server loaded but no resource or behavior packs are active on the world. "
     "If you have packs installed but they're not loading: check Packs tab → make sure they're enabled (checked) on the active world. "
     "Behind the scenes, this means world_resource_packs.json / world_behavior_packs.json in the world folder is empty."),

    (re.compile(r"Pack ('[^']+'|\"[^\"]+\")\s+failed to load", re.I),
     "Bedrock Pack Failed to Load", "error",
     "A specific pack couldn't be loaded by the server. Common causes: missing manifest.json, invalid UUID format, "
     "missing dependencies on other packs the world doesn't have enabled, or min_engine_version higher than your server's Bedrock version. "
     "The pack name is in the log line — check its manifest.json."),

    (re.compile(r"Content logging to console is disabled", re.I),
     "Content Logging Disabled", "info",
     "Script and pack errors are being suppressed in the console. To see them, edit server.properties: "
     "set content-log-console-output-enabled=true. Without this on, script crashes happen silently and you'll get the impression that scripts \"don't work\" with no visible cause."),

    (re.compile(r"Failed to parse.*manifest\.json|manifest\.json.*invalid", re.I),
     "Bedrock Pack Manifest Invalid", "error",
     "A pack's manifest.json couldn't be parsed. Common causes: trailing commas, missing quotes, "
     "UUID in wrong format (must be lowercase with hyphens like aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee), "
     "version not formatted as [maj, min, patch]. The log line names the pack."),

    (re.compile(r"Block definition .* (?:failed|parsing failed|unable to parse)", re.I),
     "Bedrock Block Definition Error", "error",
     "A behavior pack has a malformed block definition JSON. Often this is a pack written for an older Bedrock version "
     "using component syntax that's been deprecated (e.g. ntk:on_tick or older block component formats). "
     "The pack name + block ID is in the log — that pack needs an update from its author."),

    (re.compile(r"ScriptModuleError|Error in.*\.js\b|Script error\s*:", re.I),
     "Bedrock Script Runtime Error", "error",
     "A pack's script threw an unhandled error at runtime. The log will name the script file and often the line number. "
     "This is a pack-internal bug — the manager can't fix it. Check if the pack author has an updated version, "
     "or look at the script source to see what API call is failing."),

    (re.compile(r"experiment ['\"]?(\w+)['\"]?.*not\s+(?:enabled|allowed|active)", re.I),
     "Bedrock Experiment Required", "warn",
     "A pack capability requires an experiment the world doesn't have enabled. "
     "Open Packs → World Setup, find the experiment named in the error, enable it, save, restart server."),

    (re.compile(r"Unable to load world|Could not load level", re.I),
     "Bedrock World Load Failed", "critical",
     "The Bedrock server couldn't load the world named in level-name=. "
     "Common causes: level-name in server.properties doesn't match any folder name in worlds/ "
     "(Bedrock will silently create a blank one); world folder permissions; corrupted level.dat. "
     "Use the Server Health Check (Dashboard) to diagnose."),

    # ── Bedrock function & command parsing errors (1.0) ───────────────────
    # Behavior packs include .mcfunction files containing commands. Bedrock's
    # parser is strict and different from Java edition in a few crucial ways
    # that bite anyone porting a Java pack or copying commands from chat:
    #   - Functions must NOT have leading slashes on commands
    #   - Modern execute syntax requires subcommands (as / at / run)
    # The errors show up as repetitive WARN spam, one per broken line.

    (re.compile(r"Commands?\s+in\s+functions?\s+may\s+not\s+begin\s+with\s+['\"]?/", re.I),
     "Bedrock Function File Has Leading Slashes", "error",
     "One or more .mcfunction files in a behavior pack contain commands that start with '/'. "
     "In Bedrock function files, commands must NOT have leading slashes — '/tp' should just be 'tp'. "
     "This usually happens when someone copies commands from in-game chat (which requires the slash) "
     "or ports a Java edition pack without converting the syntax.\n\n"
     "Fix: open the pack's behavior_packs/<pack>/functions/ folder and remove the leading '/' from each command line. "
     "Each warning line in the log names which line of which file is broken. "
     "Until fixed, those function calls silently fail at runtime."),

    (re.compile(r"Function\s+\S+\s+failed\s+to\s+load\s+correctly", re.I),
     "Bedrock Pack Function Failed to Load", "warn",
     "A .mcfunction file in a behavior pack couldn't be loaded — the pack still loads, but this specific function won't run. "
     "The log line names the function (e.g. 'Function pelican failed to load correctly'). "
     "Look immediately above this line for the specific syntax errors that caused it.\n\n"
     "Common causes: leading '/' on command lines (Bedrock forbids them in functions), "
     "Java edition syntax used instead of Bedrock syntax (especially the 'execute' command), "
     "or commands removed/changed in the current Bedrock version."),

    (re.compile(r"command\s+failed\s+to\s+parse.*Syntax\s+error.*Unexpected\s+['\"]@", re.I),
     "Bedrock Command Syntax Error (likely execute syntax)", "error",
     "A pack function contains a command using syntax this Bedrock version doesn't accept. "
     "The most common cause by far: old-style 'execute' commands. Bedrock 1.19.50+ requires the modern "
     "execute syntax with explicit subcommands.\n\n"
     "OLD (Java edition style — broken in Bedrock):  execute @s ~ ~ ~ tp @s ~ ~5 ~\n"
     "NEW (current Bedrock):                          execute as @s at @s run tp @s ~ ~5 ~\n\n"
     "The >>@s<< or >>@p<< markers in the error are the parser pointing at where it expected an "
     "execute subcommand (as / at / positioned / facing / etc.) and instead found a selector. "
     "The pack author needs to update the function files for current Bedrock command syntax. "
     "This is not a manager-side fix — the pack itself needs editing or replacing with an updated version."),
]


def _strip_log_prefix(line):
    """Remove [HH:MM:SS] [Thread/LEVEL]: prefix from log lines."""
    line = re.sub(r"^\[[\d:]+\]\s*\[[^\]]+\]:\s*", "", line.strip())
    line = re.sub(r"^\[[\d:]+\]\s*", "", line)
    return line


def _extract_exception(text):
    """Pull out Java exception class and most-relevant stack frames.

    The previous implementation kept the first 3 frames, which often
    cut off before the actual mod code (the diagnostic frame). JVM
    internal frames (java.base, java.util, etc.) are not useful for
    diagnosing mod issues — the user wants to see WHICH MOD caused
    the problem.

    Strategy:
      1. Extract ALL frames
      2. Filter out JVM internals (java.*, javax.*, jdk.*, sun.*)
      3. Keep up to 5 of the remaining (mod-code) frames
      4. If filtering leaves nothing (rare — error truly is in JVM
         code), fall back to first 5 raw frames
    """
    exc_re   = re.compile(r"([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*\.[A-Z][A-Za-z0-9_$]*(Exception|Error|Throwable))")
    frame_re = re.compile(r"at ([a-zA-Z][a-zA-Z0-9_$]*(?:\.[a-zA-Z][a-zA-Z0-9_$]*)+)\(")
    exc_match = exc_re.search(text)
    all_frames = frame_re.findall(text)

    # Filter to non-JVM frames — these are where mods live
    JVM_PREFIXES = ("java.", "javax.", "jdk.", "sun.", "com.sun.",
                    "kotlin.", "scala.")
    mod_frames = [f for f in all_frames if not f.startswith(JVM_PREFIXES)]

    # Prefer mod frames; fall back to all frames if there are no
    # non-JVM frames (very rare in real Minecraft crashes)
    relevant = mod_frames[:5] if mod_frames else all_frames[:5]

    return (
        exc_match.group(1) if exc_match else None,
        relevant,
    )


# Tokens that look like mod IDs but aren't. These appear inside square
# brackets in Java/Fabric server logs as thread names, log levels, or
# Fabric internal package paths. The old extractor matched anything in
# brackets and produced false positives like "loader" or "main" treated
# as mod IDs.
_NOT_A_MOD_ID = {
    # Java thread tags
    "main", "server", "client", "worker", "io", "thread", "pool",
    # Log levels
    "info", "warn", "error", "debug", "trace", "fatal", "severe",
    # Fabric/loader internals — NOT mods even though they appear in log paths
    "loader", "fabric", "fabricmc", "minecraft", "api", "common",
    "internal", "impl", "core",
    # Other generic tokens
    "system", "stdout", "stderr", "render", "tick", "network",
    # Geyser internals
    "geyser", "geysermc", "floodgate",
    # Java module-style internals
    "java", "javax", "sun", "jdk",
}


def _extract_mod_names(text):
    """Find actual mod slugs/names mentioned in errors. Strict — prefers
    no result over a false positive. The previous implementation matched
    anything in brackets and treated `loader`, `main`, etc. as mod IDs.

    Looks for mod identifiers in well-defined contexts only:
      - `Mod '<name>'` and lowercase variant (Fabric loader's standard
        format when reporting mod errors)
      - `(<modname>-<version>.jar)` (loader naming when reporting JAR
        load failures)
      - `[<modid>]:` (after a colon — Fabric mods commonly log with
        this prefix; the trailing colon distinguishes it from log
        thread brackets like `[Server thread/INFO]`)
      - `at <pkg>.<modname>.` where the package looks like a recognized
        mod author/group prefix (e.g. com.someone.modname)

    All results are filtered through _NOT_A_MOD_ID before being returned.
    """
    patterns = [
        re.compile(r"Mod '([^']+)'"),
        re.compile(r"mod '([^']+)'"),
        # JAR filename context: parenthesized name-version.jar
        re.compile(r"\(([a-z][a-z0-9_-]+)[-_]\d[^)]*\.jar\)", re.I),
        # [modid]: prefix — requires colon to exclude log thread brackets
        re.compile(r"\[([a-z][a-z0-9_]{2,})\]\s*:"),
    ]
    found = []
    for p in patterns:
        for m in p.findall(text):
            # filter false-positives
            tok = m.lower()
            if tok in _NOT_A_MOD_ID:
                continue
            # tokens of length 1-2 are almost certainly noise
            if len(tok) < 3:
                continue
            found.append(m)
    return list(dict.fromkeys(found))[:6]  # deduplicated, max 6


def analyze_error(text):
    """Smart error analyzer — regex patterns, exception extraction, mod detection."""
    if not text or not text.strip():
        return {"findings": [], "summary": "No error text provided.", "analyzed_at": now_str()}

    lines    = text.split("\n")
    stripped = "\n".join(_strip_log_prefix(l) for l in lines)
    findings = []
    matched  = set()

    # Pattern matching against stripped text
    for pattern, title, severity, fix in ERROR_PATTERNS:
        if pattern.search(stripped) or pattern.search(text):
            if title in matched:
                continue
            matched.add(title)
            # Find the matching line for context
            ctx_line = next(
                (_strip_log_prefix(l) for l in lines
                 if pattern.search(l)), ""
            )
            findings.append({
                "title":    title,
                "fix":      fix,
                "severity": severity,
                "context":  ctx_line[:250],
            })

    # Extract Java exception info
    exc_class, frames = _extract_exception(text)
    if exc_class and exc_class.split(".")[-1] not in str(findings):
        short = exc_class.split(".")[-1]
        pkg   = ".".join(exc_class.split(".")[:-1])
        # frames is already filtered to mod-code frames by _extract_exception,
        # so we can show all of them without drowning in JVM internals.
        frame_str = " → ".join(frames) if frames else ""
        findings.append({
            "title":    f"Java Exception: {short}",
            "fix":      f"Exception type: {exc_class}\n"
                        f"{'Call chain: ' + frame_str if frame_str else 'No stack frames found — paste more of the log for better analysis.'}",
            "severity": "error",
            "context":  frame_str,
        })

    # Detect mod names
    mods = _extract_mod_names(text)
    if mods:
        findings.append({
            "title":    "Mods Referenced in Error",
            "fix":      f"These mod IDs appear in the error: {', '.join(mods)}. "
                        f"Check these mods for compatibility issues or run a Mod Scan.",
            "severity": "info",
            "context":  "",
        })

    # If still no findings, extract the most useful raw lines
    if not findings:
        error_lines = [
            _strip_log_prefix(l) for l in lines
            if any(kw in l.upper() for kw in ["ERROR","FATAL","EXCEPTION","CAUSED BY","WARN"])
            and len(l.strip()) > 10
        ][:8]
        if error_lines:
            findings.append({
                "title":    "Error Lines Detected",
                "fix":      "No specific pattern matched, but these lines look significant. "
                            "Try pasting the full crash report from the crash-reports folder for better analysis.",
                "severity": "warn",
                "context":  "\n".join(error_lines),
            })
        else:
            findings.append({
                "title":    "No Errors Detected",
                "fix":      "No error patterns were found in the pasted text. "
                            "Make sure you paste the actual error message or crash report, "
                            "not just normal server output. "
                            "Check crash-reports/ in your server folder for .txt files.",
                "severity": "info",
                "context":  "",
            })

    # Sort by severity
    sev_order = {"critical": 0, "error": 1, "warn": 2, "info": 3}
    findings.sort(key=lambda f: sev_order.get(f.get("severity","info"), 3))

    n_crit = sum(1 for f in findings if f["severity"]=="critical")
    n_err  = sum(1 for f in findings if f["severity"]=="error")
    summary = (
        f"Found {len(findings)} issue(s) — "
        + (f"{n_crit} critical, " if n_crit else "")
        + (f"{n_err} errors." if n_err else "review below.")
    )

    return {"findings": findings, "summary": summary, "analyzed_at": now_str()}


# ── COMMAND REGISTRY ──────────────────────────────────────────────────────────

BUILTIN_COMMANDS = [
    {
        "category": "Player",
        "commands": [
            {"name": "Teleport Player",     "template": "tp {player} {x} {y} {z}",    "fields": ["player", "x", "y", "z"]},
            {"name": "Teleport to Player",  "template": "tp {player1} {player2}",      "fields": ["player1", "player2"]},
            {"name": "Gamemode",            "template": "gamemode {mode} {player}",     "fields": ["mode", "player"],
             "field_options": {"mode": ["survival", "creative", "adventure", "spectator"]}},
            {"name": "Kick Player",         "template": "kick {player} {reason}",       "fields": ["player", "reason"]},
            {"name": "Kill Player",         "template": "kill {player}",                "fields": ["player"]},
            {"name": "Heal Player",         "template": "effect give {player} minecraft:instant_health 1 10",
             "fields": ["player"]},
            {"name": "Set Spawn Point",     "template": "spawnpoint {player} {x} {y} {z}",
             "fields": ["player", "x", "y", "z"]},
            {"name": "Add XP",              "template": "xp add {player} {amount} {type}",
             "fields": ["player", "amount", "type"],
             "field_options": {"type": ["points", "levels"]}},
            {"name": "Set XP",              "template": "xp set {player} {amount} {type}",
             "fields": ["player", "amount", "type"],
             "field_options": {"type": ["points", "levels"]}},
            {"name": "Give Effect",         "template": "effect give {player} {effect} {seconds} {amplifier}",
             "fields": ["player", "effect", "seconds", "amplifier"],
             "field_options": {"effect": [
                 "minecraft:speed", "minecraft:slowness", "minecraft:haste", "minecraft:mining_fatigue",
                 "minecraft:strength", "minecraft:jump_boost", "minecraft:nausea", "minecraft:regeneration",
                 "minecraft:resistance", "minecraft:fire_resistance", "minecraft:water_breathing",
                 "minecraft:invisibility", "minecraft:blindness", "minecraft:night_vision", "minecraft:hunger",
                 "minecraft:weakness", "minecraft:poison", "minecraft:wither", "minecraft:health_boost",
                 "minecraft:absorption", "minecraft:saturation", "minecraft:glowing", "minecraft:levitation",
                 "minecraft:luck", "minecraft:unluck", "minecraft:slow_falling", "minecraft:conduit_power",
                 "minecraft:dolphins_grace", "minecraft:bad_omen", "minecraft:hero_of_the_village", "minecraft:darkness"]}},
            {"name": "Clear Effect",        "template": "effect clear {player} {effect}",
             "fields": ["player", "effect"]},
            {"name": "Clear All Effects",   "template": "effect clear {player}",
             "fields": ["player"]},
        ]
    },
    {
        "category": "Inventory",
        "commands": [
            {"name": "Give Item",           "template": "give {player} {item} {count}","fields": ["player", "item", "count"]},
            {"name": "Give Item w/ NBT",    "template": "give {player} {item}{nbt} {count}",
             "fields": ["player", "item", "nbt", "count"]},
            {"name": "Clear Inventory",     "template": "clear {player}",               "fields": ["player"]},
            {"name": "Clear Specific Item", "template": "clear {player} {item}",        "fields": ["player", "item"]},
            {"name": "Enchant Held Item",   "template": "enchant {player} {enchant} {level}",
             "fields": ["player", "enchant", "level"],
             "field_options": {"enchant": [
                 "minecraft:sharpness", "minecraft:smite", "minecraft:bane_of_arthropods", "minecraft:knockback",
                 "minecraft:fire_aspect", "minecraft:looting", "minecraft:sweeping", "minecraft:efficiency",
                 "minecraft:silk_touch", "minecraft:unbreaking", "minecraft:fortune", "minecraft:power",
                 "minecraft:punch", "minecraft:flame", "minecraft:infinity", "minecraft:luck_of_the_sea",
                 "minecraft:lure", "minecraft:loyalty", "minecraft:impaling", "minecraft:riptide",
                 "minecraft:channeling", "minecraft:multishot", "minecraft:quick_charge", "minecraft:piercing",
                 "minecraft:mending", "minecraft:vanishing_curse", "minecraft:binding_curse",
                 "minecraft:protection", "minecraft:fire_protection", "minecraft:feather_falling",
                 "minecraft:blast_protection", "minecraft:projectile_protection", "minecraft:respiration",
                 "minecraft:aqua_affinity", "minecraft:thorns", "minecraft:depth_strider", "minecraft:frost_walker",
                 "minecraft:soul_speed", "minecraft:swift_sneak"]}},
        ]
    },
    {
        "category": "World",
        "commands": [
            {"name": "Set Time",    "template": "time set {time}",      "fields": ["time"],
             "field_options": {"time": ["day", "night", "noon", "midnight"]}},
            {"name": "Add Time",    "template": "time add {ticks}",     "fields": ["ticks"]},
            {"name": "Set Weather", "template": "weather {weather}",    "fields": ["weather"],
             "field_options": {"weather": ["clear", "rain", "thunder"]}},
            {"name": "Weather with Duration", "template": "weather {weather} {seconds}",
             "fields": ["weather", "seconds"],
             "field_options": {"weather": ["clear", "rain", "thunder"]}},
            {"name": "Set Difficulty","template": "difficulty {difficulty}",   "fields": ["difficulty"],
             "field_options": {"difficulty": ["peaceful", "easy", "normal", "hard"]}},
            {"name": "Set World Spawn","template": "setworldspawn {x} {y} {z}",
             "fields": ["x", "y", "z"]},
            {"name": "Fill Area",   "template": "fill {x1} {y1} {z1} {x2} {y2} {z2} {block}",
             "fields": ["x1", "y1", "z1", "x2", "y2", "z2", "block"]},
            {"name": "Fill Replace","template": "fill {x1} {y1} {z1} {x2} {y2} {z2} {block} replace {replace_block}",
             "fields": ["x1", "y1", "z1", "x2", "y2", "z2", "block", "replace_block"]},
            {"name": "Set Block",   "template": "setblock {x} {y} {z} {block}",
             "fields": ["x", "y", "z", "block"]},
            {"name": "Summon Entity","template": "summon {entity} {x} {y} {z}",
             "fields": ["entity", "x", "y", "z"]},
            {"name": "Locate Structure","template": "locate structure {structure}",
             "fields": ["structure"],
             "field_options": {"structure": [
                 "minecraft:village_plains", "minecraft:village_desert", "minecraft:village_savanna",
                 "minecraft:village_snowy", "minecraft:village_taiga", "minecraft:stronghold",
                 "minecraft:mansion", "minecraft:monument", "minecraft:fortress", "minecraft:bastion_remnant",
                 "minecraft:end_city", "minecraft:ancient_city", "minecraft:trail_ruins",
                 "minecraft:trial_chambers", "minecraft:ocean_ruin_cold", "minecraft:ocean_ruin_warm",
                 "minecraft:shipwreck", "minecraft:igloo", "minecraft:jungle_pyramid", "minecraft:desert_pyramid",
                 "minecraft:swamp_hut", "minecraft:pillager_outpost", "minecraft:nether_fossil",
                 "minecraft:ruined_portal", "minecraft:buried_treasure"]}},
            {"name": "Game Rule",   "template": "gamerule {rule} {value}",
             "fields": ["rule", "value"],
             "field_options": {"rule": [
                 "doDaylightCycle", "doWeatherCycle", "doMobSpawning", "doMobLoot", "doTileDrops",
                 "doEntityDrops", "doFireTick", "doInsomnia", "doImmediateRespawn", "doPatrolSpawning",
                 "doTraderSpawning", "doWardenSpawning", "keepInventory", "mobGriefing", "pvp",
                 "showDeathMessages", "naturalRegeneration", "fallDamage", "drowningDamage", "fireDamage",
                 "freezeDamage", "announceAdvancements", "disableElytraMovementCheck", "disableRaids",
                 "spectatorsGenerateChunks", "commandBlockOutput", "logAdminCommands", "sendCommandFeedback",
                 "reducedDebugInfo", "spawnRadius", "randomTickSpeed", "maxEntityCramming", "maxCommandChainLength",
                 "playersSleepingPercentage"],
                 "value": ["true", "false"]}},
        ]
    },
    {
        "category": "Server",
        "commands": [
            {"name": "List Players",        "template": "list",                        "fields": []},
            {"name": "Save World",          "template": "save-all",                    "fields": []},
            {"name": "Save World (Flush)",  "template": "save-all flush",              "fields": []},
            {"name": "Reload Datapacks",    "template": "reload",                      "fields": []},
            {"name": "Broadcast Message",   "template": "say {message}",               "fields": ["message"]},
            {"name": "Whisper Player",      "template": "tell {player} {message}",     "fields": ["player", "message"]},
            {"name": "Send Title",          "template": "title {player} title {\"text\":\"{message}\"}",
             "fields": ["player", "message"]},
            {"name": "Send Subtitle",       "template": "title {player} subtitle {\"text\":\"{message}\"}",
             "fields": ["player", "message"]},
            {"name": "Send Action Bar",     "template": "title {player} actionbar {\"text\":\"{message}\"}",
             "fields": ["player", "message"]},
            {"name": "Clear Title",         "template": "title {player} clear",        "fields": ["player"]},
            {"name": "Tellraw JSON",        "template": "tellraw {player} {json}",     "fields": ["player", "json"]},
            {"name": "Op Player",           "template": "op {player}",                 "fields": ["player"]},
            {"name": "Deop Player",         "template": "deop {player}",               "fields": ["player"]},
            {"name": "Whitelist Add",       "template": "whitelist add {player}",      "fields": ["player"]},
            {"name": "Whitelist Remove",    "template": "whitelist remove {player}",   "fields": ["player"]},
            {"name": "Whitelist On",        "template": "whitelist on",                "fields": []},
            {"name": "Whitelist Off",       "template": "whitelist off",               "fields": []},
            {"name": "Ban Player",          "template": "ban {player} {reason}",       "fields": ["player", "reason"]},
            {"name": "Pardon Player",       "template": "pardon {player}",             "fields": ["player"]},
            {"name": "Stop Server",         "template": "stop",                        "fields": []},
            {"name": "Datapack List",       "template": "datapack list",               "fields": []},
            {"name": "Datapack Enable",     "template": "datapack enable \"file/{pack}\"", "fields": ["pack"]},
            {"name": "Datapack Disable",    "template": "datapack disable \"file/{pack}\"", "fields": ["pack"]},
        ]
    },
]



# ── MOD FOLDER WATCHER ───────────────────────────────────────────────────────

_mod_watcher_states  = {}    # {profile_name: snapshot} — per-profile state
_mod_change_flag     = False
_mod_change_details  = []
_watcher_lock        = threading.Lock()


def _get_mod_snapshot():
    """Get current {filename: size} for all jars in the ACTIVE profile's
    mods folder. The active profile determines which directory we read,
    so each profile gets its own snapshot.
    """
    snap = {}
    mods = MODS_DIR()
    if not os.path.exists(mods):
        return snap
    for f in os.listdir(mods):
        if f.endswith(".jar") or f.endswith(".jar.disabled"):
            try:
                snap[f] = os.path.getsize(os.path.join(mods, f))
            except Exception:
                pass
    return snap


def _watch_mods():
    """Background thread — polls the active profile's mods folder every 5s.

    Uses per-profile state so switching from Java → Bedrock → Java doesn't
    look like 'all 78 mods removed then re-added'. The watcher remembers
    each profile's last snapshot separately, and compares only against
    that profile's previous state.

    Bedrock profiles have no mods folder; their snapshot is empty and the
    watcher quietly does nothing meaningful for them.
    """
    global _mod_change_flag, _mod_change_details
    while True:
        time.sleep(5)
        try:
            # Identify which profile we're currently watching
            active = get_active_profile().get("name", "")
            if not active:
                continue
            current = _get_mod_snapshot()
            with _watcher_lock:
                prev = _mod_watcher_states.get(active)
                if prev is None:
                    # First time we've seen this profile — establish baseline
                    # without raising a change event. This avoids the
                    # 'profile-switch looks like 78 added' issue.
                    _mod_watcher_states[active] = current
                    continue
                added   = [f for f in current if f not in prev]
                removed = [f for f in prev     if f not in current]
                changed = [f for f in current
                           if f in prev and current[f] != prev[f]]
                if added or removed or changed:
                    _mod_change_flag    = True
                    _mod_change_details = {
                        "added":   added,
                        "removed": removed,
                        "changed": changed,
                        "profile": active,
                        "at":      now_str(),
                    }
                    _mod_watcher_states[active] = current
                    _log_console(
                        f"Mods folder changed ({active}) — "
                        f"{len(added)} added, {len(removed)} removed, "
                        f"{len(changed)} updated. Rescan recommended.",
                        "warn"
                    )
        except Exception:
            pass


def get_mod_changes():
    """Return pending mod change details and clear the flag."""
    global _mod_change_flag
    with _watcher_lock:
        flag    = _mod_change_flag
        details = dict(_mod_change_details)
        _mod_change_flag = False
    return {"has_changes": flag, "details": details}


def start_mod_watcher():
    t = threading.Thread(target=_watch_mods, daemon=True)
    t.start()




# ── SMART COMMAND BUILDER ─────────────────────────────────────────────────────

# Per-profile sets of currently-online player names. Updated as join/leave
# events stream through the console output. Resistant to log buffer trimming
# and Geyser error spam (the previous log-scan approach scanned only the
# last 500 console lines and lost track of players when error storms pushed
# the join events out of that window).
_online_players_by_profile = {}   # {profile_name: set of player names}
_online_players_lock       = threading.Lock()


# Regex used by both the stream-event update path AND the fallback log
# rescan. Captures group 1 = player name, group 2 = event verb.
#
# Floodgate prefixes Bedrock player names with '.' by default to distinguish
# them from Java accounts (e.g. '.BedrockSam15'). The Java server logs them
# with the prefix included ('.BedrockSam15 joined the game'). We need to
# capture the full server-side name including any prefix or the resulting
# name won't match what Minecraft commands actually accept.
#
# Allowed leading-prefix characters: '.', '*', '~', '+', '_' — covers
# Floodgate's default plus the common alternatives admins set in
# floodgate config. The captured name itself is still bounded by word
# characters so it doesn't run into the next token.
_PLAYER_EVENT_RE = re.compile(r"[^\w.*~+]([.*~+_]?\w+) (joined the game|left the game|lost connection)")

# Standalone Bedrock servers (bedrock_server.exe) use a completely different
# log format than Java. They emit lines like:
#   [INFO] Player connected: PlayerName, xuid: 2535xxxxxxxxxxx
#   [INFO] Player disconnected: PlayerName, xuid: 2535xxxxxxxxxxx
#
# Player names can contain spaces (e.g., 'John Smith'), so we capture
# everything between the colon and the comma rather than just word chars.
# This regex is separate from the Java one to keep the intent clear and
# the patterns simpler — combining them produced an unreadable expression.
#
# Note: Bedrock-via-Geyser players (crossplay through a Java server) are
# already handled by _PLAYER_EVENT_RE above because Geyser surfaces them
# as Java-style `.PlayerName joined the game` events. This Bedrock regex
# only matters for STANDALONE Bedrock server profiles.
_BEDROCK_PLAYER_EVENT_RE = re.compile(r"Player (connected|disconnected): ([^,]+?),")


def _update_online_players_from_line(line, profile_name):
    """Called from _stream_output for each new console line. If the line
    is a join/leave event, update the per-profile online set.

    Tries the Java pattern first (most common — also catches Bedrock
    players coming through Geyser crossplay), then the standalone Bedrock
    pattern. Either match is fine; they shouldn't both match the same line.
    """
    if not profile_name:
        return

    # Try Java format first: "PlayerName joined the game"
    m = _PLAYER_EVENT_RE.search(line)
    if m:
        player, event = m.group(1), m.group(2)
        joined = "joined" in event
    else:
        # Try standalone Bedrock format: "Player connected: PlayerName, xuid: ..."
        m = _BEDROCK_PLAYER_EVENT_RE.search(line)
        if not m:
            return
        event, player = m.group(1), m.group(2).strip()
        joined = (event == "connected")

    with _online_players_lock:
        s = _online_players_by_profile.setdefault(profile_name, set())
        if joined:
            s.add(player)
        else:
            s.discard(player)


def _rebuild_online_players_from_log(profile_name):
    """Cold-start fallback: scan the console log for join/leave events
    matching this profile and rebuild the set. Called once on first
    get_online_players() if we have nothing tracked yet.

    Walks the entire current log buffer (up to 5000 lines), filtering by
    profile so Bedrock joins don't appear on the Java set. Much more
    reliable than the old 'scan last 500 lines unconditionally' approach.

    Tries Java pattern first, then standalone Bedrock pattern — matches
    the live-update logic in _update_online_players_from_line.
    """
    online = set()
    with _console_log_lock:
        snapshot = list(_console_log)
    for entry in snapshot:
        if entry.get("profile") and entry["profile"] != profile_name:
            continue
        line = entry.get("line", "")
        # Java pattern
        m = _PLAYER_EVENT_RE.search(line)
        if m:
            player, event = m.group(1), m.group(2)
            if "joined" in event: online.add(player)
            else:                 online.discard(player)
            continue
        # Standalone Bedrock pattern
        m = _BEDROCK_PLAYER_EVENT_RE.search(line)
        if m:
            event, player = m.group(1), m.group(2).strip()
            if event == "connected":  online.add(player)
            else:                     online.discard(player)
    with _online_players_lock:
        _online_players_by_profile[profile_name] = online


def get_online_players():
    """Return the list of players currently online on the ACTIVE profile."""
    profile_name = get_active_profile().get("name", "")
    if not profile_name:
        return []
    with _online_players_lock:
        s = _online_players_by_profile.get(profile_name)
    # Cold-start: first call after manager restart, set is missing.
    # Rebuild it from whatever's in the console log.
    if s is None:
        _rebuild_online_players_from_log(profile_name)
        with _online_players_lock:
            s = _online_players_by_profile.get(profile_name, set())
    return sorted(s)


def _clear_online_players_for_profile(name):
    """Wipe the online-players set for a profile (call when its server stops)."""
    with _online_players_lock:
        _online_players_by_profile.pop(name, None)


def get_all_known_players():
    online    = get_online_players()
    whitelist = [e.get("name","") for e in get_whitelist() if e.get("name")]
    seen = set(online)
    combined = list(online)
    for p in whitelist:
        if p not in seen:
            combined.append(p)
            seen.add(p)
    return combined


def get_installed_mod_slugs():
    cached = load_scan_cache()
    if not cached:
        return set()
    slugs = set()
    for key in ["compatible", "has_update", "wrong_version"]:
        for m in cached.get(key, []):
            if m.get("slug"):
                slugs.add(m["slug"])
    return slugs


ITEM_CATEGORIES = {
    "Combat": [
        # Swords (all tiers)
        "minecraft:wooden_sword", "minecraft:stone_sword", "minecraft:iron_sword",
        "minecraft:golden_sword", "minecraft:diamond_sword", "minecraft:netherite_sword",
        # Axes used as weapons
        "minecraft:wooden_axe", "minecraft:stone_axe", "minecraft:iron_axe",
        "minecraft:golden_axe", "minecraft:diamond_axe", "minecraft:netherite_axe",
        # Ranged
        "minecraft:bow", "minecraft:crossbow", "minecraft:trident",
        "minecraft:arrow", "minecraft:spectral_arrow", "minecraft:tipped_arrow",
        "minecraft:firework_rocket",
        # Defensive
        "minecraft:shield", "minecraft:totem_of_undying",
        # Mace + accessories (1.21+)
        "minecraft:mace", "minecraft:wind_charge",
    ],
    "Armor": [
        # Leather
        "minecraft:leather_helmet", "minecraft:leather_chestplate",
        "minecraft:leather_leggings", "minecraft:leather_boots",
        # Chainmail
        "minecraft:chainmail_helmet", "minecraft:chainmail_chestplate",
        "minecraft:chainmail_leggings", "minecraft:chainmail_boots",
        # Iron
        "minecraft:iron_helmet", "minecraft:iron_chestplate",
        "minecraft:iron_leggings", "minecraft:iron_boots",
        # Gold
        "minecraft:golden_helmet", "minecraft:golden_chestplate",
        "minecraft:golden_leggings", "minecraft:golden_boots",
        # Diamond
        "minecraft:diamond_helmet", "minecraft:diamond_chestplate",
        "minecraft:diamond_leggings", "minecraft:diamond_boots",
        # Netherite
        "minecraft:netherite_helmet", "minecraft:netherite_chestplate",
        "minecraft:netherite_leggings", "minecraft:netherite_boots",
        # Special
        "minecraft:elytra", "minecraft:turtle_helmet",
        # Horse armor
        "minecraft:leather_horse_armor", "minecraft:iron_horse_armor",
        "minecraft:golden_horse_armor", "minecraft:diamond_horse_armor",
    ],
    "Tools": [
        # Pickaxes
        "minecraft:wooden_pickaxe", "minecraft:stone_pickaxe", "minecraft:iron_pickaxe",
        "minecraft:golden_pickaxe", "minecraft:diamond_pickaxe", "minecraft:netherite_pickaxe",
        # Shovels
        "minecraft:wooden_shovel", "minecraft:stone_shovel", "minecraft:iron_shovel",
        "minecraft:golden_shovel", "minecraft:diamond_shovel", "minecraft:netherite_shovel",
        # Hoes
        "minecraft:wooden_hoe", "minecraft:stone_hoe", "minecraft:iron_hoe",
        "minecraft:golden_hoe", "minecraft:diamond_hoe", "minecraft:netherite_hoe",
        # Utility
        "minecraft:shears", "minecraft:flint_and_steel", "minecraft:fishing_rod",
        "minecraft:spyglass", "minecraft:brush", "minecraft:compass",
        "minecraft:recovery_compass", "minecraft:clock", "minecraft:lead",
        "minecraft:name_tag", "minecraft:bucket", "minecraft:water_bucket",
        "minecraft:lava_bucket", "minecraft:milk_bucket", "minecraft:powder_snow_bucket",
        "minecraft:saddle", "minecraft:carrot_on_a_stick", "minecraft:warped_fungus_on_a_stick",
    ],
    "Blocks (Common)": [
        # Vanilla basics + most-built-with
        "minecraft:stone", "minecraft:cobblestone", "minecraft:dirt",
        "minecraft:grass_block", "minecraft:sand", "minecraft:gravel",
        "minecraft:glass", "minecraft:obsidian", "minecraft:bedrock",
        # Wood (all six common)
        "minecraft:oak_planks", "minecraft:spruce_planks", "minecraft:birch_planks",
        "minecraft:jungle_planks", "minecraft:acacia_planks", "minecraft:dark_oak_planks",
        "minecraft:cherry_planks", "minecraft:mangrove_planks", "minecraft:bamboo_planks",
        # Logs (all common)
        "minecraft:oak_log", "minecraft:spruce_log", "minecraft:birch_log",
        "minecraft:jungle_log", "minecraft:acacia_log", "minecraft:dark_oak_log",
        "minecraft:cherry_log", "minecraft:mangrove_log",
        # Functional
        "minecraft:crafting_table", "minecraft:furnace", "minecraft:blast_furnace",
        "minecraft:smoker", "minecraft:chest", "minecraft:ender_chest",
        "minecraft:bookshelf", "minecraft:enchanting_table", "minecraft:anvil",
        "minecraft:grindstone", "minecraft:smithing_table", "minecraft:stonecutter",
        "minecraft:loom", "minecraft:cartography_table", "minecraft:fletching_table",
        "minecraft:lectern", "minecraft:beacon", "minecraft:conduit",
        "minecraft:respawn_anchor", "minecraft:lodestone",
        # Combat blocks
        "minecraft:tnt",
    ],
    "Blocks (Stone & Brick)": [
        "minecraft:stone_bricks", "minecraft:mossy_stone_bricks", "minecraft:cracked_stone_bricks",
        "minecraft:chiseled_stone_bricks", "minecraft:deepslate", "minecraft:cobbled_deepslate",
        "minecraft:polished_deepslate", "minecraft:deepslate_bricks", "minecraft:deepslate_tiles",
        "minecraft:bricks", "minecraft:nether_bricks", "minecraft:red_nether_bricks",
        "minecraft:end_stone", "minecraft:end_stone_bricks", "minecraft:purpur_block",
        "minecraft:prismarine", "minecraft:prismarine_bricks", "minecraft:dark_prismarine",
        "minecraft:quartz_block", "minecraft:smooth_quartz", "minecraft:chiseled_quartz_block",
        "minecraft:sandstone", "minecraft:smooth_sandstone", "minecraft:red_sandstone",
        "minecraft:terracotta", "minecraft:white_terracotta", "minecraft:concrete",
    ],
    "Materials": [
        # Ingots and gems
        "minecraft:iron_ingot", "minecraft:gold_ingot", "minecraft:copper_ingot",
        "minecraft:netherite_ingot", "minecraft:netherite_scrap",
        "minecraft:diamond", "minecraft:emerald", "minecraft:amethyst_shard",
        "minecraft:quartz", "minecraft:lapis_lazuli", "minecraft:nether_star",
        # Ores raw
        "minecraft:raw_iron", "minecraft:raw_gold", "minecraft:raw_copper",
        # Basics
        "minecraft:stick", "minecraft:string", "minecraft:leather",
        "minecraft:feather", "minecraft:bone", "minecraft:bone_meal",
        "minecraft:gunpowder", "minecraft:flint", "minecraft:paper",
        "minecraft:book", "minecraft:slime_ball", "minecraft:glass_bottle",
        "minecraft:clay_ball", "minecraft:wheat", "minecraft:sugar",
        "minecraft:egg", "minecraft:ink_sac", "minecraft:glow_ink_sac",
        # Nether & End
        "minecraft:blaze_rod", "minecraft:blaze_powder", "minecraft:ghast_tear",
        "minecraft:magma_cream", "minecraft:ender_pearl", "minecraft:ender_eye",
        "minecraft:end_crystal", "minecraft:shulker_shell", "minecraft:dragon_breath",
        "minecraft:phantom_membrane", "minecraft:echo_shard",
        # Crystals & special
        "minecraft:nether_wart", "minecraft:fermented_spider_eye",
        "minecraft:rabbit_foot", "minecraft:rabbit_hide",
        "minecraft:turtle_scute", "minecraft:nautilus_shell", "minecraft:heart_of_the_sea",
        "minecraft:honeycomb",
    ],
    "Food": [
        # Basics
        "minecraft:bread", "minecraft:apple", "minecraft:cookie", "minecraft:cake",
        "minecraft:pumpkin_pie",
        # Meats raw + cooked
        "minecraft:beef", "minecraft:cooked_beef",
        "minecraft:chicken", "minecraft:cooked_chicken",
        "minecraft:porkchop", "minecraft:cooked_porkchop",
        "minecraft:mutton", "minecraft:cooked_mutton",
        "minecraft:rabbit", "minecraft:cooked_rabbit",
        # Fish
        "minecraft:cod", "minecraft:cooked_cod",
        "minecraft:salmon", "minecraft:cooked_salmon",
        "minecraft:tropical_fish", "minecraft:pufferfish",
        # Crops
        "minecraft:carrot", "minecraft:potato", "minecraft:baked_potato",
        "minecraft:beetroot", "minecraft:melon_slice", "minecraft:sweet_berries",
        "minecraft:glow_berries", "minecraft:chorus_fruit",
        # Special
        "minecraft:golden_apple", "minecraft:enchanted_golden_apple",
        "minecraft:golden_carrot", "minecraft:honey_bottle", "minecraft:milk_bucket",
        "minecraft:rabbit_stew", "minecraft:beetroot_soup", "minecraft:mushroom_stew",
        "minecraft:suspicious_stew",
    ],
    "Mob Drops": [
        # Hostile drops
        "minecraft:rotten_flesh", "minecraft:bone", "minecraft:spider_eye",
        "minecraft:gunpowder", "minecraft:string", "minecraft:slime_ball",
        "minecraft:blaze_rod", "minecraft:ghast_tear", "minecraft:magma_cream",
        "minecraft:wither_skeleton_skull", "minecraft:dragon_egg", "minecraft:dragon_head",
        "minecraft:shulker_shell", "minecraft:phantom_membrane",
        # Passive drops
        "minecraft:feather", "minecraft:leather", "minecraft:rabbit_foot",
        "minecraft:rabbit_hide", "minecraft:nautilus_shell",
        # Heads
        "minecraft:zombie_head", "minecraft:skeleton_skull", "minecraft:creeper_head",
        "minecraft:player_head", "minecraft:piglin_head",
    ],
    "Transportation": [
        "minecraft:minecart", "minecraft:chest_minecart", "minecraft:furnace_minecart",
        "minecraft:tnt_minecart", "minecraft:hopper_minecart", "minecraft:command_block_minecart",
        "minecraft:rail", "minecraft:powered_rail", "minecraft:detector_rail",
        "minecraft:activator_rail",
        "minecraft:oak_boat", "minecraft:spruce_boat", "minecraft:birch_boat",
        "minecraft:jungle_boat", "minecraft:acacia_boat", "minecraft:dark_oak_boat",
        "minecraft:cherry_boat", "minecraft:mangrove_boat", "minecraft:bamboo_raft",
        "minecraft:oak_chest_boat", "minecraft:saddle",
    ],
    "Redstone": [
        "minecraft:redstone",
        "minecraft:redstone_torch", "minecraft:redstone_block", "minecraft:repeater",
        "minecraft:comparator", "minecraft:lever", "minecraft:tripwire_hook",
        "minecraft:daylight_detector", "minecraft:observer", "minecraft:target",
        "minecraft:dispenser", "minecraft:dropper", "minecraft:hopper",
        "minecraft:piston", "minecraft:sticky_piston", "minecraft:slime_block",
        "minecraft:honey_block", "minecraft:note_block", "minecraft:jukebox",
        "minecraft:redstone_lamp", "minecraft:bell",
        # Buttons
        "minecraft:stone_button", "minecraft:oak_button",
        # Pressure plates
        "minecraft:stone_pressure_plate", "minecraft:oak_pressure_plate",
        "minecraft:light_weighted_pressure_plate", "minecraft:heavy_weighted_pressure_plate",
        # 1.21+
        "minecraft:copper_bulb", "minecraft:crafter",
    ],
    "Decorative": [
        # Carpets all 16 colors
        "minecraft:white_carpet", "minecraft:orange_carpet", "minecraft:magenta_carpet",
        "minecraft:light_blue_carpet", "minecraft:yellow_carpet", "minecraft:lime_carpet",
        "minecraft:pink_carpet", "minecraft:gray_carpet", "minecraft:light_gray_carpet",
        "minecraft:cyan_carpet", "minecraft:purple_carpet", "minecraft:blue_carpet",
        "minecraft:brown_carpet", "minecraft:green_carpet", "minecraft:red_carpet",
        "minecraft:black_carpet",
        # Beds — at least give a few
        "minecraft:white_bed", "minecraft:red_bed", "minecraft:blue_bed",
        # Banners
        "minecraft:white_banner", "minecraft:red_banner", "minecraft:blue_banner",
        # Glass panes
        "minecraft:glass_pane", "minecraft:iron_bars",
        # Plants & decoration
        "minecraft:flower_pot", "minecraft:vines", "minecraft:lily_pad",
        "minecraft:sunflower", "minecraft:rose_bush", "minecraft:peony",
        "minecraft:dandelion", "minecraft:poppy", "minecraft:torchflower",
        "minecraft:cornflower", "minecraft:lilac", "minecraft:azalea",
        # Light sources
        "minecraft:torch", "minecraft:soul_torch", "minecraft:lantern",
        "minecraft:soul_lantern", "minecraft:sea_lantern", "minecraft:glowstone",
        "minecraft:shroomlight", "minecraft:end_rod", "minecraft:campfire",
        "minecraft:soul_campfire", "minecraft:candle",
        # Paintings
        "minecraft:painting", "minecraft:item_frame", "minecraft:glow_item_frame",
        # Misc
        "minecraft:armor_stand",
    ],
    "Wool & Dyes": [
        # Wool all 16 colors
        "minecraft:white_wool", "minecraft:orange_wool", "minecraft:magenta_wool",
        "minecraft:light_blue_wool", "minecraft:yellow_wool", "minecraft:lime_wool",
        "minecraft:pink_wool", "minecraft:gray_wool", "minecraft:light_gray_wool",
        "minecraft:cyan_wool", "minecraft:purple_wool", "minecraft:blue_wool",
        "minecraft:brown_wool", "minecraft:green_wool", "minecraft:red_wool",
        "minecraft:black_wool",
        # Dyes all 16 colors
        "minecraft:white_dye", "minecraft:orange_dye", "minecraft:magenta_dye",
        "minecraft:light_blue_dye", "minecraft:yellow_dye", "minecraft:lime_dye",
        "minecraft:pink_dye", "minecraft:gray_dye", "minecraft:light_gray_dye",
        "minecraft:cyan_dye", "minecraft:purple_dye", "minecraft:blue_dye",
        "minecraft:brown_dye", "minecraft:green_dye", "minecraft:red_dye",
        "minecraft:black_dye",
    ],
    "Potions & Magic": [
        "minecraft:potion", "minecraft:splash_potion", "minecraft:lingering_potion",
        "minecraft:glass_bottle", "minecraft:experience_bottle",
        "minecraft:enchanted_book", "minecraft:enchanting_table",
        "minecraft:end_crystal", "minecraft:totem_of_undying",
        "minecraft:beacon", "minecraft:conduit", "minecraft:nether_star",
        "minecraft:dragon_breath", "minecraft:dragon_egg",
        # Brewing supplies
        "minecraft:brewing_stand", "minecraft:cauldron",
        "minecraft:nether_wart", "minecraft:fermented_spider_eye",
        "minecraft:glistering_melon_slice", "minecraft:golden_carrot",
        "minecraft:ghast_tear", "minecraft:blaze_powder",
        "minecraft:rabbit_foot", "minecraft:phantom_membrane",
    ],
    "Eggs (Spawn)": [
        # Common mobs people want to spawn — partial list (vanilla has 70+ spawn eggs)
        "minecraft:cow_spawn_egg", "minecraft:pig_spawn_egg", "minecraft:sheep_spawn_egg",
        "minecraft:chicken_spawn_egg", "minecraft:horse_spawn_egg", "minecraft:wolf_spawn_egg",
        "minecraft:cat_spawn_egg", "minecraft:fox_spawn_egg", "minecraft:rabbit_spawn_egg",
        "minecraft:llama_spawn_egg", "minecraft:parrot_spawn_egg", "minecraft:panda_spawn_egg",
        "minecraft:bee_spawn_egg", "minecraft:axolotl_spawn_egg", "minecraft:turtle_spawn_egg",
        "minecraft:frog_spawn_egg", "minecraft:goat_spawn_egg", "minecraft:camel_spawn_egg",
        "minecraft:sniffer_spawn_egg", "minecraft:armadillo_spawn_egg",
        # Hostile
        "minecraft:zombie_spawn_egg", "minecraft:skeleton_spawn_egg", "minecraft:creeper_spawn_egg",
        "minecraft:spider_spawn_egg", "minecraft:enderman_spawn_egg", "minecraft:witch_spawn_egg",
        "minecraft:slime_spawn_egg", "minecraft:blaze_spawn_egg", "minecraft:ghast_spawn_egg",
        "minecraft:wither_skeleton_spawn_egg", "minecraft:warden_spawn_egg",
        "minecraft:piglin_spawn_egg", "minecraft:hoglin_spawn_egg",
        "minecraft:villager_spawn_egg", "minecraft:wandering_trader_spawn_egg",
        "minecraft:iron_golem_spawn_egg", "minecraft:snow_golem_spawn_egg",
        "minecraft:allay_spawn_egg",
    ],
    "Music & Discs": [
        # All vanilla discs as of 1.21
        "minecraft:music_disc_13", "minecraft:music_disc_cat", "minecraft:music_disc_blocks",
        "minecraft:music_disc_chirp", "minecraft:music_disc_far", "minecraft:music_disc_mall",
        "minecraft:music_disc_mellohi", "minecraft:music_disc_stal", "minecraft:music_disc_strad",
        "minecraft:music_disc_ward", "minecraft:music_disc_11", "minecraft:music_disc_wait",
        "minecraft:music_disc_otherside", "minecraft:music_disc_5", "minecraft:music_disc_pigstep",
        "minecraft:music_disc_relic", "minecraft:music_disc_creator",
        "minecraft:music_disc_creator_music_box", "minecraft:music_disc_precipice",
        "minecraft:jukebox",
    ],
    "Special": [
        "minecraft:command_block", "minecraft:repeating_command_block",
        "minecraft:chain_command_block", "minecraft:structure_block", "minecraft:structure_void",
        "minecraft:barrier", "minecraft:jigsaw", "minecraft:light",
        "minecraft:debug_stick", "minecraft:knowledge_book",
        "minecraft:written_book", "minecraft:writable_book",
        "minecraft:trial_key", "minecraft:ominous_trial_key", "minecraft:ominous_bottle",
    ],
}



BLOCK_CATEGORIES = {
    "Natural": [
        "minecraft:stone","minecraft:dirt","minecraft:grass_block","minecraft:sand",
        "minecraft:gravel","minecraft:clay","minecraft:cobblestone","minecraft:bedrock",
        "minecraft:obsidian","minecraft:water","minecraft:lava","minecraft:ice",
        "minecraft:snow_block","minecraft:netherrack","minecraft:end_stone",
    ],
    "Wood": [
        "minecraft:oak_planks","minecraft:spruce_planks","minecraft:birch_planks",
        "minecraft:jungle_planks","minecraft:acacia_planks","minecraft:dark_oak_planks",
        "minecraft:mangrove_planks","minecraft:cherry_planks","minecraft:bamboo_planks",
        "minecraft:oak_log","minecraft:spruce_log","minecraft:birch_log",
    ],
    "Ore": [
        "minecraft:coal_ore","minecraft:iron_ore","minecraft:gold_ore",
        "minecraft:diamond_ore","minecraft:emerald_ore","minecraft:redstone_ore",
        "minecraft:lapis_ore","minecraft:copper_ore","minecraft:netherite_block",
        "minecraft:diamond_block","minecraft:iron_block","minecraft:gold_block",
    ],
    "Building": [
        "minecraft:bricks","minecraft:stone_bricks","minecraft:nether_bricks",
        "minecraft:quartz_block","minecraft:smooth_stone","minecraft:polished_andesite",
        "minecraft:polished_granite","minecraft:polished_diorite","minecraft:glass",
        "minecraft:white_concrete","minecraft:black_concrete","minecraft:terracotta",
    ],
    "Glass": [
        "minecraft:glass","minecraft:white_stained_glass","minecraft:red_stained_glass",
        "minecraft:blue_stained_glass","minecraft:green_stained_glass",
        "minecraft:yellow_stained_glass","minecraft:tinted_glass","minecraft:glass_pane",
    ],
    "Utility": [
        "minecraft:chest","minecraft:crafting_table","minecraft:furnace",
        "minecraft:blast_furnace","minecraft:smoker","minecraft:enchanting_table",
        "minecraft:anvil","minecraft:cartography_table","minecraft:smithing_table",
        "minecraft:loom","minecraft:beacon","minecraft:hopper",
    ],
    "Plants": [
        "minecraft:oak_leaves","minecraft:spruce_leaves","minecraft:birch_leaves",
        "minecraft:oak_sapling","minecraft:flowering_azalea","minecraft:lily_pad",
        "minecraft:tall_grass","minecraft:large_fern","minecraft:cactus",
        "minecraft:sugar_cane","minecraft:bamboo","minecraft:dandelion",
        "minecraft:poppy","minecraft:rose_bush",
    ],
    "Redstone": [
        "minecraft:redstone_block","minecraft:redstone_torch","minecraft:redstone_lamp",
        "minecraft:repeater","minecraft:comparator","minecraft:piston",
        "minecraft:sticky_piston","minecraft:observer","minecraft:dispenser",
        "minecraft:dropper","minecraft:lever","minecraft:tripwire_hook",
    ],
    "Decoration": [
        "minecraft:torch","minecraft:lantern","minecraft:soul_lantern","minecraft:painting",
        "minecraft:item_frame","minecraft:glow_item_frame","minecraft:flower_pot",
        "minecraft:armor_stand","minecraft:end_rod","minecraft:sea_lantern",
        "minecraft:campfire","minecraft:bookshelf",
    ],
}
ENCHANT_OPTIONS = [
    "minecraft:sharpness","minecraft:smite","minecraft:bane_of_arthropods",
    "minecraft:knockback","minecraft:fire_aspect","minecraft:looting",
    "minecraft:efficiency","minecraft:fortune","minecraft:silk_touch",
    "minecraft:unbreaking","minecraft:mending","minecraft:protection",
    "minecraft:fire_protection","minecraft:blast_protection",
    "minecraft:projectile_protection","minecraft:feather_falling",
    "minecraft:thorns","minecraft:respiration","minecraft:aqua_affinity",
    "minecraft:depth_strider","minecraft:power","minecraft:punch",
    "minecraft:flame","minecraft:infinity","minecraft:riptide",
    "minecraft:loyalty","minecraft:channeling","minecraft:impaling",
    "minecraft:quick_charge","minecraft:multishot","minecraft:piercing",
    "minecraft:swift_sneak","minecraft:soul_speed",
]

EFFECT_OPTIONS = [
    "minecraft:speed","minecraft:slowness","minecraft:haste","minecraft:mining_fatigue",
    "minecraft:strength","minecraft:instant_health","minecraft:instant_damage",
    "minecraft:jump_boost","minecraft:nausea","minecraft:regeneration",
    "minecraft:resistance","minecraft:fire_resistance","minecraft:water_breathing",
    "minecraft:invisibility","minecraft:blindness","minecraft:night_vision",
    "minecraft:hunger","minecraft:weakness","minecraft:poison","minecraft:wither",
    "minecraft:health_boost","minecraft:absorption","minecraft:saturation",
    "minecraft:glowing","minecraft:levitation","minecraft:luck","minecraft:unluck",
    "minecraft:slow_falling","minecraft:conduit_power","minecraft:dolphins_grace",
    "minecraft:darkness",
]

DURATION_OPTIONS = [
    {"label":"1 second",   "value":"20"},
    {"label":"5 seconds",  "value":"100"},
    {"label":"10 seconds", "value":"200"},
    {"label":"30 seconds", "value":"600"},
    {"label":"1 minute",   "value":"1200"},
    {"label":"5 minutes",  "value":"6000"},
    {"label":"Forever",    "value":"999999"},
]

AMPLIFIER_OPTIONS = [
    {"label":"Level I",   "value":"0"},
    {"label":"Level II",  "value":"1"},
    {"label":"Level III", "value":"2"},
    {"label":"Level IV",  "value":"3"},
    {"label":"Level V",   "value":"4"},
]

STRUCTURE_OPTIONS = [
    "minecraft:village_plains","minecraft:village_desert","minecraft:village_taiga",
    "minecraft:village_savanna","minecraft:village_snowy","minecraft:stronghold",
    "minecraft:mineshaft","minecraft:mansion","minecraft:ocean_monument",
    "minecraft:fortress","minecraft:bastion_remnant","minecraft:end_city",
    "minecraft:ruined_portal","minecraft:shipwreck","minecraft:buried_treasure",
    "minecraft:desert_pyramid","minecraft:jungle_pyramid","minecraft:swamp_hut",
    "minecraft:igloo","minecraft:pillager_outpost","minecraft:ocean_ruin_cold",
    "minecraft:ancient_city","minecraft:trail_ruins",
]

BIOME_OPTIONS = [
    "minecraft:plains","minecraft:forest","minecraft:desert","minecraft:taiga",
    "minecraft:jungle","minecraft:savanna","minecraft:swamp","minecraft:badlands",
    "minecraft:ocean","minecraft:deep_ocean","minecraft:snowy_plains",
    "minecraft:windswept_hills",
    "terralith:arid_highlands","terralith:blooming_valley","terralith:brushland",
    "terralith:canyon","terralith:crags","terralith:desert_spires",
    "terralith:emerald_peaks","terralith:highlands","terralith:lavender_forest",
    "terralith:lush_valley","terralith:mirage_isles","terralith:moonlight_grove",
    "terralith:rocky_mountains","terralith:sakura_valley","terralith:scarlet_mountains",
    "terralith:yellowstone",
]


def _field_spec(field_name, field_options=None):
    """Determine smart field spec for a given field name."""
    player_fields = {"player","player1","player2","target"}
    coord_fields  = {"x","y","z","x1","y1","z1","x2","y2","z2","dx","dy","dz"}
    num_fields    = {"count","amount","level","radius"}

    if field_name in player_fields:
        return {"type": "player"}
    if field_name in coord_fields:
        return {"type": "coord", "axis": field_name[-1] if field_name[-1] in "xyz" else "x"}
    if field_name == "duration":
        return {"type": "select_labeled", "options": DURATION_OPTIONS}
    if field_name == "amplifier":
        return {"type": "select_labeled", "options": AMPLIFIER_OPTIONS}
    if field_name in num_fields:
        defaults = {"count":1,"amount":1,"level":1,"radius":1000}
        return {"type": "number", "default": defaults.get(field_name,1)}
    if field_name == "item":
        return {"type": "item_picker", "categories": ITEM_CATEGORIES}
    if field_name == "block":
        return {"type": "block_picker", "categories": BLOCK_CATEGORIES}
    if field_name == "enchantment":
        return {"type": "searchable_select", "options": ENCHANT_OPTIONS}
    if field_name == "effect":
        return {"type": "searchable_select", "options": EFFECT_OPTIONS}
    if field_name == "structure":
        return {"type": "select", "options": STRUCTURE_OPTIONS}
    if field_name == "biome":
        return {"type": "searchable_select", "options": BIOME_OPTIONS}
    if field_options:
        return {"type": "select", "options": field_options}
    return {"type": "text"}


# ── MOD COMMAND CATALOG ──────────────────────────────────────────────────────


def _normalize_slug(slug):
    """Normalize a mod slug for comparison: lowercase, strip non-alphanumeric."""
    if not slug:
        return ""
    import re as _re
    return _re.sub(r"[^a-z0-9]", "", slug.lower())


MOD_COMMANDS_BUILTIN_FILE = os.path.join(SCRIPT_DIR, "assets", "mod_commands_builtin.json")
MOD_COMMANDS_USER_FILE    = os.path.join(USER_DATA_DIR, "mod_commands_user.json")


def load_mod_commands_catalog():
    """Load the merged mod command catalog: built-in first, then user overrides.
    Returns a dict mapping display_name → {"slug": str, "commands": [...]}.
    User entries with the same display_name replace built-in ones entirely.
    """
    catalog = {}
    # Load built-in
    try:
        with open(MOD_COMMANDS_BUILTIN_FILE, "r", encoding="utf-8") as f:
            catalog.update(json.load(f))
    except Exception as e:
        print(f"[mod-catalog] Built-in load failed: {e}")
    # Load user overrides
    if os.path.exists(MOD_COMMANDS_USER_FILE):
        try:
            with open(MOD_COMMANDS_USER_FILE, "r", encoding="utf-8") as f:
                catalog.update(json.load(f))
        except Exception as e:
            print(f"[mod-catalog] User overrides load failed: {e}")
    return catalog


def save_user_mod_commands(catalog):
    """Persist user mod command overrides to JSON. Pass the full user-only dict."""
    try:
        with open(MOD_COMMANDS_USER_FILE, "w", encoding="utf-8") as f:
            json.dump(catalog, f, indent=2, ensure_ascii=False)
        return True
    except Exception as e:
        print(f"[mod-catalog] Save failed: {e}")
        return False


def load_user_mod_commands():
    """Read user override file. Empty dict if missing."""
    if not os.path.exists(MOD_COMMANDS_USER_FILE):
        return {}
    try:
        with open(MOD_COMMANDS_USER_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def detect_uncovered_mods():
    """Return list of installed mod slugs that have no catalog entry.
    Useful for the 'mods missing commands' UI hint.
    """
    installed = get_installed_mod_slugs()
    catalog = load_mod_commands_catalog()
    covered_slugs = {entry.get("slug") for entry in catalog.values() if entry.get("slug")}
    uncovered = []
    for slug in installed:
        if slug not in covered_slugs:
            uncovered.append(slug)
    return sorted(uncovered)


# Commands that work on Bedrock with the same syntax as Java.
# Names referencing "whitelist" are renamed to "allowlist" automatically below.
# Anything not in this set (per built-in category) is dropped for Bedrock.
_BEDROCK_COMMAND_NAMES = {
    "Player": {"Teleport Player", "Teleport to Player", "Give Item", "Gamemode", "Kick Player", "Kill Player"},
    "World":  {"Set Time", "Set Weather", "Fill Area"},
    "Server": {"List Players", "Save World", "Broadcast Message", "Op Player", "Deop Player",
               "Whitelist Add", "Whitelist Remove"},
}


def _bedrock_filter_command(category, cmd):
    """Return a possibly-rewritten command for Bedrock, or None to drop it."""
    if cmd.get("name") not in _BEDROCK_COMMAND_NAMES.get(category, set()):
        return None
    # Bedrock uses "allowlist" instead of "whitelist". Rewrite both the
    # display name and the underlying server command.
    out = dict(cmd)
    name = out.get("name", "")
    template = out.get("template", "")
    if "Whitelist" in name:
        out["name"] = name.replace("Whitelist", "Allowlist")
    if template.startswith("whitelist "):
        out["template"] = template.replace("whitelist ", "allowlist ", 1)
    return out


def get_smart_command_registry():
    """Return command categories appropriate for the active profile.

    - Java: BUILTIN_COMMANDS plus per-mod categories for installed mods.
    - Bedrock: a filtered set of built-in commands only (no Java mods);
      whitelist commands are rewritten to allowlist.
    """
    profile = get_active_profile()
    ptype   = get_profile_type(profile)
    registry = []

    def enhance(cmd):
        out = dict(cmd)
        out["field_specs"] = {}
        for field in cmd.get("fields", []):
            opts = cmd.get("field_options", {}).get(field)
            out["field_specs"][field] = _field_spec(field, opts)
        return out

    if ptype == "bedrock":
        # Filtered + relabeled built-in categories. No mod catalog applies.
        for cat in BUILTIN_COMMANDS:
            cat_name = cat["category"]
            filtered = []
            for c in cat["commands"]:
                br = _bedrock_filter_command(cat_name, c)
                if br is not None:
                    filtered.append(enhance(br))
            if filtered:
                registry.append({"category": cat_name, "commands": filtered})
        return registry

    # Java/Fabric path — unchanged from before
    installed = get_installed_mod_slugs()
    for cat in BUILTIN_COMMANDS:
        registry.append({**cat, "commands": [enhance(c) for c in cat["commands"]]})

    catalog = load_mod_commands_catalog()
    installed_norm = {_normalize_slug(s) for s in installed}
    for display_name, entry in catalog.items():
        slug = entry.get("slug")
        cmds = entry.get("commands", [])
        if not slug or not cmds:
            continue
        candidate_slugs = [slug] + list(entry.get("aliases", []) or [])
        if not any(_normalize_slug(s) in installed_norm for s in candidate_slugs):
            continue
        registry.append({
            "category": display_name,
            "commands": [enhance(c) for c in cmds],
        })

    return registry


# ── MODPACK CONFIG ────────────────────────────────────────────────────────────

MP_CONFIG_FILE = os.path.join(USER_DATA_DIR, "modpack_config.json")

DEFAULT_MP_CONFIG = {
    "required": [
        {"slug": "fabric-api",              "name": "Fabric API"},
        {"slug": "client-recipe-fix",       "name": "Client Recipe Fix"},
        {"slug": "appleskin",               "name": "AppleSkin"},
        {"slug": "xaeros-minimap",          "name": "Xaero's Minimap"},
        {"slug": "xaeros-world-map",        "name": "Xaero's World Map"},
        {"slug": "waystones-x-xaeros-maps", "name": "Xaero's Maps x Waystones"},
        {"slug": "travelersbackpack",       "name": "Traveler's Backpack"},
        {"slug": "modmenu",                 "name": "Mod Menu"},
        {"slug": "spawn-animations",        "name": "Spawn Animations"},
    ],
    "optional": [
        {"slug": "sodium",                       "name": "Sodium"},
        {"slug": "reeses-sodium-options",        "name": "Reese's Sodium Options"},
        {"slug": "jade",                         "name": "Jade"},
        {"slug": "betterf3",                     "name": "BetterF3"},
        {"slug": "inventory-profiles-next",      "name": "Inventory Profiles Next"},
        {"slug": "libipn",                       "name": "libIPN"},
        {"slug": "continuity",                   "name": "Continuity"},
        {"slug": "yacl",                         "name": "YetAnotherConfigLib"},
        {"slug": "explorers-compass",            "name": "Explorer's Compass"},
        {"slug": "natures-compass",              "name": "Nature's Compass"},
        {"slug": "playeranimator",               "name": "Player Animation Library"},
        {"slug": "cloth-config",                 "name": "Cloth Config API"},
        {"slug": "farmers-delight-refabricated", "name": "Farmer's Delight"},
    ],
    "server": [],
    "excluded": [],
}


def load_modpack_config():
    if not os.path.exists(MP_CONFIG_FILE):
        return DEFAULT_MP_CONFIG.copy()
    try:
        with open(MP_CONFIG_FILE) as f:
            return json.load(f)
    except Exception:
        return DEFAULT_MP_CONFIG.copy()


def save_modpack_config(cfg):
    with open(MP_CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)


def generate_mrpack_from_config(pack_type="required", output_dir=None):
    """Generate .mrpack using the saved modpack config buckets.
    pack_type: required | optional | server | full
    """
    detect_versions()
    output_dir = output_dir or SCRIPT_DIR
    os.makedirs(output_dir, exist_ok=True)
    cfg = load_modpack_config()

    if pack_type == "required":
        mod_list  = cfg.get("required", [])
        pack_name = "FoS Kellex — Required Pack"
        filename  = f"FoSKellex-Required-{MC_VERSION()}.mrpack"
    elif pack_type == "optional":
        mod_list  = cfg.get("optional", [])
        pack_name = "FoS Kellex — Optional Pack"
        filename  = f"FoSKellex-Optional-{MC_VERSION()}.mrpack"
    elif pack_type == "server":
        mod_list  = cfg.get("server", [])
        pack_name = "FoS Kellex — Server Pack"
        filename  = f"FoSKellex-Server-{MC_VERSION()}.mrpack"
    else:
        # full = required + optional
        mod_list  = cfg.get("required", []) + cfg.get("optional", [])
        pack_name = "FoS Kellex — Full Pack"
        filename  = f"FoSKellex-Full-{MC_VERSION()}.mrpack"

    out_path = os.path.join(output_dir, filename)
    files    = []
    failed   = []

    for mod in mod_list:
        slug = mod.get("slug")
        if not slug:
            continue
        v = get_latest_version_for_slug(slug)
        if not v:
            failed.append(mod.get("name", slug))
            continue
        files.append({
            "path":      f"mods/{v['filename']}",
            "hashes":    {"sha512": v["hash"] or ""},
            "env":       {"client": "required", "server": "unsupported"},
            "downloads": [v["url"]],
            "fileSize":  v["size"],
        })

    index = {
        "formatVersion": 1,
        "game":          "minecraft",
        "versionId":     MC_VERSION(),
        "name":          pack_name,
        "summary":       f"Client modpack for FoS Kellex — MC {MC_VERSION()} / Fabric {FABRIC_VERSION()}. Generated {now_str()}.",
        "files":         files,
        "dependencies":  {"minecraft": MC_VERSION(), "fabric-loader": FABRIC_VERSION()},
    }

    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("modrinth.index.json", json.dumps(index, indent=2))
        zf.writestr("overrides/.gitkeep", "")

    return {
        "success":      True,
        "path":         out_path,
        "filename":     filename,
        "pack_name":    pack_name,
        "mod_count":    len(files),
        "failed":       failed,
        "generated_at": now_str(),
    }


# ── SCAN CACHE ───────────────────────────────────────────────────────────────

_scan_cache_file = os.path.join(USER_DATA_DIR, "last_scan_cache.json")

def save_scan_cache(results):
    try:
        with open(_scan_cache_file, "w") as f:
            json.dump(results, f, indent=2)
    except Exception:
        pass

def load_scan_cache():
    if not os.path.exists(_scan_cache_file):
        return None
    try:
        with open(_scan_cache_file) as f:
            return json.load(f)
    except Exception:
        return None

# ── STATUS ────────────────────────────────────────────────────────────────────

# ── PLAYER HISTORY ────────────────────────────────────────────────────────────

PLAYER_HISTORY_FILE = os.path.join(USER_DATA_DIR, "player_history.json")


def load_player_history():
    if not os.path.exists(PLAYER_HISTORY_FILE):
        return {}
    try:
        with open(PLAYER_HISTORY_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_player_history(history):
    with open(PLAYER_HISTORY_FILE, "w") as f:
        json.dump(history, f, indent=2)


def update_player_history():
    """
    Parse latest.log and update persistent player history.
    Calculates session durations from join/leave pairs.
    """
    log_path = os.path.join(LOGS_DIR(), "latest.log")
    if not os.path.exists(log_path):
        return {}

    history   = load_player_history()
    join_re   = re.compile(r"\[(\d{2}:\d{2}:\d{2})\].*?(\w+) joined the game")
    leave_re  = re.compile(r"\[(\d{2}:\d{2}:\d{2})\].*?(\w+) (?:left the game|lost connection|disconnected)")
    today     = datetime.date.today().isoformat()
    sessions  = {}   # player -> join time for open sessions

    with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            jm = join_re.search(line)
            if jm:
                t, player = jm.groups()
                sessions[player] = t
                if player not in history:
                    history[player] = {
                        "first_seen":    today,
                        "last_seen":     today,
                        "session_count": 0,
                        "total_minutes": 0,
                        "sessions":      [],
                    }
                history[player]["last_seen"] = today

            lm = leave_re.search(line)
            if lm:
                t, player = lm.groups()
                if player in sessions:
                    join_t = sessions.pop(player)
                    # Calculate duration in minutes
                    try:
                        fmt = "%H:%M:%S"
                        j   = datetime.datetime.strptime(join_t, fmt)
                        l   = datetime.datetime.strptime(t,      fmt)
                        mins = max(0, int((l - j).total_seconds() / 60))
                    except Exception:
                        mins = 0

                    if player in history:
                        history[player]["session_count"] += 1
                        history[player]["total_minutes"] += mins
                        history[player]["sessions"].append({
                            "date":    today,
                            "join":    join_t,
                            "leave":   t,
                            "minutes": mins,
                        })
                        # Keep last 100 sessions per player
                        if len(history[player]["sessions"]) > 100:
                            history[player]["sessions"] =                                 history[player]["sessions"][-100:]

    save_player_history(history)
    return history


def get_player_history_summary():
    """Return sorted summary list for the history page."""
    update_player_history()
    history = load_player_history()
    summary = []
    for player, data in history.items():
        hrs  = data.get("total_minutes", 0) // 60
        mins = data.get("total_minutes", 0) % 60
        summary.append({
            "player":        player,
            "first_seen":    data.get("first_seen",    "—"),
            "last_seen":     data.get("last_seen",     "—"),
            "session_count": data.get("session_count", 0),
            "total_minutes": data.get("total_minutes", 0),
            "time_display":  f"{hrs}h {mins}m" if hrs else f"{mins}m",
            "recent_sessions": data.get("sessions", [])[-5:],
        })
    summary.sort(key=lambda x: x["total_minutes"], reverse=True)
    return {"players": summary, "generated_at": now_str()}


# ── CHUNKY PRE-GENERATOR ──────────────────────────────────────────────────────

def get_chunky_status():
    """Parse console log for Chunky progress messages."""
    with _console_log_lock:
        recent = _console_log[-200:]
    progress = None
    for entry in reversed(recent):
        line = entry.get("line", "")
        if "chunky" in line.lower() and "%" in line:
            progress = line.strip()
            break
    return {
        "running":  any("chunky" in e.get("line","").lower() and
                        "%" in e.get("line","")
                        for e in recent[-20:]),
        "progress": progress,
    }


def start_chunky(radius=1000, world="world", center_x=0, center_z=0):
    """Start Chunky pre-generation via server commands."""
    commands = [
        f"chunky world {world}",
        f"chunky center {center_x} {center_z}",
        f"chunky radius {radius}",
        "chunky start",
    ]
    for cmd in commands:
        send_command(cmd)
    return {"success": True, "commands": commands}


def stop_chunky():
    send_command("chunky stop")
    return {"success": True}


def pause_chunky():
    send_command("chunky pause")
    return {"success": True}


# ── CRASH REPORTS ─────────────────────────────────────────────────────────────

def list_crash_reports():
    crash_dir = os.path.join(SERVER_DIR(), "crash-reports")
    if not os.path.exists(crash_dir):
        return []
    reports = []
    for fn in sorted(os.listdir(crash_dir), reverse=True):
        if fn.endswith(".txt"):
            path = os.path.join(crash_dir, fn)
            try:
                size = os.path.getsize(path)
                mtime = datetime.datetime.fromtimestamp(
                    os.path.getmtime(path)).strftime("%Y-%m-%d %H:%M")
                reports.append({
                    "filename": fn,
                    "size_kb":  round(size / 1024, 1),
                    "date":     mtime,
                })
            except Exception:
                pass
    return reports[:20]


def read_crash_report(filename):
    crash_dir = os.path.join(SERVER_DIR(), "crash-reports")
    path      = os.path.join(crash_dir, filename)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read()
    except Exception:
        return None


# ── GEYSER CONFIG ─────────────────────────────────────────────────────────────

def get_geyser_config():
    """Read Geyser config.yml and return as a dict of key-value pairs."""
    config_path = os.path.join(CONFIG_DIR(), "geyser-fabric", "config.yml")
    if not os.path.exists(config_path):
        return {"error": f"Geyser config not found: {config_path}"}
    result = {}
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if stripped.startswith("#") or ":" not in stripped:
                    continue
                k, _, v = stripped.partition(":")
                result[k.strip()] = v.strip()
    except Exception as e:
        return {"error": str(e)}
    return result


def save_geyser_config(updates):
    """Update specific keys in Geyser config.yml."""
    config_path = os.path.join(CONFIG_DIR(), "geyser-fabric", "config.yml")
    if not os.path.exists(config_path):
        return {"success": False, "reason": "Geyser config not found"}
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        new_lines = []
        for line in lines:
            stripped = line.strip()
            if not stripped.startswith("#") and ":" in stripped:
                k = stripped.split(":")[0].strip()
                if k in updates:
                    indent = len(line) - len(line.lstrip())
                    line   = " " * indent + f"{k}: {updates[k]}\n"
            new_lines.append(line)
        with open(config_path, "w", encoding="utf-8") as f:
            f.writelines(new_lines)
        return {"success": True}
    except Exception as e:
        return {"success": False, "reason": str(e)}


GEYSER_KEY_DOCS = {
    "bedrock-port":            ("Bedrock Port",            "Port Bedrock clients connect to. Default: 19132"),
    "enable-integrated-pack":  ("Integrated Resource Pack","Set false to stop download prompts for tablet players"),
    "force-resource-packs":    ("Force Resource Packs",    "Set false to allow joining without accepting packs"),
    "auth-type":               ("Auth Type",               "floodgate = use Floodgate for auth (recommended)"),
    "allow-third-party-capes": ("Allow Third-Party Capes", "Show Optifine/Minecr.af capes on Bedrock clients"),
    "show-cooldown":           ("Show Cooldown",           "Show attack cooldown indicator to Bedrock players"),
    "command-suggestions":     ("Command Suggestions",     "Send command suggestions to Bedrock clients"),
    "passthrough-motd":        ("Passthrough MOTD",        "Use Java server MOTD for Bedrock server list"),
    "passthrough-player-counts":("Passthrough Player Counts","Use Java server player counts"),
    "max-players":             ("Max Players",             "Max Bedrock players. Should match Java server max."),
}


# ── TAILSCALE STATUS ──────────────────────────────────────────────────────────

def get_tailscale_status():
    """Check if Tailscale is running and get the Tailscale IP."""
    try:
        if platform.system() == "Windows":
            result = subprocess.check_output(
                ["tailscale", "ip", "--4"],
                stderr=subprocess.DEVNULL, timeout=3
            ).decode().strip()
            return {"connected": True, "ip": result}
        else:
            result = subprocess.check_output(
                ["tailscale", "ip", "--4"],
                stderr=subprocess.DEVNULL, timeout=3
            ).decode().strip()
            return {"connected": True, "ip": result}
    except Exception:
        pass
    # Try reading from network interfaces
    try:
        import socket
        hostname = socket.gethostname()
        ips = socket.getaddrinfo(hostname, None)
        for ip in ips:
            addr = ip[4][0]
            if addr.startswith("100."):  # Tailscale range
                return {"connected": True, "ip": addr}
    except Exception:
        pass
    return {"connected": False, "ip": None}


# ── DISCORD WEBHOOK ───────────────────────────────────────────────────────────

DISCORD_CONFIG_FILE = os.path.join(USER_DATA_DIR, "discord_config.json")

# Run the one-time migration of legacy user data into the data/ folder.
_migrate_user_data()

# Surface the data location in logs so users can see exactly where their
# profiles, mod commands, and other persistent state live.
print(f"[kellex] Install folder: {SCRIPT_DIR}")
print(f"[kellex] User data:      {USER_DATA_DIR}")
_existing_data = sorted(f for f in os.listdir(USER_DATA_DIR) if not f.startswith('.')) if os.path.exists(USER_DATA_DIR) else []
if _existing_data:
    print(f"[kellex] Data files:     {', '.join(_existing_data)}")
else:
    print(f"[kellex] Data files:     (none yet — fresh install)")


def load_discord_config():
    if not os.path.exists(DISCORD_CONFIG_FILE):
        return {"webhook_url": "", "enabled": False, "events": {
            "server_start":  True,
            "server_stop":   True,
            "player_join":   False,
            "player_leave":  False,
            "backup_done":   True,
            "mod_update":    True,
        }}
    with open(DISCORD_CONFIG_FILE) as f:
        return json.load(f)


def save_discord_config(config):
    with open(DISCORD_CONFIG_FILE, "w") as f:
        json.dump(config, f, indent=2)


def send_discord_notification(message, title=None, color=0x3282ff):
    """Send a message to Discord via webhook."""
    config = load_discord_config()
    if not config.get("enabled") or not config.get("webhook_url"):
        return False
    try:
        payload = {
            "embeds": [{
                "title":       title or "FoS Kellex",
                "description": message,
                "color":       color,
                "footer":      {"text": f"Kellex Manager · {now_str()}"},
            }]
        }
        data    = json.dumps(payload).encode("utf-8")
        req     = urllib.request.Request(
            config["webhook_url"],
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status in (200, 204)
    except Exception:
        return False


def _maybe_discord(event_key, message, title=None, color=0x3282ff):
    """Send Discord notification if that event type is enabled."""
    config = load_discord_config()
    if config.get("enabled") and config.get("events", {}).get(event_key):
        threading.Thread(
            target=send_discord_notification,
            args=(message, title, color),
            daemon=True
        ).start()


# ── WORLD SIZE TRACKING ───────────────────────────────────────────────────────

def get_world_sizes():
    """Return sizes of world folders."""
    worlds = {}
    for name in ["world", "world_nether", "world_the_end"]:
        path = os.path.join(SERVER_DIR(), name)
        if os.path.exists(path):
            total = sum(
                os.path.getsize(os.path.join(dp, f))
                for dp, _, fns in os.walk(path)
                for f in fns
                if not os.path.islink(os.path.join(dp, f))
            )
            worlds[name] = round(total / 1e6, 1)  # MB
    worlds["total_mb"] = sum(worlds.values())
    worlds["total_gb"] = round(worlds["total_mb"] / 1024, 2)
    return worlds


# ── SCHEDULED RESTART WITH BROADCAST ─────────────────────────────────────────

def broadcast_restart_warning(minutes):
    """Send in-game warning messages before restart."""
    warnings = []
    if minutes >= 5:
        warnings.append((minutes - 5, f"say Server restarting in 5 minutes!"))
    if minutes >= 1:
        warnings.append((minutes - 1, f"say Server restarting in 1 minute! Please find a safe spot."))
    warnings.append((minutes,         f"say Server restarting NOW. See you soon!"))

    def _run():
        base_time = time.time()
        for delay_mins, cmd in sorted(warnings, key=lambda x: x[0]):
            wait = delay_mins * 60 - (time.time() - base_time)
            if wait > 0:
                time.sleep(wait)
            send_command(cmd)
        time.sleep(3)
        stop_server()

    threading.Thread(target=_run, daemon=True).start()
    return {"success": True, "minutes": minutes}



# ── MODLIST GENERATOR ─────────────────────────────────────────────────────────

def generate_modlist_md(output_dir=None):
    """Generate a categorized modlist.md for GitHub Pages."""
    output_dir = output_dir or SCRIPT_DIR
    cfg        = load_modpack_config()
    cached     = load_scan_cache() or {}
    detect_versions()

    # Build a lookup of slug -> scan data
    scan_lookup = {}
    for key in ["compatible", "has_update", "wrong_version"]:
        for m in cached.get(key, []):
            if m.get("slug"):
                scan_lookup[m["slug"]] = m

    def mod_row(mod_entry):
        slug = mod_entry.get("slug", "")
        name = mod_entry.get("name", slug)
        data = scan_lookup.get(slug, {})
        ver  = data.get("installed_ver", "—")
        url  = f"https://modrinth.com/mod/{slug}" if slug else ""
        side = data.get("side", "")
        side_badge = f" `{side}`" if side else ""
        if url:
            return f"| [{name}]({url}) | `{ver}` |{side_badge} |"
        return f"| {name} | `{ver}` |{side_badge} |"

    lines = [
        f"# FoS Kellex — Mod List",
        f"",
        f"**Server:** FoS Kellex · MC `{MC_VERSION()}` / Fabric `{FABRIC_VERSION()}`  ",
        f"**Generated:** {now_str()}",
        f"",
        f"---",
        f"",
    ]

    sections = [
        ("📦 Required Client Pack", "required",
         "Everyone must install these mods to connect."),
        ("🚀 Optional Client Pack", "optional",
         "Recommended for the best experience — install any or all."),
        ("🖥 Server-Side Only",     "server",
         "These run on the server only. Do not install on your client."),
    ]

    for title, bucket, desc in sections:
        mods = cfg.get(bucket, [])
        if not mods:
            continue
        lines += [
            f"## {title}",
            f"",
            f"*{desc}*",
            f"",
            f"| Mod | Version | Side |",
            f"|-----|---------|------|",
        ]
        for m in mods:
            lines.append(mod_row(m))
        lines.append("")

    # Add update status section if there are pending updates
    updates = cached.get("has_update", [])
    if updates:
        lines += [
            f"## ⬆ Pending Updates",
            f"",
            f"| Mod | Installed | Latest |",
            f"|-----|-----------|--------|",
        ]
        for m in updates:
            name = m.get("name", m.get("slug", "?"))
            url  = f"https://modrinth.com/mod/{m.get('slug','')}"
            lines.append(
                f"| [{name}]({url}) | `{m.get('installed_ver','?')}` "
                f"| `{m.get('latest_ver','?')}` |"
            )
        lines.append("")

    content = "\n".join(lines)
    out_path = os.path.join(output_dir, "modlist.md")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(content)

    return {
        "success":    True,
        "path":       out_path,
        "mod_count":  sum(len(cfg.get(b, [])) for b in ["required","optional","server"]),
        "generated_at": now_str(),
    }


_mod_watcher_started = False


def ensure_mod_watcher():
    """Start mod watcher if not already running. Idempotent."""
    global _mod_watcher_started
    if _mod_watcher_started:
        return
    _mod_watcher_started = True
    start_mod_watcher()


# ── BACKUP SCHEDULER ─────────────────────────────────────────────────────────
#
# A single background thread wakes periodically, looks at every profile's
# backup_interval_hours, and runs a backup if it's due. Tracks last-backup
# timestamps in a small JSON file so we survive restarts.

BACKUP_SCHEDULE_FILE = os.path.join(USER_DATA_DIR, "backup_schedule.json")
_backup_scheduler_thread = None
_backup_scheduler_stop   = threading.Event()


def _load_backup_schedule():
    if not os.path.exists(BACKUP_SCHEDULE_FILE):
        return {}
    try:
        with open(BACKUP_SCHEDULE_FILE) as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _save_backup_schedule(data):
    try:
        with open(BACKUP_SCHEDULE_FILE, "w") as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        print(f"[backup-scheduler] save failed: {e}")


def _mark_backup_run(profile_name):
    """Record now() as the last backup time for a profile."""
    data = _load_backup_schedule()
    data[profile_name] = {"last_backup": datetime.datetime.now().isoformat()}
    _save_backup_schedule(data)


def _backup_due(profile, schedule_data):
    """True if the profile's scheduled interval has elapsed since last backup.
    Returns False if scheduling is disabled (interval = 0) for this profile."""
    try:
        interval = float(profile.get("backup_interval_hours", 0) or 0)
    except Exception:
        interval = 0
    if interval <= 0:
        return False
    last = schedule_data.get(profile.get("name", ""), {}).get("last_backup")
    if not last:
        return True   # never run; run now
    try:
        last_dt = datetime.datetime.fromisoformat(last)
        elapsed_hours = (datetime.datetime.now() - last_dt).total_seconds() / 3600.0
        return elapsed_hours >= interval
    except Exception:
        return True


def _reap_stale_pack_tempdirs(max_age_seconds=3600):
    """Remove kellex_pack_* tempdirs older than max_age_seconds.

    Pack import creates tempdirs that normally get cleaned up by install_pack_file
    or cancel_validation. But if the user closes the browser between validate
    and install, the tempdir lingers. This sweeps stale ones every scheduler
    tick.
    """
    import tempfile
    tmp_root = tempfile.gettempdir()
    if not os.path.isdir(tmp_root):
        return 0
    now = time.time()
    reaped = 0
    try:
        for entry in os.listdir(tmp_root):
            if not entry.startswith("kellex_pack_"):
                continue
            full = os.path.join(tmp_root, entry)
            if not os.path.isdir(full):
                continue
            try:
                age = now - os.path.getmtime(full)
            except OSError:
                continue
            if age < max_age_seconds:
                continue
            try:
                import shutil as _shutil
                _shutil.rmtree(full, ignore_errors=True)
                reaped += 1
            except Exception:
                pass
    except Exception as e:
        print(f"[pack-tempdir-reaper] error: {e}")
    if reaped:
        print(f"[pack-tempdir-reaper] cleaned {reaped} stale tempdir(s)")
    return reaped


def _backup_scheduler_loop():
    """Background loop. Sleeps 10 minutes between checks. For each profile,
    if a backup is due, switches active profile, runs backup, restores active."""
    while not _backup_scheduler_stop.is_set():
        try:
            profiles = load_profiles()
            schedule = _load_backup_schedule()
            original_active = get_active_profile().get("name") if profiles else None

            for prof in profiles:
                if _backup_scheduler_stop.is_set():
                    break
                # Safety check: only operate on profiles whose server_dir exists.
                sd = prof.get("server_dir", "")
                if not sd or not os.path.isdir(sd):
                    continue

                # Establish a restart baseline on first sight so a freshly-enabled
                # restart schedule doesn't trigger immediately.
                try:
                    interval = float(prof.get("restart_interval_hours", 0) or 0)
                except Exception:
                    interval = 0
                if interval > 0:
                    _mark_restart_baseline(prof.get("name", ""))

                # Backup check
                if _backup_due(prof, schedule):
                    try:
                        set_active_profile(prof["name"])
                        print(f"[scheduler] Running scheduled backup for {prof['name']}...")
                        result = run_backup()
                        if result.get("success"):
                            _mark_backup_run(prof["name"])
                            print(f"[scheduler] Backup OK: {result.get('location')}")
                    except Exception as e:
                        print(f"[scheduler] Backup failed for {prof.get('name', '?')}: {e}")

                # Reload schedule data since the backup write above may have
                # added timestamps that affect this profile.
                schedule = _load_backup_schedule()

                # Restart check
                if _restart_due(prof, schedule):
                    try:
                        print(f"[scheduler] Scheduled restart for {prof['name']}...")
                        run_scheduled_restart(prof)
                    except Exception as e:
                        print(f"[scheduler] Restart failed for {prof.get('name', '?')}: {e}")
                    schedule = _load_backup_schedule()

            # Restore original active profile
            if original_active:
                try:
                    set_active_profile(original_active)
                except Exception:
                    pass
        except Exception as e:
            print(f"[backup-scheduler] loop error: {e}")

        # Sweep stale pack-import tempdirs (older than 1h)
        try:
            _reap_stale_pack_tempdirs()
        except Exception as e:
            print(f"[backup-scheduler] reaper error: {e}")

        # Sleep 10 minutes between checks (interruptible)
        _backup_scheduler_stop.wait(600)


def start_backup_scheduler():
    """Spin up the background backup-scheduling thread (idempotent)."""
    global _backup_scheduler_thread
    if _backup_scheduler_thread and _backup_scheduler_thread.is_alive():
        return
    _backup_scheduler_stop.clear()
    _backup_scheduler_thread = threading.Thread(
        target=_backup_scheduler_loop, daemon=True, name="backup-scheduler"
    )
    _backup_scheduler_thread.start()
    print(f"[backup-scheduler] Started.")


def get_backup_schedule_status():
    """Return a list of {profile, interval_hours, last_backup, next_due_in_h}
    for the UI."""
    schedule = _load_backup_schedule()
    out = []
    for prof in load_profiles():
        try:
            interval = float(prof.get("backup_interval_hours", 0) or 0)
        except Exception:
            interval = 0
        name = prof.get("name", "?")
        last = schedule.get(name, {}).get("last_backup")
        next_in = None
        if interval > 0 and last:
            try:
                last_dt = datetime.datetime.fromisoformat(last)
                elapsed = (datetime.datetime.now() - last_dt).total_seconds() / 3600.0
                next_in = max(0, round(interval - elapsed, 1))
            except Exception:
                pass
        out.append({
            "profile":       name,
            "type":          prof.get("type", "java-fabric"),
            "interval_hours": interval,
            "last_backup":   last,
            "next_due_in_h": next_in,
        })
    return out


# ── SCHEDULED RESTART ─────────────────────────────────────────────────────────
#
# Per-profile setting: restart_interval_hours (0 = disabled). The same background
# thread that handles auto-backup also checks for restart-due conditions.
# Warnings are sent in-game via the existing broadcast_restart_warning helper.


def _restart_due(profile, schedule_data):
    """True if the profile's scheduled restart interval has elapsed."""
    try:
        interval = float(profile.get("restart_interval_hours", 0) or 0)
    except Exception:
        interval = 0
    if interval <= 0:
        return False
    last = schedule_data.get(profile.get("name", ""), {}).get("last_restart")
    if not last:
        # First-time setup of restart schedule. Don't trigger immediately — that
        # would surprise the user. Just mark "now" as the last restart so the
        # interval clock starts.
        return False
    try:
        last_dt = datetime.datetime.fromisoformat(last)
        elapsed_hours = (datetime.datetime.now() - last_dt).total_seconds() / 3600.0
        return elapsed_hours >= interval
    except Exception:
        return False


def _mark_restart_baseline(profile_name):
    """If a profile has restart scheduling enabled but no last_restart recorded,
    set it to now() so the clock starts ticking from setup time rather than
    triggering an immediate restart on first poll."""
    data = _load_backup_schedule()
    if profile_name not in data:
        data[profile_name] = {}
    if "last_restart" not in data[profile_name]:
        data[profile_name]["last_restart"] = datetime.datetime.now().isoformat()
        _save_backup_schedule(data)


def _mark_restart_run(profile_name):
    """Record now() as the last restart time for a profile."""
    data = _load_backup_schedule()
    if profile_name not in data:
        data[profile_name] = {}
    data[profile_name]["last_restart"] = datetime.datetime.now().isoformat()
    _save_backup_schedule(data)


def run_scheduled_restart(profile, warning_minutes=None):
    """Execute a graceful restart of the given profile's server, in-app.

    Sends warnings, stops, waits for shutdown, starts back up. Only meaningful
    if the server is currently running — skips silently if it isn't.
    """
    name = profile.get("name", "")
    try:
        warning = int(profile.get("restart_warning_minutes", 5) if warning_minutes is None else warning_minutes)
    except Exception:
        warning = 5
    warning = max(0, min(warning, 30))  # clamp 0-30 minutes

    # Switch to the profile so send_command/stop/start target the right server
    set_active_profile(name)

    if not is_server_running():
        print(f"[scheduler-restart] {name}: server not running, skipping restart")
        return {"success": False, "reason": "Server not running"}

    print(f"[scheduler-restart] {name}: starting graceful restart (warning {warning}m)")

    # broadcast_restart_warning fires off a background thread that sends
    # countdown warnings, then calls stop_server. We need to wait for that
    # to complete before starting back up. So we'll do the work inline here.

    # 1. Send the warning(s)
    if warning > 0:
        send_command(f"say Server restarting in {warning} minute{'s' if warning != 1 else ''}!")
        # Sleep half the warning time, send a halfway reminder
        if warning >= 4:
            time.sleep((warning // 2) * 60)
            send_command(f"say Server restarting in {warning - warning // 2} minute{'s' if (warning - warning // 2) != 1 else ''}!")
            time.sleep((warning - warning // 2) * 60)
        else:
            time.sleep(warning * 60)

    send_command("say Server restarting NOW. See you in a moment!")
    time.sleep(3)
    send_command("save-all")
    time.sleep(2)

    # 2. Stop the server gracefully
    stop_result = stop_server(timeout=60)
    if not stop_result.get("success"):
        print(f"[scheduler-restart] {name}: stop failed — {stop_result.get('reason')}")
        return {"success": False, "reason": f"Stop failed: {stop_result.get('reason')}"}

    # Brief pause to ensure ports are released
    time.sleep(3)

    # 3. Start back up
    start_result = start_server()
    if not start_result.get("success"):
        print(f"[scheduler-restart] {name}: start failed — {start_result.get('reason')}")
        _maybe_discord("server_start",
                       f"Scheduled restart failed to bring server back: {start_result.get('reason')}",
                       f"{name} — Restart FAILED", 0xef4444)
        return {"success": False, "reason": f"Start failed: {start_result.get('reason')}"}

    _mark_restart_run(name)
    _maybe_discord("server_start",
                   f"Scheduled restart complete.",
                   f"{name} — Restarted", 0x3282ff)
    print(f"[scheduler-restart] {name}: restart complete")
    return {"success": True}


# ── SAFE STOP ─────────────────────────────────────────────────────────────────
# In-app graceful shutdown. Like manual Stop, but sends a warning to connected
# players first, runs save-all, waits, then stops. Prevents the
# "Stop-while-someone-is-mid-save" data loss pattern that's the realistic cause
# of the 5/15 world reset.

# Track in-flight safe-stops so the dashboard can show "stopping..." progress
# and we can prevent overlap with manual Stop or scheduled restart.
_safe_stop_in_progress = {}   # {profile_name: bool}
_safe_stop_lock        = threading.Lock()


def _safe_stop_thread(name, warning_minutes):
    """The actual safe-stop work, runs in a background thread.
    Caller has already marked the profile as in-progress."""
    try:
        # Clamp warning to a sane range. 0 = immediate save & stop, no countdown.
        try: warning = int(warning_minutes)
        except Exception: warning = 1
        warning = max(0, min(warning, 30))

        # Make sure the target profile is active so send_command/stop go to it
        set_active_profile(name)
        if not is_server_running():
            print(f"[safe-stop] {name}: server not running, nothing to do")
            return

        print(f"[safe-stop] {name}: starting graceful stop (warning {warning}m)")

        # Warning broadcast(s). Mirror the scheduled-restart language but say
        # "stopping" instead of "restarting" so players know they need to log off.
        if warning > 0:
            send_command(f"say Server stopping in {warning} minute{'s' if warning != 1 else ''}!")
            # Halfway reminder for longer warnings
            if warning >= 4:
                time.sleep((warning // 2) * 60)
                remain = warning - warning // 2
                send_command(f"say Server stopping in {remain} minute{'s' if remain != 1 else ''}!")
                time.sleep(remain * 60)
            else:
                time.sleep(warning * 60)

        send_command("say Saving and stopping now. Thanks for playing!")
        time.sleep(3)
        # Critical: save-all then wait for the save to flush before stopping.
        # The 'flush' suffix forces synchronous save on Java; on Bedrock it's
        # ignored but harmless.
        send_command("save-all flush")
        time.sleep(5)

        # Now actually stop
        result = stop_server(timeout=60)
        if result.get("success"):
            print(f"[safe-stop] {name}: graceful stop complete")
        else:
            print(f"[safe-stop] {name}: stop failed — {result.get('reason')}")
    except Exception as e:
        print(f"[safe-stop] {name}: error — {e}")
    finally:
        with _safe_stop_lock:
            _safe_stop_in_progress.pop(name, None)


def safe_stop(warning_minutes=1):
    """Initiate a graceful server stop with a player warning + save-all flush.

    Returns immediately after kicking off the work in a background thread, so
    the caller (the dashboard button) doesn't hang for the warning duration.
    The dashboard can poll /api/server/safe_stop/status for progress.

    Args:
        warning_minutes: how long to wait between the first warning and the
            actual stop. 0 = no countdown (just save & stop immediately).
    """
    name = get_active_profile().get("name", "")
    if not name:
        return {"success": False, "reason": "No active profile"}

    if not is_server_running():
        return {"success": False, "reason": "Server is not running"}

    with _safe_stop_lock:
        if _safe_stop_in_progress.get(name):
            return {"success": False, "reason": "A safe stop is already in progress for this profile"}
        _safe_stop_in_progress[name] = True

    t = threading.Thread(
        target=_safe_stop_thread,
        args=(name, warning_minutes),
        daemon=True,
        name=f"safe-stop-{name}",
    )
    t.start()
    return {"success": True, "warning_minutes": int(warning_minutes), "profile": name}


def get_safe_stop_status():
    """Return whether a safe-stop is currently in progress for the active profile."""
    name = get_active_profile().get("name", "")
    with _safe_stop_lock:
        return {"in_progress": bool(_safe_stop_in_progress.get(name)), "profile": name}


def get_restart_schedule_status():
    """Return restart-schedule info for all profiles."""
    schedule = _load_backup_schedule()
    out = []
    for prof in load_profiles():
        try:
            interval = float(prof.get("restart_interval_hours", 0) or 0)
        except Exception:
            interval = 0
        try:
            warning = int(prof.get("restart_warning_minutes", 5))
        except Exception:
            warning = 5
        name = prof.get("name", "?")
        last = schedule.get(name, {}).get("last_restart")
        next_in = None
        if interval > 0 and last:
            try:
                last_dt = datetime.datetime.fromisoformat(last)
                elapsed = (datetime.datetime.now() - last_dt).total_seconds() / 3600.0
                next_in = max(0, round(interval - elapsed, 1))
            except Exception:
                pass
        out.append({
            "profile":         name,
            "type":            prof.get("type", "java-fabric"),
            "interval_hours":  interval,
            "warning_minutes": warning,
            "last_restart":    last,
            "next_due_in_h":   next_in,
        })
    return out




def get_server_status():
    profile  = get_active_profile()
    ptype    = get_profile_type(profile)
    running  = is_server_running()

    # Read ports + level name from the active profile's server.properties.
    # This lets the dashboard show the actual ports the server is configured for
    # rather than the hardcoded defaults.
    server_port_v4 = None
    server_port_v6 = None
    level_name     = None
    try:
        props = get_server_properties()
        # Bedrock uses "server-port" (IPv4) and "server-portv6"
        # Java uses "server-port" only
        sp = props.get("server-port")
        if sp: server_port_v4 = sp
        sp6 = props.get("server-portv6")
        if sp6: server_port_v6 = sp6
        level_name = props.get("level-name")
    except Exception:
        pass

    # Health: uptime + last console activity. Useful at a glance to spot a
    # server that's "alive but quiet" or one that just crashed.
    name = profile.get("name", "")
    uptime_seconds = None
    last_log_seconds_ago = None
    if running:
        start = _process_start_times.get(name)
        if start:
            uptime_seconds = int((datetime.datetime.now() - start).total_seconds())
        last_seen = _last_console_seen.get(name)
        if last_seen:
            last_log_seconds_ago = int((datetime.datetime.now() - last_seen).total_seconds())

    base = {
        "running":       running,
        "pid":           get_server_pid(),
        "type":          ptype,
        "profile":       name or "Unknown",
        "disk":          get_disk_usage(),
        "server_gb":     get_server_size(),
        "backup_count":  len(list_backups()),
        "server_port":   server_port_v4,
        "server_port_v6": server_port_v6,
        "level_name":    level_name,
        "uptime_s":      uptime_seconds,
        "last_log_s":    last_log_seconds_ago,
        "generated_at":  now_str(),
    }

    if ptype == "bedrock":
        # Prefer a version detected from the running server's output. Fall back
        # to parsing it out of the server folder name (which is how Mojang ships
        # the binary — e.g. "bedrock-server-1.26.21.1").
        bedrock_ver = detect_bedrock_version() or _bedrock_version_from_folder()
        base.update({
            "mc_version":    bedrock_ver,
            "fabric":        None,
            "mod_count":     None,
            "disabled_mods": None,
        })
    else:
        detect_versions()
        mod_count = len([f for f in os.listdir(MODS_DIR()) if f.endswith(".jar")]) \
                    if os.path.exists(MODS_DIR()) else 0
        disabled  = len([f for f in os.listdir(MODS_DIR()) if f.endswith(".jar.disabled")]) \
                    if os.path.exists(MODS_DIR()) else 0
        base.update({
            "mc_version":    MC_VERSION(),
            "fabric":        FABRIC_VERSION(),
            "mod_count":     mod_count,
            "disabled_mods": disabled,
        })

    return base


def _bedrock_version_from_folder():
    """Best-effort: parse a Bedrock version out of the server directory name.
    Mojang publishes the dedicated server as folders like 'bedrock-server-1.26.21.1'."""
    try:
        folder = os.path.basename(SERVER_DIR() or "")
        m = re.search(r"(\d+\.\d+\.\d+(?:\.\d+)?)", folder)
        if m:
            return m.group(1)
    except Exception:
        pass
    return None


# ── PLAYER SITE GENERATOR ─────────────────────────────────────────────────────
#
# Generates a single self-contained index.html for the user's GitHub Pages
# site. All CSS and JS inlined. Static — represents the state of the server
# at generation time (the user re-runs Generate when things change).
#
# Config is stored in player_site_config.json in the stable user data dir.
# Generated output goes to <output_dir>/index.html where <output_dir>
# defaults to "player_site" next to the install folder.

PLAYER_SITE_CONFIG_FILE = os.path.join(USER_DATA_DIR, "player_site_config.json")

DEFAULT_PLAYER_SITE_CONFIG = {
    "site_title":        "My Minecraft Server",
    "hero_tagline":      "A friendly Minecraft server for friends and family.",
    "show_status":       True,
    "show_mod_list":     True,
    "rules_text":        "1. Be kind to other players\n2. No griefing\n3. Have fun!",
    "discord_invite":    "",
    "contact_name":      "",
    "contact_note":      "",
    "java_ip":           "",
    "bedrock_ip":        "",
    "java_port":         25565,
    "bedrock_port":      19132,
    "output_dir":        "",
    "include_profiles":  [],
    "last_generated":    None,
}


def load_player_site_config():
    if not os.path.exists(PLAYER_SITE_CONFIG_FILE):
        return DEFAULT_PLAYER_SITE_CONFIG.copy()
    try:
        with open(PLAYER_SITE_CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f) or {}
        merged = DEFAULT_PLAYER_SITE_CONFIG.copy()
        merged.update(data)
        return merged
    except Exception:
        return DEFAULT_PLAYER_SITE_CONFIG.copy()


def save_player_site_config(config):
    try:
        with open(PLAYER_SITE_CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
        return True
    except Exception as e:
        print(f"[player_site] save failed: {e}")
        return False


def _player_site_default_output_dir():
    return os.path.join(SCRIPT_DIR, "player_site")


def _gather_site_data():
    """Collect everything the generated HTML needs from current state."""
    config   = load_player_site_config()
    profiles = load_profiles()

    include = config.get("include_profiles") or []
    if include:
        profiles = [p for p in profiles if p.get("name") in include]

    original_active = get_active_profile().get("name") if profiles else None

    profile_data = []
    for p in profiles:
        name  = p.get("name", "?")
        ptype = p.get("type", "java-fabric")
        try:
            set_active_profile(name)
            running = is_server_running()
            mc_ver  = MC_VERSION()
            fabric_ver = FABRIC_VERSION() if ptype == "java-fabric" else None
        except Exception:
            running = False
            mc_ver = None
            fabric_ver = None

        profile_data.append({
            "name":       name,
            "type":       ptype,
            "running":    running,
            "mc_version": mc_ver,
            "fabric":     fabric_ver,
        })

    if original_active:
        try:
            set_active_profile(original_active)
        except Exception:
            pass

    mods = []
    if config.get("show_mod_list") and os.path.exists(_scan_cache_file):
        try:
            with open(_scan_cache_file) as f:
                scan = json.load(f)
            for category in ("compatible", "has_update"):
                for m in scan.get(category, []):
                    slug = m.get("slug", "")
                    mods.append({
                        "name":         m.get("name") or m.get("filename", "?"),
                        "version":      m.get("installed_version", ""),
                        "slug":         slug,
                        "modrinth_url": f"https://modrinth.com/mod/{slug}" if slug else "",
                    })
        except Exception:
            pass

    return {
        "config":   config,
        "profiles": profile_data,
        "mods":     mods,
        "now":      datetime.datetime.now().strftime("%B %d, %Y at %I:%M %p"),
    }


def _esc(s):
    if s is None:
        return ""
    return (str(s)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
            .replace("'", "&#39;"))


def _build_join_section(config, has_java, has_bedrock):
    """Returns HTML for the join section (concatenated for Java + Bedrock)."""
    parts = []
    if has_java:
        java_ip = _esc(config.get("java_ip") or "your-server-ip.example.com")
        java_port = config.get("java_port", 25565)
        java_addr = java_ip + ":" + str(java_port)
        parts.append(
            "<div class=\"join-card\">"
            "<h3>&#9749; Java Edition Players</h3>"
            "<ol>"
            "<li>Open the Minecraft launcher and install <strong>Fabric Loader</strong> for the matching version (Modrinth App or Prism Launcher make this easy)</li>"
            "<li>Install the modpack (see modpack section below)</li>"
            "<li>Launch the game and click <strong>Multiplayer &rarr; Add Server</strong></li>"
            "<li>Enter the server address:"
            "<div class=\"addr-box\">"
            "<code id=\"java-addr\">" + java_addr + "</code>"
            "<button class=\"copy-btn\" onclick=\"copyToClipboard('" + java_addr + "', this)\">Copy</button>"
            "</div></li>"
            "<li>Click <strong>Done</strong>, then <strong>Join Server</strong></li>"
            "</ol></div>"
        )
    if has_bedrock:
        bedrock_ip = _esc(config.get("bedrock_ip") or config.get("java_ip") or "your-server-ip.example.com")
        bedrock_port = config.get("bedrock_port", 19132)
        site_title = _esc(config.get("site_title"))
        parts.append(
            "<div class=\"join-card\">"
            "<h3>&#128241; Bedrock Edition Players</h3>"
            "<p class=\"muted\">Bedrock players: phone, tablet, console, Switch, and Windows 10/11 Minecraft.</p>"
            "<ol>"
            "<li>Open Minecraft and click <strong>Play &rarr; Servers</strong></li>"
            "<li>Click <strong>Add Server</strong></li>"
            "<li>Fill in:"
            "<div class=\"addr-grid\">"
            "<div><span class=\"addr-label\">Name</span><code>" + site_title + "</code></div>"
            "<div><span class=\"addr-label\">Address</span>"
            "<code id=\"bedrock-ip\">" + bedrock_ip + "</code>"
            "<button class=\"copy-btn\" onclick=\"copyToClipboard('" + bedrock_ip + "', this)\">Copy</button>"
            "</div>"
            "<div><span class=\"addr-label\">Port</span><code>" + str(bedrock_port) + "</code></div>"
            "</div></li>"
            "<li>Click <strong>Save</strong>, then <strong>Play</strong></li>"
            "</ol></div>"
        )
    return "\n".join(parts) if parts else '<p class="muted">No profiles configured yet.</p>'


def _build_mod_list(mods, has_java, has_bedrock, show_mod_list):
    if not show_mod_list:
        return ""
    if has_java and mods:
        items = []
        for m in mods:
            name = _esc(m["name"])
            ver  = _esc(m["version"])
            link = ""
            if m["modrinth_url"]:
                link = '<a href="' + _esc(m["modrinth_url"]) + '" target="_blank" rel="noopener" class="mod-link">Modrinth &rarr;</a>'
            items.append(
                "<li>"
                "<span class=\"mod-name\">" + name + "</span>"
                "<span class=\"mod-ver\">v" + ver + "</span>"
                + link +
                "</li>"
            )
        return (
            '<section class="section">'
            '<h2>&#128230; Required Mods</h2>'
            '<p class="muted">Java players need these mods installed. We recommend <a href="https://modrinth.com/app" target="_blank" rel="noopener">Modrinth App</a> or <a href="https://prismlauncher.org" target="_blank" rel="noopener">Prism Launcher</a> &mdash; they handle modpack installation automatically.</p>'
            '<ul class="mod-list">' + "".join(items) + '</ul>'
            '<p class="muted">' + str(len(mods)) + ' mods total.</p>'
            '</section>'
        )
    if has_java:
        return (
            '<section class="section">'
            '<h2>&#128230; Required Mods</h2>'
            '<p class="muted">Mod list will appear once the server admin runs a scan from the manager.</p>'
            '</section>'
        )
    if has_bedrock and not has_java:
        return (
            '<section class="section">'
            '<h2>&#127918; Mods &amp; Packs</h2>'
            '<p>This is a Bedrock server, so no mods are needed to join. Resource and behavior packs will download automatically when you connect.</p>'
            '</section>'
        )
    return ""


def _build_rules_section(rules_text):
    rules_text = (rules_text or "").strip()
    if not rules_text:
        return ""
    paragraphs = []
    for line in rules_text.split("\n"):
        line = line.strip()
        if line:
            paragraphs.append("<p>" + _esc(line) + "</p>")
    return (
        '<section class="section">'
        '<h2>&#128221; Rules &amp; Community</h2>'
        + "".join(paragraphs) +
        '</section>'
    )


def _build_contact_section(config):
    parts = []
    if config.get("discord_invite"):
        di = _esc(config["discord_invite"])
        parts.append('<p><strong>Discord:</strong> <a href="' + di + '" target="_blank" rel="noopener">' + di + '</a></p>')
    if config.get("contact_name"):
        parts.append('<p><strong>Owner:</strong> ' + _esc(config["contact_name"]) + '</p>')
    if config.get("contact_note"):
        parts.append('<p>' + _esc(config["contact_note"]) + '</p>')
    if not parts:
        return ""
    return (
        '<section class="section">'
        '<h2>&#128276; Contact</h2>'
        + "".join(parts) +
        '</section>'
    )


_PLAYER_SITE_CSS = """
:root {
  --bg: #0d1117; --surface: #161b22; --surface-2: #1c232f;
  --border: #30363d; --text: #e6edf3; --muted: #8b949e;
  --accent: #58a6ff; --green: #3fb950; --orange: #d29922; --red: #f85149;
  --mono: 'JetBrains Mono', 'SF Mono', 'Consolas', 'Courier New', monospace;
}
* { box-sizing: border-box; }
html, body { margin: 0; padding: 0; }
body {
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: var(--bg); color: var(--text); line-height: 1.6;
}
.container { max-width: 880px; margin: 0 auto; padding: 24px 20px 60px; }
.hero {
  background: linear-gradient(135deg, rgba(88,166,255,.08), rgba(63,185,80,.05));
  border: 1px solid var(--border); border-radius: 14px;
  padding: 32px 28px; margin-bottom: 28px;
}
.hero h1 { margin: 0 0 8px; font-size: 36px; font-weight: 800; letter-spacing: -.02em; }
.hero .tagline { font-size: 17px; color: var(--muted); margin-bottom: 18px; }
.hero .platform { font-size: 14px; color: var(--text); margin-bottom: 14px; }
.hero .versions { font-size: 13px; color: var(--muted); font-family: var(--mono); margin-bottom: 14px; }
.pill { display: inline-block; padding: 4px 12px; border-radius: 14px; font-size: 13px; font-weight: 600; }
.pill-online  { background: rgba(63,185,80,.15);  color: var(--green); }
.pill-partial { background: rgba(210,153,34,.15); color: var(--orange); }
.pill-offline { background: rgba(248,81,73,.15);  color: var(--red); }
.section {
  background: var(--surface); border: 1px solid var(--border);
  border-radius: 12px; padding: 24px 22px; margin-bottom: 16px;
}
.section h2 { margin: 0 0 14px; font-size: 22px; font-weight: 700; letter-spacing: -.01em; }
.section h3 { margin: 18px 0 10px; font-size: 17px; font-weight: 700; }
.section p { margin: 8px 0; }
.section ol, .section ul { padding-left: 22px; }
.section ol li, .section ul li { margin-bottom: 6px; }
.muted { color: var(--muted); font-size: 14px; }
.join-card { padding: 14px 0; }
.join-card + .join-card { border-top: 1px solid var(--border); margin-top: 18px; padding-top: 22px; }
.addr-box {
  display: inline-flex; align-items: center; gap: 8px;
  background: var(--surface-2); padding: 6px 10px; border-radius: 6px;
  margin: 4px 0;
}
.addr-box code { font-family: var(--mono); font-size: 14px; color: var(--accent); }
.copy-btn {
  background: var(--accent); color: #fff; border: none;
  padding: 4px 10px; border-radius: 4px; font-size: 11px; cursor: pointer;
  font-weight: 600;
}
.copy-btn:hover { filter: brightness(1.1); }
.copy-btn.copied { background: var(--green); }
.addr-grid {
  display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin: 8px 0;
  background: var(--surface-2); padding: 12px; border-radius: 8px;
}
.addr-grid > div { display: flex; flex-direction: column; gap: 4px; }
.addr-label {
  font-size: 10px; font-weight: 700; color: var(--muted);
  text-transform: uppercase; letter-spacing: .05em;
}
.addr-grid code { font-family: var(--mono); font-size: 13px; color: var(--accent); word-break: break-all; }
.mod-list {
  list-style: none; padding: 0; margin: 0;
  display: grid; grid-template-columns: 1fr 1fr; gap: 6px 18px;
}
@media (max-width: 600px) {
  .mod-list { grid-template-columns: 1fr; }
  .addr-grid { grid-template-columns: 1fr; }
  .hero h1 { font-size: 28px; }
}
.mod-list li {
  display: flex; align-items: baseline; gap: 6px; flex-wrap: wrap;
  padding: 4px 0; border-bottom: 1px dotted var(--border);
  font-size: 13px;
}
.mod-name { font-weight: 600; }
.mod-ver { font-family: var(--mono); font-size: 11px; color: var(--muted); }
.mod-link { font-size: 11px; color: var(--accent); text-decoration: none; margin-left: auto; }
.mod-link:hover { text-decoration: underline; }
.footer {
  text-align: center; color: var(--muted); font-size: 12px;
  margin-top: 30px; padding-top: 20px; border-top: 1px solid var(--border);
}
.footer a { color: var(--muted); }
a { color: var(--accent); }
a:hover { text-decoration: underline; }
"""


_PLAYER_SITE_JS = """
function copyToClipboard(text, btn) {
  navigator.clipboard.writeText(text).then(function() {
    var orig = btn.textContent;
    btn.textContent = 'Copied!';
    btn.classList.add('copied');
    setTimeout(function() {
      btn.textContent = orig;
      btn.classList.remove('copied');
    }, 1400);
  }).catch(function() { btn.textContent = 'Failed'; });
}
"""


def _render_player_site(data):
    config   = data["config"]
    profiles = data["profiles"]
    mods     = data["mods"]

    has_java    = any(p["type"] == "java-fabric" for p in profiles)
    has_bedrock = any(p["type"] == "bedrock"     for p in profiles)

    if has_java and has_bedrock:
        platform_line = "Java &amp; Bedrock (crossplay)"
    elif has_java:
        platform_line = "Java Edition"
    elif has_bedrock:
        platform_line = "Bedrock Edition"
    else:
        platform_line = "Minecraft Server"

    running_count = sum(1 for p in profiles if p["running"])
    if profiles and running_count == len(profiles):
        status_pill = '<span class="pill pill-online">&#11044; Online</span>'
    elif running_count > 0:
        status_pill = '<span class="pill pill-partial">&#11044; ' + str(running_count) + '/' + str(len(profiles)) + ' online</span>'
    elif profiles:
        status_pill = '<span class="pill pill-offline">&#11044; Offline</span>'
    else:
        status_pill = ''

    versions = []
    for p in profiles:
        if p["type"] == "java-fabric" and p.get("mc_version"):
            v = "Java " + str(p["mc_version"])
            if p.get("fabric"):
                v += " / Fabric " + str(p["fabric"])
            versions.append(v)
        elif p["type"] == "bedrock" and p.get("mc_version"):
            versions.append("Bedrock " + str(p["mc_version"]))
    version_line = " &middot; ".join(versions) if versions else ""

    join_html = _build_join_section(config, has_java, has_bedrock)
    mod_html = _build_mod_list(mods, has_java, has_bedrock, config.get("show_mod_list"))
    rules_html = _build_rules_section(config.get("rules_text"))
    contact_html = _build_contact_section(config)

    title    = _esc(config.get("site_title"))
    tagline  = _esc(config.get("hero_tagline"))
    pill_html = status_pill if config.get("show_status") else ''
    versions_html = '<div class="versions">' + version_line + '</div>' if version_line else ''

    html = (
        '<!DOCTYPE html>\n'
        '<html lang="en">\n'
        '<head>\n'
        '<meta charset="UTF-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1.0">\n'
        '<title>' + title + '</title>\n'
        '<style>' + _PLAYER_SITE_CSS + '</style>\n'
        '</head>\n'
        '<body>\n'
        '  <div class="container">\n'
        '    <header class="hero">\n'
        '      <h1>' + title + '</h1>\n'
        '      <div class="tagline">' + tagline + '</div>\n'
        '      <div class="platform">' + platform_line + '</div>\n'
        '      ' + versions_html + '\n'
        '      ' + pill_html + '\n'
        '    </header>\n'
        '    <section class="section">\n'
        '      <h2>&#9989; How to Join</h2>\n'
        '      ' + join_html + '\n'
        '    </section>\n'
        '    ' + mod_html + '\n'
        '    ' + rules_html + '\n'
        '    ' + contact_html + '\n'
        '    <div class="footer">\n'
        '      Status snapshot as of ' + _esc(data["now"]) + ' &middot; Re-generate to update<br>\n'
        '      Built with Kellex Server Manager\n'
        '    </div>\n'
        '  </div>\n'
        '  <script>' + _PLAYER_SITE_JS + '</script>\n'
        '</body>\n'
        '</html>\n'
    )
    return html


def generate_player_site():
    """Render the player site HTML and write it to the output directory."""
    try:
        config = load_player_site_config()
        data = _gather_site_data()
        html_text = _render_player_site(data)

        output_dir = config.get("output_dir") or _player_site_default_output_dir()
        os.makedirs(output_dir, exist_ok=True)
        output_file = os.path.join(output_dir, "index.html")

        with open(output_file, "w", encoding="utf-8") as f:
            f.write(html_text)

        size_kb = round(os.path.getsize(output_file) / 1024.0, 1)
        config["last_generated"] = datetime.datetime.now().isoformat()
        save_player_site_config(config)

        print("[player_site] Generated " + output_file + " (" + str(size_kb) + " KB)")
        return {
            "success":      True,
            "output_path":  output_file,
            "output_dir":   output_dir,
            "size_kb":      size_kb,
            "generated_at": config["last_generated"],
        }
    except Exception as e:
        import traceback
        traceback.print_exc()
        return {"success": False, "reason": str(e)}


def reveal_player_site_folder():
    """Open the player_site output folder in the OS file manager.
    Cross-platform: Windows Explorer, macOS Finder, or xdg-open on Linux.
    Returns {"success": bool, "path": str, "reason": str (on failure)}.
    """
    config = load_player_site_config()
    output_dir = config.get("output_dir") or _player_site_default_output_dir()
    # Ensure the folder exists before trying to reveal it (avoid surprise OS errors)
    try:
        os.makedirs(output_dir, exist_ok=True)
    except Exception as e:
        return {"success": False, "reason": "Could not create folder: " + str(e), "path": output_dir}

    try:
        if sys.platform == "win32":
            # explorer.exe sets returncode=1 even on success — accept that
            subprocess.Popen(["explorer", os.path.normpath(output_dir)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", output_dir])
        else:
            subprocess.Popen(["xdg-open", output_dir])
        return {"success": True, "path": output_dir}
    except Exception as e:
        return {"success": False, "reason": str(e), "path": output_dir}

def reveal_backup_folder(backup_path=None):
    """Open the backup folder in the OS file manager.

    Without a specific backup_path, opens the per-profile backup root
    (BACKUP_ROOT). Auto-creates the folder if it doesn't exist so the
    button always works.

    With a specific backup_path, opens that folder. Refuses paths outside
    BACKUP_ROOT or its parent (the legacy flat-layout folder).
    """
    if backup_path:
        target = backup_path
        # Sanity guard: must be under BACKUP_ROOT or its parent (legacy)
        try:
            real_target = os.path.realpath(target)
            real_root   = os.path.realpath(BACKUP_ROOT())   if BACKUP_ROOT()   else None
            real_parent = os.path.realpath(BACKUP_PARENT()) if BACKUP_PARENT() else None
            in_root   = real_root   and real_target.startswith(real_root)
            in_parent = real_parent and real_target.startswith(real_parent)
            if not (in_root or in_parent):
                return {"success": False, "reason": "Path is outside backup root"}
        except Exception:
            pass
        if not os.path.exists(target):
            return {"success": False, "reason": "Folder doesn't exist: " + target}
    else:
        target = BACKUP_ROOT()
        if not target:
            return {"success": False, "reason": "No backup folder configured"}
        # Auto-create so the 'Open Backup Folder' button always works,
        # even before the first backup runs.
        try:
            os.makedirs(target, exist_ok=True)
        except Exception as e:
            return {"success": False, "reason": "Could not create folder: " + str(e), "path": target}

    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", os.path.normpath(target)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", target])
        else:
            subprocess.Popen(["xdg-open", target])
        return {"success": True, "path": target}
    except Exception as e:
        return {"success": False, "reason": str(e), "path": target}


# ── PLAYER PROFILE LOOKUP (mcprofile.io) ──────────────────────────────────────

MCPROFILE_API_BASE = "https://mcprofile.io/api/v1"

# Map of edition + lookup-mode → endpoint path. Keys are the four lookup types
# the user can pick in the UI; values map to mcprofile.io's actual endpoints.
_MCPROFILE_ENDPOINTS = {
    ("java",    "username"): "/java/username/{q}",
    ("java",    "uuid"):     "/java/uuid/{q}",
    ("bedrock", "gamertag"): "/bedrock/gamertag/{q}",
    ("bedrock", "xuid"):     "/bedrock/xuid/{q}",
    ("bedrock", "fuid"):     "/bedrock/fuid/{q}",
}


def lookup_player_profile(edition, mode, query):
    """Look up a Minecraft player profile via mcprofile.io's API.

    Args:
        edition: "java" or "bedrock"
        mode:    "username" / "uuid" for Java
                 "gamertag" / "xuid" / "fuid" for Bedrock
        query:   the actual value to look up

    Returns a dict:
        {
          "success": bool,
          "data":    the raw JSON response from mcprofile.io (on success),
          "reason":  error description (on failure),
          "status":  HTTP status code if we got one (helpful for debugging),
        }

    We proxy the request through the manager rather than letting the browser
    call mcprofile.io directly. Two reasons:
      1. CORS is unpredictable on third-party APIs and could break the UI
         silently if they tighten policy.
      2. If the API ever requires auth or rate-limiting workarounds, we
         have a single place to handle it.
    The cost is one extra HTTP hop. Negligible.
    """
    edition = (edition or "").lower().strip()
    mode    = (mode    or "").lower().strip()
    query   = (query   or "").strip()

    if not query:
        return {"success": False, "reason": "Empty query"}

    endpoint_template = _MCPROFILE_ENDPOINTS.get((edition, mode))
    if not endpoint_template:
        return {"success": False,
                "reason": f"Invalid edition/mode combination: {edition!r} + {mode!r}"}

    # URL-encode the user-supplied query so spaces, dashes, etc. work safely.
    # urllib.parse.quote handles this. We exclude '/' from safe chars so a
    # user can't sneak in path traversal in the query value.
    encoded = urllib.parse.quote(query, safe="")
    url = MCPROFILE_API_BASE + endpoint_template.format(q=encoded)

    try:
        req = urllib.request.Request(url, headers={
            "User-Agent":  "KellexServerManager/" + APP_VERSION,
            "Accept":      "application/json",
        })
        with urllib.request.urlopen(req, timeout=10) as resp:
            status = resp.status
            body = resp.read().decode("utf-8", errors="replace")
            try:
                data = json.loads(body)
            except json.JSONDecodeError:
                return {"success": False,
                        "reason": "Response was not valid JSON",
                        "status": status,
                        "raw":    body[:500]}
            return {"success": True, "data": data, "status": status}
    except urllib.error.HTTPError as e:
        # 404 = player not found, which is a normal "no result" not an error.
        # Distinguish from real failures so the UI can show the right message.
        body = ""
        try:    body = e.read().decode("utf-8", errors="replace")[:500]
        except Exception: pass
        return {
            "success": False,
            "reason":  ("Player not found" if e.code == 404
                        else f"Lookup service returned HTTP {e.code}"),
            "status":  e.code,
            "raw":     body,
        }
    except urllib.error.URLError as e:
        return {"success": False,
                "reason": "Could not reach mcprofile.io: " + str(e.reason)}
    except Exception as e:
        return {"success": False, "reason": "Lookup failed: " + str(e)}



def detect_bedrock_version():
    """Pull the Bedrock server's reported version from console logs if available.
    Bedrock prints something like 'Version: 1.21.50.07' on startup.
    """
    with _console_log_lock:
        for entry in reversed(_console_log[-500:]):
            line = entry.get("line", "")
            if "Version" in line and entry.get("profile") == get_active_profile().get("name"):
                m = re.search(r"Version[:\s]+([\d.]+)", line)
                if m:
                    return m.group(1)
    return None
