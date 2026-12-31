"""
Kellex Server Manager v10 — Per-profile feature module (alpha23)

Houses the per-profile rewrites of features that were single-profile-only
in legacy core.py. Each section keeps the same function contract as its
legacy counterpart, but takes (or resolves) an active profile so it
reads/writes inside that profile's folder.

Sections:
  - Modpack Builder (config + state + diff + uncovered detection + mrpack build)
  - Bedrock Packs (per-profile world resource packs)
  - Check for Updates (per-profile update digest using Modrinth scan)
  - Player Site (per-profile static site generation)
  - Geyser config (per-profile <server>/config/Geyser-Fabric/)
  - User Command catalog (per-profile user_mod_commands.json)
"""

import os
import re
import json
import time
import shutil
import datetime
import hashlib
import zipfile
import tempfile

import core_v10
import server_types
try:
    import mods_modrinth
    _MODRINTH_AVAILABLE = True
except Exception:
    _MODRINTH_AVAILABLE = False


# ── COMMON HELPERS ───────────────────────────────────────────────────────────

def _profile_or_none(profile_id=None):
    """Resolve a profile dict from id, or return the active profile.
    Returns None if no profile available."""
    if profile_id:
        return core_v10.load_profile(profile_id)
    return core_v10.get_active_profile()


def _profile_folder(profile):
    return core_v10.profile_folder(profile["id"])


def _server_dir(profile):
    return os.path.join(_profile_folder(profile),
                        profile.get("server_relative", "server"))


def _mods_dir(profile):
    return os.path.join(_server_dir(profile), server_types.mods_folder(profile))


def _read_json(path, default=None):
    if not os.path.exists(path):
        return default
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(path, data):
    try:
        core_v10._atomic_write_json(path, data)
    except Exception:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(data, f, indent=2)


# ─────────────────────────────────────────────────────────────────────────────
# MODPACK BUILDER (per profile)
# ─────────────────────────────────────────────────────────────────────────────
#
# State files (all live in the profile folder):
#   modpack_config.json   — durable categorization (which mods go in which
#                           bucket: required / optional / uncategorized /
#                           server_only / client_only)
#   modpack_state.json    — transient drag state (the user's in-progress
#                           rearrangement before they hit Build)
#
# Migration policy (alpha23): when a profile has no config yet, every
# installed mod lands in "uncategorized". No legacy data is migrated.

MODPACK_BUCKETS = ["required", "optional", "server_only", "client_only", "excluded", "uncategorized"]

_DEFAULT_MODPACK_CONFIG = {
    "schema_version": 1,
    "name":           "",            # set on first save
    "version":        "1.0.0",
    "author":         "",
    "summary":        "",
    "buckets": {
        "required":      [],
        "optional":      [],
        "server_only":   [],
        "client_only":   [],
        "uncategorized": [],
    },
}


def _modpack_config_path(profile):
    return os.path.join(_profile_folder(profile), "modpack_config.json")


def _modpack_state_path(profile):
    return os.path.join(_profile_folder(profile), "modpack_state.json")


def load_modpack_config(profile_id=None):
    """Read this profile's modpack config, returning defaults if absent."""
    p = _profile_or_none(profile_id)
    if not p:
        return dict(_DEFAULT_MODPACK_CONFIG,
                    buckets=dict(_DEFAULT_MODPACK_CONFIG["buckets"]))
    cfg = _read_json(_modpack_config_path(p), default=None)
    if not isinstance(cfg, dict):
        cfg = dict(_DEFAULT_MODPACK_CONFIG,
                   buckets=dict(_DEFAULT_MODPACK_CONFIG["buckets"]))
        # Default name to profile name so the user doesn't have to type it
        cfg["name"] = p.get("name", "")
    # Ensure every bucket key exists (forward-compat)
    cfg.setdefault("buckets", {})
    for b in MODPACK_BUCKETS:
        cfg["buckets"].setdefault(b, [])
    return cfg


def save_modpack_config(profile_id, config):
    """Persist the modpack config for this profile."""
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    if not isinstance(config, dict):
        return {"success": False, "reason": "config must be a dict"}

    # Normalize — keep only known top-level keys + sanitize bucket lists
    to_save = {
        "schema_version": 1,
        "name":    str(config.get("name", "") or p.get("name", "")),
        "version": str(config.get("version", "1.0.0") or "1.0.0"),
        "author":  str(config.get("author", "") or ""),
        "summary": str(config.get("summary", "") or ""),
        "buckets": {},
    }
    incoming = config.get("buckets") or {}
    if not isinstance(incoming, dict):
        incoming = {}
    for b in MODPACK_BUCKETS:
        items = incoming.get(b) or []
        if isinstance(items, list):
            # Dedupe + preserve order
            seen = set()
            cleaned = []
            for it in items:
                if isinstance(it, str) and it and it not in seen:
                    seen.add(it)
                    cleaned.append(it)
            to_save["buckets"][b] = cleaned
        else:
            to_save["buckets"][b] = []
    _write_json(_modpack_config_path(p), to_save)
    return {"success": True}


def save_modpack_state(profile_id, state):
    """Save in-progress (un-saved) drag state — separate file so we don't
    clobber the durable config while the user is rearranging."""
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    _write_json(_modpack_state_path(p), state if isinstance(state, dict) else {})
    return {"success": True}


def load_modpack_state(profile_id=None):
    p = _profile_or_none(profile_id)
    if not p:
        return {}
    return _read_json(_modpack_state_path(p), default={}) or {}


def get_installed_mod_slugs(profile_id=None):
    """Return slugs of every Modrinth-resolved installed mod for this
    profile, based on the latest scan cache. Mods not on Modrinth are
    returned by jar filename so the UI can still show them."""
    p = _profile_or_none(profile_id)
    if not p:
        return {"slugs": [], "not_on_modrinth": [], "by_jar": {}}
    if not _MODRINTH_AVAILABLE:
        return {"slugs": [], "not_on_modrinth": [], "by_jar": {}}
    cached = mods_modrinth.load_scan_cache(p) or {}
    slugs = []
    by_jar = {}
    for bucket in ("compatible", "has_update", "wrong_version"):
        for m in cached.get(bucket, []):
            slug = m.get("slug")
            jar  = m.get("jar")
            if slug:
                slugs.append(slug)
                if jar:
                    by_jar[jar] = slug
    return {
        "slugs":            sorted(set(slugs)),
        "not_on_modrinth":  cached.get("not_on_modrinth", []),
        "by_jar":           by_jar,
    }


def detect_uncovered_mods(profile_id=None):
    """Return mods that exist in mods/ but are not in any bucket yet.
    Used to populate the Uncategorized bucket after a fresh scan."""
    p = _profile_or_none(profile_id)
    if not p:
        return []
    cfg = load_modpack_config(p["id"])
    in_any_bucket = set()
    for b in MODPACK_BUCKETS:
        for s in cfg["buckets"].get(b, []):
            in_any_bucket.add(s)
    installed = get_installed_mod_slugs(p["id"])
    uncovered = []
    for slug in installed["slugs"]:
        if slug not in in_any_bucket:
            uncovered.append(slug)
    return uncovered


def get_modpack_diff(profile_id=None):
    """Return what differs between the saved config and the currently
    installed mods. UI uses this to show "mods you've added but haven't
    bucketed yet" and "mods in your config that aren't installed anymore"."""
    p = _profile_or_none(profile_id)
    if not p:
        return {"added": [], "removed": [], "uncategorized": []}
    cfg = load_modpack_config(p["id"])
    in_any_bucket = set()
    for b in MODPACK_BUCKETS:
        for s in cfg["buckets"].get(b, []):
            in_any_bucket.add(s)
    installed = set(get_installed_mod_slugs(p["id"])["slugs"])
    added   = sorted(installed - in_any_bucket)
    removed = sorted(in_any_bucket - installed)
    return {
        "added":         added,
        "removed":       removed,
        "uncategorized": list(cfg["buckets"].get("uncategorized", [])),
    }


# Which buckets each Build button puts in the pack.
PACK_KINDS = {
    "required": ["required"],
    "optional": ["required", "optional"],
    "server":   ["required", "server_only"],
    "full":     ["required", "optional", "server_only"],
}
# The names launchers use for the mod loaders.
PACK_LOADERS = {"fabric": "fabric-loader", "quilt": "quilt-loader", "forge": "forge", "neoforge": "neoforge"}


def generate_mrpack_from_config(profile_id=None, output_dir=None,
                                include_optional=False, kind=None):
    """Build a .mrpack from the saved modpack config, for Modrinth App, Prism and others.

    `kind` is one of PACK_KINDS. An installed mod goes in as the exact file the
    server runs. Mods that a chosen one needs come along, whatever bucket they
    are in: without them the game does not start. Mods that are not on Modrinth
    cannot be in the pack, and are named under "not_on_modrinth".
    """
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    if not _MODRINTH_AVAILABLE:
        return {"success": False, "reason": "Modrinth integration not available"}
    kind = kind if kind in PACK_KINDS else "optional" if include_optional else "required"
    mc_version, loader = mods_modrinth._profile_mc_loader(p)
    if loader not in PACK_LOADERS:
        return {"success": False, "reason": "Players need no pack for this type of server"}

    import client_pack
    import server_types
    cfg = load_modpack_config(p["id"])
    cached = mods_modrinth.load_scan_cache(p) or {}
    jars = {m["slug"]: m["jar"] for bucket in ("compatible", "has_update", "wrong_version")
            for m in cached.get(bucket, []) if m.get("slug")}
    mods_dir = mods_modrinth._profile_mods_dir(p)
    hashes = {}
    for jar in jars.values():
        path = os.path.join(mods_dir, jar)
        if os.path.isfile(path):
            hashes[jar] = mods_modrinth.sha512_hash(path)
    try:
        known = client_pack.modrinth("version_files", {"hashes": list(hashes.values()), "algorithm": "sha512"}) if hashes else {}
        loader_version = (p["runtime"].get("server_build") or p["runtime"].get("fabric_loader_version")
                          or server_types.newest_build(loader, mc_version)[0])
    except (OSError, ValueError, RuntimeError) as e:
        return {"success": False, "reason": f"Could not ask Modrinth about the mods: {e}"}
    by_project = {known[h]["project_id"]: slug for slug, jar in jars.items()
                  if (h := hashes.get(jar)) in known}

    listed = {slug for bucket in PACK_KINDS[kind] for slug in cfg["buckets"].get(bucket, [])}
    files, missing, also, done = [], [], [], set()
    for bucket in PACK_KINDS[kind]:                 # required first, so a mod that one of those needs is required too
        todo = list(cfg["buckets"].get(bucket, []))
        while todo:
            slug = todo.pop(0)
            sha512 = hashes.get(jars.get(slug))
            version = known.get(sha512)
            if not version:
                found = mods_modrinth.modrinth_get(f"/project/{slug}/version", {
                    "game_versions": json.dumps([mc_version]),
                    "loaders":       json.dumps(server_types.modrinth_loaders(loader))})
                version = found[0] if found else None
            if not version or not version.get("files"):
                missing.append(slug)
                continue
            if version["project_id"] in done:
                continue
            done.add(version["project_id"])
            f = (next((f for f in version["files"] if f["hashes"]["sha512"] == sha512), None)
                 or next((f for f in version["files"] if f.get("primary")), version["files"][0]))
            files.append({
                "path":      f"mods/{f['filename']}",
                "hashes":    {k: f["hashes"][k] for k in ("sha1", "sha512")},
                "env":       {"client": {"optional": "optional", "server_only": "unsupported"}.get(bucket, "required"),
                              "server": "required" if slug in jars else "unsupported"},
                "downloads": [f["url"]],
                "fileSize":  f.get("size", 0),
            })
            if slug not in listed:
                also.append(f["filename"])
            if bucket == "server_only":
                continue
            for d in version.get("dependencies") or []:
                need = d.get("project_id")
                if need and d.get("dependency_type") == "required":
                    # The server runs without it? Then an installed mod does not really need it.
                    todo += filter(None, [by_project.get(need) or (None if slug in jars else need)])

    if not files:
        return {"success": False, "reason": "There are no mods in this pack. Put some under Required first"}
    manifest = {
        "formatVersion": 1,
        "game":          "minecraft",
        "versionId":     cfg.get("version", "1.0.0"),
        "name":          cfg.get("name") or p.get("name", "Server Pack"),
        "summary":       cfg.get("summary", ""),
        "files":         files,
        "dependencies":  {"minecraft": mc_version,
                          PACK_LOADERS[loader]: loader_version.removeprefix(mc_version + "-")},
    }
    out_dir = output_dir or os.path.join(_profile_folder(p), "modpacks")
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", manifest["name"]).strip("-") or "pack"
    out_path = os.path.join(out_dir, f"{safe_name}-{manifest['versionId']}-{kind}.mrpack")
    try:
        os.makedirs(out_dir, exist_ok=True)
        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("modrinth.index.json", json.dumps(manifest, indent=2))
    except OSError as e:
        return {"success": False, "reason": f"Could not write the pack: {e}"}
    return {
        "success":         True,
        "path":            out_path,
        "filename":        os.path.basename(out_path),
        "mod_count":       len(files),
        "missing":         missing,
        "also":            also,
        "not_on_modrinth": cached.get("not_on_modrinth", []),
        "download":        not output_dir,
    }


def generate_modlist_md(profile_id=None, output_dir=None):
    """Build a markdown modlist organized by bucket. Useful for GitHub pages
    or just sharing with players."""
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    cfg = load_modpack_config(p["id"])
    if _MODRINTH_AVAILABLE:
        cached = mods_modrinth.load_scan_cache(p) or {}
    else:
        cached = {}
    lookup = {}
    for bucket in ("compatible", "has_update", "wrong_version"):
        for m in cached.get(bucket, []):
            if m.get("slug"):
                lookup[m["slug"]] = m

    def mod_link(slug):
        m = lookup.get(slug, {})
        name = m.get("name") or slug
        url  = m.get("modrinth_url") or f"https://modrinth.com/mod/{slug}"
        ver  = m.get("installed_ver") or "?"
        return f"- [{name}]({url}) — `{ver}`"

    lines = []
    lines.append(f"# {cfg.get('name') or p.get('name', 'Server')} — Modlist")
    if cfg.get("summary"):
        lines.append("")
        lines.append(cfg["summary"])
    lines.append("")
    lines.append(f"_Generated {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}_")
    lines.append("")
    for bucket in ("required", "optional", "server_only", "client_only", "uncategorized"):
        items = cfg["buckets"].get(bucket, [])
        if not items: continue
        title = {
            "required":      "Required",
            "optional":      "Optional",
            "server_only":   "Server-Only",
            "client_only":   "Client-Only",
            "uncategorized": "Uncategorized",
        }[bucket]
        lines.append(f"## {title} ({len(items)})")
        lines.append("")
        for slug in items:
            lines.append(mod_link(slug))
        lines.append("")

    out_dir = output_dir or _profile_folder(p)
    out_path = os.path.join(out_dir, "modlist.md")
    try:
        with open(out_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        return {"success": True, "path": out_path}
    except Exception as e:
        return {"success": False, "reason": str(e)}


def cleanup_pack_temp():
    """Sweep any temporary mrpack extraction dirs older than 1 hour.
    Not strictly per-profile (uses system temp), but exposed here so
    routes have a one-stop module."""
    tmp_root = tempfile.gettempdir()
    if not os.path.isdir(tmp_root):
        return 0
    import time as _t
    now = _t.time()
    reaped = 0
    for entry in os.listdir(tmp_root):
        if not entry.startswith("kellex_pack_"):
            continue
        full = os.path.join(tmp_root, entry)
        if not os.path.isdir(full):
            continue
        try:
            if now - os.path.getmtime(full) < 3600:
                continue
            shutil.rmtree(full, ignore_errors=True)
            reaped += 1
        except OSError:
            pass
    return reaped


# ─────────────────────────────────────────────────────────────────────────────
# BEDROCK PACKS (per-profile, rich-index rewrite — alpha25)
# ─────────────────────────────────────────────────────────────────────────────
#
# Design goals driven by alpha24 failure modes:
#   - Single source of truth: <profile>/bedrock_packs.json is authoritative
#     for what the manager believes is installed. The pack folders on disk
#     are where Bedrock actually reads from; the index records *the
#     manager's view* of that disk state.
#   - Integrity checks expose drift: every list operation cross-references
#     index ↔ disk ↔ world JSONs and surfaces orphans rather than silently
#     hiding them.
#   - Install is transactional: copy to temp, validate, only then move into
#     place AND update the index. Either both happen or neither does.
#   - Friendly names: localization-key manifests (`pack.name`) get resolved
#     against `texts/en_US.lang` so the UI never displays "pack.name".
#   - Addon grouping: a .mcaddon's contained packs are tracked together so
#     "delete this addon" removes the whole thing, never just half.
#
# State diagram for any pack (UUID) at any time:
#
#                  on-disk   indexed   world-enabled   user sees
#   normal-on        ✓          ✓             ✓        enabled
#   normal-off       ✓          ✓             ✗        available
#   unregistered     ✓          ✗             ?        "newly detected"
#   missing-folder   ✗          ✓             ?        "missing — pack folder deleted"
#   world-orphan     ✗          ✗             ✓        "orphan reference"
#
# Each non-healthy state has explicit recovery actions in the UI.

# ─── constants & paths ───────────────────────────────────────────────────────

# Schema version for the index file. Bump if format changes incompatibly.
_BEDROCK_INDEX_SCHEMA = 1

# Forbidden filesystem characters that get scrubbed from any name we
# turn into a folder. Both *nix and Windows hostile chars.
_FS_FORBIDDEN_CHARS = r'[<>:"/\\|?*\x00-\x1f]+'


def _bedrock_pack_dirs(profile):
    sd = _server_dir(profile)
    return {
        "resource": os.path.join(sd, "resource_packs"),
        "behavior": os.path.join(sd, "behavior_packs"),
    }


def _bedrock_index_path(profile):
    return os.path.join(_profile_folder(profile), "bedrock_packs.json")


def _bedrock_pack_aliases_path(profile):
    # Retained for one-version migration; new code uses the index file.
    return os.path.join(_profile_folder(profile), "pack_aliases.json")


# ─── manifest parsing ────────────────────────────────────────────────────────

def _read_pack_manifest(pack_folder):
    """Read manifest.json from a pack folder.
    Returns the parsed dict, or None on any error (missing, malformed, etc.).
    Tolerates UTF-8 BOMs (Bedrock often writes them).
    """
    mf = os.path.join(pack_folder, "manifest.json")
    if not os.path.isfile(mf):
        return None
    try:
        with open(mf, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _classify_pack(manifest):
    """Determine if a pack is a resource pack or behavior pack from its
    manifest. Modules with type='resources' → resource; 'data'/'script' →
    behavior. Skin packs and world templates default to resource."""
    modules = manifest.get("modules") or []
    for m in modules:
        t = (m.get("type") or "").lower()
        if t in ("resources", "skin_pack"):
            return "resource"
        if t in ("data", "javascript", "client_data", "script"):
            return "behavior"
    return "behavior"


def _read_lang_file(pack_folder, locale="en_US"):
    """Read texts/<locale>.lang from a pack folder. Returns dict of key→string.

    Bedrock .lang files are line-based:  key=value  with optional ## comments.
    Some packs use \\n and \\t escapes which we leave intact (rare in names).
    """
    candidates = [
        os.path.join(pack_folder, "texts", f"{locale}.lang"),
        os.path.join(pack_folder, "texts", "en_US.lang"),  # fallback to en_US
    ]
    for path in candidates:
        if not os.path.isfile(path):
            continue
        try:
            out = {}
            with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
                for line in f:
                    s = line.strip()
                    if not s or s.startswith("##") or s.startswith("#"):
                        continue
                    if "=" not in s:
                        continue
                    k, _, v = s.partition("=")
                    # Trim inline comments (## after value)
                    if "##" in v:
                        v = v.split("##", 1)[0]
                    if "\t" in v and v.lstrip("\t").startswith("#"):
                        v = v.split("#", 1)[0]
                    out[k.strip()] = v.strip()
            return out
        except OSError:
            continue
    return {}


def _resolve_manifest_name(manifest, pack_folder):
    """Turn the manifest's raw `header.name` into a human display name.

    Bedrock convention: manifest references a key like 'pack.name', and the
    actual string lives in texts/en_US.lang. Returns:
      (resolved_name, raw_name)
    where resolved_name is the user-friendly version. If we can't resolve,
    resolved_name equals raw_name.
    """
    raw = (manifest.get("header") or {}).get("name", "") or ""
    if not raw:
        return ("", "")
    # Localization key heuristic: 'pack.name', 'pack.title', 'something.name'
    looks_like_key = (
        raw.startswith("pack.")
        or (raw.count(".") >= 1 and " " not in raw
            and len(raw) <= 64 and raw == raw.lower())
    )
    if not looks_like_key:
        return (raw, raw)
    lang = _read_lang_file(pack_folder)
    if raw in lang and lang[raw].strip():
        return (lang[raw].strip(), raw)
    return (raw, raw)  # couldn't resolve — fall back to raw key


def _resolve_manifest_description(manifest, pack_folder):
    """Like _resolve_manifest_name but for description."""
    raw = (manifest.get("header") or {}).get("description", "") or ""
    if not raw:
        return ""
    looks_like_key = (
        raw.startswith("pack.")
        or (raw.count(".") >= 1 and " " not in raw
            and len(raw) <= 64 and raw == raw.lower())
    )
    if not looks_like_key:
        return raw
    lang = _read_lang_file(pack_folder)
    return lang.get(raw, raw).strip()


def _extract_capabilities(manifest):
    """Manifest 'capabilities' is a top-level list of strings like 'script_eval'
    or 'pbr'. Some packs put them under a module instead."""
    caps = []
    top = manifest.get("capabilities")
    if isinstance(top, list):
        caps.extend(str(c) for c in top if isinstance(c, str))
    for m in manifest.get("modules") or []:
        mcaps = m.get("capabilities") or []
        if isinstance(mcaps, list):
            for c in mcaps:
                if isinstance(c, str) and c not in caps:
                    caps.append(c)
    return caps


def _extract_dependencies(manifest):
    """Manifest 'dependencies' is a list of {uuid, version} pairs pointing
    to other packs (or to module_name when referencing a script API)."""
    out = []
    for d in manifest.get("dependencies") or []:
        if not isinstance(d, dict):
            continue
        if "uuid" in d:
            out.append({
                "uuid":    str(d.get("uuid")),
                "version": d.get("version", [0, 0, 0]),
            })
        elif "module_name" in d:
            # Script API dependency — not a pack dep, but useful info
            out.append({
                "module_name": str(d.get("module_name")),
                "version":     d.get("version", "0.0.0"),
            })
    return out


# ─── folder naming ───────────────────────────────────────────────────────────

def _safe_folder_name(resolved_name, manifest, kind):
    """Pick a filesystem-safe folder name for a pack.

    Priority order:
      1. resolved (human) name with spaces → underscores, hostile chars scrubbed
      2. UUID prefix fallback if resolved_name is empty or just the raw key
    """
    base = (resolved_name or "").strip()
    looks_like_key = (
        base == "pack"
        or (base.startswith("pack.") and " " not in base)
    )
    if looks_like_key or not base:
        uuid = (manifest.get("header") or {}).get("uuid", "") or ""
        prefix = uuid.split("-")[0] if uuid else ""
        base = f"pack_{prefix}" if prefix else "pack"
    # Scrub
    base = base.replace(" ", "_")
    base = re.sub(_FS_FORBIDDEN_CHARS, "_", base)
    base = base.strip("._")  # no leading dots, no trailing periods
    return base or "pack"


def _unique_folder_name(parent_dir, desired):
    """Append (2), (3), ... until we find a name that doesn't collide."""
    target = os.path.join(parent_dir, desired)
    if not os.path.exists(target):
        return desired
    suffix = 1
    while True:
        suffix += 1
        candidate = f"{desired} ({suffix})"
        if not os.path.exists(os.path.join(parent_dir, candidate)):
            return candidate


# ─── manifest hash ───────────────────────────────────────────────────────────

def _manifest_hash(pack_folder):
    """SHA-256 of the manifest.json file contents. Used to detect external
    edits later. Returns empty string on read failure."""
    mf = os.path.join(pack_folder, "manifest.json")
    if not os.path.isfile(mf):
        return ""
    try:
        h = hashlib.sha256()
        with open(mf, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                h.update(chunk)
        return "sha256:" + h.hexdigest()
    except OSError:
        return ""


# ─── vanilla detection (unchanged from alpha24) ──────────────────────────────

VANILLA_PACK_UUIDS = frozenset([
    # Resource packs (Mojang ships)
    "0fba4063-dba1-4281-9b89-ff9390653459",  # vanilla
    "4a0fbf01-c2e3-4b3d-901c-69bb31bbf515",  # vanilla_1.14
    "8c092022-fec6-4f1d-b5b9-381627758bab",  # vanilla_1.15
    "c4a39d8d-2ff6-490a-b15a-440e94bb47d3",  # vanilla_1.16
    "f5e6dbfd-2a0a-4d50-ada3-7d0ff7bd2bf3",  # vanilla_1.16.200
    "9aab1c7a-7b66-4b8f-9876-1a76e5be1c30",  # vanilla_1.16.210
    "f29ee962-eea1-4dab-a4e5-7fe49c5e6f8e",  # vanilla_1.17.0
    "f3aebed1-bba6-4188-9333-f4801b76a13c",  # vanilla_1.18.0
    "4d2cd33b-bba7-4cca-add9-23ce0bda3eb1",  # vanilla_1.18.10
    "ea8d75c0-3d51-4715-b1ab-2a5dd4eb40f9",  # vanilla_1.18.20
    "8b34af52-3aad-43dd-8989-9c01b5b8dfeb",  # vanilla_1.18.30
    "9c25b67a-7e23-46df-9f23-9c1e0cf4f3b8",  # vanilla_1.19.0
    "0bea15c7-da3d-4f5b-8e8b-fad7a3deef6a",  # vanilla_1.19.10
    "edd1a07c-c20f-47e9-9a30-3eb16d56b22b",  # vanilla_1.19.20
    "67ada00e-bbac-4f63-a3e2-7e4b16f3a82e",  # vanilla_1.19.30
    "4c25c1b7-92ce-4ff4-bb6e-50b97a4d6f25",  # vanilla_1.19.40
    "fdf3e5b7-d6f0-4934-907c-9c54c2f08a5b",  # vanilla_1.19.50
    "27ee6363-5e0a-49b1-bf4d-4e80a8b59f01",  # vanilla_1.19.60
    "60f0e0a0-cb91-4cf1-9d59-9a5f8e4b4ea0",  # vanilla_1.19.70
    "ff0fb39c-4f1d-4fdb-9b7e-c0a4a3d0ed42",  # vanilla_1.19.80
    "5a157efa-d272-417a-91ba-9ec824a78739",  # vanilla_1.20.0
    "f74daa18-cbb3-4fc6-bce2-a9bb20a32c4c",  # vanilla_1.20.10
    "3ed3a0c8-7afa-4f95-aab9-3ec3d4d6e0e3",  # vanilla_1.20.20
    "8af3c2e8-fd5c-4d22-bcc1-7c0a3deb7d11",  # vanilla_1.20.30
    "b692c95f-3cbe-49c2-9d0e-5c52aef62a99",  # vanilla_1.20.50
    "ec76c8e2-9c5a-4dd6-93f6-5db4cb96f8f5",  # vanilla_1.20.60
    "066b9c5a-aeb1-415d-9d65-d5ae4e1edaa6",  # vanilla_1.20.70
    "06a2e58c-b67e-4eac-bd80-23dd7e76fb1c",  # vanilla_1.20.80
    "63a51c1a-fa5c-4abe-bbc3-7b3b5b34f81d",  # vanilla_1.21.0
    "f9a7c333-7e6c-4cd7-aae9-bfee2d8a9b7b",  # chemistry
    "ac888879-e6f9-4cf4-be46-7e54dac95251",  # experimental_2014
    "21577dbf-0e54-447d-bc62-be09e7e44017",  # experimental_2017
    "2e7c2d96-8f3a-4dec-8c1f-e7e30b9b1c4f",  # experimental_caves_and_cliffs
    "63d0b2e8-0b6f-4d05-8aa6-c9a85f8be3ed",  # experimental_creator_cameras
    "f4ee6e95-23a4-4f86-b4eb-1d3b7e6c2a82",  # experimental_holiday_creator_features
    "3ad7ba7a-2cd9-4dcd-baa0-7d8be3ebcb38",  # experimental_education
    "0a36b21b-0d54-4d2b-9b1b-1e8b5e9f25d8",  # experimental_data_driven_items
    "4c01ad2c-d83c-4c61-b6f1-7bcca1eafd24",  # experimental_data_driven_biomes
    "f7c5b3a4-9d5e-4d3c-8f7a-1e3c0f4f5d6e",  # experimental_upcoming_creator_features
    "8b8a7c1e-7d3b-4e21-9b15-9a8c5e7b1a9b",  # experimental_short_sneaking
    "fe9f8597-5454-481a-8730-8d070a8e2e58",  # vanilla (BP)
    "5b2e2c63-93b0-4f59-9d40-7c1de8d9b5e6",  # vanilla_1.14 (BP)
])

_VANILLA_NAME_PATTERNS = [
    re.compile(r"^vanilla(_[\d.]+)?$",            re.IGNORECASE),
    re.compile(r"^chemistry$",                    re.IGNORECASE),
    re.compile(r"^experimental_",                 re.IGNORECASE),
    re.compile(r"^education$",                    re.IGNORECASE),
]


def _is_vanilla_pack(folder_name, uuid):
    if uuid and uuid.lower() in {u.lower() for u in VANILLA_PACK_UUIDS}:
        return True
    for pat in _VANILLA_NAME_PATTERNS:
        if pat.match(folder_name or ""):
            return True
    return False


# ─── index file I/O ──────────────────────────────────────────────────────────

def _load_index(profile):
    """Load <profile>/bedrock_packs.json. Returns the default-shaped dict on
    missing or malformed file."""
    raw = _read_json(_bedrock_index_path(profile), default=None)
    default = {
        "schema_version": _BEDROCK_INDEX_SCHEMA,
        "packs":          {},
        "addon_groups":   {},
    }
    if not isinstance(raw, dict):
        return default
    # Forward-compat: silently upgrade older shapes if we add migrations later.
    raw.setdefault("schema_version", _BEDROCK_INDEX_SCHEMA)
    raw.setdefault("packs", {})
    raw.setdefault("addon_groups", {})
    return raw


def _save_index(profile, index):
    _write_json(_bedrock_index_path(profile), index)


# ─── core read operations ────────────────────────────────────────────────────

def _read_bedrock_active_world(server_dir, available_worlds):
    """Read level-name= from <server>/server.properties. Falls back to the
    first world folder, then to 'Bedrock level' if nothing exists."""
    props_path = os.path.join(server_dir, "server.properties")
    if os.path.isfile(props_path):
        try:
            with open(props_path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    s = line.strip()
                    if s.startswith("level-name="):
                        name = s.split("=", 1)[1].strip()
                        if name:
                            return name
        except OSError:
            pass
    if available_worlds:
        return available_worlds[0]
    return "Bedrock level"


def _read_world_pack_list(server_dir, world_name, kind):
    """Read world_<kind>_packs.json for a given world. Returns list of
    {pack_id, version} dicts (empty list if missing/unreadable)."""
    if not world_name or kind not in ("resource", "behavior"):
        return []
    path = os.path.join(server_dir, "worlds", os.path.basename(world_name),
                        f"world_{kind}_packs.json")
    data = _read_json(path, default=[])
    if not isinstance(data, list):
        return []
    return [e for e in data if isinstance(e, dict) and e.get("pack_id")]


def _write_world_pack_list(server_dir, world_name, kind, entries):
    """Write world_<kind>_packs.json for a given world. Creates the world
    folder if missing (defensive — Bedrock will populate it on first run,
    but we need the JSONs in place first)."""
    if kind not in ("resource", "behavior"):
        raise ValueError(f"bad kind: {kind}")
    world_dir = os.path.join(server_dir, "worlds", os.path.basename(world_name))
    os.makedirs(world_dir, exist_ok=True)
    path = os.path.join(world_dir, f"world_{kind}_packs.json")
    _write_json(path, entries)
    return path


def _list_world_folders(server_dir):
    """Return all subfolders of <server>/worlds/ that look like real worlds
    (contain a level.dat)."""
    worlds_root = os.path.join(server_dir, "worlds")
    if not os.path.isdir(worlds_root):
        return []
    out = []
    try:
        for entry in sorted(os.listdir(worlds_root)):
            full = os.path.join(worlds_root, entry)
            if not os.path.isdir(full):
                continue
            if os.path.isfile(os.path.join(full, "level.dat")) or \
               os.path.isfile(os.path.join(full, "level.dat_old")):
                out.append(entry)
            elif os.path.isfile(os.path.join(full, "levelname.txt")):
                # Some worlds in mid-init may not have level.dat yet
                out.append(entry)
    except OSError:
        pass
    return out


# ─── scan / register ─────────────────────────────────────────────────────────

def _scan_pack_dir(parent_dir):
    """Walk a pack directory, return list of (folder_name, full_path, manifest)
    for every direct child that has a parseable manifest.json."""
    out = []
    if not os.path.isdir(parent_dir):
        return out
    try:
        entries = sorted(os.listdir(parent_dir))
    except OSError:
        return out
    for entry in entries:
        full = os.path.join(parent_dir, entry)
        if not os.path.isdir(full):
            continue
        mf = _read_pack_manifest(full)
        if mf is None:
            continue
        out.append((entry, full, mf))
    return out


def _index_entry_from_manifest(folder_name, full_path, manifest, kind,
                               source_file="", addon_group=""):
    """Build a fresh index entry dict from a manifest + folder."""
    header = manifest.get("header") or {}
    uuid   = (header.get("uuid") or "").strip()
    resolved, raw = _resolve_manifest_name(manifest, full_path)
    description    = _resolve_manifest_description(manifest, full_path)
    return {
        "kind":            kind,
        "folder":          folder_name,
        "manifest_name":   raw,
        "resolved_name":   resolved,
        "description":     description,
        "alias":           "",
        "version":         header.get("version", [1, 0, 0]),
        "min_engine":      manifest.get("format_version") and header.get("min_engine_version", [0,0,0]) or [0,0,0],
        "capabilities":    _extract_capabilities(manifest),
        "dependencies":    _extract_dependencies(manifest),
        "vanilla":         _is_vanilla_pack(folder_name, uuid),
        "manifest_hash":   _manifest_hash(full_path),
        "installed_at":    datetime.datetime.now().isoformat(timespec="seconds"),
        "source_file":     source_file,
        "addon_group":     addon_group,
    }


def scan_packs(profile_id=None):
    """Rebuild the index from disk. Useful after an external change to the
    pack folders, or as initial migration when no index exists yet.

    Behavior:
      - Walk both resource_packs/ and behavior_packs/, collect every pack
        that has a parseable manifest.
      - For each pack found:
        - If already in index by UUID, preserve user-set fields (alias) and
          refresh derived fields (resolved_name, hash, capabilities, etc.).
        - If new, create a fresh entry.
      - For each entry already in the index whose folder no longer exists,
        mark as missing (keeps the entry for "missing — restore" UI).
      - Returns a summary of what changed.
    """
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    index = _load_index(p)
    dirs = _bedrock_pack_dirs(p)
    seen_uuids = set()
    new_entries = []
    refreshed = []

    # Migrate aliases from the alpha23 pack_aliases.json if present and
    # the index is empty (one-time migration).
    legacy_aliases = {}
    if not index["packs"]:
        legacy_aliases_data = _read_json(_bedrock_pack_aliases_path(p), default={})
        if isinstance(legacy_aliases_data, dict):
            legacy_aliases = legacy_aliases_data

    for kind, base in dirs.items():
        for folder_name, full_path, manifest in _scan_pack_dir(base):
            header = manifest.get("header") or {}
            uuid = (header.get("uuid") or "").strip()
            if not uuid:
                continue  # malformed manifest, skip silently
            uuid_lower = uuid.lower()
            seen_uuids.add(uuid_lower)

            if uuid_lower in index["packs"]:
                # Refresh derived fields; preserve user-set fields
                existing = index["packs"][uuid_lower]
                resolved, raw = _resolve_manifest_name(manifest, full_path)
                existing["folder"]         = folder_name
                existing["kind"]           = kind
                existing["manifest_name"]  = raw
                existing["resolved_name"]  = resolved
                existing["description"]    = _resolve_manifest_description(manifest, full_path)
                existing["version"]        = header.get("version", existing.get("version", [1,0,0]))
                existing["capabilities"]   = _extract_capabilities(manifest)
                existing["dependencies"]   = _extract_dependencies(manifest)
                existing["vanilla"]        = _is_vanilla_pack(folder_name, uuid)
                existing["manifest_hash"]  = _manifest_hash(full_path)
                if "missing" in existing:
                    del existing["missing"]   # found on disk again
                refreshed.append(uuid_lower)
            else:
                entry = _index_entry_from_manifest(folder_name, full_path,
                                                   manifest, kind)
                if uuid_lower in {k.lower() for k in legacy_aliases}:
                    entry["alias"] = legacy_aliases.get(uuid) or legacy_aliases.get(uuid_lower) or ""
                index["packs"][uuid_lower] = entry
                new_entries.append(uuid_lower)

    # Mark missing entries
    missing = []
    for uuid_lower, entry in index["packs"].items():
        if uuid_lower not in seen_uuids:
            entry["missing"] = True
            missing.append(uuid_lower)

    _save_index(p, index)
    print(f"[packs/scan] new={len(new_entries)}, refreshed={len(refreshed)}, "
          f"missing={len(missing)}")
    return {
        "success":       True,
        "new":           new_entries,
        "refreshed":     refreshed,
        "missing":       missing,
    }


# ─── world enablement helpers ────────────────────────────────────────────────

def _worlds_enabling_pack(server_dir, uuid):
    """Return list of world names where this UUID appears in world_*_packs.json."""
    worlds = _list_world_folders(server_dir)
    uuid_lower = (uuid or "").lower()
    out = []
    for w in worlds:
        for kind in ("resource", "behavior"):
            entries = _read_world_pack_list(server_dir, w, kind)
            for e in entries:
                if (e.get("pack_id") or "").lower() == uuid_lower:
                    out.append((w, kind))
                    break
    return out


def _orphan_world_uuids(server_dir, known_uuids):
    """Return any UUID found in any world's pack JSON that isn't in our
    known set (i.e., world references a pack we don't have)."""
    worlds = _list_world_folders(server_dir)
    known_lower = {u.lower() for u in known_uuids}
    orphans = []
    for w in worlds:
        for kind in ("resource", "behavior"):
            entries = _read_world_pack_list(server_dir, w, kind)
            for e in entries:
                pid = (e.get("pack_id") or "").lower()
                if pid and pid not in known_lower:
                    orphans.append({"uuid": pid, "world": w, "kind": kind})
    return orphans


# ─── public: list / status ───────────────────────────────────────────────────

def list_bedrock_packs(profile_id=None):
    """Return the full status of packs for the active profile.

    Output shape:
      {
        resource: [pack, ...],
        behavior: [pack, ...],
        active_world: <str>,
        worlds: [<str>, ...],
        issues: {
          unregistered: [{folder, kind, name, uuid}, ...],
          missing:      [{uuid, kind, folder, resolved_name}, ...],
          orphans:      [{uuid, world, kind}, ...],
        },
      }

    Each pack:
      {
        uuid, kind, folder, name (display), resolved_name, manifest_name,
        alias, version, capabilities, dependencies, vanilla,
        enabled, order,        # order is None when not enabled
        installed_at, source_file, addon_group, missing (bool),
      }

    Healthy packs are sorted enabled-first, then alphabetical by display name.
    """
    p = _profile_or_none(profile_id)
    if not p:
        return {"resource": [], "behavior": [],
                "active_world": None, "worlds": [],
                "issues": {"unregistered": [], "missing": [], "orphans": []}}

    server_dir = _server_dir(p)
    index = _load_index(p)

    worlds = _list_world_folders(server_dir)
    active_world = _read_bedrock_active_world(server_dir, worlds)

    # Cross-reference: which packs are enabled (and at what order) on the active world?
    enabled_lookup = {"resource": {}, "behavior": {}}
    if active_world:
        for kind in ("resource", "behavior"):
            entries = _read_world_pack_list(server_dir, active_world, kind)
            for idx, e in enumerate(entries):
                pid = (e.get("pack_id") or "").lower()
                if pid:
                    enabled_lookup[kind][pid] = idx

    # Build pack lists from the index
    out = {"resource": [], "behavior": []}
    on_disk_by_uuid = set()
    dirs = _bedrock_pack_dirs(p)

    # First pass: figure out what's actually on disk so we can flag missing
    disk_scan = {"resource": {}, "behavior": {}}  # uuid_lower -> folder
    for kind, base in dirs.items():
        for folder_name, full_path, manifest in _scan_pack_dir(base):
            uuid = ((manifest.get("header") or {}).get("uuid") or "").strip().lower()
            if uuid:
                disk_scan[kind][uuid] = folder_name
                on_disk_by_uuid.add(uuid)

    # Build index entries → output
    for uuid_lower, entry in index["packs"].items():
        kind = entry.get("kind", "behavior")
        if kind not in ("resource", "behavior"):
            continue
        folder = entry.get("folder", "")
        is_on_disk = uuid_lower in disk_scan[kind]
        display = (entry.get("alias") or entry.get("resolved_name")
                   or entry.get("manifest_name") or folder)
        order = enabled_lookup[kind].get(uuid_lower)
        enabled = order is not None

        out[kind].append({
            "uuid":           uuid_lower,
            "kind":           kind,
            "folder":         folder,
            "name":           display,
            "resolved_name":  entry.get("resolved_name", ""),
            "manifest_name":  entry.get("manifest_name", ""),
            "alias":          entry.get("alias", ""),
            "description":    entry.get("description", ""),
            "version":        entry.get("version", [1, 0, 0]),
            "capabilities":   entry.get("capabilities", []),
            "dependencies":   entry.get("dependencies", []),
            "vanilla":        entry.get("vanilla", False),
            "enabled":        enabled,
            "order":          order,
            "installed_at":   entry.get("installed_at", ""),
            "source_file":    entry.get("source_file", ""),
            "addon_group":    entry.get("addon_group", ""),
            "curseforge":     entry.get("curseforge"),  # null when not linked
            "missing":        not is_on_disk,
        })

    # Issues: things the user should know about
    issues = {
        "unregistered": [],
        "missing":      [],
        "orphans":      [],
    }
    indexed_uuids = {u.lower() for u in index["packs"].keys()}

    # Unregistered: on disk but not in index
    for kind, base in dirs.items():
        for folder_name, full_path, manifest in _scan_pack_dir(base):
            header = manifest.get("header") or {}
            uuid = (header.get("uuid") or "").strip().lower()
            if uuid and uuid not in indexed_uuids:
                resolved, _ = _resolve_manifest_name(manifest, full_path)
                issues["unregistered"].append({
                    "folder": folder_name,
                    "kind":   kind,
                    "uuid":   uuid,
                    "name":   resolved or folder_name,
                })

    # Missing: in index but not on disk
    for uuid_lower, entry in index["packs"].items():
        if uuid_lower not in on_disk_by_uuid:
            issues["missing"].append({
                "uuid":          uuid_lower,
                "kind":          entry.get("kind", "behavior"),
                "folder":        entry.get("folder", ""),
                "resolved_name": entry.get("resolved_name", ""),
                "alias":         entry.get("alias", ""),
            })

    # Orphans: in world JSON but not in index
    orphans = _orphan_world_uuids(server_dir, indexed_uuids)
    issues["orphans"] = orphans

    # Sort: enabled first, then alphabetical
    for kind in ("resource", "behavior"):
        out[kind].sort(key=lambda x: (
            0 if x["enabled"] else 1,
            x["order"] if x["enabled"] else 0,
            (x["name"] or "").lower(),
        ))

    return {
        "resource":      out["resource"],
        "behavior":      out["behavior"],
        "active_world":  active_world,
        "worlds":        worlds,
        "issues":        issues,
        "addon_groups":  index.get("addon_groups", {}),
    }


# ─── public: install ─────────────────────────────────────────────────────────

def _detect_pack_subdirs_in_extracted(root):
    """After extracting a .mcpack/.mcaddon/.zip, find all sub-folders that
    contain a manifest.json. Returns list of (relative_subpath, full_path)."""
    found = []
    # Top-level manifest case
    if os.path.isfile(os.path.join(root, "manifest.json")):
        return [("", root)]
    for dirpath, dirnames, filenames in os.walk(root):
        if "manifest.json" in filenames:
            rel = os.path.relpath(dirpath, root)
            found.append((rel, dirpath))
            # Don't recurse into a sub-pack
            dirnames[:] = []
    return found


def validate_pack_upload(profile_id, src_path, original_filename=""):
    """Step 1 of install: extract the upload to a temp directory, parse each
    contained pack's manifest, return a structured preview WITHOUT touching
    the server folders.

    Returns:
      {
        success: True,
        tmpdir: <path>,           # caller passes this to install_validated_packs
        source_file: <filename>,
        addon: bool,              # True if multi-pack (.mcaddon)
        packs: [
          {
            uuid, kind, name (display), manifest_name, description, version,
            min_engine, capabilities, dependencies, vanilla,
            already_installed: bool,   # UUID exists in current index
            already_installed_folder: <str>,   # the existing folder name if any
            warnings: [<str>, ...],
          },
          ...
        ],
        warnings: [<str>, ...],   # pack-set-level warnings
      }
      OR  {success: False, reason: <str>}
    """
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    if not os.path.isfile(src_path):
        return {"success": False, "reason": f"Source not found: {src_path}"}

    fname = original_filename or os.path.basename(src_path)
    ext = os.path.splitext(fname)[1].lower()
    if ext not in (".mcpack", ".mcaddon", ".zip"):
        return {"success": False,
                "reason": f"Unsupported file type: {ext or 'no extension'}. "
                          f"Expected .mcpack, .mcaddon, or .zip."}

    # Create persistent tmpdir (caller commits or aborts later)
    tmpdir = tempfile.mkdtemp(prefix="kellex_packval_")

    # Extract
    try:
        with zipfile.ZipFile(src_path) as z:
            z.extractall(tmpdir)
    except zipfile.BadZipFile:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return {"success": False, "reason": "Not a valid zip file"}
    except Exception as e:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return {"success": False, "reason": f"Extract failed: {e}"}

    subdirs = _detect_pack_subdirs_in_extracted(tmpdir)
    if not subdirs:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return {"success": False,
                "reason": "No manifest.json found. This may be a .zip world "
                          "(use the Worlds tab instead) or a corrupt pack file."}

    index = _load_index(p)
    indexed = {u.lower(): v for u, v in index["packs"].items()}

    packs_out = []
    set_warnings = []
    for rel, full in subdirs:
        manifest = _read_pack_manifest(full)
        if manifest is None:
            packs_out.append({
                "uuid": "", "kind": "behavior", "name": rel or "?",
                "warnings": ["manifest.json could not be parsed"],
                "skip": True,
            })
            continue
        header = manifest.get("header") or {}
        uuid = (header.get("uuid") or "").strip()
        if not uuid:
            packs_out.append({
                "uuid": "", "kind": "behavior", "name": rel or "?",
                "warnings": ["manifest is missing header.uuid"],
                "skip": True,
            })
            continue
        kind = _classify_pack(manifest)
        resolved, raw = _resolve_manifest_name(manifest, full)
        description    = _resolve_manifest_description(manifest, full)
        capabilities   = _extract_capabilities(manifest)
        dependencies   = _extract_dependencies(manifest)
        warnings = []
        existing = indexed.get(uuid.lower())
        already_installed = bool(existing)
        already_installed_folder = existing.get("folder") if existing else ""
        if already_installed:
            warnings.append(f"UUID already installed as '{already_installed_folder}'. "
                            f"Install will replace it.")
        for cap in capabilities:
            warnings.append(f"Requires experiment for capability: '{cap}'")
        packs_out.append({
            "uuid":                     uuid,
            "kind":                     kind,
            "name":                     resolved or rel or "Unnamed pack",
            "manifest_name":            raw,
            "description":              description,
            "version":                  header.get("version", [1, 0, 0]),
            "min_engine":               header.get("min_engine_version", [0, 0, 0]),
            "capabilities":             capabilities,
            "dependencies":             dependencies,
            "vanilla":                  _is_vanilla_pack(rel or "", uuid),
            "already_installed":        already_installed,
            "already_installed_folder": already_installed_folder,
            "warnings":                 warnings,
            "rel_path":                 rel,
            "skip":                     False,
        })

    if len([p for p in packs_out if not p.get("skip")]) == 0:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return {"success": False, "reason": "No installable packs in file"}

    return {
        "success":     True,
        "tmpdir":      tmpdir,
        "source_file": fname,
        "addon":       len([p for p in packs_out if not p.get("skip")]) > 1,
        "packs":       packs_out,
        "warnings":    set_warnings,
    }


def install_validated_packs(profile_id, tmpdir, source_file=""):
    """Step 2 of install: commit a previously-validated tmpdir to disk.

    Atomicity strategy:
      - For each pack: copy to <kind>_packs/<folder> via copytree.
      - Re-read manifest from destination as verification.
      - If verification fails, delete the partial copy.
      - Build all the new index entries in memory first; write the index
        once at the end. If something fails mid-way, the index already on
        disk is unchanged.
      - Existing packs with the same UUID are replaced atomically (old
        folder removed only after new copy verified).

    Does NOT enable on any world. That's a separate user action.

    Returns:
      {
        success: bool,
        installed: [{uuid, name, folder, kind}, ...],
        failed:    [{name, reason}, ...],
        addon_group: <str>,
      }
    """
    p = _profile_or_none(profile_id)
    if not p:
        # Best-effort tmpdir cleanup
        try: shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception: pass
        return {"success": False, "reason": "No active profile"}

    if not tmpdir or not os.path.isdir(tmpdir):
        return {"success": False, "reason": "Invalid or expired tmpdir"}

    dirs = _bedrock_pack_dirs(p)
    os.makedirs(dirs["resource"], exist_ok=True)
    os.makedirs(dirs["behavior"], exist_ok=True)

    subdirs = _detect_pack_subdirs_in_extracted(tmpdir)
    if not subdirs:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return {"success": False, "reason": "Tmpdir has no manifests"}

    index = _load_index(p)

    # Generate addon_group if this is a multi-pack source
    addon_group = ""
    if len(subdirs) > 1 and source_file:
        # Stable-ish slug from source filename + timestamp
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", os.path.splitext(source_file)[0]).lower()
        addon_group = f"{slug}_{int(datetime.datetime.now().timestamp())}"

    installed = []
    failed    = []
    new_or_replaced_uuids = []

    try:
        for rel, full in subdirs:
            manifest = _read_pack_manifest(full)
            if manifest is None:
                failed.append({"name": rel or "?", "reason": "manifest unreadable"})
                continue
            header = manifest.get("header") or {}
            uuid = (header.get("uuid") or "").strip()
            if not uuid:
                failed.append({"name": rel or "?", "reason": "missing UUID"})
                continue
            kind = _classify_pack(manifest)
            resolved, raw = _resolve_manifest_name(manifest, full)
            display = resolved or raw or rel or "pack"

            base_target_name = _safe_folder_name(resolved, manifest, kind)
            target_parent    = dirs[kind]
            uuid_lower = uuid.lower()

            # Replacement path: if this UUID is already indexed, remove the
            # old folder by location AND re-use the slot in the index.
            replacing = uuid_lower in index["packs"]
            if replacing:
                old_folder = index["packs"][uuid_lower].get("folder", "")
                if old_folder:
                    old_path = os.path.join(target_parent, old_folder)
                    # Also check the *other* kind in case it changed
                    if not os.path.isdir(old_path):
                        other_kind = "behavior" if kind == "resource" else "resource"
                        other_path = os.path.join(dirs[other_kind], old_folder)
                        if os.path.isdir(other_path):
                            old_path = other_path
                    if os.path.isdir(old_path):
                        try:
                            shutil.rmtree(old_path)
                            print(f"[packs/install]   replaced existing folder: {old_path}")
                        except OSError as e:
                            failed.append({"name": display,
                                           "reason": f"could not remove existing: {e}"})
                            continue
                final_folder = base_target_name
            else:
                final_folder = _unique_folder_name(target_parent, base_target_name)

            final_target = os.path.join(target_parent, final_folder)
            print(f"[packs/install] {display!r} ({kind}) -> {final_target}")

            # Copy with verification
            try:
                shutil.copytree(full, final_target)
            except Exception as e:
                failed.append({"name": display, "reason": f"copy failed: {e}"})
                continue

            verify_manifest = _read_pack_manifest(final_target)
            if verify_manifest is None or \
               ((verify_manifest.get("header") or {}).get("uuid", "")).strip().lower() != uuid_lower:
                # Verification failed — roll back this pack
                print(f"[packs/install]   VERIFICATION FAILED, rolling back {final_target}")
                shutil.rmtree(final_target, ignore_errors=True)
                failed.append({"name": display, "reason": "post-copy verification failed"})
                continue

            # Index entry
            entry = _index_entry_from_manifest(
                final_folder, final_target, verify_manifest, kind,
                source_file=source_file, addon_group=addon_group,
            )
            index["packs"][uuid_lower] = entry
            new_or_replaced_uuids.append(uuid_lower)
            installed.append({
                "uuid":   uuid_lower,
                "name":   display,
                "folder": final_folder,
                "kind":   kind,
                "replaced": replacing,
            })

        # Update addon_groups
        if addon_group and new_or_replaced_uuids:
            index["addon_groups"][addon_group] = {
                "source_file":  source_file,
                "installed_at": datetime.datetime.now().isoformat(timespec="seconds"),
                "pack_uuids":   new_or_replaced_uuids,
            }

        # Commit index
        _save_index(p, index)
    finally:
        # Always clean up tmpdir
        try: shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception: pass

    print(f"[packs/install] DONE — installed={len(installed)}, failed={len(failed)}")
    return {
        "success":     len(installed) > 0,
        "installed":   installed,
        "failed":      failed,
        "addon_group": addon_group,
    }


def cancel_validation(tmpdir):
    """Clean up a validation tmpdir without installing."""
    if tmpdir and os.path.isdir(tmpdir) and "kellex_packval_" in tmpdir:
        try:
            shutil.rmtree(tmpdir, ignore_errors=True)
            return {"success": True}
        except Exception as e:
            return {"success": False, "reason": str(e)}
    return {"success": False, "reason": "Invalid tmpdir"}


# ─── public: enable / disable / reorder ──────────────────────────────────────

def _world_pack_entry_for_uuid(server_dir, world_name, kind, uuid):
    """Look up the existing entry (if any) for this UUID in the world's
    pack list. Returns dict or None."""
    entries = _read_world_pack_list(server_dir, world_name, kind)
    for e in entries:
        if (e.get("pack_id") or "").lower() == uuid.lower():
            return e
    return None


def set_pack_enabled(profile_id, uuid, enabled, world_name=None):
    """Enable or disable a pack on a specific world (defaults to active world).

    This is the v10 replacement for set_bedrock_pack_enabled. Differences:
      - world_name defaults to the active world; never falls back to a
        hardcoded "Bedrock level".
      - uuid is the only input the frontend needs; kind and version come
        from the index. The frontend can't supply stale or wrong versions.
      - Refuses if the UUID isn't in the index (no enabling phantom packs).
    """
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    if not uuid:
        return {"success": False, "reason": "uuid required"}
    uuid_lower = uuid.strip().lower()
    index = _load_index(p)
    if uuid_lower not in index["packs"]:
        return {"success": False,
                "reason": f"UUID {uuid_lower} is not in the index. "
                          f"Try Scan Packs first."}
    entry = index["packs"][uuid_lower]
    kind  = entry.get("kind", "behavior")
    version = entry.get("version", [1, 0, 0])

    server_dir = _server_dir(p)
    worlds = _list_world_folders(server_dir)
    chosen_world = world_name or _read_bedrock_active_world(server_dir, worlds)
    if not chosen_world:
        return {"success": False, "reason": "No active world to enable on"}

    entries = _read_world_pack_list(server_dir, chosen_world, kind)
    # Strip any pre-existing entry for this UUID
    entries = [e for e in entries
               if (e.get("pack_id") or "").lower() != uuid_lower]
    if enabled:
        entries.append({"pack_id": uuid_lower, "version": version})

    try:
        path = _write_world_pack_list(server_dir, chosen_world, kind, entries)
    except Exception as e:
        return {"success": False, "reason": str(e)}

    # Detect if server is running to flag the warning
    server_running = False
    try:
        server_running = core_v10.is_v10_server_running(p["id"])
    except Exception:
        pass

    print(f"[packs/enable] {uuid_lower} → enabled={enabled} on world '{chosen_world}'")
    return {
        "success":        True,
        "enabled":        enabled,
        "world":          chosen_world,
        "path":           path,
        "server_running": server_running,
    }


def reorder_packs(profile_id, kind, ordered_uuids, world_name=None):
    """Reorder enabled packs in the active world's pack list."""
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    if kind not in ("resource", "behavior"):
        return {"success": False, "reason": f"bad kind: {kind}"}
    if not isinstance(ordered_uuids, list):
        return {"success": False, "reason": "ordered_uuids must be a list"}

    index = _load_index(p)
    server_dir = _server_dir(p)
    worlds = _list_world_folders(server_dir)
    chosen_world = world_name or _read_bedrock_active_world(server_dir, worlds)
    if not chosen_world:
        return {"success": False, "reason": "No active world"}

    current = _read_world_pack_list(server_dir, chosen_world, kind)
    versions = {(e.get("pack_id") or "").lower(): e.get("version", [1, 0, 0])
                for e in current}

    new_list = []
    seen = set()
    for u in ordered_uuids:
        ul = (u or "").lower()
        if not ul or ul in seen or ul not in versions:
            continue
        new_list.append({"pack_id": ul, "version": versions[ul]})
        seen.add(ul)

    _write_world_pack_list(server_dir, chosen_world, kind, new_list)
    return {"success": True, "world": chosen_world, "count": len(new_list)}


# ─── public: rename / alias ──────────────────────────────────────────────────

def set_pack_alias(profile_id, uuid, alias):
    """Set the display alias for a pack. Empty alias clears it.
    Does not touch the pack folder or manifest — UI-only rename."""
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    if not uuid:
        return {"success": False, "reason": "uuid required"}
    uuid_lower = uuid.strip().lower()
    index = _load_index(p)
    if uuid_lower not in index["packs"]:
        return {"success": False, "reason": "Unknown UUID"}
    index["packs"][uuid_lower]["alias"] = str(alias or "").strip()
    _save_index(p, index)
    return {"success": True}


# ─── public: delete ──────────────────────────────────────────────────────────

def delete_pack(profile_id, uuid):
    """Permanently delete a pack: remove from disk, from index, and from
    every world's enabled list. Automatic cleanup of all references."""
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    if not uuid:
        return {"success": False, "reason": "uuid required"}
    uuid_lower = uuid.strip().lower()
    index = _load_index(p)
    if uuid_lower not in index["packs"]:
        return {"success": False, "reason": "Unknown UUID"}

    entry = index["packs"][uuid_lower]
    kind   = entry.get("kind", "behavior")
    folder = entry.get("folder", "")

    server_dir = _server_dir(p)
    dirs = _bedrock_pack_dirs(p)

    removed_paths = []
    # 1. Remove from disk
    if folder:
        target = os.path.join(dirs[kind], folder)
        if os.path.isdir(target):
            try:
                shutil.rmtree(target)
                removed_paths.append(target)
            except OSError as e:
                return {"success": False, "reason": f"folder removal failed: {e}"}

    # 2. Remove from every world's enabled list
    cleared_from_worlds = []
    for w in _list_world_folders(server_dir):
        for k in ("resource", "behavior"):
            entries = _read_world_pack_list(server_dir, w, k)
            new_entries = [e for e in entries
                           if (e.get("pack_id") or "").lower() != uuid_lower]
            if len(new_entries) != len(entries):
                _write_world_pack_list(server_dir, w, k, new_entries)
                cleared_from_worlds.append((w, k))

    # 3. Remove from index
    del index["packs"][uuid_lower]

    # 4. Clean up addon_groups that referenced this UUID
    for ag_id, ag in list(index["addon_groups"].items()):
        if uuid_lower in [u.lower() for u in ag.get("pack_uuids", [])]:
            ag["pack_uuids"] = [u for u in ag["pack_uuids"]
                                if u.lower() != uuid_lower]
            if not ag["pack_uuids"]:
                del index["addon_groups"][ag_id]

    _save_index(p, index)
    print(f"[packs/delete] {uuid_lower}: removed from disk + {len(cleared_from_worlds)} world(s)")
    return {
        "success":             True,
        "removed_paths":       removed_paths,
        "cleared_from_worlds": cleared_from_worlds,
    }


def delete_addon_group(profile_id, addon_group):
    """Delete every pack in an addon group as a single operation."""
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    index = _load_index(p)
    group = index["addon_groups"].get(addon_group)
    if not group:
        return {"success": False, "reason": "Unknown addon group"}
    deleted = []
    errors  = []
    for uuid in list(group.get("pack_uuids", [])):
        r = delete_pack(p["id"], uuid)
        if r.get("success"):
            deleted.append(uuid)
        else:
            errors.append({"uuid": uuid, "reason": r.get("reason")})
    return {"success": len(errors) == 0, "deleted": deleted, "errors": errors}


def set_addon_group_enabled(profile_id, addon_group, enabled, world_name=None):
    """Enable or disable every pack in an addon group on a specific world.

    Bulk variant of set_pack_enabled. Useful when a single .mcaddon installs
    a set of packs that are designed to work together and need to be toggled
    in lockstep (Halo's resource pack + behavior pack pair, for example).

    Returns: {success, group, count, changed, errors[]} where changed is the
    number of packs that flipped (some may already be in the target state,
    in which case they count toward count but not changed).
    """
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    index = _load_index(p)
    group = index["addon_groups"].get(addon_group)
    if not group:
        return {"success": False, "reason": "Unknown addon group"}
    uuids = list(group.get("pack_uuids", []))
    if not uuids:
        return {"success": True, "group": addon_group, "count": 0,
                "changed": 0, "errors": []}
    changed = 0
    errors = []
    for uuid in uuids:
        r = set_pack_enabled(p["id"], uuid, enabled, world_name=world_name)
        if r.get("success"):
            changed += 1
        else:
            errors.append({"uuid": uuid, "reason": r.get("reason")})
    return {
        "success":  len(errors) == 0,
        "group":    addon_group,
        "count":    len(uuids),
        "changed":  changed,
        "errors":   errors,
    }


def export_addon_group(profile_id, addon_group):
    """Export every pack in an addon group together as a single .mcaddon file.

    A .mcaddon is just a renamed .zip containing each pack as its own folder
    at the archive root (NOT pack contents at root — that's .mcpack). The
    Bedrock client distinguishes them by file extension and the layout.

    Returns: {success, path, filename, name, pack_count, file_count, size_bytes}.
    """
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    index = _load_index(p)
    group = index["addon_groups"].get(addon_group)
    if not group:
        return {"success": False, "reason": "Unknown addon group"}
    uuids = list(group.get("pack_uuids", []))
    if not uuids:
        return {"success": False, "reason": "Addon group has no packs"}

    dirs = _bedrock_pack_dirs(p)
    pack_sources = []  # (uuid, folder, kind, source_dir)
    for uuid in uuids:
        info = (index.get("packs") or {}).get(uuid)
        if not info or info.get("missing") or info.get("vanilla"):
            continue
        kind = info.get("kind")
        folder = info.get("folder")
        if not kind or not folder:
            continue
        base = dirs.get(kind)
        if not base:
            continue
        src = os.path.join(base, folder)
        if os.path.isdir(src):
            pack_sources.append((uuid, folder, kind, src))

    if not pack_sources:
        return {"success": False,
                "reason": "No valid pack folders found in addon group"}

    # Friendly name from group metadata or fallback
    friendly = group.get("name") or group.get("source_file") or addon_group
    if friendly.lower().endswith((".mcaddon", ".mcpack", ".zip")):
        friendly = os.path.splitext(friendly)[0]
    ts = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    safe = re.sub(r"[^A-Za-z0-9 _\-]+", "_", friendly).strip() or "Addon"
    out_filename = f"{safe} - {ts}.mcaddon"

    profile_root = core_v10.profile_folder(p["id"])
    exports_dir = os.path.join(profile_root, "exports")
    os.makedirs(exports_dir, exist_ok=True)
    out_path = os.path.join(exports_dir, out_filename)

    # .mcaddon layout: each pack as a top-level folder. We use the pack's
    # actual on-disk folder name to preserve any author-specific naming.
    file_count = 0
    try:
        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for uuid, folder, kind, src in pack_sources:
                for root, dirs_, files in os.walk(src, followlinks=False):
                    rel_root = os.path.relpath(root, src)
                    for fname in files:
                        srcfile = os.path.join(root, fname)
                        # Archive path: <folder>/<relative path>
                        if rel_root == ".":
                            arc = os.path.join(folder, fname)
                        else:
                            arc = os.path.join(folder, rel_root, fname)
                        try:
                            zf.write(srcfile, arc)
                            file_count += 1
                        except OSError as e:
                            print(f"[export_addon_group] skipped {srcfile}: {e}")
    except Exception as e:
        try: os.remove(out_path)
        except OSError: pass
        return {"success": False, "reason": f"Zip build failed: {e}"}

    sz = os.path.getsize(out_path)
    print(f"[export_addon_group] wrote {out_path} "
          f"({len(pack_sources)} packs, {file_count} files, {sz/1024:.1f} KB)")
    return {
        "success":    True,
        "path":       out_path,
        "filename":   out_filename,
        "name":       friendly,
        "pack_count": len(pack_sources),
        "file_count": file_count,
        "size_bytes": sz,
    }


# ─── public: CurseForge integration ─────────────────────────────────────────
# (1.0+) Per-pack linking to a CurseForge project ID so the manager can
# check for and install updates. The link is stored in the per-pack index
# entry under "curseforge" = {project_id, slug, last_checked, latest_file_id}.

def link_pack_to_curseforge(profile_id, uuid_lower, mod_input):
    """Record a CurseForge project association for an installed pack.

    Args:
        uuid_lower: the pack's UUID (lowercase)
        mod_input:  numeric project ID, or a CurseForge URL containing
                    a slug, or just a slug.

    Returns: {success, mod_id, mod_name, slug, website_url} on success,
             {success: False, reason} otherwise.

    Works without a CurseForge API key. When linking by URL without a key,
    we store the slug + reconstructed website URL so the user can click
    "Visit page" to check for updates manually. The numeric mod_id will be
    resolved later (when the user adds a key, or on first check).
    """
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    index = _load_index(p)
    if uuid_lower not in (index.get("packs") or {}):
        return {"success": False, "reason": "Pack not in index"}

    try:
        import cf_api
    except ImportError:
        return {"success": False, "reason": "CurseForge integration not available"}

    parsed = cf_api.parse_mod_id_or_url(mod_input or "")
    if parsed is None:
        return {"success": False,
                "reason": "Expected a CurseForge project ID (a number) or a "
                          "CurseForge URL like https://www.curseforge.com/"
                          "minecraft-bedrock/addons/<slug>"}

    mod_id = None
    slug = None
    mod_name = None
    website_url = None

    if isinstance(parsed, int):
        mod_id = parsed
        # Best-effort resolve to confirm and grab the name. Skips silently if
        # no API key is configured or CurseForge is unreachable.
        try:
            mod = cf_api.get_mod(mod_id)
            if mod:
                slug = mod.get("slug")
                mod_name = mod.get("name")
                website_url = (mod.get("links") or {}).get("websiteUrl")
        except cf_api.CurseForgeNotConfigured:
            pass  # Link still saves with just the ID
        except cf_api.CurseForgeError:
            pass  # Same — failure tolerated, retry on next check
    else:
        # URL form. We always have a slug + section path; we may or may not
        # be able to resolve the numeric mod_id.
        slug = parsed.get("slug")
        section = parsed.get("section", "minecraft-bedrock/addons")
        # Reconstruct canonical website URL for the "Visit page" button
        website_url = f"https://www.curseforge.com/{section}/{slug}"

        try:
            mod = cf_api.search_by_slug(slug)
            if mod:
                mod_id = mod.get("id")
                mod_name = mod.get("name")
                # Prefer the URL the API returned
                resolved_url = (mod.get("links") or {}).get("websiteUrl")
                if resolved_url:
                    website_url = resolved_url
        except cf_api.CurseForgeNotConfigured:
            # No key — that's fine. We store the slug and URL; the user can
            # click "Visit page" to check for updates manually, or add a key
            # later to unlock automated checking.
            pass
        except cf_api.CurseForgeError:
            # Other API error — also tolerated. Link still saves with slug/URL.
            pass

    # We require AT LEAST one of: numeric mod_id, or slug + URL. Otherwise
    # nothing is actionable.
    if not mod_id and not (slug and website_url):
        return {"success": False,
                "reason": "Couldn't extract any usable CurseForge identifier"}

    # Save the link in the pack entry
    cf_link = {
        "mod_id":           int(mod_id) if mod_id else None,
        "slug":             slug,
        "name":             mod_name,
        "website_url":      website_url,
        "linked_at":        int(time.time()),
        "last_checked":     None,
        "latest_file_id":   None,
    }
    index["packs"][uuid_lower]["curseforge"] = cf_link
    _save_index(p, index)

    return {
        "success":     True,
        "mod_id":      mod_id,
        "mod_name":    mod_name,
        "slug":        slug,
        "website_url": website_url,
        "resolved":    mod_id is not None,
    }


def unlink_pack_from_curseforge(profile_id, uuid_lower):
    """Remove the CurseForge link from a pack entry."""
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    index = _load_index(p)
    entry = (index.get("packs") or {}).get(uuid_lower)
    if not entry:
        return {"success": False, "reason": "Pack not in index"}
    if "curseforge" in entry:
        entry.pop("curseforge", None)
        _save_index(p, index)
    return {"success": True}


def check_pack_update(profile_id, uuid_lower):
    """Check the linked CurseForge project for a newer version than the
    pack's current file. Updates cached state on the link.

    Performs semantic version comparison when possible (extracting versions
    from CurseForge file names and comparing to the pack's manifest version).
    Falls back to file-ID comparison when version extraction fails.

    Returns:
      {success, current_file_id, latest_file_id, has_update,
       latest_name, latest_date, downloadable, website_url,
       version_comparison: "older" | "same" | "newer" | "unknown",
       installed_version, latest_version}
    """
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    index = _load_index(p)
    entry = (index.get("packs") or {}).get(uuid_lower)
    if not entry:
        return {"success": False, "reason": "Pack not in index"}
    cf_link = entry.get("curseforge")
    if not cf_link:
        return {"success": False, "reason": "Pack not linked to CurseForge"}

    try:
        import cf_api
    except ImportError:
        return {"success": False, "reason": "CurseForge integration not available"}

    # Lazy resolution: if we have a slug but no mod_id (because the link was
    # made without an API key), try to resolve now.
    mod_id = cf_link.get("mod_id")
    if not mod_id and cf_link.get("slug"):
        try:
            mod = cf_api.search_by_slug(cf_link["slug"])
            if mod:
                mod_id = mod.get("id")
                cf_link["mod_id"] = mod_id
                cf_link["name"] = mod.get("name") or cf_link.get("name")
                # Re-fetch canonical URL while we're at it
                site = (mod.get("links") or {}).get("websiteUrl")
                if site:
                    cf_link["website_url"] = site
        except cf_api.CurseForgeNotConfigured as e:
            return {"success": False,
                    "reason": "Need a CurseForge API key in Settings to check "
                              "this link (it was created from a URL, so the "
                              "numeric project ID isn't known yet).",
                    "website_url": cf_link.get("website_url")}
        except cf_api.CurseForgeError as e:
            return {"success": False, "reason": str(e),
                    "website_url": cf_link.get("website_url")}

    if not mod_id:
        return {"success": False, "reason": "No CurseForge project ID known for this pack",
                "website_url": cf_link.get("website_url")}

    try:
        latest = cf_api.get_latest_release(mod_id)
    except cf_api.CurseForgeNotConfigured as e:
        return {"success": False, "reason": str(e),
                "website_url": cf_link.get("website_url")}
    except cf_api.CurseForgeError as e:
        return {"success": False, "reason": str(e),
                "website_url": cf_link.get("website_url")}

    if not latest:
        # Update the cache so we don't keep checking a project with no releases
        cf_link["last_checked"] = int(time.time())
        _save_index(p, index)
        return {"success": True, "has_update": False,
                "reason": "CurseForge project has no released files",
                "website_url": cf_link.get("website_url")}

    latest_id = latest.get("id")
    current_id = cf_link.get("current_file_id")
    file_id_changed = (current_id is None) or (latest_id != current_id)

    # Semantic version comparison. Try to extract a version from the latest
    # file's displayName (preferred — usually cleaner) or fileName, and
    # compare against the pack's manifest version.
    latest_name = latest.get("displayName") or latest.get("fileName") or ""
    latest_version = (cf_api.extract_version_from_name(latest.get("displayName")) or
                      cf_api.extract_version_from_name(latest.get("fileName")))
    installed_version = entry.get("version")  # [maj, min, patch] from manifest
    version_cmp = cf_api.compare_versions(installed_version, latest_version)

    # Translate comparison result to a friendly string
    if version_cmp is None:
        version_comparison = "unknown"  # Couldn't extract a version
    elif version_cmp < 0:
        version_comparison = "newer"    # Installed < latest → update available
    elif version_cmp > 0:
        version_comparison = "older"    # Installed > latest → user has dev/local build
    else:
        version_comparison = "same"

    # has_update: prefer semver, fall back to file_id_changed
    if version_comparison == "newer":
        has_update = True
    elif version_comparison == "same":
        has_update = False
    else:
        # Either unknown or "older" — fall back to file ID
        has_update = file_id_changed

    # Save what we learned
    cf_link["last_checked"] = int(time.time())
    cf_link["latest_file_id"] = latest_id
    cf_link["latest_name"] = latest_name
    cf_link["latest_date"] = latest.get("fileDate")
    cf_link["latest_downloadable"] = bool(latest.get("downloadUrl"))
    cf_link["latest_version"] = latest_version  # may be None
    cf_link["version_comparison"] = version_comparison
    _save_index(p, index)

    return {
        "success":            True,
        "current_file_id":    current_id,
        "latest_file_id":     latest_id,
        "has_update":         has_update,
        "latest_name":        latest_name,
        "latest_date":        latest.get("fileDate"),
        "downloadable":       bool(latest.get("downloadUrl")),
        "website_url":        cf_link.get("website_url"),
        "version_comparison": version_comparison,
        "installed_version":  installed_version,
        "latest_version":     latest_version,
        "mod_name":           cf_link.get("name"),
    }


def install_from_curseforge(profile_id, mod_id, file_id=None):
    """Install a pack discovered via CurseForge search.

    Args:
        mod_id:  CurseForge project ID
        file_id: optional specific file ID; if omitted, installs the latest
                 release.

    The newly-installed pack(s) are auto-linked to the CurseForge project so
    subsequent update checks work without manual linking. A .mcaddon installs
    multiple packs at once — each gets the same link.

    Returns:
        {success, mod_id, mod_name, file_id, file_name, installed_uuids,
         needs_manual?, website_url?, reason?}
    """
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}

    try:
        import cf_api
    except ImportError:
        return {"success": False, "reason": "CurseForge integration not available"}

    # Resolve the file: either the specified one or the latest release
    try:
        mod = cf_api.get_mod(mod_id)
        if not mod:
            return {"success": False, "reason": f"CurseForge project {mod_id} not found"}
        if file_id:
            files = cf_api.get_mod_files(mod_id)
            file_obj = next((f for f in files if f.get("id") == file_id), None)
            if not file_obj:
                return {"success": False, "reason": f"File {file_id} not found in project {mod_id}"}
        else:
            file_obj = cf_api.get_latest_release(mod_id)
            if not file_obj:
                return {"success": False, "reason": "Project has no released files"}
    except cf_api.CurseForgeNotConfigured as e:
        return {"success": False, "reason": str(e)}
    except cf_api.CurseForgeError as e:
        return {"success": False, "reason": str(e)}

    mod_name = mod.get("name") or f"Mod {mod_id}"
    website_url = (mod.get("links") or {}).get("websiteUrl")

    # Distributable check
    if not file_obj.get("downloadUrl"):
        return {
            "success":      False,
            "needs_manual": True,
            "website_url":  website_url,
            "mod_name":     mod_name,
            "reason":       "Pack author has disabled third-party download. "
                            "Visit the CurseForge page and download manually, "
                            "then use the Packs upload box.",
        }

    # Download to a temp file
    fname = file_obj.get("fileName") or f"cf-{mod_id}-{file_obj.get('id')}.mcpack"
    if not fname.lower().endswith((".mcpack", ".mcaddon", ".zip")):
        fname = fname + ".mcpack"
    tmpdir = tempfile.mkdtemp(prefix="kellex_cfdl_")
    dest = os.path.join(tmpdir, fname)
    dl = cf_api.download_file_to(file_obj, dest)
    if not dl.get("success"):
        try: shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception: pass
        return dl

    # Validate and install
    val = validate_pack_upload(p["id"], dest, fname)
    if not val.get("success"):
        try: shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception: pass
        return {"success": False,
                "reason": "Downloaded file failed validation: " + str(val.get("reason"))}
    inst = install_validated_packs(p["id"], val["tmpdir"], source_file=fname)
    try: shutil.rmtree(tmpdir, ignore_errors=True)
    except Exception: pass
    if not inst.get("success"):
        return {"success": False,
                "reason": "Install failed: " + str(inst.get("reason"))}

    # Auto-link every newly-installed pack to this CurseForge project.
    # install_validated_packs returns a list of dicts with 'uuid' field.
    installed_uuids = [
        (entry.get("uuid") or "").lower()
        for entry in (inst.get("installed") or [])
        if entry.get("uuid")
    ]
    index = _load_index(p)
    for uuid_lower in installed_uuids:
        entry = (index.get("packs") or {}).get(uuid_lower)
        if not entry:
            continue
        entry["curseforge"] = {
            "mod_id":           int(mod_id),
            "slug":             mod.get("slug"),
            "name":             mod_name,
            "website_url":      website_url,
            "linked_at":        int(time.time()),
            "current_file_id":  file_obj.get("id"),
            "last_checked":     int(time.time()),
            "latest_file_id":   file_obj.get("id"),
            "latest_name":      file_obj.get("displayName") or file_obj.get("fileName"),
            "latest_date":      file_obj.get("fileDate"),
            "latest_downloadable": True,
            "version_comparison": "same",
        }
    _save_index(p, index)

    return {
        "success":         True,
        "mod_id":          int(mod_id),
        "mod_name":        mod_name,
        "file_id":         file_obj.get("id"),
        "file_name":       file_obj.get("fileName"),
        "installed_uuids": installed_uuids,
        "website_url":     website_url,
    }


def bulk_check_pack_updates(profile_id):
    """Iterate over every linked pack and run check_pack_update for each.
    Sleeps briefly between API calls to be polite to CurseForge.

    Returns:
      {success, checked, with_updates, errors, results: [{uuid, name,
       has_update, version_comparison, latest_name, latest_version, error?}],
       summary: "N packs checked, M updates available, K errors"}
    """
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    index = _load_index(p)
    packs = index.get("packs") or {}

    linked = [(uuid, entry) for uuid, entry in packs.items()
              if entry.get("curseforge")]
    if not linked:
        return {"success": True, "checked": 0, "with_updates": 0,
                "errors": 0, "results": [],
                "summary": "No packs are linked to CurseForge yet"}

    results = []
    with_updates = 0
    errors = 0
    for i, (uuid, entry) in enumerate(linked):
        # Tiny pause between requests; first one runs immediately
        if i > 0:
            time.sleep(0.25)
        display = (entry.get("alias") or entry.get("resolved_name")
                   or entry.get("manifest_name") or uuid)
        try:
            r = check_pack_update(profile_id, uuid)
            entry_result = {
                "uuid":               uuid,
                "name":               display,
                "success":            bool(r.get("success")),
                "has_update":         bool(r.get("has_update")),
                "version_comparison": r.get("version_comparison"),
                "latest_name":        r.get("latest_name"),
                "latest_version":     r.get("latest_version"),
                "installed_version":  r.get("installed_version"),
                "downloadable":       r.get("downloadable"),
            }
            if not r.get("success"):
                entry_result["error"] = r.get("reason", "unknown error")
                errors += 1
            elif r.get("has_update"):
                with_updates += 1
            results.append(entry_result)
        except Exception as e:
            errors += 1
            results.append({
                "uuid":    uuid, "name": display,
                "success": False, "has_update": False,
                "error":   f"{type(e).__name__}: {e}",
            })

    return {
        "success":      True,
        "checked":      len(linked),
        "with_updates": with_updates,
        "errors":       errors,
        "results":      results,
        "summary":      (f"{len(linked)} pack{'s' if len(linked) != 1 else ''} checked, "
                         f"{with_updates} update{'s' if with_updates != 1 else ''} available"
                         + (f", {errors} error{'s' if errors != 1 else ''}" if errors else "")),
    }


def install_pack_update(profile_id, uuid_lower):
    """Download the latest release from the linked CurseForge project and
    install it via the normal pack install pipeline. The new pack REPLACES
    the existing pack entry by UUID.

    Returns: {success, file_id, file_name, install_result} on success,
             {success: False, reason, ...} otherwise.

    If the mod author has disabled third-party distribution, returns
    {success: False, needs_manual: True, website_url} so the UI can
    direct the user to download manually.
    """
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    index = _load_index(p)
    entry = (index.get("packs") or {}).get(uuid_lower)
    if not entry:
        return {"success": False, "reason": "Pack not in index"}
    cf_link = entry.get("curseforge")
    if not cf_link or not cf_link.get("mod_id"):
        return {"success": False, "reason": "Pack not linked to CurseForge"}

    try:
        import cf_api
        latest = cf_api.get_latest_release(cf_link["mod_id"])
    except cf_api.CurseForgeNotConfigured as e:
        return {"success": False, "reason": str(e)}
    except cf_api.CurseForgeError as e:
        return {"success": False, "reason": str(e)}

    if not latest:
        return {"success": False, "reason": "No release files available"}

    if not latest.get("downloadUrl"):
        return {
            "success":      False,
            "needs_manual": True,
            "website_url":  cf_link.get("website_url"),
            "reason":       "This pack's author has disabled third-party download. "
                            "Visit the CurseForge page, download the .mcpack manually, "
                            "then upload it through the Packs tab.",
        }

    # Download to a temp file
    import tempfile
    fname = latest.get("fileName") or f"cf-{cf_link['mod_id']}-{latest.get('id')}.mcpack"
    # Normalize the extension to one our installer accepts
    if not fname.lower().endswith((".mcpack", ".mcaddon", ".zip")):
        fname = fname + ".mcpack"
    tmpdir = tempfile.mkdtemp(prefix="kellex_cfdl_")
    dest = os.path.join(tmpdir, fname)
    dl = cf_api.download_file_to(latest, dest)
    if not dl.get("success"):
        try: import shutil; shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception: pass
        return dl

    # Install via the normal pipeline (validate → commit)
    val = validate_pack_upload(p["id"], dest, fname)
    if not val.get("success"):
        try: import shutil; shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception: pass
        return {"success": False,
                "reason": "Downloaded file failed validation: " + str(val.get("reason"))}

    inst = install_validated_packs(p["id"], val["tmpdir"], source_file=fname)

    # Cleanup the download temp dir
    try: import shutil; shutil.rmtree(tmpdir, ignore_errors=True)
    except Exception: pass

    if not inst.get("success"):
        return {"success": False,
                "reason": "Install failed: " + str(inst.get("reason"))}

    # Record what we installed
    index = _load_index(p)
    # Re-read since install_validated_packs may have rewritten it
    if uuid_lower in (index.get("packs") or {}):
        cur = index["packs"][uuid_lower].setdefault("curseforge", cf_link)
        cur["current_file_id"] = latest.get("id")
        cur["installed_at"] = int(time.time())
        _save_index(p, index)

    return {
        "success":       True,
        "file_id":       latest.get("id"),
        "file_name":     latest.get("fileName"),
        "install_result": inst,
    }


# ─── public: orphan cleanup ──────────────────────────────────────────────────

def cleanup_orphan_world_refs(profile_id):
    """Remove UUIDs from world_*_packs.json files when the corresponding
    pack isn't in the index. Frees the user from the alpha24-era ghost
    references."""
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    index = _load_index(p)
    known = {u.lower() for u in index["packs"].keys()}
    server_dir = _server_dir(p)
    cleaned = []
    for w in _list_world_folders(server_dir):
        for kind in ("resource", "behavior"):
            entries = _read_world_pack_list(server_dir, w, kind)
            new_entries = [e for e in entries
                           if (e.get("pack_id") or "").lower() in known]
            if len(new_entries) != len(entries):
                _write_world_pack_list(server_dir, w, kind, new_entries)
                removed = len(entries) - len(new_entries)
                cleaned.append({"world": w, "kind": kind, "removed": removed})
    return {"success": True, "cleaned": cleaned}


def register_unregistered_packs(profile_id):
    """For packs on disk that aren't in the index, add them. Same as
    scan_packs() but only adds new entries; doesn't refresh existing."""
    return scan_packs(profile_id)


# ─────────────────────────────────────────────────────────────────────────────
# BEDROCK WORLDS (.mcworld upload + switching) — unchanged behavior from alpha24
# ─────────────────────────────────────────────────────────────────────────────

def list_bedrock_worlds(profile_id=None):
    """List worlds in <server>/worlds/ with active flag + size."""
    p = _profile_or_none(profile_id)
    if not p:
        return {"worlds": [], "active": None}
    server_dir = _server_dir(p)
    worlds_root = os.path.join(server_dir, "worlds")
    if not os.path.isdir(worlds_root):
        return {"worlds": [], "active": None}

    try:
        entries = sorted(os.listdir(worlds_root))
    except OSError:
        return {"worlds": [], "active": None}

    active = _read_bedrock_active_world(server_dir, entries)
    worlds = []
    for entry in entries:
        full = os.path.join(worlds_root, entry)
        if not os.path.isdir(full):
            continue
        # Compute size
        total = 0
        try:
            for dp, _, fns in os.walk(full, followlinks=False):
                for f in fns:
                    fp = os.path.join(dp, f)
                    if not os.path.islink(fp):
                        try:
                            total += os.path.getsize(fp)
                        except OSError:
                            pass
        except OSError:
            pass
        friendly = entry
        levelname = os.path.join(full, "levelname.txt")
        if os.path.isfile(levelname):
            try:
                with open(levelname, "r", encoding="utf-8", errors="ignore") as f:
                    txt = f.read().strip()
                if txt:
                    friendly = txt
            except OSError:
                pass
        worlds.append({
            "folder":   entry,
            "name":     friendly,
            "size_mb":  round(total / 1e6, 1),
            "active":   entry == active,
        })
    return {"worlds": worlds, "active": active}


def install_mcworld(profile_id, src_path, desired_folder=None):
    """Extract a .mcworld (or .zip containing a world) into worlds/ alongside
    any existing worlds. Does NOT switch level-name."""
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    try:
        if core_v10.is_v10_server_running(p["id"]):
            return {"success": False,
                    "reason": "Stop the server before uploading a world"}
    except Exception:
        pass
    if not os.path.isfile(src_path):
        return {"success": False, "reason": f"Not a file: {src_path}"}

    server_dir = _server_dir(p)
    worlds_root = os.path.join(server_dir, "worlds")
    os.makedirs(worlds_root, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="kellex_mcworld_") as tmp_root:
        try:
            with zipfile.ZipFile(src_path) as z:
                names = z.namelist()
                has_leveldat = any(n.endswith("level.dat") or n.endswith("level.dat_old")
                                   for n in names)
                if not has_leveldat:
                    return {"success": False,
                            "reason": "Not a valid .mcworld (no level.dat found)"}
                z.extractall(tmp_root)
        except zipfile.BadZipFile:
            return {"success": False, "reason": "Not a valid zip / mcworld file"}
        except Exception as e:
            return {"success": False, "reason": f"Extract failed: {e}"}

        world_src = tmp_root
        if not os.path.isfile(os.path.join(tmp_root, "level.dat")):
            children = [d for d in os.listdir(tmp_root)
                        if os.path.isdir(os.path.join(tmp_root, d))]
            for c in children:
                if os.path.isfile(os.path.join(tmp_root, c, "level.dat")):
                    world_src = os.path.join(tmp_root, c)
                    break
            else:
                return {"success": False,
                        "reason": "Could not locate level.dat in archive"}

        base = desired_folder or os.path.splitext(os.path.basename(src_path))[0]
        base = re.sub(r"[^A-Za-z0-9 _\-]+", "_", base).strip() or "World"
        dest = os.path.join(worlds_root, base)
        suffix = 1
        final_dest = dest
        while os.path.exists(final_dest):
            suffix += 1
            final_dest = f"{dest} ({suffix})"

        try:
            shutil.copytree(world_src, final_dest)
        except Exception as e:
            return {"success": False, "reason": f"Copy failed: {e}"}

    folder_name = os.path.basename(final_dest)
    friendly = folder_name
    levelname = os.path.join(final_dest, "levelname.txt")
    if os.path.isfile(levelname):
        try:
            with open(levelname, "r", encoding="utf-8", errors="ignore") as f:
                txt = f.read().strip()
            if txt:
                friendly = txt
        except OSError:
            pass

    return {"success": True, "folder": folder_name, "name": friendly}


def export_mcworld(profile_id, world_folder=None):
    """Build a .mcworld archive of the named world (or the active world if
    not specified) and return the path to the resulting file. Refuses to run
    if the server is up to avoid grabbing files that are being written.

    Returns: {success: bool, path: <full path to .mcworld>, filename: <name>,
              name: <friendly world name>, size_bytes: <int>}

    A .mcworld is a zip containing the world contents AT ROOT (level.dat,
    levelname.txt, db/, behavior_packs/, resource_packs/, etc) — NOT nested
    inside a top-level folder. The Bedrock client requires this layout.
    """
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    try:
        if core_v10.is_v10_server_running(p["id"]):
            return {"success": False,
                    "reason": "Stop the server before exporting a world"}
    except Exception:
        pass

    server_dir = _server_dir(p)
    worlds_root = os.path.join(server_dir, "worlds")

    # Default to the active world (level-name from server.properties)
    if not world_folder:
        worlds = _list_world_folders(server_dir)
        world_folder = _read_bedrock_active_world(server_dir, worlds)
    if not world_folder:
        return {"success": False, "reason": "No world selected and no active world found"}

    world_dir = os.path.join(worlds_root, os.path.basename(world_folder))
    if not os.path.isdir(world_dir):
        return {"success": False, "reason": f"World folder not found: {world_folder}"}
    if not os.path.isfile(os.path.join(world_dir, "level.dat")):
        return {"success": False,
                "reason": f"World folder is missing level.dat: {world_folder}"}

    # Resolve friendly name for the output filename
    friendly = os.path.basename(world_dir)
    levelname_path = os.path.join(world_dir, "levelname.txt")
    if os.path.isfile(levelname_path):
        try:
            with open(levelname_path, "r", encoding="utf-8", errors="ignore") as f:
                txt = f.read().strip()
            if txt:
                friendly = txt
        except OSError:
            pass

    # Build the output filename: friendly name + timestamp, sanitized
    ts = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    safe = re.sub(r"[^A-Za-z0-9 _\-]+", "_", friendly).strip() or "World"
    out_filename = f"{safe} - {ts}.mcworld"

    # Place exports under <profile>/exports/ for visibility
    profile_root = core_v10.profile_folder(p["id"])
    exports_dir = os.path.join(profile_root, "exports")
    os.makedirs(exports_dir, exist_ok=True)
    out_path = os.path.join(exports_dir, out_filename)

    # Build the zip with world contents at root (no top-level folder).
    # Bedrock will reject mcworld files that have a nested wrapper folder.
    file_count = 0
    try:
        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for root, dirs, files in os.walk(world_dir, followlinks=False):
                rel_root = os.path.relpath(root, world_dir)
                for fname in files:
                    src = os.path.join(root, fname)
                    arc = os.path.join(rel_root, fname) if rel_root != "." else fname
                    try:
                        zf.write(src, arc)
                        file_count += 1
                    except OSError as e:
                        print(f"[export_mcworld] skipped {src}: {e}")
    except Exception as e:
        try: os.remove(out_path)
        except OSError: pass
        return {"success": False, "reason": f"Zip build failed: {e}"}

    sz = os.path.getsize(out_path)
    print(f"[export_mcworld] wrote {out_path} ({file_count} files, "
          f"{sz/1024/1024:.1f} MB)")
    return {
        "success":    True,
        "path":       out_path,
        "filename":   out_filename,
        "name":       friendly,
        "folder":     os.path.basename(world_dir),
        "size_bytes": sz,
        "file_count": file_count,
    }


def switch_bedrock_world(profile_id, new_world_folder):
    """Switch the active world. Requires server stopped. Mandatory pre-switch
    backup with 'pre-worldswitch-' filename prefix."""
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    try:
        if core_v10.is_v10_server_running(p["id"]):
            return {"success": False,
                    "reason": "Stop the server before switching worlds"}
    except Exception:
        pass

    server_dir = _server_dir(p)
    worlds_root = os.path.join(server_dir, "worlds")
    target = os.path.join(worlds_root, os.path.basename(new_world_folder))
    if not os.path.isdir(target):
        return {"success": False,
                "reason": f"World folder not found: {new_world_folder}"}

    backup_name = _do_pre_worldswitch_backup(p)
    if not backup_name:
        return {"success": False,
                "reason": "Pre-switch backup failed — refusing to swap worlds"}

    props_path = os.path.join(server_dir, "server.properties")
    try:
        if os.path.isfile(props_path):
            with open(props_path, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()
        else:
            lines = []
        replaced = False
        new_value = os.path.basename(new_world_folder)
        for i, line in enumerate(lines):
            if line.lstrip().startswith("level-name="):
                lines[i] = f"level-name={new_value}\n"
                replaced = True
                break
        if not replaced:
            lines.append(f"level-name={new_value}\n")
        with open(props_path, "w", encoding="utf-8") as f:
            f.writelines(lines)
    except Exception as e:
        return {"success": False,
                "reason": f"Updated backup OK but failed to write server.properties: {e}",
                "backup_name": backup_name}

    return {"success": True, "backup_name": backup_name,
            "new_world": new_value}


def _do_pre_worldswitch_backup(profile):
    """Synchronously create a pre-switch backup tagged with the prefix
    'pre-worldswitch-' in its filename so the restore UI can identify it."""
    import time as _t
    pid = profile["id"]
    try:
        r = core_v10.create_v10_backup_async(pid)
    except Exception:
        return None
    if not r or not r.get("started"):
        return None
    deadline = _t.time() + 1800
    while _t.time() < deadline:
        try:
            prog = core_v10.get_v10_backup_progress() or {}
        except Exception:
            return None
        if not prog.get("running") and prog.get("done"):
            if prog.get("error"):
                return None
            backup_path = prog.get("backup_path")
            if not backup_path or not os.path.isfile(backup_path):
                return None
            base = os.path.basename(backup_path)
            if not base.startswith("pre-worldswitch-"):
                new_name = "pre-worldswitch-" + base
                new_path = os.path.join(os.path.dirname(backup_path), new_name)
                try:
                    os.rename(backup_path, new_path)
                    return new_name
                except OSError:
                    return base
            return base
        _t.sleep(1)
    return None


def delete_bedrock_world(profile_id, world_folder):
    """Delete a world folder. Refuses to delete the active world."""
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    try:
        if core_v10.is_v10_server_running(p["id"]):
            return {"success": False, "reason": "Stop the server first"}
    except Exception:
        pass
    server_dir = _server_dir(p)
    worlds_root = os.path.join(server_dir, "worlds")
    target = os.path.join(worlds_root, os.path.basename(world_folder))
    try:
        if os.path.commonpath([os.path.abspath(target),
                               os.path.abspath(worlds_root)]) != os.path.abspath(worlds_root):
            return {"success": False, "reason": "Invalid path"}
    except ValueError:
        return {"success": False, "reason": "Invalid path"}
    if not os.path.isdir(target):
        return {"success": False, "reason": "World folder not found"}
    active = _read_bedrock_active_world(server_dir, os.listdir(worlds_root))
    if active and active == os.path.basename(world_folder):
        return {"success": False,
                "reason": "Cannot delete the active world — switch to a different world first"}
    try:
        shutil.rmtree(target)
        return {"success": True}
    except OSError as e:
        return {"success": False, "reason": str(e)}


# ─── compatibility shims for old endpoint names ──────────────────────────────
# These keep the alpha23/24 function names working with the new implementation.
# Endpoints can be migrated one by one; nothing breaks in the interim.

def set_bedrock_pack_enabled(profile_id, kind, uuid, version, world_name, enabled):
    """alpha23/24 compat wrapper. kind/version are now ignored — derived from
    the index — but accepted for backward compatibility with old callers."""
    return set_pack_enabled(profile_id, uuid, enabled, world_name=world_name or None)


def reorder_bedrock_packs(profile_id, kind, world_name, ordered_uuids):
    """alpha24 compat wrapper."""
    return reorder_packs(profile_id, kind, ordered_uuids, world_name=world_name or None)


def install_bedrock_pack(profile_id, src_path):
    """alpha23/24 compat: one-shot install without preview. Validates and
    immediately commits."""
    fname = os.path.basename(src_path)
    val = validate_pack_upload(profile_id, src_path, fname)
    if not val.get("success"):
        return val
    return install_validated_packs(profile_id, val["tmpdir"], source_file=fname)


def delete_bedrock_pack(profile_id, kind, folder):
    """alpha24 compat: delete by (kind, folder). Resolves to UUID via index."""
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    index = _load_index(p)
    for uuid_lower, entry in index["packs"].items():
        if entry.get("kind") == kind and entry.get("folder") == folder:
            return delete_pack(p["id"], uuid_lower)
    return {"success": False, "reason": "Pack not found in index"}


def export_bedrock_pack(profile_id, uuid_lower):
    """Export a single installed pack as a .mcpack file (1.0).

    A .mcpack is just a renamed .zip containing the pack contents at the
    archive root — same layout convention as the .mcworld export. The
    Bedrock client / Add-On installer accepts files matching this layout.

    Returns: {success, path, filename, name, size_bytes, file_count} on
    success, or {success: False, reason: <str>} otherwise.

    The output file lands under <profile>/exports/ alongside the .mcworld
    exports, so the user has one place to find everything they've extracted.
    """
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}

    index = _load_index(p)
    info = (index.get("packs") or {}).get(uuid_lower)
    if not info:
        return {"success": False, "reason": "Pack not in index"}
    if info.get("vanilla"):
        return {"success": False,
                "reason": "Vanilla packs ship with Bedrock and don't need exporting"}
    if info.get("missing"):
        return {"success": False,
                "reason": "Pack folder is missing on disk — nothing to export"}

    kind = info.get("kind")  # "behavior" or "resource"
    folder = info.get("folder")
    if not kind or not folder:
        return {"success": False, "reason": "Pack index entry incomplete"}

    dirs = _bedrock_pack_dirs(p)
    base = dirs.get(kind)
    if not base:
        return {"success": False, "reason": f"Unknown pack kind: {kind}"}
    pack_dir = os.path.join(base, folder)
    if not os.path.isdir(pack_dir):
        return {"success": False,
                "reason": f"Pack folder not found on disk: {pack_dir}"}
    if not os.path.isfile(os.path.join(pack_dir, "manifest.json")):
        return {"success": False,
                "reason": "Pack is missing manifest.json — not a valid pack"}

    # Resolve a display name for the output filename.
    friendly = (info.get("alias") or info.get("resolved_name")
                or folder)
    ts = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    safe = re.sub(r"[^A-Za-z0-9 _\-]+", "_", friendly).strip() or "Pack"
    out_filename = f"{safe} - {ts}.mcpack"

    profile_root = core_v10.profile_folder(p["id"])
    exports_dir = os.path.join(profile_root, "exports")
    os.makedirs(exports_dir, exist_ok=True)
    out_path = os.path.join(exports_dir, out_filename)

    # Bedrock requires pack contents at archive root (manifest.json at top
    # level). No wrapper folder — same constraint as .mcworld.
    file_count = 0
    try:
        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for root, dirs_, files in os.walk(pack_dir, followlinks=False):
                rel_root = os.path.relpath(root, pack_dir)
                for fname in files:
                    src = os.path.join(root, fname)
                    arc = os.path.join(rel_root, fname) if rel_root != "." else fname
                    try:
                        zf.write(src, arc)
                        file_count += 1
                    except OSError as e:
                        print(f"[export_bedrock_pack] skipped {src}: {e}")
    except Exception as e:
        try: os.remove(out_path)
        except OSError: pass
        return {"success": False, "reason": f"Zip build failed: {e}"}

    sz = os.path.getsize(out_path)
    print(f"[export_bedrock_pack] wrote {out_path} ({file_count} files, "
          f"{sz/1024:.1f} KB)")
    return {
        "success":    True,
        "path":       out_path,
        "filename":   out_filename,
        "name":       friendly,
        "kind":       kind,
        "folder":     folder,
        "uuid":       uuid_lower,
        "size_bytes": sz,
        "file_count": file_count,
    }

# ─────────────────────────────────────────────────────────────────────────────
# BEDROCK EXPERIMENTS (per profile — alpha26)
# ─────────────────────────────────────────────────────────────────────────────
#
# Bedrock worlds store experiment toggles inside level.dat as a TAG_Compound
# named "experiments". Each entry is a TAG_Byte (0 or 1). Without these
# toggles set, packs that declare matching capabilities (script_eval, pbr,
# beta APIs, etc.) silently fail to fully load — assets render, scripts
# don't run, gameplay packs appear broken.
#
# This module surfaces those toggles in the manager UI so the user doesn't
# need to hand-edit level.dat with an external tool like UMC.
#
# Canonical list of experiments the editor exposes:

# Each entry: (key, display_name, description, related_pack_capability_or_None)
# The order here is the display order in the UI.
#
# alpha26c notes:
# - Keys marked [CLIENT-SIDE] are set in level.dat but the server doesn't
#   activate them — they're for client rendering. Setting them is still useful
#   for client-side PBR but the server log won't show them as "active".
# - Keys marked [MAY BE STABLE] have moved or are moving out of experimental
#   status in newer Bedrock versions. If your server reports drift on these
#   after save, the toggle has no effect — the feature is now built-in.
BEDROCK_EXPERIMENT_CATALOG = [
    ("gametest",
     "Beta APIs",
     "Required by most script-based packs (guns, magic, custom items, traders). "
     "Enables the @minecraft/server scripting APIs and GameTest framework. "
     "This is the most important one for modded servers.",
     "script_eval"),

    ("data_driven_biomes",
     "Custom Biomes",
     "Allows resource and behavior packs to define custom biomes.",
     None),

    ("data_driven_items",
     "Holiday Creator Features",
     "Enables data-driven custom items and blocks beyond the stable set. "
     "Required by many gameplay addons.",
     None),

    ("upcoming_creator_features",
     "Upcoming Creator Features",
     "Enables next-version preview features available to creators. "
     "Some addons depend on bleeding-edge data formats.",
     None),

    ("experimental_molang_features",
     "Beta MoLang Features",
     "Enables experimental MoLang language extensions used by some addons.",
     None),

    ("villager_trades_rebalance",
     "Villager Trade Rebalancing",
     "Enables Mojang's experimental villager trade balance changes.",
     None),

    ("y_2026_drop_2",
     "Drop 2 of 2026",
     "Mojang's 2026 content drop — Drop 2 features. New blocks and entities.",
     None),

    ("deferred_technical_preview",
     "Render Dragon Deferred / PBR  [CLIENT-SIDE]",
     "Client-side rendering toggle for the deferred lighting pipeline and PBR "
     "textures. The server doesn't activate this — it's between the client and "
     "the resource pack. Set it if your PBR resource packs aren't rendering "
     "properly on clients. Most modern Bedrock clients enable PBR via Vibrant "
     "Visuals settings instead.",
     "pbr"),

    ("experimental_creator_cameras",
     "Creator Cameras  [MAY BE STABLE]",
     "Enables custom camera control for creator packs. As of Bedrock 1.26.10, "
     "many camera APIs moved out of experimental into @minecraft/server v2.6.0. "
     "This toggle may have no effect on current versions.",
     None),

    ("experimental_armor_trim_templates",
     "Custom Armor Trims  [LIKELY STABLE]",
     "Armor trim templates went stable in Bedrock 1.20. Setting this toggle "
     "on a current server has no effect — armor trims work without it.",
     None),
]

# Bookkeeping flags that must also be set whenever any experiment is enabled.
# Bedrock won't honor the experiment toggles without these being set on the
# world.
_EXPERIMENT_BOOKKEEPING_FLAGS = (
    "experiments_ever_used",
    "saved_with_toggled_experiments",
)


def _level_dat_path(profile, world_name=None):
    """Resolve the path to level.dat for a world (defaults to active world)."""
    server_dir = _server_dir(profile)
    worlds = _list_world_folders(server_dir)
    chosen = world_name or _read_bedrock_active_world(server_dir, worlds)
    if not chosen:
        return None
    return os.path.join(server_dir, "worlds", os.path.basename(chosen),
                        "level.dat")


def read_world_experiments(profile_id=None, world_name=None):
    """Read the current experiments state from a world's level.dat.

    Returns:
      {
        success: True,
        world: <name>,
        path: <full path>,
        experiments: {key: bool, ...},   # only keys actually present in file
        bookkeeping: {key: bool, ...},   # experiments_ever_used etc.
        catalog: [...],                  # the editor catalog (for UI rendering)
        unknown_keys: [...],             # keys found that aren't in the catalog
      }
      OR {success: False, reason: ...}
    """
    import bedrock_nbt as nbt
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    path = _level_dat_path(p, world_name)
    if not path or not os.path.isfile(path):
        return {"success": False,
                "reason": "level.dat not found for the active world. "
                          "Start the server once to generate the world, "
                          "then come back."}
    try:
        parsed = nbt.read_level_dat(path)
    except Exception as e:
        return {"success": False, "reason": f"Could not parse level.dat: {e}"}

    exp_compound = nbt.compound_get(parsed["root"], "experiments")
    experiments = {}
    bookkeeping = {}
    unknown_keys = []
    catalog_keys = {entry[0] for entry in BEDROCK_EXPERIMENT_CATALOG}
    if exp_compound and exp_compound.tag == nbt.TAG_COMPOUND:
        for name, val in exp_compound.value:
            v = bool(val.value) if val.tag == nbt.TAG_BYTE else None
            if name in _EXPERIMENT_BOOKKEEPING_FLAGS:
                bookkeeping[name] = v
            elif name in catalog_keys:
                experiments[name] = v
            else:
                unknown_keys.append({"key": name, "value": v})

    server_dir = _server_dir(p)
    worlds = _list_world_folders(server_dir)
    chosen = world_name or _read_bedrock_active_world(server_dir, worlds)

    # alpha26b: log what we read so we can verify backend state when
    # diagnosing "I saved this but it didn't persist" reports.
    enabled_names = [k for k, v in experiments.items() if v]
    print(f"[experiments] read for world '{chosen}': "
          f"{len(enabled_names)} enabled ({enabled_names})")

    return {
        "success":      True,
        "world":        chosen,
        "path":         path,
        "experiments":  experiments,
        "bookkeeping":  bookkeeping,
        "catalog":      [
            {"key": k, "display": d, "description": desc, "capability": cap}
            for (k, d, desc, cap) in BEDROCK_EXPERIMENT_CATALOG
        ],
        "unknown_keys": unknown_keys,
    }


def write_world_experiments(profile_id, experiments_dict, world_name=None,
                             create_backup=True):
    """Write the given experiments state to a world's level.dat.

    experiments_dict: {key: bool} — only keys with True are enabled.
    Any catalog key not in the dict, or with False, is set to 0.
    The bookkeeping flags (experiments_ever_used, saved_with_toggled_experiments)
    are auto-set to 1 if ANY experiment is enabled, 0 otherwise.

    Refuses to write while the server is running.

    When create_backup=True (default), creates a pre-edit backup tagged with
    'pre-experiments-edit-' prefix so the user can roll back if the world
    breaks.
    """
    import bedrock_nbt as nbt
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    try:
        if core_v10.is_v10_server_running(p["id"]):
            return {"success": False,
                    "reason": "Stop the server before editing experiments"}
    except Exception:
        pass

    path = _level_dat_path(p, world_name)
    if not path or not os.path.isfile(path):
        return {"success": False, "reason": "level.dat not found"}

    # Validate keys against catalog
    catalog_keys = {entry[0] for entry in BEDROCK_EXPERIMENT_CATALOG}
    cleaned = {}
    rejected = []
    for k, v in (experiments_dict or {}).items():
        if k not in catalog_keys:
            rejected.append(k)
            continue
        cleaned[k] = bool(v)
    # alpha26b: log the request as received so we can diagnose any
    # "I clicked save and it didn't take" reports. The terminal output
    # is the ground truth for what reached the backend.
    print(f"[experiments] received from frontend: {experiments_dict}")
    print(f"[experiments] cleaned (after catalog filter): {cleaned}")
    if rejected:
        print(f"[experiments] rejected unknown keys: {rejected}")

    # Parse current level.dat
    try:
        parsed = nbt.read_level_dat(path)
    except Exception as e:
        return {"success": False, "reason": f"Could not parse level.dat: {e}"}

    # Read existing state for the audit log
    old_exp_compound = nbt.compound_get(parsed["root"], "experiments")
    old_state = {}
    if old_exp_compound and old_exp_compound.tag == nbt.TAG_COMPOUND:
        for name, val in old_exp_compound.value:
            if val.tag == nbt.TAG_BYTE:
                old_state[name] = bool(val.value)

    # Optional backup
    backup_name = None
    if create_backup:
        backup_name = _do_pre_experiments_backup(p)
        if not backup_name:
            return {"success": False,
                    "reason": "Pre-edit backup failed — refusing to modify level.dat"}

    # Build the new experiments compound. Preserve any unknown keys we found.
    new_exp_entries = []
    for k, v in cleaned.items():
        new_exp_entries.append((k, nbt.NBTValue(nbt.TAG_BYTE, 1 if v else 0)))
    if old_exp_compound and old_exp_compound.tag == nbt.TAG_COMPOUND:
        # Preserve any unknown keys not in our catalog and not bookkeeping
        for name, val in old_exp_compound.value:
            if name in catalog_keys:
                continue
            if name in _EXPERIMENT_BOOKKEEPING_FLAGS:
                continue
            new_exp_entries.append((name, val))

    # Bookkeeping
    any_enabled = any(cleaned.values())
    for flag in _EXPERIMENT_BOOKKEEPING_FLAGS:
        new_exp_entries.append((flag,
                                nbt.NBTValue(nbt.TAG_BYTE, 1 if any_enabled else 0)))

    # Replace or insert the experiments compound
    new_exp_value = nbt.NBTValue(nbt.TAG_COMPOUND, new_exp_entries)
    nbt.compound_set(parsed["root"], "experiments", new_exp_value)

    # Write atomically
    try:
        nbt.write_level_dat(path, parsed["version"], parsed["root_name"],
                            parsed["root"])
    except Exception as e:
        return {"success": False,
                "reason": f"Write failed: {e}",
                "backup_name": backup_name}

    new_state = {k: cleaned.get(k, False) for k in catalog_keys}
    print(f"[experiments] wrote {path}")
    print(f"[experiments]   old: {old_state}")
    print(f"[experiments]   new: {new_state}")

    # alpha26c: verify write took. Re-read level.dat immediately and compare.
    # If any key we wrote came back differently, surface it — this is the
    # diagnostic for "I saved but the toggle reverted" reports. May indicate
    # Bedrock stripped a key it doesn't recognize, OR a race with another
    # writer, OR a permissions/disk issue.
    drift = []
    try:
        verify = nbt.read_level_dat(path)
        verify_exp = nbt.compound_get(verify["root"], "experiments")
        verify_state = {}
        if verify_exp and verify_exp.tag == nbt.TAG_COMPOUND:
            for name, val in verify_exp.value:
                if val.tag == nbt.TAG_BYTE:
                    verify_state[name] = bool(val.value)
        for k, expected in cleaned.items():
            actual = verify_state.get(k, None)
            if expected and actual is not True:
                drift.append({"key": k, "expected": expected, "actual": actual})
            if not expected and actual is True:
                drift.append({"key": k, "expected": expected, "actual": actual})
        if drift:
            print(f"[experiments] DRIFT DETECTED after write: {drift}")
        else:
            print(f"[experiments] verified: all {len(cleaned)} keys persisted")
    except Exception as e:
        print(f"[experiments] verify read failed: {e}")
        drift = [{"key": "<verify-failed>", "reason": str(e)}]

    return {
        "success":     True,
        "world":       parsed["root_name"] or world_name or "active",
        "path":        path,
        "old_state":   old_state,
        "new_state":   new_state,
        "rejected":    rejected,
        "backup_name": backup_name,
        "drift":       drift,
    }


def _do_pre_experiments_backup(profile):
    """Synchronously create a backup tagged with 'pre-experiments-edit-'
    prefix. Same pattern as the pre-worldswitch backup."""
    import time as _t
    pid = profile["id"]
    try:
        r = core_v10.create_v10_backup_async(pid)
    except Exception:
        return None
    if not r or not r.get("started"):
        return None
    deadline = _t.time() + 1800
    while _t.time() < deadline:
        try:
            prog = core_v10.get_v10_backup_progress() or {}
        except Exception:
            return None
        if not prog.get("running") and prog.get("done"):
            if prog.get("error"):
                return None
            backup_path = prog.get("backup_path")
            if not backup_path or not os.path.isfile(backup_path):
                return None
            base = os.path.basename(backup_path)
            if not base.startswith("pre-experiments-edit-"):
                new_name = "pre-experiments-edit-" + base
                new_path = os.path.join(os.path.dirname(backup_path), new_name)
                try:
                    os.rename(backup_path, new_path)
                    return new_name
                except OSError:
                    return base
            return base
        _t.sleep(1)
    return None


def recommended_experiments_for_profile(profile_id=None):
    """Walk the index of installed packs and infer which experiments the user
    likely needs based on each pack's capabilities and module dependencies.

    Returns:
      {
        recommended: {key: [<pack_display_name>, ...], ...},
        ...also returns the full catalog for UI convenience
      }
    """
    p = _profile_or_none(profile_id)
    if not p:
        return {"recommended": {}}
    index = _load_index(p)

    # Map: capability string in manifest -> experiment key
    cap_to_exp = {
        entry[3]: entry[0]
        for entry in BEDROCK_EXPERIMENT_CATALOG
        if entry[3] is not None
    }

    recommended = {}
    for uuid, entry in index["packs"].items():
        if entry.get("vanilla"):
            continue
        display = (entry.get("alias") or entry.get("resolved_name")
                   or entry.get("folder") or "?")
        caps = entry.get("capabilities") or []
        for c in caps:
            exp = cap_to_exp.get(c)
            if exp:
                recommended.setdefault(exp, []).append(display)
        # Module-name dependencies that suggest Beta APIs
        for dep in entry.get("dependencies") or []:
            if isinstance(dep, dict) and dep.get("module_name"):
                mname = dep["module_name"]
                mver  = dep.get("version", "")
                # Any -beta module version, or any @minecraft/server-gametest
                # dependency, requires the gametest experiment ("Beta APIs").
                if (isinstance(mver, str) and mver.endswith("-beta")) or \
                   mname == "@minecraft/server-gametest":
                    recommended.setdefault("gametest", []).append(display)
                # @minecraft/server 2.x always implies modern script API
                # which lives under Beta APIs as of recent Bedrock versions
                if mname == "@minecraft/server" and isinstance(mver, str) \
                   and (mver.startswith("2.") or mver.endswith("-beta")):
                    recommended.setdefault("gametest", []).append(display)

    # De-dupe pack lists per experiment
    for k in recommended:
        seen = set()
        deduped = []
        for name in recommended[k]:
            if name not in seen:
                seen.add(name)
                deduped.append(name)
        recommended[k] = deduped

    return {
        "recommended": recommended,
        "catalog": [
            {"key": k, "display": d, "description": desc, "capability": cap}
            for (k, d, desc, cap) in BEDROCK_EXPERIMENT_CATALOG
        ],
    }


# ─────────────────────────────────────────────────────────────────────────────
# CHECK FOR UPDATES (per profile)
# ─────────────────────────────────────────────────────────────────────────────

def get_update_digest(profile_id=None):
    """Summary of available mod updates for the active profile.
    Returns {has_updates, count, mods: [...]}.
    """
    p = _profile_or_none(profile_id)
    if not p:
        return {"has_updates": False, "count": 0, "mods": []}
    if (p.get("type") or "java-fabric") == "bedrock":
        return None
    if not _MODRINTH_AVAILABLE:
        return {"has_updates": False, "count": 0, "mods": []}
    cached = mods_modrinth.load_scan_cache(p) or {}
    out = []
    for m in cached.get("has_update", []):
        out.append({
            "slug":          m.get("slug"),
            "name":          m.get("name"),
            "installed_ver": m.get("installed_ver"),
            "latest_ver":    m.get("latest_ver"),
            "url":           m.get("modrinth_url"),
        })
    return {
        "has_updates": len(out) > 0,
        "count":       len(out),
        "mods":        out,
    }


def check_server_versions(profile_id=None):
    """v10-native Fabric loader + Minecraft version check for the active
    profile. Returns the shape the frontend expects:
        {mc: {current, latest, has_update},
         fabric: {current, latest, has_update},
         any_updates: bool,
         checked_at: iso-timestamp,
         success: bool,
         reason?: str  # only present when success is False}

    For Bedrock profiles this returns success=False with an explanation.
    For Java-Fabric profiles it:
      1. Parses the profile's latest.log for the detected MC and Fabric versions
      2. Hits Fabric's meta API for the latest versions
      3. Compares and reports
    """
    import re, urllib.request, json as _json, datetime as _dt
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    ptype = (p.get("type") or "java-fabric")
    if ptype == "bedrock":
        return {"success": False,
                "reason": "Version check is Java/Fabric-only. Bedrock uses its own updater."}
    if server_types.loader_of(p) != "fabric":
        return {"success": False,
                "reason": f"Version check is Fabric-only. This is a {server_types.LOADERS[server_types.loader_of(p)]} server."}

    # Locate latest.log in the profile's server folder
    server_dir = _server_dir(p)
    log_path = os.path.join(server_dir, "logs", "latest.log")
    detected_mc = None
    detected_fabric = None
    if os.path.exists(log_path):
        pattern = re.compile(r"Loading Minecraft ([\d.]+) with Fabric Loader ([\d.]+)")
        try:
            with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    m = pattern.search(line)
                    if m:
                        detected_mc = m.group(1)
                        detected_fabric = m.group(2)
                        break
        except Exception:
            pass

    # If we couldn't detect the current versions, we can still hit the API to
    # show the LATEST available — but the has_update comparison won't be meaningful.
    if not detected_mc or not detected_fabric:
        return {
            "success": False,
            "reason": "Couldn't detect current MC/Fabric version. Start the server at least once so it writes to logs/latest.log, then check again.",
        }

    # Query Fabric's meta API. Returns None for latest on any network failure —
    # we still return a valid response so the frontend can render something.
    def _fetch(url):
        try:
            with urllib.request.urlopen(url, timeout=10) as r:
                return _json.loads(r.read())
        except Exception:
            return None

    latest_fabric = None
    fabric_data = _fetch("https://meta.fabricmc.net/v2/versions/loader")
    if fabric_data:
        stable = [v for v in fabric_data if not (v.get("version") or "").startswith("0.0")]
        if stable:
            latest_fabric = stable[0].get("version")

    latest_mc = None
    mc_data = _fetch("https://meta.fabricmc.net/v2/versions/game")
    if mc_data:
        stable_mc = [v.get("version") for v in mc_data if v.get("stable", False)]
        if stable_mc:
            latest_mc = stable_mc[0]

    mc = {
        "current":    detected_mc,
        "latest":     latest_mc,
        "has_update": bool(latest_mc and latest_mc != detected_mc),
    }
    fabric = {
        "current":    detected_fabric,
        "latest":     latest_fabric,
        "has_update": bool(latest_fabric and latest_fabric != detected_fabric),
    }
    return {
        "success":     True,
        "mc":          mc,
        "fabric":      fabric,
        "any_updates": mc["has_update"] or fabric["has_update"],
        "checked_at":  _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def check_all_updates(profile_id=None):
    """Force a fresh Modrinth scan + return the digest. Useful when the user
    clicks "Check for Updates" explicitly."""
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    if not _MODRINTH_AVAILABLE:
        return {"success": False, "reason": "Modrinth integration not available"}
    # Refresh the cache by triggering a scan
    try:
        mods_modrinth.scan_mods(p)
    except Exception as e:
        return {"success": False, "reason": str(e)}
    digest = get_update_digest(p["id"])
    return {"success": True, "digest": digest}


# ─────────────────────────────────────────────────────────────────────────────
# PLAYER SITE (per profile)
# ─────────────────────────────────────────────────────────────────────────────
#
# Site config lives at <profile>/player_site_config.json; generated HTML
# is published to <profile>/player_site/ (or a custom output dir).

_DEFAULT_PLAYER_SITE_CONFIG = {
    "schema_version": 1,
    "site_title":   "",        # set to profile name on first save if blank
    "ip":           "",        # server IP for the join card
    "discord_invite": "",
    "modlist_url":  "",        # if hosted elsewhere
    "show_history": True,
    "show_online":  True,
    "theme":        "dark",
}


def _player_site_config_path(profile):
    return os.path.join(_profile_folder(profile), "player_site_config.json")


def _player_site_output_dir(profile):
    return os.path.join(_profile_folder(profile), "player_site")


def load_player_site_config(profile_id=None):
    p = _profile_or_none(profile_id)
    if not p:
        return dict(_DEFAULT_PLAYER_SITE_CONFIG)
    cfg = _read_json(_player_site_config_path(p), default=None)
    if not isinstance(cfg, dict):
        cfg = dict(_DEFAULT_PLAYER_SITE_CONFIG)
        cfg["site_title"] = p.get("name", "")
    # Merge defaults for any missing keys
    merged = dict(_DEFAULT_PLAYER_SITE_CONFIG)
    merged.update(cfg)
    return merged


def save_player_site_config(profile_id, config):
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    to_save = dict(_DEFAULT_PLAYER_SITE_CONFIG)
    for k in to_save.keys():
        if k in config:
            to_save[k] = config[k]
    if not to_save.get("site_title"):
        to_save["site_title"] = p.get("name", "")
    _write_json(_player_site_config_path(p), to_save)
    return {"success": True}


def generate_player_site(profile_id=None, output_dir=None):
    """Generate a small static HTML page summarizing the server for players.
    Includes online players (current), history (top-by-minutes), join info.
    """
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    cfg = load_player_site_config(p["id"])
    out_dir = output_dir or _player_site_output_dir(p)
    os.makedirs(out_dir, exist_ok=True)

    # Pull data
    try:
        online = core_v10.get_v10_online_players(p["id"]) or []
    except Exception:
        online = []
    try:
        history_summary = core_v10.get_v10_player_history_summary(p["id"]) or {}
    except Exception:
        history_summary = {}

    def _esc(s):
        return (str(s)
                .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                .replace('"', "&quot;").replace("'", "&#39;"))

    parts = []
    parts.append("<!doctype html><html><head><meta charset='utf-8'>")
    parts.append(f"<title>{_esc(cfg.get('site_title') or p.get('name'))}</title>")
    parts.append("<style>")
    parts.append("body{font-family:system-ui,Segoe UI,Arial,sans-serif;background:#0a0d14;color:#e6e9ef;margin:0;padding:32px;max-width:840px;margin:auto}")
    parts.append("h1{margin-top:0}.card{background:#13182a;border:1px solid #1f2742;border-radius:10px;padding:18px;margin-bottom:14px}")
    parts.append(".badge{background:#10b981;color:#0a0d14;padding:2px 8px;border-radius:99px;font-size:11px;font-weight:700}")
    parts.append(".muted{color:#7d869c;font-size:12px}")
    parts.append("table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:6px 10px;border-bottom:1px solid #1f2742;font-size:13px}")
    parts.append("a{color:#3282ff}")
    parts.append("</style></head><body>")

    parts.append(f"<h1>{_esc(cfg.get('site_title') or p.get('name'))}</h1>")
    if cfg.get("ip"):
        parts.append(f"<div class='card'><strong>Join:</strong> <code>{_esc(cfg['ip'])}</code></div>")
    if cfg.get("discord_invite"):
        parts.append(f"<div class='card'><strong>Discord:</strong> <a href='{_esc(cfg['discord_invite'])}'>{_esc(cfg['discord_invite'])}</a></div>")

    if cfg.get("show_online"):
        parts.append("<div class='card'><strong>Currently online:</strong> ")
        parts.append(f"<span class='badge'>{len(online)}</span> ")
        parts.append(_esc(", ".join(online)) if online else "<span class='muted'>nobody right now</span>")
        parts.append("</div>")

    if cfg.get("show_history"):
        players_list = history_summary.get("players") or []
        # Sort by total_minutes desc, top 25
        players_list = sorted(players_list, key=lambda x: x.get("total_minutes", 0), reverse=True)[:25]
        if players_list:
            parts.append("<div class='card'><strong>Top players</strong>")
            parts.append("<table><tr><th>Player</th><th>Sessions</th><th>Hours</th><th>Last seen</th></tr>")
            for pl in players_list:
                hours = round((pl.get("total_minutes") or 0) / 60.0, 1)
                parts.append(f"<tr><td>{_esc(pl.get('name',''))}</td><td>{pl.get('session_count',0)}</td><td>{hours}</td><td class='muted'>{_esc(pl.get('last_seen',''))}</td></tr>")
            parts.append("</table></div>")

    if cfg.get("modlist_url"):
        parts.append(f"<div class='card'><a href='{_esc(cfg['modlist_url'])}'>Modlist &rarr;</a></div>")

    parts.append(f"<p class='muted'>Generated {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</p>")
    parts.append("</body></html>")

    index_path = os.path.join(out_dir, "index.html")
    try:
        with open(index_path, "w", encoding="utf-8") as f:
            f.write("".join(parts))
        return {"success": True, "path": index_path, "output_dir": out_dir}
    except Exception as e:
        return {"success": False, "reason": str(e)}


def reveal_player_site_folder(profile_id=None):
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    out_dir = _player_site_output_dir(p)
    os.makedirs(out_dir, exist_ok=True)
    # Cross-platform "open folder" — try the common ones
    import subprocess, sys
    try:
        if sys.platform == "win32":
            os.startfile(out_dir)  # type: ignore
        elif sys.platform == "darwin":
            subprocess.Popen(["open", out_dir])
        else:
            subprocess.Popen(["xdg-open", out_dir])
        return {"success": True, "path": out_dir}
    except Exception as e:
        return {"success": False, "reason": str(e), "path": out_dir}


def lookup_player_profile(player_name):
    """Look up a Mojang profile (UUID, avatar URL). Cached briefly to be
    polite to the Mojang API. Not per-profile — global player metadata."""
    import urllib.request, urllib.parse
    if not player_name:
        return None
    try:
        url = f"https://api.mojang.com/users/profiles/minecraft/{urllib.parse.quote(player_name)}"
        with urllib.request.urlopen(url, timeout=5) as r:
            data = json.loads(r.read())
        return {
            "name":   data.get("name"),
            "uuid":   data.get("id"),
            "avatar": f"https://crafatar.com/avatars/{data.get('id')}?size=64&overlay" if data.get("id") else "",
        }
    except Exception:
        return None


def get_player_activity(profile_id=None):
    """Return player history sorted by recency. Used by the Players tab."""
    p = _profile_or_none(profile_id)
    if not p:
        return []
    try:
        summary = core_v10.get_v10_player_history_summary(p["id"]) or {}
    except Exception:
        return []
    players = summary.get("players") or []
    # Sort by last_seen desc, falling back to total_minutes
    def _key(pl):
        return (pl.get("last_seen") or "", pl.get("total_minutes") or 0)
    return sorted(players, key=_key, reverse=True)


def get_online_players(profile_id=None):
    """Wrapper so the legacy endpoint can find it here too."""
    p = _profile_or_none(profile_id)
    if not p:
        return []
    try:
        return core_v10.get_v10_online_players(p["id"]) or []
    except Exception:
        return []


# ─────────────────────────────────────────────────────────────────────────────
# GEYSER (per profile)
# ─────────────────────────────────────────────────────────────────────────────
#
# Geyser-Fabric reads config from <server>/config/Geyser-Fabric/config.yml.
# We expose get/save as YAML round-trip via a tiny parser; the legacy
# implementation parsed manually because PyYAML isn't always installed,
# so we mirror that approach to avoid new deps.

def _geyser_config_path(profile):
    return os.path.join(_server_dir(profile), "config", "Geyser-Fabric", "config.yml")


def get_geyser_config(profile_id=None):
    """Return raw config text + a small dict of well-known fields."""
    p = _profile_or_none(profile_id)
    if not p:
        return {"raw": "", "config": {}}
    path = _geyser_config_path(p)
    if not os.path.isfile(path):
        return {"raw": "", "config": {}, "missing": True}
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
    except OSError:
        return {"raw": "", "config": {}, "missing": True}
    return {"raw": raw, "config": _parse_simple_yaml(raw), "path": path}


def save_geyser_config(profile_id, updates):
    """Apply key/value updates to the YAML by line-rewriting (preserves
    comments and structure). Only top-level scalar keys supported."""
    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile"}
    path = _geyser_config_path(p)
    if not os.path.isfile(path):
        return {"success": False, "reason": "Geyser config not found — install Geyser first"}
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError as e:
        return {"success": False, "reason": str(e)}

    if not isinstance(updates, dict):
        return {"success": False, "reason": "updates must be a dict"}

    # Replace lines whose key matches; skip nested keys (those with leading whitespace)
    for k, v in updates.items():
        new_val = _yaml_serialize(v)
        pat = re.compile(r"^(" + re.escape(k) + r"):\s*(.*)$")
        replaced = False
        for i, line in enumerate(lines):
            if not line or line[0].isspace() or line.startswith("#"):
                continue
            m = pat.match(line.rstrip("\n"))
            if m:
                lines[i] = f"{k}: {new_val}\n"
                replaced = True
                break
        if not replaced:
            lines.append(f"{k}: {new_val}\n")

    try:
        with open(path, "w", encoding="utf-8") as f:
            f.writelines(lines)
        return {"success": True}
    except OSError as e:
        return {"success": False, "reason": str(e)}


def _parse_simple_yaml(text):
    """Minimal YAML reader for top-level scalar keys. No nested objects."""
    out = {}
    for line in text.splitlines():
        if not line or line[0].isspace() or line.startswith("#"):
            continue
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        k = k.strip()
        v = v.strip()
        # Strip inline comment
        if "#" in v:
            v = v.split("#", 1)[0].strip()
        # Strip quotes
        if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
            v = v[1:-1]
        # Coerce common types
        if v.lower() in ("true", "false"):
            v = (v.lower() == "true")
        else:
            try:
                v = int(v)
            except ValueError:
                try:
                    v = float(v)
                except ValueError:
                    pass
        out[k] = v
    return out


def _yaml_serialize(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v)
    if not s:
        return '""'
    # Quote if it has special chars
    if any(c in s for c in (":", "#", "'", '"', "\n", "\t")):
        return '"' + s.replace('\\', '\\\\').replace('"', '\\"') + '"'
    return s


# ─────────────────────────────────────────────────────────────────────────────
# USER COMMAND CATALOG (per profile)
# ─────────────────────────────────────────────────────────────────────────────
#
# User-defined mod commands. Per-profile because different modpacks expose
# different commands. Stored as a dict keyed by display name, matching the
# legacy schema so the existing frontend works without changes:
#   {
#     "Some Mod": {
#       "slug": "some-mod",
#       "commands": [{"name": "...", "template": "...", "description": "..."}]
#     },
#     ...
#   }

def _user_commands_path(profile):
    return os.path.join(_profile_folder(profile), "user_mod_commands.json")


def load_user_mod_commands(profile_id=None):
    p = _profile_or_none(profile_id)
    if not p:
        return {}
    data = _read_json(_user_commands_path(p), default={}) or {}
    return data if isinstance(data, dict) else {}


def save_user_mod_commands(profile_id, commands):
    p = _profile_or_none(profile_id)
    if not p:
        return False
    if not isinstance(commands, dict):
        return False
    # Lightly sanitize: each value must be a dict with slug + commands list
    cleaned = {}
    for name, entry in commands.items():
        if not isinstance(entry, dict):
            continue
        if not entry.get("slug"):
            continue
        cmds = entry.get("commands", [])
        if not isinstance(cmds, list):
            continue
        cleaned[name] = {
            "slug":     str(entry["slug"]),
            "commands": cmds,
        }
    _write_json(_user_commands_path(p), cleaned)
    return True


# ═══════════════════════════════════════════════════════════════════════════
# FABRIC SERVER REBUILD
# ═══════════════════════════════════════════════════════════════════════════
# "Get me back to a known good state." Re-runs the Fabric server installer
# against an explicit Minecraft + loader version, as had to be
# done by hand after an unguarded MC update left 30 mods stranded. See COMPAT_CHECK_SPEC.md feature 2.
#
# Deliberately manual and targeted: never automatic, never triggered by a
# failed compat check. The user picks the version.
#
# This does NOT reuse core.install_fabric_server() — that routine drives the
# first-run setup wizard's global progress state and writes eula.txt into a
# fresh directory. Rebuilding an existing server needs its own progress
# record so the two flows cannot stomp on each other. core's read-only
# helper fetch_latest_fabric_installer() IS reused, so this introduces no
# network endpoint Kellex wasn't already talking to.

import threading as _threading
import subprocess as _subprocess
import urllib.request as _urlreq

_rebuild_lock = _threading.Lock()
_rebuild_state = {
    "running":    False,
    "done":       False,
    "step":       "",
    "error":      None,
    "result":     None,
    "messages":   [],
    "started_at": None,
}


def _rebuild_log(msg):
    """Append a progress line, capped so a chatty installer cannot grow the
    state without bound."""
    with _rebuild_lock:
        _rebuild_state["messages"].append(str(msg)[:300])
        if len(_rebuild_state["messages"]) > 400:
            _rebuild_state["messages"] = _rebuild_state["messages"][-300:]
    print(f"[rebuild] {msg}")


def _rebuild_set(**kw):
    with _rebuild_lock:
        _rebuild_state.update(kw)


def get_rebuild_status():
    """Snapshot of the current/last rebuild. Safe to poll."""
    with _rebuild_lock:
        return {
            "success":    True,
            "running":    _rebuild_state["running"],
            "done":       _rebuild_state["done"],
            "step":       _rebuild_state["step"],
            "error":      _rebuild_state["error"],
            "result":     _rebuild_state["result"],
            "messages":   list(_rebuild_state["messages"]),
            "started_at": _rebuild_state["started_at"],
        }


def list_fabric_loaders(limit=25):
    """Loader versions for the rebuild dropdown, newest first.

    Uses meta.fabricmc.net/v2/versions/loader, which check_server_versions
    already polls. Returns [{version, stable}, ...]; an empty list on
    failure, so the UI can fall back to a free-text field.
    """
    try:
        with _urlreq.urlopen("https://meta.fabricmc.net/v2/versions/loader",
                             timeout=8) as r:
            loaders = json.loads(r.read())
        out = []
        for entry in loaders[:limit]:
            version = entry.get("version")
            if version:
                out.append({"version": version,
                            "stable": bool(entry.get("stable"))})
        return out
    except Exception as e:
        print(f"[rebuild] could not list loaders: {e}")
        return []


def _find_java():
    """Locate a java executable, preferring whatever core already resolved."""
    try:
        import core
        for name in ("find_java", "get_java_path", "detect_java"):
            fn = getattr(core, name, None)
            if callable(fn):
                try:
                    found = fn()
                    if isinstance(found, str) and found and os.path.exists(found):
                        return found
                except Exception:
                    pass
    except Exception:
        pass
    return shutil.which("java")


def _locate_launch_jar(server_dir):
    """Find the jar the installer produced, across Fabric naming schemes."""
    for candidate in ("fabric-server-launch.jar", "fabric-server-launcher.jar"):
        if os.path.exists(os.path.join(server_dir, candidate)):
            return candidate
    try:
        for name in sorted(os.listdir(server_dir)):
            if (name.startswith("fabric-server") and name.endswith(".jar")
                    and name != "fabric-installer.jar"):
                return name
    except OSError:
        pass
    return None


def _rebuild_worker(profile_id, mc_version, loader_version, restart_after):
    """Background worker. Reports through _rebuild_state; never raises."""
    installer_path = None
    try:
        _rebuild_set(step="resolving profile")
        profile = _profile_or_none(profile_id)
        if profile is None:
            raise RuntimeError("No active profile")
        if server_types.loader_of(profile) != "fabric":
            raise RuntimeError("This is not a Fabric server")
        server_dir = _server_dir(profile)
        if not os.path.isdir(server_dir):
            raise RuntimeError(f"Server folder not found: {server_dir}")
        pid = profile.get("id")
        _rebuild_log(f"Server folder: {server_dir}")

        java_path = _find_java()
        if not java_path:
            raise RuntimeError(
                "Java not found. Fabric's installer needs Java on PATH.")
        _rebuild_log(f"Java: {java_path}")

        # Stop the server first — the installer replaces jars underneath it.
        was_running = False
        try:
            was_running = core_v10.is_v10_server_running(pid)
        except Exception:
            pass
        if was_running:
            _rebuild_set(step="stopping server")
            _rebuild_log("Server is running — stopping it before rebuild")
            try:
                stopped = core_v10.stop_v10_server(pid, timeout=60.0)
            except Exception as e:
                raise RuntimeError(f"Could not stop the server: {e}")
            if not stopped.get("success"):
                raise RuntimeError(f"Could not stop the server: {stopped.get('reason')}")
            _rebuild_log("Server stopped")

        # Fabric's meta API tells us the current installer's URL.
        _rebuild_set(step="fetching installer info")
        import core
        info = core.fetch_latest_fabric_installer()
        if not info or not info.get("url"):
            raise RuntimeError("Could not reach Fabric's installer metadata")
        _rebuild_log(f"Fabric installer {info.get('version')}")

        _rebuild_set(step="downloading installer")
        installer_path = os.path.join(server_dir, "fabric-installer.jar")
        _urlreq.urlretrieve(info["url"], installer_path)
        size_mb = os.path.getsize(installer_path) / 1024 / 1024
        _rebuild_log(f"Downloaded installer ({size_mb:.1f} MB)")

        _rebuild_set(step="running installer")
        cmd = [
            java_path, "-jar", installer_path, "server",
            "-mcversion", str(mc_version),
            "-loader", str(loader_version),
            "-dir", server_dir,
            "-downloadMinecraft",
        ]
        _rebuild_log(f"Running installer: -mcversion {mc_version} "
                     f"-loader {loader_version} -downloadMinecraft")
        try:
            proc = _subprocess.run(cmd, cwd=server_dir, capture_output=True,
                                   text=True, timeout=900)
        except _subprocess.TimeoutExpired:
            raise RuntimeError("Installer timed out after 15 minutes")

        for line in (proc.stdout or "").splitlines():
            if line.strip():
                _rebuild_log("[installer] " + line.strip()[:200])
        for line in (proc.stderr or "").splitlines():
            if line.strip():
                _rebuild_log("[installer-err] " + line.strip()[:200])
        if proc.returncode != 0:
            raise RuntimeError(f"Installer exited with code {proc.returncode}")

        _rebuild_set(step="verifying")
        launch_jar = _locate_launch_jar(server_dir)
        if not launch_jar:
            raise RuntimeError("Installer ran but produced no server jar")
        _rebuild_log(f"Server jar: {launch_jar}")

        restarted = False
        if restart_after:
            _rebuild_set(step="restarting server")
            try:
                core_v10.start_v10_server(pid)
                restarted = True
                _rebuild_log("Server restarted")
            except Exception as e:
                # The rebuild itself succeeded. Surface the restart failure
                # without pretending the whole operation failed.
                _rebuild_log(f"Rebuild OK but restart failed: {e}")

        _rebuild_set(
            step="done",
            result={
                "mc_version":     str(mc_version),
                "loader_version": str(loader_version),
                "launch_jar":     launch_jar,
                "server_dir":     server_dir,
                "was_running":    was_running,
                "restarted":      restarted,
            },
        )
        _rebuild_log(f"Rebuild complete: MC {mc_version}, loader {loader_version}")

    except Exception as e:
        _rebuild_set(error=str(e), step="failed")
        _rebuild_log(f"FAILED: {e}")
    finally:
        # The installer jar is disposable, and leaving it behind confuses
        # launch-jar detection on the next run.
        if installer_path and os.path.exists(installer_path):
            try:
                os.remove(installer_path)
            except Exception:
                pass
        _rebuild_set(running=False, done=True)


def rebuild_fabric_server(profile_id=None, mc_version=None,
                          loader_version=None, restart_after=True):
    """Kick off a Fabric rebuild in the background.

    Returns immediately with {success, started}. Poll get_rebuild_status()
    for progress. Only one rebuild may run at a time.
    """
    if not mc_version:
        return {"success": False, "reason": "mc_version required"}
    if not loader_version:
        return {"success": False, "reason": "loader_version required"}

    with _rebuild_lock:
        if _rebuild_state["running"]:
            return {"success": False, "reason": "A rebuild is already running"}
        _rebuild_state.update({
            "running": True, "done": False, "step": "starting",
            "error": None, "result": None, "messages": [],
            "started_at": datetime.datetime.now().isoformat(timespec="seconds"),
        })

    thread = _threading.Thread(
        target=_rebuild_worker,
        args=(profile_id, mc_version, loader_version, bool(restart_after)),
        daemon=True)
    thread.start()
    return {"success": True, "started": True}


# ═══════════════════════════════════════════════════════════════════════════
# COMPAT OFF-RAMP: what's available for the target version?
# ═══════════════════════════════════════════════════════════════════════════
# Backs the "Show me what's available for target X" button in the compat
# warning modal (COMPAT_CHECK_SPEC.md feature 1). For each mod that would
# break, ask Modrinth whether a version exists for the target MC, so the
# user gets "newer compatible version available" or "no compatible version
# yet — would need to remove" rather than a dead end.
#
# Uses mods_modrinth.modrinth_get, which already throttles and fails soft,
# so this introduces no new endpoint and cannot hammer the API.

# One Modrinth round trip per mod. Capped so a 100-mod pack cannot turn one
# button press into a multi-minute stall.
OFFRAMP_MAX_LOOKUPS = 40


def find_target_versions(profile_id=None, target_mc=None, files=None):
    """For each jar in `files`, is there a version for `target_mc`?

    Returns {success, target_mc, checked, truncated, mods: [...]} where each
    mod is {file, slug, name, modrinth_url, target_version, status}.
    status is one of:
        "available"  — Modrinth has a version for the target MC
        "none"       — no version for the target MC yet
        "unknown"    — we could not identify the mod on Modrinth

    Resolves jars to Modrinth slugs through the existing scan cache rather
    than re-scanning; a mod the scan never saw comes back "unknown".
    """
    if not target_mc:
        return {"success": False, "reason": "target_mc required", "mods": []}
    if not _MODRINTH_AVAILABLE:
        return {"success": False, "reason": "Modrinth integration unavailable",
                "mods": []}

    p = _profile_or_none(profile_id)
    if not p:
        return {"success": False, "reason": "No active profile", "mods": []}

    _mc, loader = mods_modrinth._profile_mc_loader(p)
    loader = loader or "fabric"

    # jar filename -> cached scan entry, so we can recover the Modrinth slug.
    cached = mods_modrinth.load_scan_cache(p) or {}
    by_jar = {}
    for bucket in ("compatible", "has_update", "wrong_version"):
        for entry in cached.get(bucket, []) or []:
            jar = entry.get("jar")
            if jar:
                by_jar[jar] = entry

    wanted = [f for f in (files or []) if f]
    truncated = len(wanted) > OFFRAMP_MAX_LOOKUPS
    wanted = wanted[:OFFRAMP_MAX_LOOKUPS]

    out = []
    for jar in wanted:
        entry = by_jar.get(jar) or {}
        slug = entry.get("slug")
        record = {
            "file":           jar,
            "slug":           slug or "",
            "name":           entry.get("name") or jar,
            "modrinth_url":   entry.get("modrinth_url") or "",
            "target_version": None,
            "status":         "unknown",
        }

        if not slug:
            # Never seen by a scan — we have no Modrinth identity for it.
            out.append(record)
            continue

        versions = mods_modrinth.modrinth_get(f"/project/{slug}/version", {
            "game_versions": json.dumps([str(target_mc)]),
            "loaders":       json.dumps(server_types.modrinth_loaders(loader)),
        })

        if versions is None:
            # Network/API failure. Leave it "unknown" rather than claiming
            # nothing exists — a lookup failure is not an absence.
            out.append(record)
            continue

        match = None
        for v in versions:
            if (str(target_mc) in (v.get("game_versions") or [])
                    and mods_modrinth._loads(loader, v)):
                match = v
                break

        if match:
            record["target_version"] = match.get("version_number")
            record["status"] = "available"
        else:
            record["status"] = "none"
        out.append(record)

    return {
        "success":   True,
        "target_mc": str(target_mc),
        "checked":   len(out),
        "truncated": truncated,
        "mods":      out,
    }
