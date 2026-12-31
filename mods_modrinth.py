"""
Kellex Server Manager v10 — Modrinth integration (alpha21)

Ported from v9.5.0/core.py to the v10 per-profile architecture. All
functions take a profile dict (or resolve the active one) and read/write
into <profile_folder>/<server_relative>/mods/ rather than v9's single
global mods folder.

Public functions:
  scan_mods(profile=None, progress_callback=None) -> dict
  load_scan_cache(profile)                        -> dict | None
  invalidate_scan_cache(profile)                  -> None
  toggle_mod(profile, jar_filename)               -> dict
  remove_mod(profile, jar_filename)               -> bool
  update_mod(profile, slug, dl_url, dl_filename, old_jar) -> bool
  update_all_mods(profile, mods_list)             -> dict
  cleanup_delete_markers(profile)                 -> None
  search_mods(profile, query, ...)                -> list
  get_mod_dependencies(profile, slug)             -> list
  install_mod(profile, slug, include_deps=True)   -> dict
  modrinth_get(path, params=None)                 -> any | None
"""

import os
import re
import json
import time
import hashlib
import datetime
import zipfile
import urllib.parse
import urllib.request

import server_types
import core_v10  # the v10 module — get_active_profile, profile_folder, etc.

MODRINTH_API = "https://api.modrinth.com/v2"

# Modrinth allows 300 req/min; spacing ~100ms keeps us well under.
_last_request_ts = 0.0
_REQUEST_GAP_SEC = 0.10


def _now_str():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def sha512_hash(filepath):
    h = hashlib.sha512()
    with open(filepath, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def modrinth_get(path, params=None):
    """Single Modrinth API GET with throttle + soft failure."""
    global _last_request_ts
    elapsed = time.time() - _last_request_ts
    if elapsed < _REQUEST_GAP_SEC:
        time.sleep(_REQUEST_GAP_SEC - elapsed)

    url = f"{MODRINTH_API}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "KellexServerManager/v10 (github.com/kellex)"
        })
        with urllib.request.urlopen(req, timeout=15) as r:
            _last_request_ts = time.time()
            return json.loads(r.read())
    except Exception:
        _last_request_ts = time.time()
        return None


# ── INTERNAL CONSOLE LOGGING ──────────────────────────────────────────────────

def _console(profile, msg, level="info"):
    """Best-effort: append a line to the profile's console buffer so users
    can see what the manager is doing during updates. Falls back to print()
    on environments where that fails."""
    pid = profile.get("id") if isinstance(profile, dict) else profile
    prefix = {
        "info":    "[mods]    ",
        "warn":    "[mods/!]  ",
        "error":   "[mods/x]  ",
        "success": "[mods/ok] ",
    }.get(level, "[mods]    ")
    try:
        core_v10._v10_console_append(pid, prefix + msg)
    except Exception:
        print(prefix + msg)


# ── PROFILE-AWARE PATH HELPERS ────────────────────────────────────────────────

def _server_dir(profile):
    return os.path.join(
        core_v10.profile_folder(profile["id"]),
        profile.get("server_relative", "server"),
    )


def _profile_mods_dir(profile):
    return os.path.join(_server_dir(profile), server_types.mods_folder(profile))


def _profile_scan_cache_file(profile):
    return os.path.join(core_v10.profile_folder(profile["id"]),
                        "last_scan_cache.json")


# ── VERSION DETECTION (FROM LOG OR PROFILE) ───────────────────────────────────

_LOG_PATTERNS = [
    # Fabric: "Loading Minecraft 1.21.1 with Fabric Loader 0.16.9"
    (re.compile(r"Loading Minecraft ([\d.]+) with Fabric Loader ([\d.]+)"), "fabric"),
    # NeoForge: "Minecraft 1.21.1, NeoForge 21.1.66"
    (re.compile(r"Minecraft ([\d.]+),\s*NeoForge ([\d.]+)"), "neoforge"),
    # Quilt: "Loading Minecraft 1.21.1 with Quilt Loader 0.26.0"
    (re.compile(r"Loading Minecraft ([\d.]+) with Quilt Loader ([\d.]+)"), "quilt"),
]


def _detect_versions_from_log(profile):
    """Scan the profile's server/logs/latest.log for MC version + loader."""
    log_path = os.path.join(_server_dir(profile), "logs", "latest.log")
    out = {"mc_version": None, "loader_version": None, "loader": None}
    if not os.path.exists(log_path):
        return out
    try:
        with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
            for i, line in enumerate(f):
                if i > 200:  # Version banner is at the top
                    break
                for pattern, loader_name in _LOG_PATTERNS:
                    m = pattern.search(line)
                    if m:
                        out["mc_version"]     = m.group(1)
                        out["loader_version"] = m.group(2)
                        out["loader"]         = loader_name
                        return out
    except Exception:
        pass
    return out


def _profile_mc_loader(profile):
    """Resolve (mc_version, loader) for the profile.

    Prefer values detected from the latest.log banner; fall back to fields
    on the profile's runtime block. This lets scans work on a freshly
    created profile that hasn't been started yet, while picking up the
    most accurate version once the server has run.
    """
    runtime = profile.get("runtime", {}) or {}
    detected = _detect_versions_from_log(profile)

    # MC version: detected → profile runtime → 1.21.1 fallback
    mc = (detected.get("mc_version")
          or runtime.get("mc_version")
          or "1.21.1")

    # Loader: detected → profile runtime → infer from profile type
    loader = detected.get("loader") or runtime.get("loader")
    if not loader:
        loader = server_types.loader_of(profile) or "bedrock"
    return mc, loader.lower()


# ── SCAN CACHE ────────────────────────────────────────────────────────────────

def save_scan_cache(profile, results):
    path = _profile_scan_cache_file(profile)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(results, f, indent=2)
    except Exception as e:
        _console(profile, f"Could not save scan cache: {e}", "warn")


def load_scan_cache(profile):
    path = _profile_scan_cache_file(profile)
    if not os.path.exists(path):
        return None
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None


def invalidate_scan_cache(profile):
    path = _profile_scan_cache_file(profile)
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


# ── MOD SCAN ──────────────────────────────────────────────────────────────────

def _loads(loader, version):
    """Can a server of this type load this Modrinth version?"""
    return any(x in version.get("loaders", []) for x in server_types.modrinth_loaders(loader))


def _classify_side(client_side, server_side):
    """Map Modrinth's two-axis side info to a single UI label."""
    if client_side == "required" and server_side in ("required", "optional"):
        return "both"
    if client_side in ("required", "optional") and server_side == "unsupported":
        return "client"
    if client_side == "unsupported" and server_side in ("required", "optional"):
        return "server"
    if client_side == "optional" and server_side == "optional":
        return "client/optional"
    return "both"


def _server_only(jar, slug):
    """Can players do without this mod for certain? Only the mod itself says so.
    Modrinth calls some mods "not for players" that players cannot join without."""
    if slug in ("geyser", "floodgate"):
        return True
    try:
        with zipfile.ZipFile(jar) as z:
            return json.loads(z.read("fabric.mod.json"), strict=False).get("environment") == "server"
    except (OSError, KeyError, ValueError, AttributeError, zipfile.BadZipFile):
        return False


def _guess_server_only(mods_dir, entries):
    """Mark the mods Modrinth says players can do without, unless another mod
    players get depends on them. A guess: Modrinth is sometimes wrong, so the
    Modpack Builder shows these to be checked."""
    import client_pack
    try:
        mods = client_pack.scan(mods_dir, skip_bad=True)
    except OSError:
        return
    sides = {e["jar"]: e["client_side"] for e in entries}
    skip = client_pack.server_only(
        mods, {m["sha1"]: {"project_id": m["file"]} for m in mods.values()},
        [{"id": jar, "client_side": side} for jar, side in sides.items()])
    jars = {mods[k]["file"] for k in skip}
    for e in entries:
        e["server_only_guess"] = e["jar"] in jars and not e["server_only"]


def scan_mods(profile=None, progress_callback=None):
    """Scan the active profile's mods folder against Modrinth.
    Returns a results dict shaped for the existing frontend renderer.
    """
    if profile is None:
        profile = core_v10.get_active_profile()
    if not profile:
        return {"error": "No active profile"}

    mods_dir = _profile_mods_dir(profile)
    if not os.path.exists(mods_dir):
        return {"error": f"Mods folder not found: {mods_dir}"}

    mc_version, loader = _profile_mc_loader(profile)

    all_files = sorted([
        f for f in os.listdir(mods_dir)
        if f.endswith(".jar") or f.endswith(".jar.disabled")
    ])

    results = {
        "compatible":      [],
        "has_update":      [],
        "wrong_version":   [],
        "not_on_modrinth": [],
        "disabled":        [],
        "errors":          [],
        "total":           len(all_files),
        "mc_version":      mc_version,
        "loader":          loader,
        # The legacy UI also looked at fabric_version; keep it as an alias
        # so the old subtitle doesn't show "?" while we transition.
        "fabric_version":  mc_version if loader == "fabric" else "",
        "profile_id":      profile["id"],
        "generated_at":    _now_str(),
    }

    for i, jar in enumerate(all_files):
        if progress_callback:
            try:
                progress_callback(i + 1, len(all_files), jar)
            except Exception:
                pass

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

        proj = modrinth_get(f"/project/{project_id}") or {}
        name = proj.get("title", "Unknown")
        slug = proj.get("slug", project_id)

        latest_data = modrinth_get(f"/project/{project_id}/version", {
            "game_versions": json.dumps([mc_version]),
            "loaders":       json.dumps(server_types.modrinth_loaders(loader)),
        })

        latest_ver = dl_url = dl_filename = None
        has_target = False

        if latest_data:
            for v in latest_data:
                if (mc_version in v.get("game_versions", []) and
                        _loads(loader, v)):
                    latest_ver = v.get("version_number")
                    files = [f for f in v.get("files", []) if f.get("primary", False)] \
                            or v.get("files", [])
                    if files:
                        dl_filename = files[0].get("filename")
                        dl_url      = files[0].get("url")
                    has_target = True
                    break

        client_side = proj.get("client_side", "unknown")
        server_side = proj.get("server_side", "unknown")
        side        = _classify_side(client_side, server_side)

        try:
            mtime = os.path.getmtime(filepath)
            file_date = datetime.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d")
        except Exception:
            file_date = "—"

        entry = {
            "jar":           jar,
            "name":          name,
            "slug":          slug,
            "installed_ver": installed_ver,
            "latest_ver":    latest_ver,
            "dl_url":        dl_url,
            "dl_filename":   dl_filename,
            "modrinth_url":  f"https://modrinth.com/mod/{slug}",
            "client_side":   client_side,
            "server_side":   server_side,
            "side":          side,
            "server_only":   _server_only(filepath, slug),
            "file_date":     file_date,
            "disabled":      False,
        }

        is_correct_mc     = mc_version in game_versions
        is_correct_loader = _loads(loader, data)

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

    if loader in ("fabric", "quilt"):       # the other types do not say in a readable way what needs what
        _guess_server_only(mods_dir, results["compatible"] + results["has_update"] + results["wrong_version"])
    save_scan_cache(profile, results)
    return results


# ── ENABLE / DISABLE / REMOVE ─────────────────────────────────────────────────

def toggle_mod(profile, jar_filename):
    """Enable/disable a mod by renaming .jar <-> .jar.disabled."""
    mods_dir = _profile_mods_dir(profile)
    jar_filename = os.path.basename(jar_filename or "")
    if not jar_filename:
        return {"success": False, "reason": "Empty filename"}

    if jar_filename.endswith(".jar.disabled"):
        base = jar_filename[:-len(".disabled")]
    else:
        base = jar_filename
        if not base.endswith(".jar"):
            base = base + ".jar"

    jar_path      = os.path.join(mods_dir, base)
    disabled_path = jar_path + ".disabled"

    # Case-insensitive fallback for Windows
    if not os.path.exists(jar_path) and not os.path.exists(disabled_path):
        listing = {f.lower(): f for f in os.listdir(mods_dir)} if os.path.isdir(mods_dir) else {}
        actual_base     = listing.get(base.lower())
        actual_disabled = listing.get((base + ".disabled").lower())
        if actual_base:
            jar_path = os.path.join(mods_dir, actual_base)
        if actual_disabled:
            disabled_path = os.path.join(mods_dir, actual_disabled)

    try:
        if os.path.exists(jar_path):
            os.rename(jar_path, disabled_path)
            invalidate_scan_cache(profile)
            return {"success": True, "action": "disabled",
                    "new_jar": os.path.basename(disabled_path)}
        if os.path.exists(disabled_path):
            os.rename(disabled_path, jar_path)
            invalidate_scan_cache(profile)
            return {"success": True, "action": "enabled",
                    "new_jar": os.path.basename(jar_path)}
        return {"success": False, "reason": f"Not found: {jar_filename}"}
    except Exception as e:
        return {"success": False, "reason": str(e)}


def remove_mod(profile, jar_filename):
    mods_dir = _profile_mods_dir(profile)
    jar_filename = os.path.basename(jar_filename or "")
    if not jar_filename:
        return False
    candidates = [jar_filename]
    if jar_filename.endswith(".jar"):
        candidates.append(jar_filename + ".disabled")
    for c in candidates:
        path = os.path.join(mods_dir, c)
        if os.path.exists(path):
            try:
                os.remove(path)
                invalidate_scan_cache(profile)
                return True
            except Exception as e:
                _console(profile, f"Remove failed for {c}: {e}", "error")
                return False
    return False


# ── UPDATE ────────────────────────────────────────────────────────────────────

def update_mod(profile, slug, dl_url, dl_filename, old_jar):
    """Download new version. If old jar is locked (server running), rename it
    to .jar.delete for cleanup on next start."""
    mods_dir = _profile_mods_dir(profile)
    os.makedirs(mods_dir, exist_ok=True)
    dest     = os.path.join(mods_dir, dl_filename)
    old_path = os.path.join(mods_dir, old_jar)
    try:
        _console(profile, f"Updating {slug} → {dl_filename}...", "info")
        urllib.request.urlretrieve(dl_url, dest)
        if os.path.exists(old_path) and old_jar != dl_filename:
            try:
                os.remove(old_path)
                _console(profile, f"Removed old {old_jar}", "info")
            except OSError:
                delete_marker = old_path + ".delete"
                try:
                    os.rename(old_path, delete_marker)
                    _console(profile,
                             f"Old {old_jar} is locked — marked for cleanup on restart",
                             "warn")
                except OSError:
                    _console(profile,
                             f"Old {old_jar} locked. New version downloaded; "
                             f"remove old file after restarting server.", "warn")
        _console(profile, f"Updated {slug} successfully.", "success")
        invalidate_scan_cache(profile)
        # alpha22: Discord notification (off by default; controlled per profile)
        try:
            import discord_v10 as _dv10
            _dv10.maybe_notify(
                profile["id"], "mod_update_applied",
                f"Mod **{slug}** updated to `{dl_filename}`.",
                title="Mod updated",
            )
        except Exception:
            pass
        return True
    except Exception as e:
        _console(profile, f"Update failed for {slug}: {e}", "error")
        if os.path.exists(dest) and dest != old_path:
            try:
                os.remove(dest)
            except Exception:
                pass
        return False


def update_all_mods(profile, mods_list):
    """Batch update. Each entry: {slug, dl_url, dl_filename, old_jar}."""
    results = {"success": [], "failed": []}
    for m in mods_list:
        ok = update_mod(profile, m["slug"], m["dl_url"], m["dl_filename"], m["old_jar"])
        (results["success"] if ok else results["failed"]).append(m["slug"])
    return results


def cleanup_delete_markers(profile):
    """Called on server start — removes any .jar.delete files left from updates."""
    mods_dir = _profile_mods_dir(profile)
    if not os.path.exists(mods_dir):
        return
    cleaned = []
    for fn in os.listdir(mods_dir):
        if fn.endswith(".jar.delete"):
            path = os.path.join(mods_dir, fn)
            try:
                os.remove(path)
                cleaned.append(fn)
                _console(profile, f"Cleaned up: {fn}", "info")
            except Exception as e:
                _console(profile, f"Could not clean {fn}: {e}", "warn")
    if cleaned:
        _console(profile,
                 f"Cleaned up {len(cleaned)} pending update file(s).", "success")


# ── SEARCH / FIND MODS ────────────────────────────────────────────────────────

def search_mods(profile, query, limit=30, categories=None, sort="relevance",
                loader=None, version=None, env=None, offset=0):
    """Modrinth project search. loader/version/env override profile defaults."""
    p_mc, p_loader = _profile_mc_loader(profile)
    use_loader  = (loader  or p_loader).lower()
    use_version = version or p_mc

    facets = [
        [f"versions:{use_version}"],
        ["project_type:mod", "project_type:plugin"],
        [f"categories:{x}" for x in server_types.modrinth_loaders(use_loader)],
    ]
    if categories:
        for cat in categories:
            facets.append([f"categories:{cat}"])

    if env == "client":
        facets.append(["client_side:required", "client_side:optional"])
    elif env == "server":
        facets.append(["server_side:required", "server_side:optional"])
    elif env == "both":
        facets.append(["client_side:required", "client_side:optional"])
        facets.append(["server_side:required", "server_side:optional"])

    params = {
        "query":  query or "",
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
        "client_side": h.get("client_side", "unknown"),
        "server_side": h.get("server_side", "unknown"),
    } for h in data.get("hits", [])]


def get_mod_dependencies(profile, slug):
    mc, loader = _profile_mc_loader(profile)
    data = modrinth_get(f"/project/{slug}/version", {
        "game_versions": json.dumps([mc]),
        "loaders":       json.dumps(server_types.modrinth_loaders(loader)),
    })
    if not data:
        return []
    deps = []
    for v in data:
        if mc in v.get("game_versions", []) and _loads(loader, v):
            for dep in v.get("dependencies", []):
                if dep.get("dependency_type") == "required":
                    dep_id = dep.get("project_id")
                    if dep_id:
                        proj = modrinth_get(f"/project/{dep_id}")
                        if proj:
                            deps.append({
                                "slug": proj.get("slug"),
                                "name": proj.get("title"),
                                "url":  f"https://modrinth.com/mod/{proj.get('slug')}",
                            })
            break
    return deps


def install_mod(profile, slug, include_deps=True):
    """Download a mod (and required deps) into the profile's mods folder."""
    mc, loader = _profile_mc_loader(profile)
    mods_dir   = _profile_mods_dir(profile)
    os.makedirs(mods_dir, exist_ok=True)

    installed = []
    failed    = []
    visited   = set()

    def _install(s):
        if s in visited:
            return
        visited.add(s)

        data = modrinth_get(f"/project/{s}/version", {
            "game_versions": json.dumps([mc]),
            "loaders":       json.dumps(server_types.modrinth_loaders(loader)),
        })
        if not data:
            failed.append({"slug": s, "reason": f"Not found for {mc}/{loader}"})
            return

        for v in data:
            if mc in v.get("game_versions", []) and _loads(loader, v):
                files = [f for f in v.get("files", []) if f.get("primary", False)] \
                        or v.get("files", [])
                if not files:
                    failed.append({"slug": s, "reason": "No files"})
                    return
                filename = files[0]["filename"]
                dest     = os.path.join(mods_dir, filename)
                if os.path.exists(dest):
                    installed.append({"slug": s, "filename": filename,
                                      "status": "already_installed"})
                else:
                    try:
                        urllib.request.urlretrieve(files[0]["url"], dest)
                        installed.append({"slug": s, "filename": filename,
                                          "status": "downloaded"})
                    except Exception as e:
                        failed.append({"slug": s, "reason": str(e)})
                        return

                if include_deps:
                    for dep in v.get("dependencies", []):
                        if dep.get("dependency_type") == "required":
                            dep_id = dep.get("project_id")
                            if dep_id:
                                proj = modrinth_get(f"/project/{dep_id}")
                                if proj and proj.get("slug"):
                                    _install(proj["slug"])
                return
        failed.append({"slug": s, "reason": f"No {mc}/{loader} version"})

    _install(slug)
    # Many mods need Fabric API without listing it, and the server then refuses to start.
    if (include_deps and installed and loader in ("fabric", "quilt")
            and not any("fabric-api-" in f.lower() for f in os.listdir(mods_dir))):
        _install("fabric-api")
    invalidate_scan_cache(profile)
    return {"installed": installed, "failed": failed}
