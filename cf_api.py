"""
CurseForge API client (1.0+) — for checking and installing pack updates.

This module wraps the CurseForge "Eternal API" so the manager can check
for newer versions of installed Bedrock packs and download them.

Auth: requires a per-user API key from https://console.curseforge.com/.
The key is stored in app_settings.json under "curseforge_api_key" and
loaded on demand. Without a key, every function in this module raises
CurseForgeNotConfigured — callers should check is_configured() first
and surface a clean "Add an API key in Settings" message in the UI.

Game IDs (constants below):
  MINECRAFT_GAME_ID = 78022 — "Minecraft Bedrock". Java is 432, and holds no Bedrock add-ons

Class IDs for filtering Bedrock content:
  Discovered empirically the first time the user searches. The API
  returns a categories endpoint per game; we filter to the ones whose
  slug starts with "bc-" or "bedrock-" or whose URL contains
  "/minecraft-bedrock/" to identify Bedrock-specific classes.

Rate limiting: CurseForge is moderately aggressive. We cache:
  - search results for 5 minutes
  - mod details / file lists for 15 minutes
The caches are in-process (dict + timestamp); fine for a single-user
desktop tool.

Redistribution rights: some mods set "allowModDistribution": false. For
those the file objects come back with downloadUrl=null. In that case the
manager cannot auto-install — it must point the user at the CurseForge
website to download manually, then use the existing .mcpack upload flow.
"""

import os
import time
import json
import urllib.request
import urllib.parse
import urllib.error

MINECRAFT_GAME_ID = 78022

# CurseForge API base. Production endpoint; not configurable.
_API_BASE = "https://api.curseforge.com"

# Cache TTLs in seconds.
_SEARCH_TTL = 300        # 5 min
_MOD_DETAIL_TTL = 900    # 15 min
_FILES_TTL = 900         # 15 min

# Simple in-process cache. Key → (expires_at, value).
_cache = {}


class CurseForgeError(Exception):
    """Generic error from the CurseForge API call (HTTP failure, parse error, etc)."""
    pass


class CurseForgeNotConfigured(CurseForgeError):
    """Raised when an API call is attempted but no API key has been saved."""
    pass


class CurseForgeRateLimited(CurseForgeError):
    """Raised on HTTP 429. Includes a retry_after seconds field when known."""
    def __init__(self, msg, retry_after=None):
        super().__init__(msg)
        self.retry_after = retry_after


class CurseForgeUnauthorized(CurseForgeError):
    """Raised on HTTP 401/403. Usually a bad or revoked API key."""
    pass


# ────────────────────────────────────────────────────────────────────────────
# Key storage
# ────────────────────────────────────────────────────────────────────────────

def _load_api_key():
    """Read the saved API key from app_settings.json, or return None."""
    try:
        import core
        path = os.path.join(core.USER_DATA_DIR, "app_settings.json")
        if not os.path.isfile(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            settings = json.load(f)
        key = (settings.get("curseforge_api_key") or "").strip()
        return key or None
    except Exception:
        return None


def _save_api_key(key):
    """Write the API key to app_settings.json, preserving other fields.
    Use empty string to clear."""
    import core
    path = os.path.join(core.USER_DATA_DIR, "app_settings.json")
    settings = {}
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                settings = json.load(f)
        except Exception:
            settings = {}
    if not isinstance(settings, dict):
        settings = {}
    if key:
        settings["curseforge_api_key"] = key.strip()
    else:
        settings.pop("curseforge_api_key", None)
    # Atomic-ish write
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)
    os.replace(tmp, path)


def is_configured():
    """Return True if an API key is saved."""
    return _load_api_key() is not None


def configure(api_key):
    """Save (or clear) the API key. Empty string clears it."""
    _save_api_key(api_key or "")
    # Invalidate cache when key changes — different keys may see different data
    _cache.clear()


# ────────────────────────────────────────────────────────────────────────────
# HTTP plumbing
# ────────────────────────────────────────────────────────────────────────────

def _request(path, params=None, method="GET", body=None, timeout=15):
    """Make an authenticated request to the CurseForge API.

    Args:
        path: URL path starting with /v1/...
        params: dict of query parameters (URL-encoded)
        method: HTTP method
        body: dict, serialized as JSON for POST
        timeout: seconds

    Returns: parsed JSON response (always a dict from the API).

    Raises: CurseForgeNotConfigured, CurseForgeUnauthorized,
            CurseForgeRateLimited, CurseForgeError.
    """
    key = _load_api_key()
    if not key:
        raise CurseForgeNotConfigured("No CurseForge API key saved. "
                                      "Add one in Settings → CurseForge.")

    url = _API_BASE + path
    if params:
        # Strip None values; the API rejects them.
        params = {k: v for k, v in params.items() if v is not None}
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)

    headers = {
        "Accept":     "application/json",
        "x-api-key":  key,
        "User-Agent": "KellexServerManager/1.0",
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if not raw:
                return {}
            return json.loads(raw.decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise CurseForgeUnauthorized(
                f"CurseForge rejected the API key (HTTP {e.code}). "
                f"Check it at https://console.curseforge.com/.")
        if e.code == 429:
            retry_after = None
            try:
                retry_after = int(e.headers.get("Retry-After", "60"))
            except Exception:
                pass
            raise CurseForgeRateLimited(
                f"CurseForge rate limit hit. Try again in {retry_after}s.",
                retry_after=retry_after)
        # Other HTTP errors: capture body for diagnostics
        try:
            body_text = e.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            body_text = ""
        raise CurseForgeError(f"CurseForge HTTP {e.code}: {body_text or e.reason}")
    except urllib.error.URLError as e:
        raise CurseForgeError(f"CurseForge connection failed: {e.reason}")
    except json.JSONDecodeError as e:
        raise CurseForgeError(f"CurseForge returned non-JSON response: {e}")
    except Exception as e:
        raise CurseForgeError(f"CurseForge request failed: {e}")


def _cache_get(key):
    item = _cache.get(key)
    if not item:
        return None
    expires_at, value = item
    if time.time() > expires_at:
        _cache.pop(key, None)
        return None
    return value


def _cache_set(key, value, ttl):
    _cache[key] = (time.time() + ttl, value)


# ────────────────────────────────────────────────────────────────────────────
# Public API
# ────────────────────────────────────────────────────────────────────────────

def test_connection():
    """Verify the saved API key works. Returns a dict with the result.

    Doesn't raise on auth failure — instead returns a structured response so
    the UI can show a clear error message without unwrapping exceptions.
    """
    if not _load_api_key():
        return {"ok": False, "reason": "No API key saved"}
    try:
        # The cheapest known endpoint that requires auth is /v1/games/{id}.
        # We don't want to use /v1/mods/search since that's quota-sensitive.
        data = _request(f"/v1/games/{MINECRAFT_GAME_ID}")
        game_name = (data.get("data") or {}).get("name", "Minecraft")
        return {"ok": True, "game": game_name}
    except CurseForgeUnauthorized as e:
        return {"ok": False, "reason": str(e)}
    except CurseForgeError as e:
        return {"ok": False, "reason": str(e)}


def parse_mod_id_or_url(s):
    """Accept either a raw numeric mod ID or a CurseForge URL and return the
    project ID as int. Returns None if it can't extract one.

    Recognized URL shapes:
        https://www.curseforge.com/minecraft-bedrock/addons/some-pack
        https://www.curseforge.com/minecraft/mc-mods/some-mod
        https://legacy.curseforge.com/minecraft/mc-mods/some-mod/files/12345

    For URL form we can't extract the numeric ID without an API call.
    Callers should resolve the slug via search_by_slug() in that case.

    Returns: int mod_id if it looks like a raw integer, or a dict
        {"slug": "some-pack", "section": "minecraft-bedrock/addons"}
        if it looks like a URL we'd need to resolve.
        None if it's neither.
    """
    if not s:
        return None
    s = s.strip()
    if s.isdigit():
        try:
            return int(s)
        except ValueError:
            return None
    # URL form
    if "curseforge.com" in s:
        # Path after the domain
        # Common patterns:
        #   /minecraft-bedrock/addons/<slug>
        #   /minecraft-bedrock/addons/<slug>/files/<fileId>
        #   /minecraft/mc-mods/<slug>
        try:
            from urllib.parse import urlparse
            parsed = urlparse(s)
            parts = [p for p in parsed.path.split("/") if p]
            # We need the slug, which is the segment after addons/ or mc-mods/
            for keyword in ("addons", "mc-mods", "scripts", "modpacks",
                            "texture-packs", "worlds", "maps", "skins"):
                if keyword in parts:
                    idx = parts.index(keyword)
                    if idx + 1 < len(parts):
                        slug = parts[idx + 1]
                        section = "/".join(parts[:idx + 1])
                        return {"slug": slug, "section": section}
            return None
        except Exception:
            return None
    return None


def search_by_slug(slug):
    """Find a mod by its URL slug. The CurseForge search endpoint accepts a
    slug parameter that does exact matching, which is what we want for URL
    resolution.

    Returns: the mod object dict, or None if not found.
    """
    cache_key = f"slug:{slug}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    data = _request("/v1/mods/search", params={
        "gameId": MINECRAFT_GAME_ID,
        "slug":   slug,
    })
    mods = data.get("data") or []
    result = mods[0] if mods else None
    if result is not None:
        _cache_set(cache_key, result, _MOD_DETAIL_TTL)
    return result


def get_mod(mod_id):
    """Get full details for a mod. Returns the mod object or None if not found."""
    cache_key = f"mod:{mod_id}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    try:
        data = _request(f"/v1/mods/{int(mod_id)}")
    except CurseForgeError as e:
        # 404 surfaces as a generic error from urllib; treat as not-found
        if "404" in str(e):
            return None
        raise
    mod = data.get("data")
    if mod is not None:
        _cache_set(cache_key, mod, _MOD_DETAIL_TTL)
    return mod


def get_mod_files(mod_id, page_size=50):
    """Get the list of files (versions) for a mod, newest first.

    Each file dict typically has:
        id              numeric file ID
        displayName     human label
        fileName        actual filename
        fileDate        ISO date string
        releaseType     1=release, 2=beta, 3=alpha
        downloadUrl     direct URL or None if non-distributable
        fileLength      bytes
        gameVersions    list of MC version strings
        modules         list of folder fingerprints (used for verification)
    """
    cache_key = f"files:{mod_id}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    data = _request(f"/v1/mods/{int(mod_id)}/files", params={
        "pageSize": page_size,
        # Newest first
        "index":    0,
    })
    files = data.get("data") or []
    # API sometimes returns ascending; sort descending by fileDate to be safe
    files.sort(key=lambda f: f.get("fileDate", ""), reverse=True)
    _cache_set(cache_key, files, _FILES_TTL)
    return files


def get_latest_release(mod_id, release_types=(1,)):
    """Return the most recent file matching one of the given release types.
    Defaults to release-only (no beta/alpha). Returns None if no match."""
    files = get_mod_files(mod_id)
    for f in files:
        if f.get("releaseType") in release_types:
            return f
    return None


def download_file_to(file_obj, dest_path):
    """Download a CurseForge file object's payload to dest_path.

    Returns: dict with {success, size_bytes} or {success: False, reason}.

    Special case: if downloadUrl is None or empty, the mod author has
    disabled third-party distribution. We can't fetch it; the caller
    needs to direct the user to the website.
    """
    url = (file_obj or {}).get("downloadUrl")
    if not url:
        return {
            "success":      False,
            "reason":       "Mod author has disabled third-party distribution. "
                            "Download from the CurseForge website and use the "
                            ".mcpack upload flow instead.",
            "needs_manual": True,
            "website_url":  (file_obj or {}).get("websiteUrl"),
        }
    try:
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        req = urllib.request.Request(url, headers={
            "User-Agent": "KellexServerManager/1.0",
        })
        with urllib.request.urlopen(req, timeout=60) as resp, \
                open(dest_path, "wb") as out:
            total = 0
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                total += len(chunk)
        return {"success": True, "size_bytes": total, "path": dest_path}
    except Exception as e:
        try: os.remove(dest_path)
        except OSError: pass
        return {"success": False, "reason": f"Download failed: {e}"}


# ── Version extraction & comparison ────────────────────────────────────────
#
# CurseForge files don't carry a structured semver — pack authors typically
# embed the version in the displayName or fileName like "Halo v2.1.3.mcaddon"
# or "AwesomePack-1.0.5.mcpack". We try a small set of regex patterns and
# return a list of ints we can compare against the pack's manifest version.

_VERSION_PATTERNS = [
    # vX.Y.Z or VX.Y.Z (optionally extended to 4 parts)
    __import__("re").compile(r"[vV](\d+)\.(\d+)\.(\d+)(?:\.(\d+))?"),
    # X.Y.Z surrounded by separators (avoid matching parts of dates/UUIDs)
    __import__("re").compile(r"(?:^|[-_\s\[\(])(\d+)\.(\d+)\.(\d+)(?:\.(\d+))?(?:[-_\s\]\).]|$)"),
    # vX.Y with no third part — common in "v1.0_beta" style names
    __import__("re").compile(r"[vV](\d+)\.(\d+)(?![.\d])"),
    # X.Y (less common, less reliable — try last)
    __import__("re").compile(r"(?:^|[-_\s\[\(])(\d+)\.(\d+)(?:[-_\s\]\).]|$)"),
]


def extract_version_from_name(name):
    """Try to pull a [major, minor, patch, build] version list out of a file
    or display name. Returns a list of ints (1-4 long) or None if nothing
    matches. List shape matches the manifest.json header.version convention.
    """
    if not name:
        return None
    # Strip the file extension first — patch versions can collide with .mcpack
    base = name
    for ext in (".mcaddon", ".mcpack", ".zip"):
        if base.lower().endswith(ext):
            base = base[:-len(ext)]
            break
    for pat in _VERSION_PATTERNS:
        m = pat.search(base)
        if m:
            try:
                parts = [int(g) for g in m.groups() if g is not None]
                if parts and all(0 <= p < 10000 for p in parts):
                    return parts
            except (ValueError, TypeError):
                continue
    return None


def compare_versions(a, b):
    """Compare two version lists. Returns:
      -1 if a < b   (a is older)
       0 if a == b  (same)
      +1 if a > b   (a is newer)
       None if either is None (can't compare)

    Shorter side is zero-padded to match the longer.
    """
    if a is None or b is None:
        return None
    if not isinstance(a, (list, tuple)) or not isinstance(b, (list, tuple)):
        return None
    a = list(a)
    b = list(b)
    while len(a) < len(b):
        a.append(0)
    while len(b) < len(a):
        b.append(0)
    if tuple(a) < tuple(b):
        return -1
    if tuple(a) > tuple(b):
        return +1
    return 0


def search_bedrock(query, page_size=20, index=0, class_id=None,
                   game_version=None, hide_non_redistributable=False):
    """Search for Bedrock content matching the query string.

    Args:
        query: search string
        page_size: results per page (CurseForge caps at 50; we default to 20)
        index: pagination offset
        class_id: filter to a specific CurseForge class
                  (6552=Addons, 6553=Maps, 6554=Texture Packs, 6555=Scripts,
                   6556=Skins, 6557=Worlds — IDs known from inspecting their
                   own filter UI; correct as of late 2025)
        game_version: Minecraft version filter ("1.20", "1.21", etc).
                      Forwarded to CurseForge as-is; their filter is loose.
        hide_non_redistributable: if True, drop results whose author has
                                  disabled third-party distribution
                                  (allowModDistribution=False).

    Returns dict {results, raw_count, filtered_count, filter_method}.
    """
    if not query or not query.strip():
        return {"results": [], "raw_count": 0, "filtered_count": 0,
                "filter_method": "none"}
    cache_key = (f"search:{query.strip().lower()}:{page_size}:{index}:"
                 f"{class_id or ''}:{game_version or ''}:{hide_non_redistributable}")
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    params = {
        "gameId":       MINECRAFT_GAME_ID,
        "searchFilter": query.strip(),
        "pageSize":     page_size,
        "index":        index,
        "sortField":    2,   # Popularity
        "sortOrder":    "desc",
    }
    if class_id is not None:
        params["classId"] = class_id
    if game_version:
        params["gameVersion"] = game_version
    data = _request("/v1/mods/search", params=params)
    mods = data.get("data") or []
    raw_count = len(mods)

    # Try the URL-based filter first.
    def _looks_bedrock(m):
        url = ((m.get("links") or {}).get("websiteUrl") or "") + " " + \
              (m.get("websiteUrl") or "")
        return "/minecraft-bedrock/" in url

    bedrock_mods = [m for m in mods if _looks_bedrock(m)]
    filter_method = "url"

    # If the URL filter stripped everything but the API returned results,
    # CurseForge's URL format doesn't match our heuristic — fall back to
    # showing everything and let the user inspect each result's Page link.
    if not bedrock_mods and raw_count > 0:
        bedrock_mods = mods
        filter_method = "unfiltered_fallback"

    # Optional: drop non-redistributable mods. This is OUR filter, not
    # CurseForge's — we use the allowModDistribution flag to skip mods we
    # know we can't auto-install.
    if hide_non_redistributable:
        before = len(bedrock_mods)
        bedrock_mods = [m for m in bedrock_mods
                        if m.get("allowModDistribution") is not False]
        if before > len(bedrock_mods):
            filter_method = (filter_method + "+redist") if filter_method else "redist"

    result = {
        "results":        bedrock_mods,
        "raw_count":      raw_count,
        "filtered_count": len(bedrock_mods),
        "filter_method":  filter_method,
    }
    _cache_set(cache_key, result, _SEARCH_TTL)
    return result


def clear_cache():
    """Drop the in-memory cache. Used after configure() or for debugging."""
    _cache.clear()
