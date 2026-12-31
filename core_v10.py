"""
core_v10.py — v10 rebuild data layer.

This module is the foundation for the v10 profile system rebuild (see
REBUILD_DESIGN.md). It provides:
  - Workspace concept (user-chosen folder where all managed profiles live)
  - App-wide settings storage
  - Per-profile folder lifecycle (create, list, load, save, delete)
  - profile.json schema definition + validation

Phase 2 scope: pure data layer. No UI, no server start/stop, no wizard.
This module is SAFE to import alongside core.py — it shares no globals and
writes to a different set of files. The legacy v9.20.1 code path is
untouched as long as nothing here gets called from the existing browser_gui
routes.

Storage zones (matches REBUILD_DESIGN.md):

  Zone 1 — App-wide config (OS standard user config dir)
      app_settings.json     — workspace path, UI prefs
      active_profile.json   — pointer to active profile (by id)

  Zone 2 — Workspace (user-chosen)
      <workspace>/profiles/<profile-id>/
          profile.json
          server/     (created by wizard, not by this module)
          backups/    (created on first backup, not by this module)
          state/      (created lazily as features use it)

  Zone 3 — Per-profile backup override (optional, stored in profile.json)

Coexistence with legacy v9.20.1: the app config dir is the SAME as
core.py's USER_DATA_DIR. But the v10 files (`app_settings.json`,
`active_profile.json` keyed by id) live alongside legacy files
(`profiles.json`, `active_profile.json` keyed by name). They share a
folder but not filenames. Important: legacy `active_profile.json` is
NOT touched by v10 code — v10 reads/writes its own copy at a different
path so the two systems don't fight.
"""

from __future__ import annotations

import datetime
import glob
import json
import os
import re
import sys
import time
import threading
from typing import Optional

import running_servers


# ── Platform / paths ──────────────────────────────────────────────────────────

def _platform_app_config_dir() -> str:
    """Return the OS-standard user app-config directory.

    Mirrors the same logic as core.py::_platform_user_data_dir so legacy and
    v10 install share the same folder. v10 stores DIFFERENT FILES inside it
    (see module docstring).
    """
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "KellexServerManager")
    if sys.platform == "darwin":
        return os.path.join(
            os.path.expanduser("~"), "Library", "Application Support",
            "KellexServerManager",
        )
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
        os.path.expanduser("~"), ".config"
    )
    return os.path.join(base, "kellex-server-manager")


def _platform_default_workspace() -> str:
    """Return a sensible default workspace location for first-launch suggestion.

    Windows: %USERPROFILE%\\Documents\\Kellex if Documents exists, else
             %USERPROFILE%\\Kellex
    macOS:   ~/Documents/Kellex if Documents exists, else ~/Kellex
    Linux:   ~/Kellex (no universal Documents convention)
    """
    home = os.path.expanduser("~")
    if sys.platform in ("win32", "darwin"):
        docs = os.path.join(home, "Documents")
        if os.path.isdir(docs):
            return os.path.join(docs, "Kellex")
    return os.path.join(home, "Kellex")


APP_CONFIG_DIR = _platform_app_config_dir()
APP_SETTINGS_FILE   = os.path.join(APP_CONFIG_DIR, "app_settings.json")
ACTIVE_PROFILE_FILE = os.path.join(APP_CONFIG_DIR, "active_profile_v10.json")
TAB_ORDER_FILE      = os.path.join(APP_CONFIG_DIR, "profile_tab_order.json")
RUNNING_FILE        = os.path.join(APP_CONFIG_DIR, "running_servers.json")
# alpha24: TAB_ORDER_FILE persists the user's preferred order of profile
# tabs at the top of the UI. Stored as {"order": [profile_id, ...]}.
# Profiles not in the list fall to the end; unknown ids are ignored.
# We deliberately name it `_v10` so we never conflict with the legacy
# `active_profile.json` written by core.py. Even if v9.20.1 and v10 are
# installed side-by-side and pointing at the same APP_CONFIG_DIR, neither
# overwrites the other's active-profile state.


# ── Atomic JSON write ─────────────────────────────────────────────────────────

_io_lock = threading.Lock()


def _atomic_write_json(path: str, data) -> None:
    """Write JSON to path atomically: write to .tmp, then rename.

    POSIX rename is atomic. Windows os.replace is atomic in practice.
    The lock prevents two threads in this process from racing each other
    on the same file.
    """
    tmp = path + ".tmp"
    with _io_lock:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        for tries_left in range(40, -1, -1):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:     # another program, such as a virus scanner, is reading it
                if not tries_left:
                    raise
                time.sleep(0.05)


def _read_json(path: str, default=None):
    """Read JSON from path. Returns `default` if file missing or corrupt."""
    if not os.path.exists(path):
        return default
    try:
        with _io_lock, open(path, "r", encoding="utf-8") as f:     # Windows cannot replace a file being read
            return json.load(f)
    except Exception:
        return default


# ── App settings (Zone 1) ─────────────────────────────────────────────────────

DEFAULT_APP_SETTINGS = {
    "schema_version": 1,
    "workspace_path": None,   # set on first launch via setup
    "ui_theme":       "dark",
    # Reserved for future expansion. Unknown fields preserved on save.
}


def load_app_settings() -> dict:
    """Load app settings. Returns DEFAULT_APP_SETTINGS if no file exists.

    Always returns a dict with at minimum the keys in DEFAULT_APP_SETTINGS,
    so callers can read fields without KeyError.
    """
    raw = _read_json(APP_SETTINGS_FILE, default=None)
    if raw is None:
        # Fresh install — return defaults but DON'T persist them yet.
        # We only persist when the user makes a real choice (e.g. picks
        # a workspace).
        return dict(DEFAULT_APP_SETTINGS)
    # Merge defaults under user-set values to fill in missing keys without
    # overriding the user's choices.
    merged = dict(DEFAULT_APP_SETTINGS)
    if isinstance(raw, dict):
        merged.update(raw)
    return merged


def save_app_settings(settings: dict) -> None:
    """Persist app settings to disk atomically."""
    if not isinstance(settings, dict):
        raise TypeError("settings must be a dict")
    _atomic_write_json(APP_SETTINGS_FILE, settings)


SITE_NAME = "Kellex Minecraft"


def get_site_name() -> str:
    """The name on the web pages: the user's own, or ours."""
    return load_app_settings().get("site_name") or SITE_NAME


def set_site_name(name) -> str:
    """Save the name for the web pages. Empty goes back to ours."""
    name = " ".join(str(name or "").split())
    if len(name) > 40 or not name.isprintable():
        raise ValueError("Use up to 40 ordinary characters")
    settings = load_app_settings()
    settings["site_name"] = name
    save_app_settings(settings)
    return name or SITE_NAME


def get_max_running() -> int:
    """How many servers may run at once. 0 means no limit."""
    settings = load_app_settings()
    n = settings.get("max_running")
    if n is None:       # before there was a number, there was only a switch for one at a time
        n = (settings.get("rotation") or {}).get("on") is True
    return int(n) if isinstance(n, int) and n > 0 else 0


def set_max_running(n) -> int:
    n = int(n)
    if not 0 <= n <= 50:
        raise ValueError("Pick a number from 0 (no limit) to 50")
    settings = load_app_settings()
    settings["max_running"] = n
    save_app_settings(settings)
    return n


def is_workspace_configured() -> bool:
    """True if the user has picked a workspace location AND it exists on disk."""
    settings = load_app_settings()
    wp = settings.get("workspace_path")
    return bool(wp) and os.path.isdir(wp)


# ── Workspace selection + validation ──────────────────────────────────────────

class WorkspaceError(Exception):
    """Raised on workspace setup problems (invalid path, permission denied, etc.)."""


# Folders we refuse to use as workspace because the consequences of touching
# them are catastrophic. Pattern matching is intentionally lax — if it could
# plausibly be one of these, refuse.
_FORBIDDEN_WORKSPACE_PREFIXES_WIN = (
    "c:\\windows", "c:\\program files", "c:\\program files (x86)",
    "c:\\programdata", "c:\\users\\default", "c:\\users\\public",
)
_FORBIDDEN_WORKSPACE_PATHS_POSIX = (
    "/", "/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc",
    "/root", "/run", "/sbin", "/sys", "/usr", "/var",
)


def validate_workspace_path(path: str) -> tuple[bool, Optional[str]]:
    """Validate a candidate workspace path.

    Returns (ok, reason). If ok is False, reason is a human-readable message.

    Checks:
      - Path is non-empty
      - Path is absolute
      - Path isn't a system folder
      - If the path exists, it's a directory we can write to
      - If the path doesn't exist, its parent exists and is writable
    """
    if not path or not isinstance(path, str):
        return False, "Workspace path is required."

    if not os.path.isabs(path):
        return False, "Workspace path must be absolute (e.g. C:\\Kellex or /home/you/Kellex)."

    # System folder guard
    norm = path.replace("/", "\\").lower() if sys.platform == "win32" else path.rstrip("/")
    if sys.platform == "win32":
        for bad in _FORBIDDEN_WORKSPACE_PREFIXES_WIN:
            if norm.startswith(bad):
                return False, f"That looks like a system folder ({bad}). Pick somewhere under your home folder instead."
    else:
        if norm in _FORBIDDEN_WORKSPACE_PATHS_POSIX:
            return False, f"That's a system folder ({norm}). Pick somewhere under your home directory instead."

    # Existence check
    if os.path.exists(path):
        if not os.path.isdir(path):
            return False, "Path exists but is not a directory."
        if not os.access(path, os.W_OK):
            return False, "Directory exists but isn't writable. Check permissions."
        return True, None

    # Doesn't exist — check parent
    parent = os.path.dirname(path.rstrip(os.sep))
    if not parent or not os.path.isdir(parent):
        return False, "Parent folder doesn't exist. Create it first or pick a different location."
    if not os.access(parent, os.W_OK):
        return False, "Parent folder isn't writable. Check permissions."

    return True, None


def set_workspace(path: str) -> None:
    """Set the workspace path. Creates the workspace + profiles folder if missing.

    Raises WorkspaceError on invalid path or write failure.
    """
    ok, reason = validate_workspace_path(path)
    if not ok:
        raise WorkspaceError(reason)

    try:
        os.makedirs(path, exist_ok=True)
        os.makedirs(os.path.join(path, "profiles"), exist_ok=True)
    except OSError as e:
        raise WorkspaceError(f"Could not create workspace folder: {e}")

    settings = load_app_settings()
    settings["workspace_path"] = path
    save_app_settings(settings)


def get_workspace() -> Optional[str]:
    """Return the configured workspace path, or None if not configured."""
    return load_app_settings().get("workspace_path")


def get_profiles_dir() -> Optional[str]:
    """Return <workspace>/profiles or None if no workspace configured."""
    wp = get_workspace()
    if not wp:
        return None
    return os.path.join(wp, "profiles")


# ── Profile id generation ─────────────────────────────────────────────────────

_SLUG_MAX_LEN = 40
_SLUG_INVALID = re.compile(r"[^a-z0-9-]+")


def slugify(name: str) -> str:
    """Convert a display name into a folder-safe slug.

    Lowercases, replaces non-alphanumeric runs with single hyphens, strips
    leading/trailing hyphens, and caps length. Returns 'profile' if the
    input has no usable characters.
    """
    if not name:
        return "profile"
    s = name.lower()
    s = _SLUG_INVALID.sub("-", s)
    s = s.strip("-")
    s = re.sub(r"-{2,}", "-", s)  # collapse multiple hyphens
    if not s:
        return "profile"
    return s[:_SLUG_MAX_LEN]


def _timestamp_suffix(when: Optional[datetime.datetime] = None) -> str:
    """Generate a YYYY-MM-DD-HHMM timestamp suffix."""
    when = when or datetime.datetime.now()
    return when.strftime("%Y-%m-%d-%H%M")


def generate_profile_id(name: str, when: Optional[datetime.datetime] = None,
                        existing_ids: Optional[set] = None) -> str:
    """Generate a stable profile id from a display name.

    Format: <slug>-YYYY-MM-DD-HHMM, with -2/-3/... suffix on collision.

    `existing_ids` should be a set of currently-existing profile ids in the
    workspace. If None, we read the live workspace state.
    """
    if existing_ids is None:
        existing_ids = set(list_profile_ids())

    base = f"{slugify(name)}-{_timestamp_suffix(when)}"
    if base not in existing_ids:
        return base

    # Collision (two profiles created in the same minute with the same slug).
    # Walk -2, -3, ... until we find an unused id.
    n = 2
    while f"{base}-{n}" in existing_ids:
        n += 1
    return f"{base}-{n}"


# ── Profile schema + validation ───────────────────────────────────────────────

# Minimum required keys for a valid profile.json. Other keys may be present
# (forward compat) — we don't strip them.
_PROFILE_REQUIRED_FIELDS = {"id", "name", "type", "created_at", "server_relative"}
_PROFILE_VALID_TYPES = {"java-fabric", "bedrock"}


def make_profile_dict(profile_id: str, name: str, profile_type: str,
                      *, when: Optional[datetime.datetime] = None) -> dict:
    """Construct a fresh profile.json dict.

    The wizard will call this, set runtime fields (RAM, java path, etc),
    then save_profile() it. Anything not set here will default to sensible
    values.
    """
    if profile_type not in _PROFILE_VALID_TYPES:
        raise ValueError(f"Unknown profile type: {profile_type!r}")
    when = when or datetime.datetime.now()
    return {
        "schema_version":   1,
        "id":               profile_id,
        "name":             name,
        "type":             profile_type,
        "created_at":       when.replace(microsecond=0).isoformat() + "Z",
        "server_relative":  "server",
        "backup_path":      None,
        "runtime": {
            "ram_min":      "2G",
            "ram_max":      "8G",
            "java_path":    "",
            "jvm_args":     "",
            "server_jar":   "",
            "auto_restart": False,
            "restart_delay": 10,
        },
    }


def validate_profile_dict(profile: dict) -> tuple[bool, list]:
    """Return (ok, errors). errors is a list of human-readable strings.

    Strict on required fields and types. Lenient on extra fields (for
    forward compat with newer schema versions).
    """
    errors: list = []

    if not isinstance(profile, dict):
        return False, ["profile must be a dict"]

    missing = _PROFILE_REQUIRED_FIELDS - set(profile.keys())
    if missing:
        errors.append(f"Missing required fields: {', '.join(sorted(missing))}")

    pid = profile.get("id")
    if pid is not None and not isinstance(pid, str):
        errors.append("id must be a string")
    elif isinstance(pid, str) and not pid:
        errors.append("id must be non-empty")

    name = profile.get("name")
    if name is not None and not isinstance(name, str):
        errors.append("name must be a string")
    elif isinstance(name, str) and not name.strip():
        errors.append("name must be non-empty")

    ptype = profile.get("type")
    if ptype is not None and ptype not in _PROFILE_VALID_TYPES:
        errors.append(f"type must be one of {sorted(_PROFILE_VALID_TYPES)}, got {ptype!r}")

    sr = profile.get("server_relative")
    if sr is not None and not isinstance(sr, str):
        errors.append("server_relative must be a string")

    bp = profile.get("backup_path")
    if bp is not None and not isinstance(bp, str):
        errors.append("backup_path must be a string or null")

    rt = profile.get("runtime")
    if rt is not None and not isinstance(rt, dict):
        errors.append("runtime must be a dict")

    return (len(errors) == 0), errors


# ── Profile folder lifecycle ──────────────────────────────────────────────────

class ProfileError(Exception):
    """Raised on profile create/load/save/delete failures."""


def profile_folder(profile_id: str) -> str:
    """Return the absolute folder path for a profile id.

    Raises WorkspaceError if no workspace is configured.
    """
    pd = get_profiles_dir()
    if not pd:
        raise WorkspaceError("No workspace configured. Set workspace first.")
    return os.path.join(pd, profile_id)


def profile_json_path(profile_id: str) -> str:
    """Return absolute path to a profile's profile.json file."""
    return os.path.join(profile_folder(profile_id), "profile.json")


def list_profile_ids() -> list:
    """List all profile ids in the workspace.

    A "profile" is identified by a folder containing a valid profile.json.
    Folders without profile.json are ignored (incomplete profiles from
    crashed wizards, or just unrelated user folders the manager doesn't
    own). Returns an empty list if no workspace is configured.
    """
    pd = get_profiles_dir()
    if not pd or not os.path.isdir(pd):
        return []
    out = []
    try:
        entries = os.listdir(pd)
    except OSError:
        return []
    for entry in entries:
        full = os.path.join(pd, entry)
        if os.path.isdir(full) and os.path.isfile(os.path.join(full, "profile.json")):
            out.append(entry)
    return sorted(out)


def list_profiles() -> list:
    """Return a list of profile dicts loaded from all profile.json files.

    Skips folders with unreadable or invalid profile.json — these are
    reported via list_profile_issues() instead. Returns an empty list if
    no workspace is configured.
    """
    ids = list_profile_ids()
    out = []
    for pid in ids:
        try:
            p = load_profile(pid)
            if p is not None:
                out.append(p)
        except ProfileError:
            # Skip invalid profiles silently here. Caller can use
            # list_profile_issues() to surface them.
            continue
    return out


def list_profile_issues() -> list:
    """List ids whose profile.json is missing, unreadable, or invalid.

    Returns a list of dicts: [{"id": str, "issue": str}, ...].
    Useful for diagnostic UI ("These profile folders look broken").
    """
    pd = get_profiles_dir()
    if not pd or not os.path.isdir(pd):
        return []

    issues = []
    try:
        entries = os.listdir(pd)
    except OSError:
        return []

    for entry in entries:
        full = os.path.join(pd, entry)
        if not os.path.isdir(full):
            continue
        json_path = os.path.join(full, "profile.json")
        if not os.path.isfile(json_path):
            # Folder exists but no profile.json — likely a crashed wizard
            issues.append({"id": entry, "issue": "Missing profile.json"})
            continue
        raw = _read_json(json_path, default=None)
        if raw is None:
            issues.append({"id": entry, "issue": "profile.json unreadable or corrupt"})
            continue
        ok, errors = validate_profile_dict(raw)
        if not ok:
            issues.append({"id": entry, "issue": "; ".join(errors)})

    return issues


def load_profile(profile_id: str) -> Optional[dict]:
    """Load a profile by id. Returns None if it doesn't exist.

    Raises ProfileError if the file exists but is unreadable or invalid.
    """
    if not profile_id:
        return None
    path = profile_json_path(profile_id)
    if not os.path.isfile(path):
        return None
    raw = _read_json(path, default=None)
    if raw is None:
        raise ProfileError(f"profile.json unreadable: {path}")
    ok, errors = validate_profile_dict(raw)
    if not ok:
        raise ProfileError(f"profile.json invalid: {'; '.join(errors)}")
    return raw


def save_profile(profile: dict) -> None:
    """Persist a profile dict to its profile.json file (atomic).

    The profile must have a valid id and the profile's folder must already
    exist (create it with create_profile_folder first).
    """
    ok, errors = validate_profile_dict(profile)
    if not ok:
        raise ProfileError(f"Refusing to save invalid profile: {'; '.join(errors)}")
    pid = profile["id"]
    folder = profile_folder(pid)
    if not os.path.isdir(folder):
        raise ProfileError(
            f"Profile folder does not exist for id={pid!r}. "
            "Use create_profile_folder() first."
        )
    _atomic_write_json(profile_json_path(pid), profile)


def create_profile_folder(profile: dict) -> str:
    """Create the on-disk folder structure for a new profile and write its
    profile.json. Returns the profile folder path.

    Caller should already have called make_profile_dict() and set any
    custom runtime fields. We create:
      <workspace>/profiles/<id>/
      <workspace>/profiles/<id>/profile.json

    We do NOT create server/, backups/, state/ — those are created lazily
    by other code that needs them.

    Raises ProfileError if the folder already exists (refuse to clobber).
    """
    ok, errors = validate_profile_dict(profile)
    if not ok:
        raise ProfileError(f"Cannot create profile from invalid dict: {'; '.join(errors)}")

    pid = profile["id"]
    folder = profile_folder(pid)
    if os.path.exists(folder):
        raise ProfileError(f"Profile folder already exists: {folder}")

    try:
        os.makedirs(folder, exist_ok=False)
    except OSError as e:
        raise ProfileError(f"Could not create profile folder: {e}")

    try:
        _atomic_write_json(profile_json_path(pid), profile)
    except OSError as e:
        # If we created the folder but couldn't write the JSON, clean up
        # so we don't leave a half-created profile folder lying around.
        try:
            os.rmdir(folder)
        except OSError:
            pass
        raise ProfileError(f"Could not write profile.json: {e}")

    return folder


def delete_profile_folder(profile_id: str) -> None:
    """Remove a profile's folder and ALL its contents (server, backups,
    state, everything). This is a HARD delete — no trash, no recovery.

    Raises ProfileError if the folder doesn't exist or can't be removed.

    Safety: this function does NOT check whether the profile is active or
    running. That's the caller's responsibility — we expose the lowest
    layer here, higher layers add safety checks.
    """
    if not profile_id:
        raise ProfileError("profile_id is required")
    folder = profile_folder(profile_id)
    if not os.path.isdir(folder):
        raise ProfileError(f"Profile folder does not exist: {folder}")

    # Recursive delete. We avoid shutil.rmtree's tendency to swallow
    # individual file errors silently — we want to know if a file couldn't
    # be deleted (e.g. server still running with file lock).
    import shutil
    try:
        shutil.rmtree(folder)
    except OSError as e:
        raise ProfileError(f"Could not delete profile folder: {e}")


def rename_profile(profile_id: str, new_name: str) -> dict:
    """Rename a profile's display name. The folder name (id) does NOT change.

    Raises ProfileError if the profile doesn't exist or the new name is
    invalid. Returns the updated profile dict.
    """
    if not new_name or not new_name.strip():
        raise ProfileError("Name cannot be empty")
    new_name = " ".join(new_name.split())

    profile = load_profile(profile_id)
    if profile is None:
        raise ProfileError(f"No profile with id={profile_id!r}")

    profile.setdefault("old_name", profile["name"])     # until name_in_game has passed it on
    profile["name"] = new_name
    save_profile(profile)
    return profile


STOCK_NAMES = {"", "Dedicated Server", "A Minecraft Server", "A Kellex Server"}


def name_in_game(profile_id: str) -> str:
    """After a rename, let players see the new name too. Returns "now", "restart" if the server
    runs and gets it at its next start, or "own" if a Java server has a message someone wrote."""
    profile = load_profile(profile_id)
    if profile is None or "old_name" not in profile:
        return "now"
    bedrock = profile.get("type") == "bedrock"
    key, name = ("server-name", profile["name"].replace(";", ",")) if bedrock else ("motd", profile["name"])
    shown, answer = get_v10_server_properties(profile_id)["props"].get(key, ""), "now"
    if not bedrock and shown not in STOCK_NAMES | {profile["old_name"], name}:
        answer = "own"
    elif shown != name and not set_v10_server_properties(profile_id, {key: name})["success"]:
        return "restart"
    del profile["old_name"]
    save_profile(profile)
    return answer


def get_folder_size_bytes(path: str, max_files: int = 200_000) -> int:
    """Return total size of a folder in bytes (recursive).

    Returns 0 if path doesn't exist. Walks every file, summing sizes.
    For huge worlds this can be slow — caller should run this in a
    background thread or accept the wait.

    `max_files` caps iteration so a pathological case (millions of files)
    doesn't hang the manager. If hit, returns the partial sum (with no
    indicator) — callers needing exact size should accept the slow path.
    """
    if not os.path.isdir(path):
        return 0
    total = 0
    count = 0
    for root, dirs, files in os.walk(path, followlinks=False):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                continue
            count += 1
            if count > max_files:
                return total
    return total


def get_backup_count(profile_id: str) -> int:
    """Count backup files for a managed profile.

    Looks in the backup_path override if set; otherwise <profile>/backups/.
    Counts files ending in common backup extensions (zip, tar.gz, 7z).
    Returns 0 if no backup folder exists or it's empty.
    """
    profile = load_profile(profile_id)
    if profile is None:
        return 0
    folder = profile_folder(profile_id)
    backup_dir = profile.get("backup_path") or os.path.join(folder, "backups")
    if not os.path.isdir(backup_dir):
        return 0
    count = 0
    try:
        for entry in os.listdir(backup_dir):
            lower = entry.lower()
            if lower.endswith(".zip") or lower.endswith(".tar.gz") or \
               lower.endswith(".7z") or lower.endswith(".tgz"):
                count += 1
    except OSError:
        return 0
    return count


# ── Copy profile (async with progress) ────────────────────────────────────────
#
# Copying a managed profile is potentially slow — world data can be 10-50GB.
# We run it in a background thread and report progress via a module-global
# state dict, mirroring the pattern from core.py's _setup_progress.

_copy_progress = {
    "running":   False,
    "src_id":    None,
    "dest_id":   None,
    "phase":     "",     # "preparing", "copying-server", "copying-backups", "finalizing", "done"
    "bytes_total": 0,
    "bytes_done":  0,
    "files_total": 0,
    "files_done":  0,
    "done":      False,
    "error":     None,
    "messages":  [],
}
_copy_lock = threading.Lock()


def _copy_log(msg: str) -> None:
    with _copy_lock:
        _copy_progress["messages"].append(msg)
        if len(_copy_progress["messages"]) > 200:
            del _copy_progress["messages"][:50]


def get_copy_progress() -> dict:
    """Return current copy progress snapshot (for polling)."""
    with _copy_lock:
        return dict(_copy_progress)


def _reset_copy_progress() -> None:
    with _copy_lock:
        _copy_progress.update({
            "running":   False,
            "src_id":    None,
            "dest_id":   None,
            "phase":     "",
            "bytes_total": 0,
            "bytes_done":  0,
            "files_total": 0,
            "files_done":  0,
            "done":      False,
            "error":     None,
            "messages":  [],
        })


def _copy_tree_with_progress(src: str, dest: str) -> None:
    """Copy a directory tree, updating _copy_progress as we go.

    Uses a manual walk + per-file copy so we can report byte-level progress.
    shutil.copytree would be simpler but gives us no progress signal.
    """
    import shutil

    if not os.path.isdir(src):
        return  # nothing to do
    if os.path.exists(dest):
        raise ProfileError(f"Copy destination already exists: {dest}")

    # First pass: count total bytes + files (best-effort)
    total_bytes = 0
    total_files = 0
    for root, dirs, files in os.walk(src, followlinks=False):
        for f in files:
            try:
                total_bytes += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
            total_files += 1
    with _copy_lock:
        _copy_progress["bytes_total"] = total_bytes
        _copy_progress["files_total"] = total_files

    # Second pass: actually copy
    bytes_done = 0
    files_done = 0
    os.makedirs(dest, exist_ok=False)
    for root, dirs, files in os.walk(src, followlinks=False):
        rel = os.path.relpath(root, src)
        target_dir = dest if rel == "." else os.path.join(dest, rel)
        if rel != ".":
            os.makedirs(target_dir, exist_ok=True)
        for f in files:
            src_file = os.path.join(root, f)
            dst_file = os.path.join(target_dir, f)
            try:
                shutil.copy2(src_file, dst_file)
                try:
                    bytes_done += os.path.getsize(src_file)
                except OSError:
                    pass
            except OSError as e:
                _copy_log(f"warn: could not copy {src_file}: {e}")
            files_done += 1
            with _copy_lock:
                _copy_progress["bytes_done"] = bytes_done
                _copy_progress["files_done"] = files_done


def _copy_profile_worker(src_id: str, new_name: str, copy_world: bool,
                         copy_backups: bool, dest_backup_path=None) -> None:
    """Run the copy in a background thread. Updates _copy_progress."""
    try:
        src = load_profile(src_id)
        if src is None:
            raise ProfileError(f"Source profile not found: {src_id}")

        _copy_log("Preparing destination…")
        with _copy_lock:
            _copy_progress["phase"] = "preparing"

        # Build dest profile dict — copy runtime config from source, give new id/name
        dest_id = generate_profile_id(new_name)
        with _copy_lock:
            _copy_progress["dest_id"] = dest_id

        dest_profile = dict(src)
        dest_profile["id"]   = dest_id
        dest_profile.setdefault("old_name", src["name"])
        dest_profile["name"] = new_name
        dest_profile.pop("connection", None)    # that address leads to the other server
        dest_profile["created_at"] = datetime.datetime.now().replace(microsecond=0).isoformat() + "Z"
        if dest_backup_path and dest_backup_path.strip():
            dest_profile["backup_path"] = dest_backup_path.strip()
        else:
            dest_profile["backup_path"] = None
        # Defensive deep-copy of nested runtime dict so source isn't aliased
        if isinstance(dest_profile.get("runtime"), dict):
            dest_profile["runtime"] = dict(dest_profile["runtime"])

        dest_folder = create_profile_folder(dest_profile)

        # Copy server files if requested
        if copy_world:
            src_server = os.path.join(profile_folder(src_id), src.get("server_relative", "server"))
            dest_server = os.path.join(dest_folder, dest_profile.get("server_relative", "server"))
            if os.path.isdir(src_server):
                with _copy_lock:
                    _copy_progress["phase"] = "copying-server"
                _copy_log(f"Copying server files…")
                if os.path.exists(dest_server):
                    import shutil as _sh
                    _sh.rmtree(dest_server)
                _copy_tree_with_progress(src_server, dest_server)

        # Copy backups if requested (and not using a backup_path override)
        if copy_backups and not dest_profile.get("backup_path"):
            src_backups = os.path.join(profile_folder(src_id), "backups")
            dest_backups = os.path.join(dest_folder, "backups")
            if os.path.isdir(src_backups):
                with _copy_lock:
                    _copy_progress["phase"] = "copying-backups"
                _copy_log(f"Copying backups…")
                if os.path.exists(dest_backups):
                    import shutil as _sh
                    _sh.rmtree(dest_backups)
                _copy_tree_with_progress(src_backups, dest_backups)

        # Finalize
        with _copy_lock:
            _copy_progress["phase"] = "finalizing"
        save_profile(dest_profile)
        give_own_port(dest_profile)
        name_in_game(dest_id)
        _copy_log(f"Copy complete: {new_name}")

        with _copy_lock:
            _copy_progress["phase"]   = "done"
            _copy_progress["done"]    = True
            _copy_progress["running"] = False

    except Exception as e:
        _copy_log(f"ERROR: {e}")
        with _copy_lock:
            _copy_progress["error"]   = str(e)
            _copy_progress["done"]    = True
            _copy_progress["running"] = False
        # Clean up partial dest folder
        try:
            dest_id_local = None
            with _copy_lock:
                dest_id_local = _copy_progress.get("dest_id")
            if dest_id_local:
                delete_profile_folder(dest_id_local)
        except Exception:
            pass


def copy_profile_async(src_id: str, new_name: str, copy_world: bool,
                       copy_backups: bool, dest_backup_path=None) -> dict:
    """Kick off a profile copy in a background thread.

    Returns immediately with {"started": True} or {"started": False, "reason": ...}.
    Poll get_copy_progress() to watch.
    """
    with _copy_lock:
        if _copy_progress["running"]:
            return {"started": False, "reason": "Another copy is already running"}
    _reset_copy_progress()
    with _copy_lock:
        _copy_progress["running"] = True
        _copy_progress["src_id"]  = src_id
        _copy_progress["phase"]   = "starting"

    t = threading.Thread(
        target=_copy_profile_worker,
        args=(src_id, new_name, copy_world, copy_backups, dest_backup_path),
        daemon=True,
    )
    t.start()
    return {"started": True}


# ── Geyser + Floodgate + Fabric API install (Phase 7b) ────────────────────────
#
# After a Fabric server install completes, the wizard can optionally drop:
#   - Geyser-Fabric.jar (lets Bedrock clients join Java servers)
#   - floodgate-fabric.jar (lets them authenticate without a Microsoft acct)
#   - fabric-api jar (REQUIRED dependency for both of the above)
#
# Geyser is downloaded from geysermc.org. fabric-api comes from Modrinth's
# v2 API (which returns version metadata, not jars directly — we then
# download the primary file).
#
# Without fabric-api, Geyser cannot load. The server will refuse to start
# with a HARD_DEP_NO_CANDIDATE error. This was the alpha9 bug — Geyser
# downloaded fine but the server couldn't use it.

GEYSER_URL    = "https://download.geysermc.org/v2/projects/geyser/versions/latest/builds/latest/downloads/"
# Floodgate for Fabric and NeoForge is only on Modrinth.
FLOODGATE_SPIGOT_URL = "https://download.geysermc.org/v2/projects/floodgate/versions/latest/builds/latest/downloads/spigot"
# Server type -> (its name in those addresses, its name in the file). Paper takes the Spigot build.
GEYSER_BUILDS = {"fabric": ("fabric", "Fabric"), "neoforge": ("neoforge", "NeoForge"),
                 "paper": ("spigot", "Spigot"), "purpur": ("spigot", "Spigot")}


def _download_to_file(url: str, dest_path: str, log_callback=None, timeout: int = 60) -> int:
    """Stream a URL to a file. Returns bytes downloaded. Raises on failure.

    Used for binary downloads (jars). Caller is responsible for catching
    exceptions if it wants soft-fail behavior.
    """
    import urllib.request as _ur
    req = _ur.Request(url, headers={"User-Agent": "Kellex-Manager/v10"})
    with _ur.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
    with open(dest_path, "wb") as f:
        f.write(data)
    if log_callback:
        try:
            log_callback(f"  saved {_os_basename(dest_path)} ({len(data):,} bytes)")
        except Exception:
            pass
    return len(data)


def _os_basename(path: str) -> str:
    return os.path.basename(path)


def install_fabric_api_into(server_dir: str, mc_version: str,
                            log_callback=None, slug: str = "fabric-api",
                            loader: str = "fabric", folder: str = "mods",
                            save_as: str = "") -> dict:
    """Download fabric-api (or another Modrinth mod) for this MC version into mods/.

    Queries Modrinth's API for versions filtered to mc_version and
    loader, picks the newest 'release', and downloads its primary file.
    `save_as` overrides the file name.

    Returns {"success": bool, "path": str|None, "error": str|None}.
    """
    import json as _json
    import urllib.request as _ur
    import urllib.parse as _up

    def _log(msg):
        if log_callback:
            try: log_callback(msg)
            except Exception: pass

    result = {"success": False, "path": None, "error": None}

    if not server_dir or not os.path.isdir(server_dir):
        result["error"] = f"Server folder not found: {server_dir}"
        return result
    if not mc_version:
        result["error"] = f"Minecraft version is required to pick a compatible {slug}"
        return result

    mods_dir = os.path.join(server_dir, folder)
    try:
        os.makedirs(mods_dir, exist_ok=True)
    except OSError as e:
        result["error"] = f"Could not create mods folder: {e}"
        return result

    # Query Modrinth for versions filtered to this MC version
    # and fabric loader. The JSON array params are URL-encoded.
    params = {
        "loaders":       _json.dumps([loader]),
        "game_versions": _json.dumps([mc_version]),
    }
    query = _up.urlencode(params)
    api_url = f"https://api.modrinth.com/v2/project/{slug}/version?{query}"
    _log(f"Querying Modrinth for {slug} compatible with MC {mc_version}…")
    try:
        req = _ur.Request(api_url, headers={"User-Agent": "Kellex-Manager/v10"})
        with _ur.urlopen(req, timeout=30) as resp:
            versions = _json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        result["error"] = f"Could not query Modrinth: {e}"
        _log(f"  ERROR: {result['error']}")
        return result

    if not isinstance(versions, list) or not versions:
        # Modrinth returned [] — nothing for this MC version.
        result["error"] = f"No {slug} found on Modrinth for MC {mc_version}"
        _log(f"  ERROR: {result['error']}")
        return result

    # Pick the newest release. Modrinth returns versions sorted newest first.
    # Prefer version_type=release over beta/alpha.
    chosen = None
    for v in versions:
        if v.get("version_type") == "release":
            chosen = v
            break
    if chosen is None:
        chosen = versions[0]  # fall back to whatever's newest

    # Find the primary file in the version's files array
    files = chosen.get("files") or []
    primary = None
    for f in files:
        if f.get("primary"):
            primary = f
            break
    if primary is None and files:
        primary = files[0]
    if primary is None or not primary.get("url"):
        result["error"] = f"{slug} version metadata has no downloadable file"
        _log(f"  ERROR: {result['error']}")
        return result

    file_url  = primary["url"]
    file_name = save_as or primary.get("filename") or f"{slug}-{mc_version}.jar"
    _log(f"  {slug} version: {chosen.get('version_number', '?')}")
    _log(f"  Downloading {file_name}…")

    dest = os.path.join(mods_dir, file_name)
    try:
        _download_to_file(file_url, dest, log_callback=_log)
    except Exception as e:
        result["error"] = f"{slug} download failed: {e}"
        _log(f"  ERROR: {result['error']}")
        return result

    result["success"] = True
    result["path"] = dest
    return result


def _floodgate_jars(folder: str) -> list:
    """The Floodgate jars in `folder`, whatever their names. A jar says what it is."""
    import zipfile
    found = []
    for name in sorted(os.listdir(folder)):
        if not name.lower().endswith(".jar"):
            continue
        ident = None
        try:
            with zipfile.ZipFile(os.path.join(folder, name)) as z:
                for entry, pattern in (("fabric.mod.json", r'"id"\s*:\s*"([^"]+)"'),
                                       ("META-INF/neoforge.mods.toml", r'modId\s*=\s*"([^"]+)"'),
                                       ("plugin.yml", r"(?m)^name:\s*['\"]?([\w-]+)")):
                    if entry in z.namelist():
                        m = re.search(pattern, z.read(entry).decode("utf-8", "replace"))
                        ident = m and m.group(1).lower()
                        break
        except (OSError, zipfile.BadZipFile):
            pass
        if ident == "floodgate" or (ident is None and name.lower().startswith("floodgate")):
            found.append(name)
    return found


def install_geyser_into(server_dir: str, install_floodgate: bool = True,
                        install_fabric_api: bool = True, mc_version: str = "",
                        log_callback=None, loader: str = "fabric") -> dict:
    """Download Geyser for this server type (and optionally Floodgate, plus
    fabric-api on Fabric) into the server folder's mods/ or plugins/.

    Returns a result dict with explicit per-component success/failure:
      {
        "success":             bool,          # overall — fatal if Geyser or fabric-api fails
        "geyser":     {"success": bool, "path": str|None, "error": str|None},
        "floodgate":  {"success": bool, "path": str|None, "error": str|None},
        "fabric_api": {"success": bool, "path": str|None, "error": str|None},
      }

    Geyser cannot load without fabric-api. If install_fabric_api is False,
    the caller takes responsibility for ensuring fabric-api is present
    some other way.
    """
    def _log(msg):
        if log_callback:
            try: log_callback(msg)
            except Exception: pass

    result = {
        "success":   False,
        "geyser":    {"success": False, "path": None, "error": None},
        "floodgate": {"success": False, "path": None, "error": None},
        "fabric_api":{"success": False, "path": None, "error": None},
    }

    if not server_dir or not os.path.isdir(server_dir):
        err = f"Server folder not found: {server_dir}"
        result["geyser"]["error"] = err
        return result

    if loader not in GEYSER_BUILDS:
        result["geyser"]["error"] = "There is no Geyser for this server type"
        return result
    platform, label = GEYSER_BUILDS[loader]
    import server_types
    problem = server_types.geyser_problem(loader, mc_version)
    if problem:
        result["geyser"]["error"] = problem
        return result
    install_fabric_api = install_fabric_api and loader == "fabric"
    mods_dir = os.path.join(server_dir, "plugins" if platform == "spigot" else "mods")
    try:
        os.makedirs(mods_dir, exist_ok=True)
    except OSError as e:
        err = f"Could not create mods folder: {e}"
        result["geyser"]["error"] = err
        return result

    # Geyser
    geyser_dst = os.path.join(mods_dir, f"Geyser-{label}.jar")
    _log(f"Downloading Geyser-{label}…")
    try:
        _download_to_file(GEYSER_URL + platform, geyser_dst, log_callback=_log)
        result["geyser"]["success"] = True
        result["geyser"]["path"]    = geyser_dst
    except Exception as e:
        result["geyser"]["error"] = f"Geyser download failed: {e}"
        _log(f"ERROR: {result['geyser']['error']}")
        # Without Geyser there's nothing left to do — bail.
        return result

    # Geyser joins as the Minecraft version it was built for. These two let a
    # server on an older or newer version accept that.
    if platform == "spigot":
        for slug in ("viaversion", "viabackwards"):
            r = install_fabric_api_into(server_dir, mc_version, _log, slug=slug, loader="paper", folder="plugins")
            if not r["success"]:
                result["geyser"].update(success=False, error=f"Geyser also needs {slug}: {r['error']}")
                return result

    # Floodgate
    if install_floodgate:
        floodgate_dst = os.path.join(mods_dir, f"floodgate-{platform}.jar")
        _log(f"Downloading Floodgate-{label}…")
        try:
            # Write over a copy that is already there under any name: the
            # server refuses to start with two.
            have = _floodgate_jars(mods_dir)
            if have:
                floodgate_dst = os.path.join(mods_dir, have[0])
            if platform == "spigot":
                _download_to_file(FLOODGATE_SPIGOT_URL, floodgate_dst, log_callback=_log)
            else:
                r = install_fabric_api_into(server_dir, mc_version, _log, slug="floodgate", loader=platform,
                                            save_as=os.path.basename(floodgate_dst))
                if not r["success"]:
                    raise RuntimeError(r["error"])
            for extra in have[1:]:
                os.replace(os.path.join(mods_dir, extra), os.path.join(mods_dir, extra + ".disabled"))
                _log(f"  Turned off a second Floodgate: {extra}")
            result["floodgate"]["success"] = True
            result["floodgate"]["path"]    = floodgate_dst
        except Exception as e:
            result["floodgate"]["error"] = f"Floodgate download failed: {e}"
            _log(f"WARN: {result['floodgate']['error']}")
            _log("  (Geyser still works without Floodgate, but Bedrock players")
            _log("   will need to authenticate against Mojang differently.)")

    # fabric-api — required for Geyser to actually load on a Fabric server.
    if install_fabric_api:
        _log("")
        fa = install_fabric_api_into(server_dir, mc_version, log_callback=_log)
        result["fabric_api"] = {
            "success": fa.get("success", False),
            "path":    fa.get("path"),
            "error":   fa.get("error"),
        }

    # Overall success: Geyser succeeded AND (if requested) fabric-api succeeded.
    # Floodgate is treated as optional — its failure doesn't block overall success.
    fabric_ok = (not install_fabric_api) or result["fabric_api"]["success"]
    result["success"] = result["geyser"]["success"] and fabric_ok

    if result["success"]:
        _log("")
        _log("Install complete:")
        _log(f"  Geyser:     {os.path.basename(result['geyser']['path'])}")
        if result["floodgate"]["success"]:
            _log(f"  Floodgate:  {os.path.basename(result['floodgate']['path'])}")
        elif install_floodgate:
            _log(f"  Floodgate:  FAILED ({result['floodgate']['error']})")
        if result["fabric_api"]["success"]:
            _log(f"  fabric-api: {os.path.basename(result['fabric_api']['path'])}")
        elif install_fabric_api:
            _log(f"  fabric-api: FAILED ({result['fabric_api']['error']})")

    return result


_geyser_progress = {
    "running":  False,
    "done":     False,
    "error":    None,
    "messages": [],
    "geyser_path":    None,
    "floodgate_path": None,
    "fabric_api_path": None,
    "components": None,   # full per-component breakdown for the UI
}
_geyser_lock = threading.Lock()


def get_geyser_progress() -> dict:
    """Snapshot of Geyser install progress for polling."""
    with _geyser_lock:
        return dict(_geyser_progress)


def install_geyser_async(server_dir: str, install_floodgate: bool = True,
                         install_fabric_api: bool = True,
                         mc_version: str = "", loader: str = "fabric") -> dict:
    """Kick off Geyser install (with fabric-api) in a background thread.

    Returns {"started": True} or {"started": False, "reason": str}.
    Poll get_geyser_progress() to watch.
    """
    with _geyser_lock:
        if _geyser_progress["running"]:
            return {"started": False, "reason": "A Geyser install is already running"}
        _geyser_progress.update({
            "running": True,
            "done": False,
            "error": None,
            "messages": [],
            "geyser_path": None,
            "floodgate_path": None,
            "fabric_api_path": None,
            "components": None,
        })

    def _log(msg):
        with _geyser_lock:
            _geyser_progress["messages"].append(msg)
            if len(_geyser_progress["messages"]) > 100:
                del _geyser_progress["messages"][:25]

    def _worker():
        try:
            r = install_geyser_into(
                server_dir,
                install_floodgate=install_floodgate,
                install_fabric_api=install_fabric_api,
                mc_version=mc_version,
                log_callback=_log,
                loader=loader,
            )
            with _geyser_lock:
                _geyser_progress["geyser_path"]     = r.get("geyser", {}).get("path")
                _geyser_progress["floodgate_path"]  = r.get("floodgate", {}).get("path")
                _geyser_progress["fabric_api_path"] = r.get("fabric_api", {}).get("path")
                _geyser_progress["components"]      = {
                    "geyser":     r.get("geyser"),
                    "floodgate":  r.get("floodgate"),
                    "fabric_api": r.get("fabric_api"),
                }
                if not r.get("success"):
                    # Find the first hard error to surface
                    if r.get("geyser") and r["geyser"].get("error"):
                        _geyser_progress["error"] = f"Geyser: {r['geyser']['error']}"
                    elif r.get("fabric_api") and r["fabric_api"].get("error"):
                        _geyser_progress["error"] = f"fabric-api: {r['fabric_api']['error']}"
                    else:
                        _geyser_progress["error"] = "Install failed (see log)"
        except Exception as e:
            with _geyser_lock:
                _geyser_progress["error"] = str(e)
        finally:
            with _geyser_lock:
                _geyser_progress["done"]    = True
                _geyser_progress["running"] = False

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    return {"started": True}


# ── Header focus (Phase 8 — Option A integration) ────────────────────────────
#
# When the unified header shows both legacy and managed profiles as tabs, we
# need to know which the user has CURRENTLY selected. This is independent of
# the legacy active profile (still tracked by legacy's active_profile.json)
# and the v10 active profile (tracked by active_profile_v10.json).
#
# The header focus says: "the tab currently highlighted in the top bar is
# this one." When the user clicks Start/Stop in the master bar, this is the
# profile they mean. If header_focus.kind == "legacy", the master buttons
# route to the existing legacy code path. If "v10", they route to v10.
#
# This is a deliberate three-pointer design so legacy code never needs to
# know v10 exists.

HEADER_FOCUS_FILE = os.path.join(APP_CONFIG_DIR, "header_focus_v10.json")


def get_header_focus() -> dict:
    """Return {kind: 'legacy'|'v10'|'none', id: str|None}."""
    try:
        with open(HEADER_FOCUS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        kind = data.get("kind")
        if kind not in ("legacy", "v10"):
            return {"kind": "none", "id": None}
        return {"kind": kind, "id": data.get("id")}
    except (OSError, ValueError):
        return {"kind": "none", "id": None}


def set_header_focus(kind: str, id_value) -> None:
    """Persist the header focus. kind must be 'legacy' or 'v10'."""
    if kind not in ("legacy", "v10"):
        raise ValueError(f"Invalid header focus kind: {kind!r}")
    os.makedirs(APP_CONFIG_DIR, exist_ok=True)
    _atomic_write_json(HEADER_FOCUS_FILE, {"kind": kind, "id": id_value})


def clear_header_focus() -> None:
    try:
        os.remove(HEADER_FOCUS_FILE)
    except FileNotFoundError:
        pass


# ── Backups (Phase 7b) ────────────────────────────────────────────────────────
#
# Managed profiles store backups in <profile>/backups/ by default, or the
# folder set in profile.backup_path if the user overrode it. Each backup is a
# .zip of the server folder, named with a timestamp.
#
# Restore overwrites the current server folder. The previous server folder is
# moved aside to <server>.replaced-<ts> for one-undo safety; the user can
# delete it manually.

_v10_backup_progress = {
    "running":   False,
    "done":      False,
    "error":     None,
    "phase":     "",
    "messages":  [],
    "backup_path": None,
}
_v10_backup_lock = threading.Lock()


def _v10_backup_dir_for(profile) -> str:
    folder = profile_folder(profile["id"])
    return profile.get("backup_path") or os.path.join(folder, "backups")


def list_v10_backups(profile_id: str) -> list:
    """Return a list of backup files for the profile, newest first.
    Each entry: {name, path, size_bytes, mtime_iso}.
    """
    profile = load_profile(profile_id)
    if profile is None:
        return []
    backup_dir = _v10_backup_dir_for(profile)
    if not os.path.isdir(backup_dir):
        return []
    out = []
    try:
        for entry in os.listdir(backup_dir):
            low = entry.lower()
            if not (low.endswith(".zip") or low.endswith(".tar.gz") or
                    low.endswith(".7z") or low.endswith(".tgz")):
                continue
            full = os.path.join(backup_dir, entry)
            try:
                st = os.stat(full)
            except OSError:
                continue
            out.append({
                "name":       entry,
                "path":       full,
                "size_bytes": st.st_size,
                "mtime_iso":  datetime.datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                "mtime_ts":   st.st_mtime,
            })
    except OSError:
        return []
    out.sort(key=lambda b: b["mtime_ts"], reverse=True)
    for b in out:
        del b["mtime_ts"]
    return out


def get_v10_backup_progress() -> dict:
    with _v10_backup_lock:
        return dict(_v10_backup_progress)


def _v10_backup_log(msg):
    with _v10_backup_lock:
        _v10_backup_progress["messages"].append(msg)
        if len(_v10_backup_progress["messages"]) > 100:
            del _v10_backup_progress["messages"][:25]


def verify_backup_file(path: str, deep: bool = True) -> tuple:
    """Is `path` a readable archive? Returns (ok, reason).

    `deep` runs a full CRC pass (zipfile.testzip), which reads the whole
    file. That is the only check that catches silent corruption inside an
    otherwise well-formed zip, and a backup is exactly where that matters.
    Pass deep=False for a cheap central-directory-only check.
    """
    import zipfile
    if not os.path.isfile(path):
        return False, "file does not exist"
    if os.path.getsize(path) == 0:
        return False, "file is empty"
    if not zipfile.is_zipfile(path):
        return False, "not a valid zip (central directory missing or truncated)"
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            if not names:
                return False, "archive contains no entries"
            if deep:
                bad = zf.testzip()
                if bad is not None:
                    return False, f"CRC mismatch on {bad}"
    except Exception as e:
        return False, f"unreadable: {e}"
    return True, "ok"


def _verify_backup_archive(path: str, expected_count: int = 0) -> tuple:
    """Verify a freshly written backup. Also confirms the entry count
    matches what we believe we wrote, which catches a directory that was
    closed early."""
    ok, reason = verify_backup_file(path, deep=True)
    if not ok:
        return False, reason
    if expected_count:
        import zipfile
        try:
            with zipfile.ZipFile(path) as zf:
                actual = len(zf.namelist())
        except Exception as e:
            return False, f"unreadable on recount: {e}"
        if actual != expected_count:
            return False, (f"entry count mismatch: wrote {expected_count}, "
                           f"archive holds {actual}")
    return True, "ok"


def create_v10_backup_async(profile_id: str) -> dict:
    """Kick off a backup zip in a background thread.
    Refuses if the server is running (file locks).
    """
    profile = load_profile(profile_id)
    if profile is None:
        return {"started": False, "reason": "Profile not found"}
    if is_v10_server_running(profile_id):
        return {"started": False, "reason": "Stop the server before creating a backup"}
    with _v10_backup_lock:
        if _v10_backup_progress["running"]:
            return {"started": False, "reason": "Another backup is already running"}
        _v10_backup_progress.update({
            "running": True, "done": False, "error": None,
            "phase": "starting", "messages": [], "backup_path": None,
        })

    def _worker():
        import shutil, zipfile
        try:
            backup_dir = _v10_backup_dir_for(profile)
            os.makedirs(backup_dir, exist_ok=True)
            server_dir = os.path.join(profile_folder(profile_id), profile.get("server_relative", "server"))
            if not os.path.isdir(server_dir):
                raise RuntimeError(f"Server folder missing: {server_dir}")
            ts = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            safe_name = slugify(profile.get("name", "profile"))
            archive = os.path.join(backup_dir, f"{safe_name}-{ts}.zip")
            # Build under .part and rename only after verification, so a
            # killed or failed run can never leave a file that looks like a
            # usable backup. See _verify_backup_archive.
            partial = archive + ".part"
            with _v10_backup_lock:
                _v10_backup_progress["phase"] = "archiving"
                _v10_backup_progress["backup_path"] = archive
            _v10_backup_log(f"Creating backup: {os.path.basename(archive)}")

            file_count = 0
            with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED) as zf:
                for root, dirs, files in os.walk(server_dir, followlinks=False):
                    rel_root = os.path.relpath(root, server_dir)
                    for f in files:
                        src = os.path.join(root, f)
                        arc = os.path.join(rel_root, f) if rel_root != "." else f
                        try:
                            zf.write(src, arc)
                            file_count += 1
                        except OSError as e:
                            _v10_backup_log(f"  warn: skipped {src}: {e}")

                # 1.0: include profile-level metadata files under a reserved
                # path so they can be restored alongside the server contents.
                # The __kellex_meta__/ prefix is unlikely to collide with any
                # real server file. Restore code knows to route these to the
                # profile folder, not server_dir.
                profile_root = profile_folder(profile_id)
                for meta_name in ("bedrock_packs.json",):
                    src = os.path.join(profile_root, meta_name)
                    if os.path.isfile(src):
                        try:
                            zf.write(src, os.path.join("__kellex_meta__", meta_name))
                            file_count += 1
                            _v10_backup_log(f"  included meta: {meta_name}")
                        except OSError as e:
                            _v10_backup_log(f"  warn: meta skipped {src}: {e}")
            # Verify before the archive is allowed to exist under its real
            # name. A backup nobody checked is a guess, not a backup.
            with _v10_backup_lock:
                _v10_backup_progress["phase"] = "verifying"
            _v10_backup_log("Verifying archive...")
            ok, reason = _verify_backup_archive(partial, file_count)
            if not ok:
                try:
                    os.remove(partial)
                except OSError:
                    pass
                raise RuntimeError(f"Backup failed verification: {reason}")

            os.replace(partial, archive)
            sz = os.path.getsize(archive)
            _v10_backup_log(f"Verified OK. {file_count:,} files, {sz/1024/1024:.1f} MB")
            with _v10_backup_lock:
                _v10_backup_progress["phase"] = "done"

            # alpha22: Discord notification for manual backup completion.
            # Scheduler-triggered backups send their own from scheduler_v10
            # (since the scheduler already has the success/fail context).
            # To avoid double-posting, the scheduler's notification is what
            # users see for scheduled runs; here we only fire when it looks
            # like a user-initiated backup. We can't perfectly tell the two
            # apart, so we post on every successful manual run — duplicates
            # would only happen if a scheduled backup goes through this same
            # code path, but scheduler always posts after _wait completes,
            # not from inside _worker.
            try:
                import discord_v10 as _dv10
                _dv10.maybe_notify(
                    profile_id, "backup_done",
                    f"Backup completed: `{os.path.basename(archive)}` "
                    f"({sz/1024/1024:.1f} MB).",
                    title="Backup complete",
                )
            except Exception:
                pass
        except Exception as e:
            _v10_backup_log(f"ERROR: {e}")
            with _v10_backup_lock:
                _v10_backup_progress["error"] = str(e)
            # alpha22: Discord notification for backup failure
            try:
                import discord_v10 as _dv10
                _dv10.maybe_notify(
                    profile_id, "backup_failed",
                    f"Backup failed: `{e}`",
                    title="Backup failed",
                )
            except Exception:
                pass
        finally:
            with _v10_backup_lock:
                _v10_backup_progress["done"] = True
                _v10_backup_progress["running"] = False

    threading.Thread(target=_worker, daemon=True).start()
    return {"started": True}


RELEASE_WAIT = 20      # seconds


def _rename_when_free(src: str, dst: str) -> None:
    """os.rename, but Windows can hold on to a server's files for a moment after it stops."""
    end = time.monotonic() + RELEASE_WAIT
    while True:
        try:
            return os.rename(src, dst)
        except PermissionError as e:
            if time.monotonic() > end:
                raise PermissionError(f"Another program is using {src}. Close it and try again") from e
            time.sleep(0.5)


def _restore_world_only(profile, archive, server_dir, replaced_dir) -> dict:
    """Put back the world folders from `archive` and touch nothing else.

    Unpacked next to the server first and only then swapped in, so a damaged
    backup or a full disk leaves the current world where it was.
    """
    import shutil, zipfile
    if profile.get("type") == "bedrock":
        wanted = ["worlds"]
    else:
        props = get_v10_server_properties(profile["id"]).get("props") or {}
        name = (props.get("level-name") or "world").strip()
        wanted = [name, name + "_nether", name + "_the_end"]
    incoming = server_dir + ".restoring"
    moved_out, moved_in = [], []
    try:
        if os.path.isdir(incoming):
            shutil.rmtree(incoming)         # ours, from a restore that was cut short
        with zipfile.ZipFile(archive) as zf:
            members = [n for n in zf.namelist() if n.split("/", 1)[0] in wanted and "/" in n]
            if not any(n.split("/", 1)[0] == wanted[0] for n in members):
                return {"success": False, "reason":
                        f"This backup has no world folder called \"{wanted[0]}\". Nothing was changed."}
            zf.extractall(incoming, members)
        os.makedirs(server_dir, exist_ok=True)
        os.makedirs(replaced_dir)
        for name in wanted:
            here = os.path.join(server_dir, name)
            if os.path.isdir(here):
                _rename_when_free(here, os.path.join(replaced_dir, name))
                moved_out.append(name)
        for name in sorted(os.listdir(incoming)):
            _rename_when_free(os.path.join(incoming, name), os.path.join(server_dir, name))
            moved_in.append(name)
        return {"success": True, "restored": moved_in,
                "replaced_path": replaced_dir, "safety_backup": replaced_dir}
    except Exception as e:
        try:
            for name in moved_in:
                _rename_when_free(os.path.join(server_dir, name), os.path.join(incoming, name))
            for name in moved_out:
                _rename_when_free(os.path.join(replaced_dir, name), os.path.join(server_dir, name))
            if os.path.isdir(replaced_dir):
                os.rmdir(replaced_dir)
        except OSError as undo:
            return {"success": False, "reason":
                    f"Restore failed: {e}. The old world is in {replaced_dir} ({undo})"}
        return {"success": False, "reason": f"Restore failed, nothing was changed: {e}"}
    finally:
        shutil.rmtree(incoming, ignore_errors=True)


def restore_v10_backup(profile_id: str, backup_name: str, mode: str = "full") -> dict:
    """Restore a backup file over the profile's server folder.
    Moves the current server/ to server.replaced-<ts> as a one-undo safety.
    Refuses if the server is running.

    mode "world_only" puts back only the world and leaves mods, settings and
    player lists as they are; "full" replaces everything.

    1.0: also restores profile-level metadata files (currently just
    bedrock_packs.json) if the backup contains them under __kellex_meta__/.
    Older backups without that prefix still restore normally — the
    extraction code just sees no meta to handle.
    """
    import shutil, zipfile, tempfile
    profile = load_profile(profile_id)
    if profile is None:
        return {"success": False, "reason": "Profile not found"}
    if mode not in ("full", "world_only"):
        return {"success": False, "reason": "mode must be 'world_only' or 'full'"}
    if is_v10_server_running(profile_id):
        return {"success": False, "reason": "Stop the server before restoring"}
    backup_dir = _v10_backup_dir_for(profile)
    archive = os.path.join(backup_dir, backup_name)
    if not os.path.isfile(archive):
        return {"success": False, "reason": f"Backup not found: {backup_name}"}
    if not archive.lower().endswith(".zip"):
        return {"success": False, "reason": "Only .zip backups can be restored automatically"}

    server_dir = os.path.join(profile_folder(profile_id), profile.get("server_relative", "server"))
    profile_root = profile_folder(profile_id)
    ts = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    replaced_dir = server_dir + f".replaced-{ts}"

    if mode == "world_only":
        return _restore_world_only(profile, archive, server_dir, replaced_dir)

    # Extract everything to a temp dir first so we can route meta files
    # to the profile folder instead of server_dir. Then move/copy from tmp
    # into the right destinations.
    tmp_extract = tempfile.mkdtemp(prefix="kellex_restore_")
    try:
        with zipfile.ZipFile(archive, "r") as zf:
            zf.extractall(tmp_extract)

        # Move current server/ aside as safety
        if os.path.isdir(server_dir):
            try:
                _rename_when_free(server_dir, replaced_dir)
            except PermissionError as e:
                return {"success": False, "reason": f"Restore failed, nothing was changed: {e}"}
        os.makedirs(server_dir, exist_ok=True)

        # Walk the extracted tree. Everything outside __kellex_meta__/ goes
        # into server_dir. __kellex_meta__/<file> goes into profile_root.
        meta_dir = os.path.join(tmp_extract, "__kellex_meta__")
        meta_restored = []
        meta_skipped_existing = []

        for entry in os.listdir(tmp_extract):
            src = os.path.join(tmp_extract, entry)
            if entry == "__kellex_meta__":
                continue  # handled separately below
            dst = os.path.join(server_dir, entry)
            # Move whole directory tree or single file
            if os.path.isdir(src):
                shutil.move(src, dst)
            else:
                shutil.move(src, dst)

        if os.path.isdir(meta_dir):
            for meta_name in os.listdir(meta_dir):
                src = os.path.join(meta_dir, meta_name)
                if not os.path.isfile(src):
                    continue
                # Allowlist: only restore meta files the manager knows about.
                # Future-proofing against backups carrying unexpected entries
                # in the meta folder.
                if meta_name not in ("bedrock_packs.json",):
                    meta_skipped_existing.append(meta_name)
                    continue
                dst = os.path.join(profile_root, meta_name)
                # Overwrite the current meta file with the backed-up one.
                # The user is restoring a state, so the index in that state
                # is what they want — including any aliases / groups / etc.
                try:
                    shutil.copy2(src, dst)
                    meta_restored.append(meta_name)
                except OSError as e:
                    meta_skipped_existing.append(f"{meta_name} ({e})")

        if profile.get("type") == "bedrock":
            import server_types
            server_types.bedrock_restored(profile_id, server_dir)
            rename_profile(profile_id, profile["name"])     # the backup can hold an older name
            name_in_game(profile_id)
        else:
            import server_types
            server_types.java_restored(profile_id, server_dir)

        return {
            "success":         True,
            "replaced_path":   replaced_dir if os.path.isdir(replaced_dir) else None,
            "safety_backup":   replaced_dir if os.path.isdir(replaced_dir) else None,
            "meta_restored":   meta_restored,
            "meta_skipped":    meta_skipped_existing,
        }
    except Exception as e:
        # Best effort rollback
        try:
            if os.path.isdir(replaced_dir) and not os.path.isdir(server_dir):
                os.rename(replaced_dir, server_dir)
            elif os.path.isdir(server_dir) and os.path.isdir(replaced_dir):
                # We may have partial state — leave both, user can inspect
                pass
        except Exception:
            pass
        return {"success": False, "reason": f"Restore failed: {e}"}
    finally:
        try:
            shutil.rmtree(tmp_extract, ignore_errors=True)
        except Exception:
            pass


def get_v10_server_properties(profile_id: str) -> dict:
    """Read server.properties from a managed profile's server folder.

    Returns {success, props: {key: str_value}, exists: bool}.
    Missing file returns empty props with exists=False.
    """
    profile = load_profile(profile_id)
    if profile is None:
        return {"success": False, "reason": "Profile not found", "props": {}}
    server_dir = os.path.join(profile_folder(profile_id), profile.get("server_relative", "server"))
    props_path = os.path.join(server_dir, "server.properties")
    if not os.path.isfile(props_path):
        return {"success": True, "props": {}, "exists": False}
    props = {}
    try:
        with open(props_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.rstrip("\r\n")
                if not line or line.startswith("#"):
                    continue
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                props[k.strip()] = v
        return {"success": True, "props": props, "exists": True}
    except OSError as e:
        return {"success": False, "reason": str(e), "props": {}}


def set_v10_server_properties(profile_id: str, updates: dict) -> dict:
    """Update keys in a managed profile's server.properties.

    Preserves existing keys/comments/order. Adds new keys at the end if not
    present. Refuses if the server is running.
    """
    profile = load_profile(profile_id)
    if profile is None:
        return {"success": False, "reason": "Profile not found"}
    if is_v10_server_running(profile_id):
        return {"success": False, "reason": "Stop the server before editing properties"}
    port = str(updates.get("server-port", "")).strip()
    if port and not (port.isascii() and port.isdigit() and 1024 <= int(port) <= 65535 and int(port) != 8765):
        return {"success": False, "reason": "The server port must be a number from 1024 to 65535, and not 8765, "
                                            "which this manager uses"}
    server_dir = os.path.join(profile_folder(profile_id), profile.get("server_relative", "server"))
    props_path = os.path.join(server_dir, "server.properties")
    existing_lines = []
    seen_keys = set()
    shown = get_v10_server_properties(profile_id)["props"].get("server-name")
    if os.path.isfile(props_path):
        try:
            with open(props_path, "r", encoding="utf-8", errors="replace") as f:
                existing_lines = f.read().splitlines()
        except OSError as e:
            return {"success": False, "reason": str(e)}
    out = []
    for line in existing_lines:
        stripped = line.strip()
        if (not stripped) or stripped.startswith("#") or "=" not in stripped:
            out.append(line)
            continue
        k, _ = stripped.split("=", 1)
        k = k.strip()
        if k in updates:
            out.append(f"{k}={updates[k]}")
            seen_keys.add(k)
        else:
            out.append(line)
    for k, v in updates.items():
        if k not in seen_keys:
            out.append(f"{k}={v}")
    try:
        os.makedirs(server_dir, exist_ok=True)
        with open(props_path, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
        name = " ".join(str(updates.get("server-name", "")).split())
        if profile.get("type") == "bedrock" and name and name not in (shown, profile["name"].replace(";", ",")):
            profile["name"] = name      # a new name for players is the name here too
            save_profile(profile)
        return {"success": True}
    except OSError as e:
        return {"success": False, "reason": str(e)}


def delete_v10_backup(profile_id: str, backup_name: str) -> dict:
    profile = load_profile(profile_id)
    if profile is None:
        return {"success": False, "reason": "Profile not found"}
    backup_dir = _v10_backup_dir_for(profile)
    archive = os.path.join(backup_dir, backup_name)
    # Safety: make sure the resolved path is inside backup_dir
    try:
        if os.path.commonpath([os.path.abspath(archive), os.path.abspath(backup_dir)]) != os.path.abspath(backup_dir):
            return {"success": False, "reason": "Invalid backup path"}
    except ValueError:
        return {"success": False, "reason": "Invalid backup path"}
    if not os.path.isfile(archive):
        return {"success": False, "reason": "Backup not found"}
    try:
        os.remove(archive)
        return {"success": True}
    except OSError as e:
        return {"success": False, "reason": str(e)}


# ── Server lifecycle (Phase 7a) ───────────────────────────────────────────────
#
# Minimal start/stop for managed profiles. Pure-new code path: shares no
# state with legacy core.py's _processes dict or _stop_events. A v10
# managed profile started here is invisible to the legacy system and
# vice-versa. This is intentional for the preview phase — once Phase 8
# integration is done, we'll unify.
#
# Concurrent design: one server per managed profile, keyed by profile id.
# Multiple different managed profiles CAN run simultaneously if you've got
# the ports configured to not collide.

_v10_processes: dict = {}        # profile_id -> subprocess.Popen
# The same, on disk, so a restarted manager still knows what is running.
_RUNNING_FILE = os.path.join(APP_CONFIG_DIR, "running_servers_v10.json")
_v10_stop_events: dict = {}      # profile_id -> threading.Event
_v10_console_buffers: dict = {}  # profile_id -> list of recent lines
_v10_console_totals: dict = {}   # profile_id -> total lines emitted since start
_v10_console_issues: dict = {}   # profile_id -> {title: issue_dict}
                                  # Detected error-pattern matches from real-time
                                  # line scanning. Cleared on server start and
                                  # via /api/console/issues/clear. See
                                  # _v10_check_line_for_issues below.
_v10_proc_lock = threading.Lock()
_V10_CONSOLE_MAX_LINES = 500     # tail buffer per profile


# ── Player tracking (Phase 7c) ────────────────────────────────────────────────
#
# We watch each console line for join/leave events (same regexes as legacy)
# and maintain (a) a per-profile in-memory set of currently-online players,
# and (b) per-profile persisted history with session counts, total minutes,
# first/last-seen, recent sessions. History lives in
# <profile>/player_history.json.
#
# Java regex captures players including Floodgate prefix chars (. * ~ + _).
# Bedrock regex handles standalone Bedrock servers (rarely seen since most
# Bedrock joins go through Geyser which surfaces as Java-format events).

import re as _re_player
_V10_PLAYER_EVENT_RE         = _re_player.compile(r"[^\w.*~+]([.*~+_]?\w+) (joined the game|left the game|lost connection)")
_V10_BEDROCK_PLAYER_EVENT_RE = _re_player.compile(r"Player (connected|disconnected): ([^,]+?),")

_v10_online_players: dict = {}    # profile_id -> set of names
_v10_open_sessions:  dict = {}    # profile_id -> {player_name: join_time "HH:MM:SS"}
_v10_player_lock = threading.Lock()


def _v10_player_history_path(profile_id: str) -> str:
    return os.path.join(profile_folder(profile_id), "player_history.json")


def _v10_load_player_history(profile_id: str) -> dict:
    p = _v10_player_history_path(profile_id)
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _v10_save_player_history(profile_id: str, history: dict) -> None:
    try:
        os.makedirs(profile_folder(profile_id), exist_ok=True)
        _atomic_write_json(_v10_player_history_path(profile_id), history)
    except OSError:
        pass


def _v10_update_players_from_line(profile_id: str, line: str, line_time: str) -> None:
    """Parse a console line for join/leave events and update player state.

    line_time is the wall-clock HH:MM:SS we stored when the line was
    appended. We use this rather than re-parsing the bracketed timestamp
    inside the line because it's more reliable across line formats.
    """
    # Try Java pattern first (also catches Geyser-Bedrock crossplay)
    m = _V10_PLAYER_EVENT_RE.search(line)
    if m:
        player, event = m.group(1), m.group(2)
        joined = "joined" in event
    else:
        m = _V10_BEDROCK_PLAYER_EVENT_RE.search(line)
        if not m:
            return
        event, player = m.group(1), m.group(2).strip()
        joined = (event == "connected")

    today = datetime.date.today().isoformat()

    with _v10_player_lock:
        online = _v10_online_players.setdefault(profile_id, set())
        sessions = _v10_open_sessions.setdefault(profile_id, {})

        if joined:
            online.add(player)
            sessions[player] = line_time

            # Bump history: first_seen if new, always update last_seen
            history = _v10_load_player_history(profile_id)
            entry = history.get(player) or {
                "first_seen":    today,
                "last_seen":     today,
                "session_count": 0,
                "total_minutes": 0,
                "sessions":      [],
            }
            entry["last_seen"] = today
            history[player] = entry
            _v10_save_player_history(profile_id, history)

            # alpha22: Discord notification (off by default — opt-in per profile)
            try:
                import discord_v10 as _dv10
                _dv10.maybe_notify(
                    profile_id, "player_join",
                    f"**{player}** joined the game.",
                    title="Player joined",
                )
            except Exception:
                pass
        else:
            online.discard(player)
            join_t = sessions.pop(player, None)
            if join_t:
                # Compute session minutes
                try:
                    fmt = "%H:%M:%S"
                    j = datetime.datetime.strptime(join_t,   fmt)
                    l = datetime.datetime.strptime(line_time, fmt)
                    secs = (l - j).total_seconds()
                    # Handle day-crossover: if leave appears earlier than join,
                    # assume the player crossed midnight and add 24h.
                    if secs < 0:
                        secs += 24 * 3600
                    mins = max(0, int(secs / 60))
                except Exception:
                    mins = 0

                history = _v10_load_player_history(profile_id)
                entry = history.get(player)
                if entry is not None:
                    entry["session_count"] = entry.get("session_count", 0) + 1
                    entry["total_minutes"] = entry.get("total_minutes", 0) + mins
                    sessions_list = entry.get("sessions", [])
                    sessions_list.append({
                        "date":    today,
                        "join":    join_t,
                        "leave":   line_time,
                        "minutes": mins,
                    })
                    # Keep last 100 sessions per player to bound disk usage
                    if len(sessions_list) > 100:
                        sessions_list = sessions_list[-100:]
                    entry["sessions"] = sessions_list
                    history[player] = entry
                    _v10_save_player_history(profile_id, history)

        # alpha22: Discord notification on leave (off by default).
        # Outside the `if joined:` branch but at the same indent so it
        # fires for every leave, including ones with no matching join.
        if not joined:
            try:
                import discord_v10 as _dv10
                _dv10.maybe_notify(
                    profile_id, "player_leave",
                    f"**{player}** left the game.",
                    title="Player left",
                )
            except Exception:
                pass


def get_v10_online_players(profile_id: str) -> list:
    """Return a sorted list of currently-online player names."""
    with _v10_player_lock:
        return sorted(_v10_online_players.get(profile_id, set()))


def get_v10_player_history_summary(profile_id: str) -> dict:
    """Summary list for the players-history UI. Sorted by total minutes desc."""
    history = _v10_load_player_history(profile_id)
    summary = []
    for player, data in history.items():
        mins = data.get("total_minutes", 0)
        hrs  = mins // 60
        m    = mins % 60
        summary.append({
            "player":          player,
            "first_seen":      data.get("first_seen", "—"),
            "last_seen":       data.get("last_seen",  "—"),
            "session_count":   data.get("session_count", 0),
            "total_minutes":   mins,
            "time_display":    f"{hrs}h {m}m" if hrs else f"{m}m",
            "recent_sessions": data.get("sessions", [])[-5:],
        })
    summary.sort(key=lambda x: x["total_minutes"], reverse=True)
    return {
        "players":      summary,
        "generated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def get_v10_known_players(profile_id: str) -> list:
    """All players ever seen on this profile, with last_seen for sorting."""
    history = _v10_load_player_history(profile_id)
    out = []
    for player, data in history.items():
        out.append({
            "name":      player,
            "last_seen": data.get("last_seen", "—"),
        })
    out.sort(key=lambda x: x["last_seen"], reverse=True)
    return out


def _v10_clear_online_on_stop(profile_id: str) -> None:
    """Called from the exit handler so a stopped server's online set is empty
    and any still-open sessions get an implicit close at the moment of stop."""
    line_time = datetime.datetime.now().strftime("%H:%M:%S")
    today = datetime.date.today().isoformat()
    with _v10_player_lock:
        online = _v10_online_players.get(profile_id, set())
        sessions = _v10_open_sessions.get(profile_id, {})
        if sessions:
            history = _v10_load_player_history(profile_id)
            for player, join_t in list(sessions.items()):
                try:
                    fmt = "%H:%M:%S"
                    j = datetime.datetime.strptime(join_t,   fmt)
                    l = datetime.datetime.strptime(line_time, fmt)
                    secs = (l - j).total_seconds()
                    if secs < 0: secs += 24 * 3600
                    mins = max(0, int(secs / 60))
                except Exception:
                    mins = 0
                entry = history.get(player)
                if entry is not None:
                    entry["session_count"] = entry.get("session_count", 0) + 1
                    entry["total_minutes"] = entry.get("total_minutes", 0) + mins
                    sessions_list = entry.get("sessions", [])
                    sessions_list.append({
                        "date": today, "join": join_t,
                        "leave": line_time, "minutes": mins,
                    })
                    if len(sessions_list) > 100:
                        sessions_list = sessions_list[-100:]
                    entry["sessions"] = sessions_list
                    history[player] = entry
            _v10_save_player_history(profile_id, history)
        # Reset
        _v10_online_players[profile_id] = set()
        _v10_open_sessions[profile_id]  = {}


def _v10_check_line_for_issues(profile_id: str, line: str, line_time: str) -> None:
    """Scan a single console line against core.ERROR_PATTERNS and update the
    per-profile issues dict if anything matches.

    Deduplication: same title firing again within 60 seconds doesn't bump
    the count. This prevents a stuck error loop (e.g. a broken pack function
    file logging the same error every tick) from inflating the badge into
    the thousands. The user wants to know the error happened, not how often.

    Severity tiering for notification eligibility happens at the UI layer.
    """
    if not line or not line.strip():
        return
    try:
        import core as _core
        patterns = _core.ERROR_PATTERNS
    except Exception:
        return

    # Strip the timestamp/log-level prefix the same way the analyzer does,
    # so server log formatting doesn't break patterns that anchor on text.
    try:
        stripped = _core._strip_log_prefix(line)
    except Exception:
        stripped = line

    now_ts = int(time.time())
    cooldown = 60  # seconds

    with _v10_proc_lock:
        issues = _v10_console_issues.setdefault(profile_id, {})
        for pattern, title, severity, fix in patterns:
            try:
                if not (pattern.search(stripped) or pattern.search(line)):
                    continue
            except Exception:
                continue

            existing = issues.get(title)
            if existing:
                # Cooldown: if seen recently, just update last_seen_at and skip count
                if now_ts - existing.get("last_seen_at", 0) < cooldown:
                    existing["last_seen_at"] = now_ts
                    existing["last_time"] = line_time
                    continue
                # Past the cooldown window — count this as a new occurrence
                existing["count"] = existing.get("count", 1) + 1
                existing["last_seen_at"] = now_ts
                existing["last_time"] = line_time
                existing["context"] = stripped[:250]
            else:
                issues[title] = {
                    "title":          title,
                    "severity":       severity,
                    "fix":            fix,
                    "count":          1,
                    "first_seen_at":  now_ts,
                    "last_seen_at":   now_ts,
                    "first_time":     line_time,
                    "last_time":      line_time,
                    "context":        stripped[:250],
                }


def _v10_console_append(profile_id: str, line: str) -> None:
    """Append a console line to the rolling tail buffer for a profile.
    Each entry is stored as a dict {time, line} so the UI's timestamp
    prefix has data to display. Also bumps the per-profile total counter
    for cursor-based pagination and opportunistically extracts the Fabric
    Loader version from output so the dashboard can show it."""
    entry = {
        "time": datetime.datetime.now().strftime("%H:%M:%S"),
        "line": line,
    }
    with _v10_proc_lock:
        buf = _v10_console_buffers.setdefault(profile_id, [])
        buf.append(entry)
        if len(buf) > _V10_CONSOLE_MAX_LINES:
            del buf[: len(buf) - _V10_CONSOLE_MAX_LINES]
        _v10_console_totals[profile_id] = _v10_console_totals.get(profile_id, 0) + 1

    # Update player tracking from this line (join/leave events). Cheap regex
    # check; runs outside the proc-lock to avoid contention.
    try:
        _v10_update_players_from_line(profile_id, line, entry["time"])
    except Exception:
        pass

    # Real-time error analyzer (1.0+): scan the line against ERROR_PATTERNS
    # and accumulate matches in _v10_console_issues. The UI polls a separate
    # endpoint to show a badge on the Console tab. Failure here must never
    # break console streaming, so swallow exceptions.
    try:
        _v10_check_line_for_issues(profile_id, line, entry["time"])
    except Exception:
        pass

    # A completed start resets the crash-loop backoff.
    _v10_note_ready_line(profile_id, line)

    # Detect "Loading Minecraft 26.1.2 with Fabric Loader 0.19.2" so we can
    # populate the profile's fabric_loader_version field.
    try:
        if "Fabric Loader" in line:
            import re as _re
            m = _re.search(r"Fabric Loader\s+([0-9][0-9A-Za-z.\-+]*)", line)
            if m:
                ver = m.group(1)
                prof = load_profile(profile_id)
                if prof is not None:
                    rt = prof.get("runtime", {}) or {}
                    if rt.get("fabric_loader_version") != ver:
                        rt["fabric_loader_version"] = ver
                        prof["runtime"] = rt
                        try:
                            save_profile(prof)
                        except Exception:
                            pass
    except Exception:
        pass


def get_v10_console_total_count(profile_id: str) -> int:
    """Total number of lines ever appended for this profile."""
    with _v10_proc_lock:
        return _v10_console_totals.get(profile_id, 0)


def get_v10_console_lines(profile_id: str, max_lines: int = 200) -> list:
    """Return the tail of the console buffer for a managed profile.

    Returns a list of plain strings (compatible with existing callers that
    expect string-only lines, like the per-card console drawer). For richer
    callers that need timestamps, use get_v10_console_entries.
    """
    with _v10_proc_lock:
        buf = _v10_console_buffers.get(profile_id, [])
        tail = buf[-max_lines:]
    # Old callers expected strings — handle both old-string and new-dict
    # forms transparently (defensive for any stale buffer state).
    return [e["line"] if isinstance(e, dict) else str(e) for e in tail]


def get_v10_console_entries(profile_id: str, max_lines: int = 200) -> list:
    """Return the tail of the console buffer as full {time, line} dicts."""
    with _v10_proc_lock:
        buf = _v10_console_buffers.get(profile_id, [])
        tail = buf[-max_lines:]
    out = []
    for e in tail:
        if isinstance(e, dict):
            out.append({"time": e.get("time", ""), "line": e.get("line", "")})
        else:
            out.append({"time": "", "line": str(e)})
    return out


def get_v10_server_status(profile_id: str) -> dict:
    """Return current status for a managed profile's server process.

    Returns:
      {"state": "stopped" | "running", "pid": int | None,
       "return_code": int | None, "auto_restart": {...}}

    `auto_restart` is additive — existing callers read only the three keys
    above. It carries the backoff state so the UI can say why a crash loop
    ended instead of leaving a server that looks merely stopped.
    """
    auto = get_v10_autorestart_state(profile_id)
    with _v10_proc_lock:
        proc = _v10_processes.get(profile_id)
    if proc is None:
        pid = running_servers.find(_RUNNING_FILE, profile_id)
        if pid is not None:
            # Started before the manager was restarted. It is running, and its
            # files are in use, but its console cannot be reached any more.
            return {"state": "running", "pid": pid, "return_code": None,
                    "detached": True, "auto_restart": auto}
        return {"state": "stopped", "pid": None, "return_code": None,
                "auto_restart": auto}
    rc = proc.poll()
    if rc is None:
        return {"state": "running", "pid": proc.pid, "return_code": None,
                "auto_restart": auto}
    # Process finished — reap it and clear our reference
    with _v10_proc_lock:
        if _v10_processes.get(profile_id) is proc:
            del _v10_processes[profile_id]
    return {"state": "stopped", "pid": None, "return_code": rc,
            "auto_restart": auto}


def _v10_stream_output(profile_id: str, proc) -> None:
    """Read the server process's stdout/stderr line by line into the
    console buffer AND a rotating log file. Runs in a daemon thread.
    """
    log_fh = None
    try:
        # Open a log file in the profile's logs/ folder (next to server/).
        try:
            prof = load_profile(profile_id)
            if prof is not None:
                logs_dir = os.path.join(profile_folder(profile_id), "logs")
                os.makedirs(logs_dir, exist_ok=True)
                ts = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
                log_path = os.path.join(logs_dir, f"server-{ts}.log")
                log_fh = open(log_path, "w", encoding="utf-8", errors="replace")
                _v10_console_append(profile_id, f"[v10] Logging to {log_path}")
        except Exception as e:
            _v10_console_append(profile_id, f"[v10] Could not open log file: {e}")

        for raw in iter(proc.stdout.readline, b""):
            try:
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            except Exception:
                line = repr(raw)
            _v10_console_append(profile_id, line)
            if log_fh is not None:
                try:
                    log_fh.write(line + "\n")
                    log_fh.flush()
                except Exception:
                    pass
    except Exception as e:
        _v10_console_append(profile_id, f"[v10] stream error: {e}")
    finally:
        try: proc.stdout.close()
        except Exception: pass
        if log_fh is not None:
            try: log_fh.close()
            except Exception: pass

        # The pipe closed which means the process is done. Notify the
        # crash-watcher (if any). We do this here rather than in stop_v10_server
        # so it fires on both intentional and unintentional exits.
        # The process itself can outlive its pipe by a moment, so wait for it.
        try:
            rc = proc.wait(timeout=30)
        except Exception:       # still there after 30 seconds: report it as unknown
            rc = None
        _v10_on_server_exit(profile_id, rc)


# Auto-restart bookkeeping — separate from process state. The "intent" is
# whether the user wants this profile to be running. Auto-restart fires only
# when intent=running but the process exited.
_v10_intent_running: dict = {}      # profile_id -> bool
_v10_restart_threads: dict = {}     # profile_id -> threading.Thread
_v10_shutting_down = threading.Event()


def _v10_set_intent(profile_id: str, running: bool) -> None:
    """Record whether the user wants this server running, and remember it for
    resume_v10_servers(). A shutdown is not the user's choice, so it is not saved."""
    _v10_intent_running[profile_id] = running
    if _v10_shutting_down.is_set():
        return
    try:
        _atomic_write_json(RUNNING_FILE, sorted(p for p, on in list(_v10_intent_running.items()) if on))
    except OSError as e:
        _v10_console_append(profile_id, f"[v10] Could not remember running state: {e}")


def resume_v10_servers() -> None:
    """Start the servers that were running when the manager last went away."""
    saved = _read_json(RUNNING_FILE, [])
    wanted = [p for p in saved if isinstance(p, str)] if isinstance(saved, list) else []
    # All first, so that saving one start cannot forget the rest, and Stop works
    # on a server that is still waiting its turn.
    _v10_intent_running.update((p, True) for p in wanted)
    for pid in wanted:
        if not _v10_intent_running.get(pid):
            continue
        try:
            r = start_v10_server(pid, _internal_keep_intent=True)
        except Exception as e:
            r = {"success": False, "reason": str(e)}
        print(f"[resume] {pid}: {'started' if r.get('success') else r.get('reason')}", flush=True)


def shutdown_v10_servers(timeout: float = 90.0) -> None:
    """Save and stop every server, all at once, and refuse new starts."""
    _v10_shutting_down.set()
    for pid in list(_v10_intent_running):       # also cancels a pending auto-restart
        _v10_intent_running[pid] = False
    with _v10_proc_lock:
        running = [pid for pid, proc in _v10_processes.items() if proc.poll() is None]
    threads = [threading.Thread(target=stop_v10_server, args=(pid, timeout)) for pid in running]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


# ── Crash-loop backoff ──────────────────────────────────────────────────────
#
# On 2026-12-07 a server that died at loader resolution in about a second was
# relaunched every 11 seconds overnight: 2,990 attempts and 35 MB of
# byte-identical logs, and no way to stop it from the UI, because every stop
# found the process already dead and the next launch was still to come.
#
# Auto-restart exists for a server that was up and fell over. A server that
# cannot start at all is a different thing, and relaunching it buries the one
# log that explains why under thousands of copies of the symptom. So a start
# that dies before the server is ready does not earn an unlimited number of
# retries: three in a row and auto-restart stands down, leaving the intent
# cleared, the reason on the console, and the logs readable.
_V10_FAST_FAIL_SECONDS = 60.0   # died this soon after launch = never came up
_V10_MAX_FAST_FAILS    = 3      # consecutive fast failures before standing down

_v10_start_times: dict = {}     # profile_id -> time.monotonic() at launch
_v10_ready: dict = {}           # profile_id -> reached the "Done" line
_v10_fast_fails: dict = {}      # profile_id -> consecutive fast failures
_v10_backoff_reason: dict = {}  # profile_id -> why auto-restart stood down

# Minecraft's own "server is up" line. Geyser prints a near-identical
# "Done (2.0s)! Run /geyser help", which is not the server being ready.
_V10_READY_LINE = re.compile(r"Done \([0-9.]+s\)! For help")


def _v10_note_ready_line(profile_id: str, line: str) -> None:
    """A completed start clears the fast-failure budget.

    Reaching this line is the only unambiguous proof the server came up, and
    it is what separates 'crashed after running' — which auto-restart should
    handle — from 'cannot start', which it should not keep retrying.
    """
    try:
        if _V10_READY_LINE.search(line):
            _v10_ready[profile_id] = True
            _v10_fast_fails[profile_id] = 0
            _v10_backoff_reason.pop(profile_id, None)
    except Exception:
        pass


def _v10_restart_decision(profile_id: str, rt: dict, uptime, ready: bool):
    """Should this exit be auto-restarted? Returns (restart, reason).

    Kept separate from _v10_on_server_exit so the policy can be tested
    without launching a server. It does update the fast-failure streak, so
    call it once per exit.
    """
    if not rt.get("auto_restart", False):
        return False, "auto_restart is off"

    if ready or (uptime is not None and uptime >= _V10_FAST_FAIL_SECONDS):
        # It ran. Whatever took it down, this is the case auto-restart is for.
        _v10_fast_fails[profile_id] = 0
        return True, "the server had come up, so this is a crash to recover"

    streak = _v10_fast_fails.get(profile_id, 0) + 1
    _v10_fast_fails[profile_id] = streak
    if streak >= _V10_MAX_FAST_FAILS:
        return False, (
            f"{streak} starts in a row died within "
            f"{int(_V10_FAST_FAIL_SECONDS)}s without the server coming up. "
            "This is a server that cannot start, not one that fell over, so "
            "auto-restart has stood down — otherwise the log that explains "
            "it gets buried under copies of the symptom. Run the preflight "
            "check, fix what it names, then start the server again.")
    return True, (f"start died after "
                  f"{'%.0f' % uptime if uptime is not None else '?'}s "
                  f"({streak} of {_V10_MAX_FAST_FAILS} before standing down)")


def get_v10_autorestart_state(profile_id: str) -> dict:
    """Why auto-restart is or is not going to fire. For the UI and the API."""
    return {
        "fast_fails":        _v10_fast_fails.get(profile_id, 0),
        "max_fast_fails":    _V10_MAX_FAST_FAILS,
        "fast_fail_seconds": int(_V10_FAST_FAIL_SECONDS),
        "stood_down":        bool(_v10_backoff_reason.get(profile_id)),
        "reason":            _v10_backoff_reason.get(profile_id),
        "came_up":           bool(_v10_ready.get(profile_id)),
    }


def clear_v10_autorestart_backoff(profile_id: str) -> None:
    """Give a profile its retry budget back. A manual start means the user
    has decided to try again, and the previous streak is not theirs."""
    _v10_fast_fails.pop(profile_id, None)
    _v10_backoff_reason.pop(profile_id, None)


def _v10_forget_if_ended(profile_id: str) -> None:
    try:
        if running_servers.find(_RUNNING_FILE, profile_id) is None:
            running_servers.forget(_RUNNING_FILE, profile_id)
    except OSError:
        pass        # a stale note is harmless: it no longer matches a process


_DETACHED_REASON = (
    "This server was started before the manager was last restarted, so the "
    "manager cannot reach its console. An operator can type /stop in the game. "
    "Kill also ends it, but can lose the last few minutes of play.")


def _v10_on_server_exit(profile_id: str, return_code) -> None:
    """Called from the stream thread when a server process exits.
    If auto-restart is enabled AND the user intended for the server to be
    running, schedule a restart after the configured delay.
    """
    _v10_console_append(profile_id, f"[v10] Process exited (code {return_code})")
    _v10_forget_if_ended(profile_id)
    # Close any still-open player sessions and zero the online set.
    try:
        _v10_clear_online_on_stop(profile_id)
    except Exception:
        pass

    # alpha22: Discord notification. Crash vs clean-stop is determined by:
    # the user-intended state at the moment of exit. If intent_running is
    # True at this point, the server died on its own (crash). If it's
    # False, the user issued stop_v10_server.
    try:
        import discord_v10 as _dv10
        intent = _v10_intent_running.get(profile_id, False)
        profile = load_profile(profile_id)
        pname = (profile or {}).get("name", profile_id)
        if intent:
            _dv10.maybe_notify(
                profile_id, "server_crash",
                f"Server **{pname}** exited unexpectedly (code {return_code}).",
                title="Server crashed",
            )
        else:
            _dv10.maybe_notify(
                profile_id, "server_stop",
                f"Server **{pname}** stopped (code {return_code}).",
                title="Server stopped",
            )
    except Exception:
        pass

    try:
        intent = _v10_intent_running.get(profile_id, False)
        if not intent:
            return  # user wanted it stopped; do nothing
        profile = load_profile(profile_id)
        if profile is None:
            return
        rt = profile.get("runtime", {}) or {}
        started = _v10_start_times.get(profile_id)
        uptime  = (time.monotonic() - started) if started else None
        ready   = bool(_v10_ready.get(profile_id))
        may_restart, why = _v10_restart_decision(profile_id, rt, uptime, ready)
        if not may_restart:
            if rt.get("auto_restart", False):
                # Clear the intent too, or the next manual stop has nothing
                # to stop and the UI cannot tell the loop has ended.
                _v10_backoff_reason[profile_id] = why
                _v10_intent_running[profile_id] = False
                _v10_console_append(
                    profile_id, f"[v10] Auto-restart stood down: {why}")
                try:
                    import discord_v10 as _dv10
                    _dv10.maybe_notify(
                        profile_id, "server_crash",
                        "Auto-restart stood down for "
                        f"**{profile.get('name', profile_id)}**: {why}",
                        title="Auto-restart stopped")
                except Exception:
                    pass
            return
        delay = int(rt.get("restart_delay", 10) or 10)
        _v10_console_append(profile_id,
                            f"[v10] Auto-restart in {delay}s … ({why})")

        def _restarter():
            import time as _t
            for _ in range(delay):
                _t.sleep(1)
                if not _v10_intent_running.get(profile_id, False):
                    _v10_console_append(profile_id, "[v10] Auto-restart cancelled (intent cleared)")
                    return
            _v10_console_append(profile_id, "[v10] Auto-restart firing")
            r = start_v10_server(profile_id, _internal_keep_intent=True)
            if not r.get("success"):
                _v10_console_append(profile_id, f"[v10] Auto-restart failed: {r.get('reason')}")

        t = threading.Thread(target=_restarter, daemon=True)
        _v10_restart_threads[profile_id] = t
        t.start()
    except Exception as e:
        _v10_console_append(profile_id, f"[v10] on-exit error: {e}")


def send_v10_console_input(profile_id: str, command: str) -> dict:
    """Send a single command line to a running managed profile's stdin."""
    if not command:
        return {"success": False, "reason": "Empty command"}
    with _v10_proc_lock:
        proc = _v10_processes.get(profile_id)
    if proc is None or proc.poll() is not None:
        if get_v10_server_status(profile_id).get("detached"):
            return {"success": False, "reason": _DETACHED_REASON}
        return {"success": False, "reason": "Server is not running"}
    try:
        profile = load_profile(profile_id) or {}
        if "gamerule" in command and profile.get("type") != "bedrock":
            import mods_modrinth
            import server_types
            command = server_types.translate_command(command.strip(), mods_modrinth._profile_mc_loader(profile)[0])
        if not command.endswith("\n"):
            command = command + "\n"
        proc.stdin.write(command.encode("utf-8", errors="replace"))
        proc.stdin.flush()
        _v10_console_append(profile_id, f"[v10] > {command.rstrip()}")
        return {"success": True}
    except (BrokenPipeError, OSError) as e:
        return {"success": False, "reason": f"Could not send: {e}"}


PORT_WAIT = 75     # seconds; Linux holds a used port for 60
_v10_starting: set = set()


def _wait_for_bedrock_port(profile_id: str) -> Optional[str]:
    """Wait until Bedrock can open its join port. Returns a reason if it cannot.

    After a stop, Linux holds the port for a minute. Bedrock tries it once, gives
    up without a word and runs on with nobody able to join."""
    import socket
    raw = get_v10_server_properties(profile_id)["props"].get("server-port", "")
    port = int(raw) if str(raw).strip().isdigit() else 19132
    end, told = time.monotonic() + PORT_WAIT, False
    while _v10_intent_running.get(profile_id):
        family = socket.AF_INET6 if socket.has_dualstack_ipv6() else socket.AF_INET
        try:
            with socket.socket(family, socket.SOCK_STREAM) as s:
                if family == socket.AF_INET6:
                    s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                s.bind(("", port))
            return None
        except (OSError, OverflowError) as e:
            if time.monotonic() > end:
                return f"Port {port} is not available: {e}"
        if not told:
            told = True
            _v10_console_append(profile_id, f"[v10] Waiting for port {port} to be free (up to {PORT_WAIT}s) ...")
        time.sleep(0.5)
    return "Start was cancelled"


DEFAULT_PORT = {"bedrock": 19132, "java-fabric": 25565}


def _port_in(text, default: int) -> int:
    text = str(text or "").strip()
    return int(text) if text.isdigit() else default


def server_ports(profile: dict) -> set:
    """The ports this server opens, from its settings files."""
    ptype = profile.get("type", "java-fabric")
    props = get_v10_server_properties(profile["id"])["props"]
    ports = {_port_in(props.get("server-port"), DEFAULT_PORT.get(ptype, 25565))}
    if ptype == "bedrock":
        # [IP:][public:]local, and each side can be a range
        m = re.search(r"(\d+)(?:-(\d+))?\s*$", props.get("server-udp-ports", ""))
        if m:
            ports.update(range(int(m[1]), min(int(m[2] or m[1]), 65535) + 1))
    else:
        folder = os.path.join(profile_folder(profile["id"]), profile.get("server_relative", "server"))
        for path in glob.glob(os.path.join(folder, "*", "Geyser-*", "config.yml")):
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    m = re.search(r"^bedrock:\s*\n(?:[ \t#].*\n|\s*\n)*?[ \t]+port:\s*(\d+)", f.read(), re.M)
            except OSError:
                continue
            ports.add(int(m[1]) if m else 19132)
    return ports


def free_port(ptype: str, besides: str = "") -> int:
    """A join port that no other server here uses, starting from the usual one."""
    taken = {8765}
    for p in list_profiles():
        if p["id"] != besides:
            taken |= server_ports(p)
    port = DEFAULT_PORT.get(ptype, 25565)
    while port in taken:
        port += 2
    return port


def give_own_port(profile: dict) -> None:
    """Move a new server to a free port if another one already uses its port."""
    if any(port_clash(profile, p) for p in list_profiles() if p["id"] != profile["id"]):
        port = free_port(profile.get("type", "java-fabric"), profile["id"])
        wanted = {"server-port": port}
        if profile.get("type") == "bedrock":
            wanted["server-portv6"] = port + 1
            if get_v10_server_properties(profile["id"])["props"].get("server-udp-ports"):
                wanted["server-udp-ports"] = ""       # a tunnel leads to the server this one was copied from
        set_v10_server_properties(profile["id"], wanted)


def port_clash(a: dict, b: dict) -> set:
    """The ports two servers both want. Different server-ip settings keep them apart."""
    ips = {get_v10_server_properties(p["id"])["props"].get("server-ip", "").strip() for p in (a, b)}
    return server_ports(a) & server_ports(b) if len(ips) == 1 or "" in ips else set()


def _no_room(profile_id: str, others: list) -> Optional[dict]:
    """Why this server cannot run next to the others, or None. `running` names one to stop for it."""
    profile = load_profile(profile_id)
    if profile is None or not others:
        return None     # with no such profile, the start itself says so

    def instead_of(other: dict) -> dict:
        return {"running": {"id": other["id"], "name": other["name"], "players": get_v10_online_players(other["id"])}}

    limit = get_max_running()
    running = [p for p in map(load_profile, others) if p]
    if limit == 1 and running:
        return {"reason": f"{running[0]['name']} is running, and only one server runs at a time", **instead_of(running[0])}
    clashes = [(p, both) for p in running if (both := port_clash(profile, p))]
    if clashes:
        other, both = clashes[0]
        own = _port_in(get_v10_server_properties(profile_id)["props"].get("server-port"),
                       DEFAULT_PORT.get(profile.get("type"), 25565))
        if own in both:
            fix = ("Give one of them another port in Settings > Properties, such as "
                   f"{free_port(profile.get('type', 'java-fabric'), profile_id)}")
        else:
            what = "its Game Port (UDP)" if profile.get("type") == "bedrock" else "Geyser"
            fix = f"Here that is set for {what}. Change one of the two in Settings"
        return {"reason": f"{other['name']} is running, and both use the same port, {own if own in both else min(both)}. {fix}",
                **(instead_of(other) if len(clashes) == 1 else {})}
    if limit and len(others) >= limit:
        return {"reason": f"{len(others)} servers are running already, and {limit} is the most you allow. "
                          "Stop one first, or change it in Settings > Profiles"}
    return None


_v10_room_lock = threading.Lock()


def start_v10_server(profile_id: str, _internal_keep_intent: bool = False) -> dict:
    """Start a managed profile's server process. See _start_v10_server."""
    if running_servers.find(_RUNNING_FILE, profile_id) is not None and profile_id not in _v10_processes:
        return {"success": False, "reason": "Server is already running. " + _DETACHED_REASON}
    detached = {p for p in list_profile_ids() if running_servers.find(_RUNNING_FILE, p) is not None}
    with _v10_room_lock:        # one at a time, so that two starts cannot both take the last place
        with _v10_proc_lock:
            others = {p for p, proc in _v10_processes.items() if proc.poll() is None} | _v10_starting
            if profile_id in others:
                starting = profile_id in _v10_starting
                return {"success": False, "reason": f"Server is already {'starting' if starting else 'running'}"}
        problem = _no_room(profile_id, sorted(others | detached - {profile_id}))
        if problem:
            return {"success": False, **problem}
        with _v10_proc_lock:
            _v10_starting.add(profile_id)
    try:
        return _start_v10_server(profile_id, _internal_keep_intent)
    finally:
        with _v10_proc_lock:
            _v10_starting.discard(profile_id)


def _start_v10_server(profile_id: str, _internal_keep_intent: bool) -> dict:
    """Start a managed profile's server process.

    For Java/Fabric: builds java -jar command from the profile's runtime
    settings, points cwd at the profile's server folder, captures stdout.

    For Bedrock: launches the bedrock_server executable directly.

    Returns {"success": bool, "pid": int, "reason": str}.
    Refuses if the profile is already running.
    """
    import subprocess

    if _v10_shutting_down.is_set():
        return {"success": False, "reason": "The manager is shutting down"}
    import server_types
    if profile_id in server_types.updating:
        return {"success": False, "reason": "This server is being installed or updated"}

    name_in_game(profile_id)        # it may have been renamed while it ran
    profile = load_profile(profile_id)
    if profile is None:
        return {"success": False, "reason": f"No profile with id={profile_id!r}"}

    with _v10_proc_lock:
        existing = _v10_processes.get(profile_id)
        if existing is not None and existing.poll() is None:
            return {"success": False, "reason": "Server is already running"}
    if running_servers.find(_RUNNING_FILE, profile_id) is not None:
        return {"success": False, "reason": "Server is already running. " + _DETACHED_REASON}
    port = (get_v10_server_properties(profile_id).get("props") or {}).get("server-port")
    # Bedrock on Linux waits for its port further down instead of giving up at once.
    waits = profile.get("type") == "bedrock" and sys.platform != "win32"
    if not waits and running_servers.port_answers(port):
        return {"success": False, "reason":
                f"Something is already using port {port}: this server from before the "
                "manager was restarted, or another server set to the same port."}

    server_dir = os.path.join(profile_folder(profile_id), profile.get("server_relative", "server"))
    if not os.path.isdir(server_dir):
        return {"success": False, "reason": f"Server folder missing: {server_dir}"}

    # alpha21: clear any .jar.delete markers left from updates that ran
    # while the previous session was live. Best-effort — never blocks start.
    try:
        import mods_modrinth as _mods_modrinth
        _mods_modrinth.cleanup_delete_markers(profile)
    except Exception:
        pass

    ptype = profile.get("type", "java-fabric")
    runtime = profile.get("runtime", {}) or {}
    import rotation
    problem = rotation.use_shared_address(profile)
    if problem:
        return {"success": False, "reason": problem}

    if ptype == "bedrock":
        # A folder copied between systems can hold both.
        candidates = ["bedrock_server.exe", "bedrock_server"]
        if sys.platform != "win32":
            candidates.reverse()
        exe_path = None
        for c in candidates:
            p = os.path.join(server_dir, c)
            if os.path.isfile(p):
                exe_path = p
                break
        if exe_path is None:
            return {"success": False, "reason":
                    "bedrock_server.exe (or bedrock_server) not found in server folder. "
                    "Settings > Updates can install it."}
        if sys.platform != "win32" and not os.access(exe_path, os.X_OK):
            # Python's unzip drops the executable mark.
            try:
                os.chmod(exe_path, os.stat(exe_path).st_mode | 0o100)
            except OSError as e:
                return {"success": False, "reason": f"Could not make {exe_path} executable: {e}"}
        if sys.platform != "win32":
            if not _internal_keep_intent:
                _v10_set_intent(profile_id, True)       # so that Stop can cancel the wait
            problem = _wait_for_bedrock_port(profile_id)
            if problem:
                if not _internal_keep_intent:
                    _v10_set_intent(profile_id, False)
                return {"success": False, "reason": problem}
        cmd = [exe_path]
    else:
        # Java/Fabric. Find the launch jar.
        jar = None
        try:
            entries = os.listdir(server_dir)
        except OSError as e:
            return {"success": False, "reason": f"Cannot read server folder: {e}"}
        # A Quilt folder also holds Minecraft's own server.jar, so the profile says which to start.
        import server_types
        own = server_types.SERVER_JAR.get(server_types.loader_of(profile))
        if own in entries:
            jar = os.path.join(server_dir, own)
        # Preference order: fabric-server-launch.jar > fabric-server*.jar > server*.jar
        for candidate in entries if jar is None else ():
            if candidate == "fabric-server-launch.jar":
                jar = os.path.join(server_dir, candidate)
                break
        if jar is None:
            for candidate in sorted(entries):
                low = candidate.lower()
                if low.startswith("fabric-server") and low.endswith(".jar"):
                    jar = os.path.join(server_dir, candidate)
                    break
        if jar is None:
            for candidate in sorted(entries):
                low = candidate.lower()
                if low.startswith("server") and low.endswith(".jar"):
                    jar = os.path.join(server_dir, candidate)
                    break
        if jar is None:
            return {"success": False, "reason":
                    f"No server jar found in server folder. Expected {own or 'fabric-server-launch.jar'} "
                    "or similar."}

        java = runtime.get("java_path") or ""
        if not java or not os.path.isfile(java):
            return {"success": False, "reason":
                    "Java path is not set or doesn't exist. Re-run the setup wizard "
                    "or edit profile.json to set runtime.java_path."}

        ram_min = runtime.get("ram_min", "2G")
        ram_max = runtime.get("ram_max", "8G")
        cmd = [java, f"-Xms{ram_min}", f"-Xmx{ram_max}",
               "-jar", jar, "nogui"]

    # Reset tail buffer + total counter for the new run so the UI's
    # cursor-based console pagination doesn't see stale indices.
    # Also clear the real-time issues dict so the UI starts each run fresh.
    with _v10_proc_lock:
        _v10_console_buffers[profile_id] = []
        _v10_console_totals[profile_id]  = 0
        _v10_console_issues[profile_id]  = {}

    _v10_console_append(profile_id, f"[v10] Starting: {' '.join(str(c) for c in cmd[:3])} ...")
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=server_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.PIPE,
            bufsize=1,
        )
    except FileNotFoundError as e:
        return {"success": False, "reason": f"Could not launch: {e}"}
    except OSError as e:
        return {"success": False, "reason": f"OS error launching: {e}"}

    with _v10_proc_lock:
        _v10_processes[profile_id] = proc
    try:
        running_servers.remember(_RUNNING_FILE, profile_id, proc.pid)
    except OSError as e:
        _v10_console_append(profile_id, f"[v10] Could not note the running server: {e}")
    with _v10_proc_lock:
        _v10_stop_events[profile_id] = threading.Event()

    # Backoff bookkeeping: this run has not come up yet, and the clock for
    # "died too fast to have started" begins now.
    _v10_start_times[profile_id] = time.monotonic()
    _v10_ready[profile_id] = False

    # Auto-restart: mark intent unless this start was an internal restart
    # (in which case intent is already set).
    if not _internal_keep_intent:
        _v10_set_intent(profile_id, True)
        # A manual start is the user deciding to try again; the previous
        # run's failures are not charged against it.
        clear_v10_autorestart_backoff(profile_id)

    t = threading.Thread(target=_v10_stream_output, args=(profile_id, proc), daemon=True)
    t.start()

    # alpha22: Discord notification (best-effort, never blocks startup).
    try:
        import discord_v10 as _dv10
        _dv10.maybe_notify(
            profile_id, "server_start",
            f"Server **{profile.get('name', profile_id)}** is starting (pid {proc.pid}).",
            title="Server starting",
        )
    except Exception:
        pass

    return {"success": True, "pid": proc.pid}


def stop_v10_server(profile_id: str, timeout: float = 30.0, force: bool = False) -> dict:
    """Stop a managed profile's server.

    Sends 'stop\\n' to stdin, waits for graceful exit, then terminate, then kill.
    Clears auto-restart intent so the server stays stopped.

    A server left from before the manager restarted cannot be asked to stop,
    so it is only ended when `force` says the caller accepts that.
    """
    with _v10_proc_lock:
        proc = _v10_processes.get(profile_id)
    detached = proc is None and get_v10_server_status(profile_id).get("detached")
    if detached and not force:
        # It keeps running, so --resume must still bring it back after a reboot.
        return {"success": False, "reason": _DETACHED_REASON}
    # Clear intent immediately so the auto-restart watcher does NOT fire
    _v10_set_intent(profile_id, False)
    if proc is None:
        if not detached:
            return {"success": False, "reason": "Server is not running"}
        try:
            running_servers.end(_RUNNING_FILE, profile_id)
        except OSError as e:
            return {"success": False, "reason": f"Could not stop process: {e}"}
        for _ in range(50):
            if running_servers.find(_RUNNING_FILE, profile_id) is None:
                _v10_forget_if_ended(profile_id)
                return {"success": True, "method": "kill"}
            time.sleep(0.1)
        return {"success": False, "reason": "The server did not end"}
    if proc.poll() is not None:
        with _v10_proc_lock:
            if _v10_processes.get(profile_id) is proc:
                del _v10_processes[profile_id]
        return {"success": True, "already_stopped": True}

    try:
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.write(b"stop\n")
            proc.stdin.flush()
            _v10_console_append(profile_id, "[v10] Sent stop command")
    except (BrokenPipeError, OSError) as e:
        _v10_console_append(profile_id, f"[v10] Could not send stop command: {e}")

    try:
        rc = proc.wait(timeout=timeout)
        with _v10_proc_lock:
            if _v10_processes.get(profile_id) is proc:
                del _v10_processes[profile_id]
        _v10_console_append(profile_id, f"[v10] Server exited with code {rc}")
        return {"success": True, "return_code": rc}
    except Exception:
        pass

    _v10_console_append(profile_id, f"[v10] Graceful stop timed out after {timeout}s; terminating")
    try:
        proc.terminate()
        rc = proc.wait(timeout=10.0)
        with _v10_proc_lock:
            if _v10_processes.get(profile_id) is proc:
                del _v10_processes[profile_id]
        return {"success": True, "return_code": rc, "method": "terminate"}
    except Exception:
        pass

    _v10_console_append(profile_id, "[v10] Terminate failed; killing")
    try:
        proc.kill()
        rc = proc.wait(timeout=5.0)
        with _v10_proc_lock:
            if _v10_processes.get(profile_id) is proc:
                del _v10_processes[profile_id]
        return {"success": True, "return_code": rc, "method": "kill"}
    except Exception as e:
        return {"success": False, "reason": f"Could not stop process: {e}"}



# ── Safe stop: warn the players, save, then stop ─────────────────────────────

_v10_safe_stops: dict = {}       # profile_id -> the process being stopped


def safe_stop_v10_server(profile_id: str, warning_minutes: int = 1) -> dict:
    """Warn players, wait, save and stop. Returns at once; runs in a thread.

    Tied to the process that was running when asked: if that one is stopped or
    restarted during the countdown, the new one is left alone.
    """
    with _v10_proc_lock:
        proc = _v10_processes.get(profile_id)
    if proc is None or proc.poll() is not None:
        if get_v10_server_status(profile_id).get("detached"):
            return {"success": False, "reason": _DETACHED_REASON}
        return {"success": False, "reason": "Server is not running"}
    try:
        minutes = max(0, min(60, int(warning_minutes)))
    except (TypeError, ValueError):
        minutes = 1
    with _v10_proc_lock:
        if profile_id in _v10_safe_stops:
            return {"success": False, "reason": "A safe stop is already in progress"}
        _v10_safe_stops[profile_id] = proc
    threading.Thread(target=_v10_safe_stop_worker, args=(profile_id, proc, minutes),
                     daemon=True, name=f"safe-stop-{profile_id}").start()
    return {"success": True, "warning_minutes": minutes}


def _v10_safe_stop_worker(profile_id, proc, minutes, minute=60.0):
    def still_it():
        with _v10_proc_lock:
            return _v10_processes.get(profile_id) is proc and proc.poll() is None
    try:
        for left in range(minutes, 0, -1):
            if left in (minutes, 10, 5, 1):
                send_v10_console_input(
                    profile_id, f"say Server stopping in {left} minute{'s' if left != 1 else ''}!")
            end = time.monotonic() + minute
            while time.monotonic() < end:
                if not still_it():
                    return
                time.sleep(min(0.5, minute))
        if still_it():
            send_v10_console_input(profile_id, "say Server stopping now.")
            # A big world can take a while to save, so allow more than a plain stop.
            stop_v10_server(profile_id, timeout=120.0)     # stopping saves, on both editions
    finally:
        with _v10_proc_lock:
            _v10_safe_stops.pop(profile_id, None)


def get_v10_safe_stop_status(profile_id: str) -> dict:
    with _v10_proc_lock:
        return {"in_progress": profile_id in _v10_safe_stops}

def is_v10_server_running(profile_id: str) -> bool:
    """Convenience predicate."""
    return get_v10_server_status(profile_id)["state"] == "running"


# ── World folder helpers (alpha22) ────────────────────────────────────────────
#
# Java profiles have world/, world_nether/, world_the_end/. Bedrock profiles
# have worlds/<name>/. Everything is rooted at <profile>/<server_relative>/.

_WORLD_DIRS_JAVA = ["world", "world_nether", "world_the_end"]


def _server_dir_for(profile_id: str) -> Optional[str]:
    profile = load_profile(profile_id)
    if profile is None:
        return None
    return os.path.join(profile_folder(profile_id), profile.get("server_relative", "server"))


def get_world_sizes_v10(profile_id: str) -> dict:
    """Return per-world disk sizes (MB) and total (GB) for a profile.

    Java: scans world, world_nether, world_the_end at the server root.
    Bedrock: scans every folder under worlds/.
    Returns {<world_name>: <MB>, ..., total_mb, total_gb}.
    """
    sd = _server_dir_for(profile_id)
    if not sd or not os.path.isdir(sd):
        return {"total_mb": 0, "total_gb": 0.0}

    profile = load_profile(profile_id)
    ptype = (profile or {}).get("type", "java-fabric")
    out = {}

    def _folder_size_mb(folder):
        total = 0
        for dp, _, fns in os.walk(folder, followlinks=False):
            for f in fns:
                full = os.path.join(dp, f)
                if os.path.islink(full):
                    continue
                try:
                    total += os.path.getsize(full)
                except OSError:
                    pass
        return round(total / 1e6, 1)

    if ptype == "bedrock":
        worlds_root = os.path.join(sd, "worlds")
        if os.path.isdir(worlds_root):
            try:
                for entry in os.listdir(worlds_root):
                    sub = os.path.join(worlds_root, entry)
                    if os.path.isdir(sub):
                        out[entry] = _folder_size_mb(sub)
            except OSError:
                pass
    else:
        for name in _WORLD_DIRS_JAVA:
            sub = os.path.join(sd, name)
            if os.path.isdir(sub):
                out[name] = _folder_size_mb(sub)

    total_mb = round(sum(out.values()), 1)
    out["total_mb"] = total_mb
    out["total_gb"] = round(total_mb / 1024.0, 2)
    return out


# ── Crash reports (alpha22) ───────────────────────────────────────────────────
#
# Vanilla writes them to <server>/crash-reports/.  Fabric does the same.

def list_crash_reports_v10(profile_id: str) -> list:
    """Return crash reports newest-first. Each entry: {filename, size, mtime}."""
    sd = _server_dir_for(profile_id)
    if not sd:
        return []
    crash_dir = os.path.join(sd, "crash-reports")
    if not os.path.isdir(crash_dir):
        return []
    out = []
    try:
        for entry in os.listdir(crash_dir):
            if not entry.lower().endswith(".txt"):
                continue
            full = os.path.join(crash_dir, entry)
            try:
                st = os.stat(full)
            except OSError:
                continue
            out.append({
                "filename":  entry,
                "size":      st.st_size,
                "mtime_iso": datetime.datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                "mtime_ts":  st.st_mtime,
            })
    except OSError:
        return []
    out.sort(key=lambda x: x["mtime_ts"], reverse=True)
    for x in out:
        del x["mtime_ts"]
    return out


def read_crash_report_v10(profile_id: str, filename: str) -> Optional[str]:
    """Return contents of a crash report. Path-traversal safe."""
    sd = _server_dir_for(profile_id)
    if not sd:
        return None
    crash_dir = os.path.join(sd, "crash-reports")
    # Strip any path component and ensure resolved path stays under crash_dir
    safe_name = os.path.basename(filename or "")
    if not safe_name or not safe_name.lower().endswith(".txt"):
        return None
    full = os.path.join(crash_dir, safe_name)
    try:
        if os.path.commonpath([os.path.abspath(full),
                               os.path.abspath(crash_dir)]) != os.path.abspath(crash_dir):
            return None
    except ValueError:
        return None
    if not os.path.isfile(full):
        return None
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


# ── Pre-Gen / Chunky (alpha22) ────────────────────────────────────────────────
#
# Chunky is a Fabric mod that pre-generates chunks. We drive it by piping
# commands to the running server. Status comes from scanning recent console
# output (last 60 lines) for chunky progress lines.

def start_chunky_v10(profile_id: str, radius: int = 1000,
                     world: str = "world", center_x: int = 0,
                     center_z: int = 0) -> dict:
    """Issue chunky world/center/radius/start commands to the server.
    Requires the server to be running with the Chunky mod installed."""
    if not is_v10_server_running(profile_id):
        return {"success": False, "reason": "Server is not running"}
    cmds = [
        f"chunky world {world}",
        f"chunky center {center_x} {center_z}",
        f"chunky radius {radius}",
        "chunky start",
    ]
    for c in cmds:
        r = send_v10_console_input(profile_id, c)
        if not r.get("success"):
            return {"success": False, "reason": r.get("reason", "send failed")}
    return {"success": True}


def stop_chunky_v10(profile_id: str) -> dict:
    if not is_v10_server_running(profile_id):
        return {"success": False, "reason": "Server is not running"}
    return send_v10_console_input(profile_id, "chunky cancel")


def pause_chunky_v10(profile_id: str) -> dict:
    if not is_v10_server_running(profile_id):
        return {"success": False, "reason": "Server is not running"}
    return send_v10_console_input(profile_id, "chunky pause")


# ── OS open-folder / open-file helpers (alpha24) ──────────────────────────────

def _os_open(path: str) -> dict:
    """Open a folder or file in the platform's native file/text handler.
    Used by 'Open Server Folder' / 'Open server.properties' buttons.
    """
    import subprocess, sys
    if not os.path.exists(path):
        return {"success": False, "reason": f"Path not found: {path}"}
    try:
        if sys.platform == "win32":
            os.startfile(path)  # type: ignore
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
        return {"success": True, "path": path}
    except Exception as e:
        return {"success": False, "reason": str(e), "path": path}


def open_server_folder_v10(profile_id: str) -> dict:
    """Open the active managed profile's server folder."""
    sd = _server_dir_for(profile_id)
    if not sd:
        return {"success": False, "reason": "Profile not found or no server folder"}
    return _os_open(sd)


def open_server_properties_v10(profile_id: str) -> dict:
    """Open the active managed profile's server.properties file directly.
    For Bedrock, opens the same-named file (which has different fields)."""
    sd = _server_dir_for(profile_id)
    if not sd:
        return {"success": False, "reason": "Profile not found or no server folder"}
    path = os.path.join(sd, "server.properties")
    if not os.path.exists(path):
        return {"success": False, "reason": f"server.properties not found at {path}"}
    return _os_open(path)


def open_profile_folder_v10(profile_id: str) -> dict:
    """Open the profile's root folder (the parent of server/, backups/, etc.)."""
    profile = load_profile(profile_id)
    if profile is None:
        return {"success": False, "reason": "Profile not found"}
    folder = profile_folder(profile_id)
    return _os_open(folder)


def get_chunky_status_v10(profile_id: str) -> dict:
    """Scan recent console lines for chunky progress info."""
    try:
        entries = get_v10_console_entries(profile_id, max_lines=60) or []
    except Exception:
        entries = []
    running = False
    progress_line = ""
    for e in reversed(entries):
        line = (e.get("line") if isinstance(e, dict) else str(e)) or ""
        low = line.lower()
        if "chunky" not in low:
            continue
        # Common progress format: "Task running for world ... 12.34% (...)"
        if "%" in line and not progress_line:
            progress_line = line.strip()
            running = True
        if "cancelled" in low or "complete" in low or "finished" in low:
            running = False
            if not progress_line:
                progress_line = line.strip()
            break
        if "starting" in low or "started" in low:
            running = True
    return {
        "running":       running,
        "last_line":     progress_line,
    }


# ── Active profile (Zone 1, v10-specific file) ────────────────────────────────

def get_active_profile_id() -> Optional[str]:
    """Return the currently-active profile's id, or None if not set or
    if the referenced profile no longer exists."""
    raw = _read_json(ACTIVE_PROFILE_FILE, default=None)
    if not isinstance(raw, dict):
        return None
    pid = raw.get("id")
    if not isinstance(pid, str) or not pid:
        return None
    # Verify the profile still exists. If it doesn't, behave as "no active".
    if pid not in set(list_profile_ids()):
        return None
    return pid


def set_active_profile_id(profile_id: str) -> None:
    """Set the active profile by id.

    Raises ProfileError if the id doesn't refer to an existing profile.
    """
    if profile_id not in set(list_profile_ids()):
        raise ProfileError(f"No profile with id={profile_id!r}")
    _atomic_write_json(ACTIVE_PROFILE_FILE, {"id": profile_id})


def get_active_profile() -> Optional[dict]:
    """Convenience: load the active profile dict, or None if no active."""
    pid = get_active_profile_id()
    if pid is None:
        return None
    return load_profile(pid)


# ── Profile tab order (alpha24) ───────────────────────────────────────────────

def get_tab_order() -> list:
    """Return the user's preferred profile id order. Profiles in the
    workspace but not in the list go at the end. Unknown ids are filtered
    out. Always returns a non-None list — empty if no preference saved."""
    saved = _read_json(TAB_ORDER_FILE, default=None)
    if not isinstance(saved, dict):
        return []
    order = saved.get("order")
    if not isinstance(order, list):
        return []
    valid_ids = set(list_profile_ids())
    return [pid for pid in order if pid in valid_ids and isinstance(pid, str)]


def set_tab_order(order: list) -> None:
    """Persist the user's preferred profile id order."""
    if not isinstance(order, list):
        raise ValueError("order must be a list")
    valid_ids = set(list_profile_ids())
    cleaned = [str(pid) for pid in order if pid in valid_ids]
    _atomic_write_json(TAB_ORDER_FILE, {"order": cleaned})


def list_profiles_ordered() -> list:
    """Like list_profiles(), but sorted by the user's saved tab order.
    Profiles not in the saved order land at the end in alphabetical order."""
    all_profiles = list_profiles()
    by_id = {p["id"]: p for p in all_profiles}
    order = get_tab_order()
    seen = set()
    out = []
    for pid in order:
        if pid in by_id and pid not in seen:
            out.append(by_id[pid])
            seen.add(pid)
    # Append anything not in the saved order
    leftovers = sorted([p for p in all_profiles if p["id"] not in seen],
                       key=lambda p: p.get("name", ""))
    out.extend(leftovers)
    return out


# ── Module export marker ──────────────────────────────────────────────────────

# Exposed surface — anything not listed here is implementation detail.
__all__ = [
    # paths
    "APP_CONFIG_DIR", "APP_SETTINGS_FILE", "ACTIVE_PROFILE_FILE",
    # errors
    "WorkspaceError", "ProfileError",
    # app settings
    "load_app_settings", "save_app_settings", "is_workspace_configured",
    # workspace
    "validate_workspace_path", "set_workspace", "get_workspace", "get_profiles_dir",
    # id / slug
    "slugify", "generate_profile_id",
    # profile schema
    "make_profile_dict", "validate_profile_dict",
    # profile lifecycle
    "profile_folder", "profile_json_path",
    "list_profile_ids", "list_profiles", "list_profile_issues",
    "load_profile", "save_profile",
    "create_profile_folder", "delete_profile_folder",
    "rename_profile",
    # utility
    "get_folder_size_bytes", "get_backup_count",
    # copy (async)
    "copy_profile_async", "get_copy_progress",
    # geyser install
    "install_geyser_into", "install_geyser_async", "get_geyser_progress",
    "install_fabric_api_into",
    # server lifecycle (Phase 7a)
    "start_v10_server", "stop_v10_server",
    "get_v10_server_status", "get_v10_console_lines", "get_v10_console_entries",
    "get_v10_console_total_count",
    # player tracking (Phase 7c)
    "get_v10_online_players", "get_v10_player_history_summary", "get_v10_known_players",
    "is_v10_server_running", "safe_stop_v10_server", "get_v10_safe_stop_status",
    "send_v10_console_input",
    # backups (Phase 7b)
    "list_v10_backups", "create_v10_backup_async", "get_v10_backup_progress",
    "restore_v10_backup", "delete_v10_backup",
    "get_v10_server_properties", "set_v10_server_properties",
    # header focus (Phase 8 — option A)
    "get_header_focus", "set_header_focus", "clear_header_focus", "HEADER_FOCUS_FILE",
    # active profile
    "get_active_profile_id", "set_active_profile_id", "get_active_profile",
]
