"""
preflight_v10.py — "why won't this server start, and what do I change?"

`mod_compat.py` answers a forward-looking question: *if* I move to Minecraft
X, which mods would break? This module answers the question you actually have
when the server is already down: **what is wrong with the install in front of
me, right now, and in what order do I fix it?**

It is deliberately disk-first. Everything it reports about the installed
Minecraft and Fabric Loader versions is read out of the server directory, not
out of `profile.json` — because the profile's recorded version can go stale,
and when it does, a rebuild happily reinstalls the stale version over a good
one. That failure mode is real: it has taken a server down, and
`check_version_drift` exists to catch it.

Checks, in roughly the order a Fabric server would hit them:

    jar health          unreadable / empty / stray files in mods/
    version syntax      versions Fabric Loader can't parse (it downranks them)
    duplicates          the same mod id shipped by two jars
    loader requirement  the highest `depends: fabricloader` across all mods
    mc requirement      every `depends: minecraft` against the installed MC
    mod dependencies    inter-mod depends / breaks / conflicts
    pack overlays       version-gated data overlays that drop required keys
    environment         client-only mods sitting in a server's mods folder
    version drift       profile.json disagreeing with what's on disk
    logs                known crash signatures + restart-loop detection

Every finding carries a severity (`blocker` / `warning` / `note`), the mods
involved, and — where one exists — a concrete `fix`. The verdict is an ordered
fix plan, because these failures mask each other: a server that cannot resolve
its mods never reaches datapack loading, so the loader problem hides the
datapack problem behind it. Reporting only the first error is what makes this
class of breakage feel unreconcilable.

Advisory, like mod_compat: a range we cannot parse becomes a note, never a
blocker. We warn; we do not guess.

Nothing here writes to the server directory.
"""

from __future__ import annotations

import io
import json
import os
import re
import time
import zipfile

try:
    import mod_compat
    _COMPAT_AVAILABLE = True
except Exception:                                    # pragma: no cover
    mod_compat = None
    _COMPAT_AVAILABLE = False


SCHEMA_VERSION = 1

# A bare `max_format: 101` means "major 101, any minor". A two-element
# `max_format: [101, 1]` means "up to and including 101.1" — a real and
# load-bearing distinction; see check_pack_overlays.
_INF = 10 ** 9

# Cap the per-jar overlay key-diff so a mod shipping thousands of data files
# cannot turn a preflight into a minute-long stall.
_OVERLAY_DIFF_CAP = 600

BLOCKER = "blocker"
WARNING = "warning"
NOTE    = "note"

_SEVERITY_RANK = {BLOCKER: 0, WARNING: 1, NOTE: 2}


# ── Findings ─────────────────────────────────────────────────────────────────

class Finding:
    """One thing that is wrong, or might be.

    `fix` is free-form but conventionally {"action": str, "detail": str} where
    `action` is a verb phrase the UI can put on a button.

    `settled` marks a finding that describes a fault which has since been
    fixed: the log recorded it, the disk no longer shows it. It is kept in
    the report as evidence of what the last crash was, but it no longer
    counts towards the verdict. See _settle_history.
    """

    __slots__ = ("severity", "code", "title", "detail", "mods", "fix",
                 "evidence", "settled")

    def __init__(self, severity, code, title, detail="", mods=None, fix=None,
                 evidence=None, settled=False):
        self.severity = severity
        self.code     = code
        self.title    = title
        self.detail   = detail
        self.mods     = list(mods or [])
        self.fix      = fix
        self.evidence = list(evidence or [])
        self.settled  = bool(settled)

    def to_dict(self):
        return {
            "severity": self.severity,
            "code":     self.code,
            "title":    self.title,
            "detail":   self.detail,
            "mods":     self.mods,
            "fix":      self.fix,
            "evidence": self.evidence,
            "settled":  self.settled,
        }

    def __repr__(self):
        return f"Finding({self.severity}, {self.code}, {self.title!r})"


def _mark_settled(finding, why):
    """Demote a finding to the record of a fault that is no longer there.

    A log-side finding is history by construction: it reports what some
    earlier attempt did. That is an asset while the fault is still there and
    a liability the moment it is fixed, because a log does not change when
    you fix what it describes — so a repaired server goes on failing its own
    preflight until the logs age out, and the fix plan goes on prescribing
    work that is already done. Keep the finding, since it is the record of
    what the crash actually was; take it out of the verdict and off the plan.
    """
    finding.severity = NOTE
    finding.settled  = True
    finding.fix      = None
    finding.detail = (finding.detail.rstrip() +
                      "\n\n**Already fixed.** " + why)
    return finding


# ── Version / format helpers ─────────────────────────────────────────────────

def _fmt_lo(val):
    """Normalise a pack-format lower bound to (major, minor)."""
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return (val, 0)
    if isinstance(val, (list, tuple)) and val:
        try:
            major = int(val[0])
            minor = int(val[1]) if len(val) > 1 else 0
        except Exception:
            return None
        return (major, minor)
    return None


def _fmt_hi(val):
    """Normalise a pack-format upper bound to (major, minor).

    A bare int is open at the minor level; an explicit pair is not.
    """
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return (val, _INF)
    if isinstance(val, (list, tuple)) and val:
        try:
            major = int(val[0])
            minor = int(val[1]) if len(val) > 1 else _INF
        except Exception:
            return None
        return (major, minor)
    return None


_SEMVER_PART = re.compile(r"^\d+$")


def _loader_parseable(version: str) -> bool:
    """Does Fabric Loader's extended-semver parser accept this version?

    Loader wants MAJOR.MINOR.PATCH with numeric components, optionally with
    `-pre`/`+build` suffixes. A component like `5n` or a leading `fabric-`
    makes it fall back to string comparison and emit a warning — which in turn
    makes dependency resolution unreliable rather than merely ugly.
    """
    if not version:
        return False
    core = str(version).split("+", 1)[0].split("-", 1)[0]
    parts = core.split(".")
    if not parts or len(parts) > 3:
        return False
    return all(_SEMVER_PART.match(p or "") for p in parts)


def _ver_key(version: str):
    """Sort key for loader/mod versions. Numeric where possible."""
    core = str(version or "").split("+", 1)[0].split("-", 1)[0]
    out = []
    for part in core.split("."):
        try:
            out.append((0, int(part)))
        except Exception:
            out.append((1, part))
    return tuple(out)


def _min_from_range(range_str):
    """Pull the lower bound out of a Fabric range like ">=0.19.5" or
    "[0.19.4,)". Returns a version string, or None when there isn't a single
    obvious floor. Used to tell the user *which version to install*, which a
    boolean compatibility answer cannot."""
    if not range_str:
        return None
    text = str(range_str).strip()
    m = re.match(r"^>=\s*v?([0-9][0-9A-Za-z.\-+]*)$", text)
    if m:
        return m.group(1)
    m = re.match(r"^\[\s*v?([0-9][0-9A-Za-z.\-+]*)\s*,", text)
    if m:
        return m.group(1)
    m = re.match(r"^[\^~]\s*v?([0-9][0-9A-Za-z.\-+]*)$", text)
    if m:
        return m.group(1)
    return None


# ── Reading a jar (lightweight; mod_inspector is far heavier than we need) ───

_FABRIC_MOD_JSON = "fabric.mod.json"


def _dep_map(raw):
    """fabric.mod.json dependency blocks map id -> range, where the range may
    be a string or a list of strings. Join lists with commas, which is what
    mod_compat's parser expects (Fabric satisfies a list if ANY entry does)."""
    out = {}
    if not isinstance(raw, dict):
        return out
    for key, val in raw.items():
        if isinstance(val, str):
            out[str(key)] = val
        elif isinstance(val, (list, tuple)):
            joined = ",".join(str(v) for v in val if isinstance(v, (str, int, float)))
            out[str(key)] = joined or "*"
        else:
            out[str(key)] = "*"
    return out


def _read_nested(zf, entry_name, depth=0):
    """Mods bundle their libraries as nested jars. Those nested mod ids satisfy
    dependencies, so skipping them produces a list of 'missing' mods that are
    in fact present — the single biggest source of false alarms in a check
    like this one."""
    found = []
    if depth > 1:
        return found
    try:
        blob = zf.read(entry_name)
    except Exception:
        return found
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as inner:
            try:
                meta = json.loads(inner.read(_FABRIC_MOD_JSON).decode("utf-8-sig"))
            except Exception:
                return found
            found.append({
                "mod_id":   str(meta.get("id") or ""),
                "version":  str(meta.get("version") or ""),
                "provides": [str(p) for p in (meta.get("provides") or [])
                             if isinstance(p, str)],
                "from":     entry_name,
            })
            for sub in (meta.get("jars") or []):
                if isinstance(sub, dict) and isinstance(sub.get("file"), str):
                    found.extend(_read_nested(inner, sub["file"], depth + 1))
    except Exception:
        return found
    return found


def read_jar(path: str) -> dict:
    """Read just the metadata a preflight needs. Never raises."""
    info = {
        "file":        os.path.basename(path),
        "path":        path,
        "size":        0,
        "ok":          False,
        "error":       None,
        "disabled":    path.lower().endswith((".disabled", ".bak", ".old")),
        "mod_id":      "",
        "name":        "",
        "version":     "",
        "environment": "*",
        "depends":     {},
        "recommends":  {},
        "breaks":      {},
        "conflicts":   {},
        "provides":    [],
        "nested":      [],
        "pack_meta":   None,
        "data_files":  [],
        "overlay_dirs": [],
    }
    try:
        info["size"] = os.path.getsize(path)
    except Exception:
        pass
    if info["size"] == 0:
        info["error"] = "file is empty"
        return info

    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            try:
                meta = json.loads(zf.read(_FABRIC_MOD_JSON).decode("utf-8-sig"))
            except KeyError:
                info["error"] = "no fabric.mod.json (not a Fabric mod?)"
                return info
            except Exception as exc:
                info["error"] = f"unreadable fabric.mod.json: {exc}"
                return info

            info["mod_id"]      = str(meta.get("id") or "")
            info["name"]        = str(meta.get("name") or info["mod_id"])
            info["version"]     = str(meta.get("version") or "")
            info["environment"] = str(meta.get("environment") or "*")
            info["depends"]     = _dep_map(meta.get("depends"))
            info["recommends"]  = _dep_map(meta.get("recommends"))
            info["breaks"]      = _dep_map(meta.get("breaks"))
            info["conflicts"]   = _dep_map(meta.get("conflicts"))
            info["provides"]    = [str(p) for p in (meta.get("provides") or [])
                                   if isinstance(p, str)]

            for sub in (meta.get("jars") or []):
                if isinstance(sub, dict) and isinstance(sub.get("file"), str):
                    info["nested"].extend(_read_nested(zf, sub["file"]))

            try:
                info["pack_meta"] = json.loads(
                    zf.read("pack.mcmeta").decode("utf-8-sig"))
            except Exception:
                info["pack_meta"] = None

            info["data_files"] = [n for n in names
                                  if n.startswith("data/") and n.endswith(".json")]
            # Overlay directories are named by the author — "backport_26.1.2"
            # is as likely as "overlay_data_26_1" — so the only reliable source
            # is pack.mcmeta itself.
            declared = []
            try:
                for e in ((info["pack_meta"] or {}).get("overlays") or {}).get(
                        "entries", []) or []:
                    if isinstance(e, dict) and isinstance(e.get("directory"), str):
                        declared.append(e["directory"].rstrip("/"))
            except Exception:
                pass
            info["overlay_dirs"] = sorted(set(declared))
            info["ok"] = True
    except zipfile.BadZipFile:
        info["error"] = "not a valid zip/jar (truncated or corrupt download?)"
    except Exception as exc:
        info["error"] = str(exc)
    return info


def read_mods_dir(mods_dir: str) -> list:
    """Read every jar-ish file in a mods folder. Sorted for stable reports."""
    out = []
    try:
        entries = sorted(os.listdir(mods_dir))
    except Exception:
        return out
    for fn in entries:
        full = os.path.join(mods_dir, fn)
        if not os.path.isfile(full):
            continue
        if not fn.lower().endswith((".jar", ".jar.disabled", ".disabled",
                                    ".bak", ".old")):
            continue
        out.append(read_jar(full))
    return out


# ── Ground truth: what is actually installed ─────────────────────────────────

def _read_version_json(jar_path):
    try:
        with zipfile.ZipFile(jar_path) as zf:
            return json.loads(zf.read("version.json").decode("utf-8-sig"))
    except Exception:
        return None


def _read_launch_jar(server_dir):
    """What the Fabric launch jar says it will run: {"mc", "loader", "error"}.

    There are two kinds, and which one is there depends on how Fabric was
    last installed:

    - The *installer* wires an exact classpath into the manifest. That names
      the loader; Minecraft is whatever server.jar sits beside it.
    - The *downloadable launcher* carries install.properties naming both
      versions, and fetches its own Minecraft into .fabric/ and versions/.
      It never touches server.jar, so a server.jar next to one of these is
      left over from an earlier install and says nothing about what runs.
    """
    out = {"mc": None, "loader": None, "error": None}
    for cand in ("fabric-server-launch.jar", "fabric-server-launcher.jar"):
        launch = os.path.join(server_dir, cand)
        if not os.path.exists(launch):
            continue
        try:
            with zipfile.ZipFile(launch) as zf:
                if "install.properties" in zf.namelist():
                    props = {}
                    for line in zf.read("install.properties").decode(
                            "utf-8", "replace").splitlines():
                        key, sep, val = line.partition("=")
                        if sep and not key.lstrip().startswith("#"):
                            props[key.strip()] = val.strip()
                    out["mc"]     = props.get("game-version") or None
                    out["loader"] = props.get("fabric-loader-version") or None
                if not out["loader"]:
                    mf = zf.read("META-INF/MANIFEST.MF").decode("utf-8", "replace")
                    # Manifest lines wrap at 72 columns, continued by a space.
                    mf = re.sub(r"\r?\n ", "", mf)
                    m = re.search(r"fabric-loader/([^/\s]+)/fabric-loader-", mf)
                    if m:
                        out["loader"] = m.group(1)
        except Exception as e:
            out["error"] = f"{cand}: {e}"
        break
    return out


def _running_mc(gt):
    """The Minecraft version the next start will use.

    The launch jar first where it says. A log is history: right after an
    upgrade it still names the old version, and would condemn every mod that
    was correctly updated for the new one.
    """
    return gt.get("mc_launch") or gt.get("mc_observed") or gt.get("mc_version")


def _running_loader(gt):
    """The loader the next start will use; same reasoning, same order."""
    return (gt.get("loader_launch") or gt.get("loader_installed")
            or gt.get("loader_observed"))


def ground_truth(server_dir: str, profile: dict = None) -> dict:
    """Read the installed Minecraft version, its pack formats, and every
    Fabric Loader jar present — from disk.

    `mc_source` records *where* the version came from, so a report never
    implies more certainty than it has.
    """
    gt = {
        "server_dir":      server_dir,
        "mc_version":      None,
        "mc_source":       None,
        "mc_launch":       None,      # the one the launch jar names, if it does
        "data_format":     None,      # (major, minor)
        "resource_format": None,
        "world_version":   None,
        "loader_jars":     [],
        "loader_installed": None,     # newest jar present
        "loader_launch":   None,      # the one the launch jar will actually use
        "loader_bundled":  [],        # mods that loader carries inside itself
        "loader_observed": None,      # what the newest log says actually loaded
        "mc_observed":     None,
        "profile_mc":      None,
        "profile_loader":  None,
        "java_path":       None,
        "errors":          [],
    }

    if isinstance(profile, dict):
        rt = profile.get("runtime") or {}
        gt["profile_mc"]     = rt.get("mc_version") or None
        gt["profile_loader"] = rt.get("fabric_loader_version") or None
        gt["java_path"]      = rt.get("java_path") or None

    # What will run is not a guess: the launch jar names it. With leftovers
    # from successive rebuilds lying around, "newest on disk" and "what will
    # start" can differ, and the second is the one that matters.
    launch = _read_launch_jar(server_dir)
    gt["mc_launch"]     = launch["mc"]
    gt["loader_launch"] = launch["loader"]
    if launch["error"]:
        gt["errors"].append(launch["error"])

    # Minecraft version + pack formats. The bundled server jar carries
    # version.json, which is the only on-disk source that gives pack formats —
    # and the overlay audit is impossible without them.
    candidates = []
    root_jar = os.path.join(server_dir, "server.jar")
    if os.path.isfile(root_jar):
        candidates.append(root_jar)
    if gt["mc_launch"]:
        candidates.insert(0, os.path.join(
            server_dir, ".fabric", "server", f"{gt['mc_launch']}-server.jar"))
    versions_dir = os.path.join(server_dir, "versions")
    try:
        for name in sorted(os.listdir(versions_dir)):
            sub = os.path.join(versions_dir, name)
            if not os.path.isdir(sub):
                continue
            for fn in sorted(os.listdir(sub)):
                if fn.lower().endswith(".jar"):
                    candidates.append(os.path.join(sub, fn))
    except Exception:
        pass

    for cand in candidates:
        vj = _read_version_json(cand)
        if not vj:
            continue
        # Jars from before an upgrade stay behind. When the launch jar says
        # which version runs, only a jar of that version may answer for it.
        if gt["mc_launch"] and gt["mc_launch"] not in (vj.get("id"), vj.get("name")):
            continue
        pv = vj.get("pack_version") or {}
        gt["mc_version"] = str(vj.get("id") or vj.get("name") or "") or None
        gt["mc_source"]  = os.path.relpath(cand, server_dir)
        gt["world_version"] = vj.get("world_version")
        try:
            gt["data_format"] = (int(pv.get("data_major")),
                                 int(pv.get("data_minor", 0)))
        except Exception:
            gt["data_format"] = None
        try:
            gt["resource_format"] = (int(pv.get("resource_major")),
                                     int(pv.get("resource_minor", 0)))
        except Exception:
            gt["resource_format"] = None
        break

    if not gt["mc_version"] and gt["mc_launch"]:
        # Its jar is not downloaded yet (first start after an upgrade). The
        # version is certain; the pack formats stay unknown rather than being
        # borrowed from the old version's jar.
        gt["mc_version"] = gt["mc_launch"]
        gt["mc_source"]  = "the Fabric launch jar"
    if not gt["mc_version"]:
        try:
            dirs = [d for d in sorted(os.listdir(versions_dir))
                    if os.path.isdir(os.path.join(versions_dir, d))]
            if len(dirs) == 1:
                gt["mc_version"] = dirs[0]
                gt["mc_source"]  = "versions/ directory name"
        except Exception:
            pass
        if not gt["mc_version"]:
            gt["errors"].append(
                "could not determine the installed Minecraft version from disk")

    # Every loader jar present. More than one is the signature of a rebuild
    # having layered a second loader in beside the first.
    libs = os.path.join(server_dir, "libraries")
    pat = re.compile(r"^fabric-loader-([0-9][^/\\]*)\.jar$", re.I)
    for base, _dirs, files in os.walk(libs):
        for fn in files:
            m = pat.match(fn)
            if m:
                gt["loader_jars"].append({
                    "version": m.group(1),
                    "path":    os.path.relpath(os.path.join(base, fn), server_dir),
                })
    gt["loader_jars"].sort(key=lambda d: _ver_key(d["version"]))
    if gt["loader_jars"]:
        gt["loader_installed"] = gt["loader_jars"][-1]["version"]

    # Fabric Loader ships some mods inside its own jar (MixinExtras). They are
    # never in mods/, so without this they look like missing dependencies.
    # Reading them, rather than ignoring the id, keeps the version honest: a
    # mod can still need a newer one than this loader carries.
    for entry in gt["loader_jars"]:
        if entry["version"] == _running_loader(gt):
            gt["loader_bundled"] = read_jar(
                os.path.join(server_dir, entry["path"]))["nested"]
            break

    return gt


_LOG_VERSIONS = re.compile(
    r"Loading Minecraft (\S+) with Fabric Loader (\S+)")


def observed_versions(log_text: str):
    """What the game itself reported loading. Authoritative when present."""
    m = _LOG_VERSIONS.search(log_text or "")
    if m:
        return m.group(1), m.group(2)
    return None, None


# ── Checks ───────────────────────────────────────────────────────────────────

# Dependency ids Fabric satisfies itself; never report these as missing mods.
_BUILTIN_IDS = {"minecraft", "java", "fabricloader", "fabric-loader", "quilt_loader"}

# Mods Fabric Loader carries inside its own jar. Normally the version is read
# from there; when that jar cannot be read these are still never "missing".
_LOADER_BUNDLED_IDS = {"mixinextras"}


def _active(jars):
    return [j for j in jars if not j["disabled"]]


def check_jar_health(jars) -> list:
    findings = []
    broken = [j for j in jars if not j["ok"] and not j["disabled"]]
    for j in broken:
        findings.append(Finding(
            BLOCKER, "jar_unreadable",
            f"{j['file']} cannot be read",
            j["error"] or "unknown error",
            mods=[j["file"]],
            fix={"action": "Re-download or remove this jar",
                 "detail": "Fabric aborts startup when a file in mods/ cannot "
                           "be opened, so one bad download takes the whole "
                           "server down."},
        ))
    stray = [j for j in jars if j["disabled"]]
    if stray:
        findings.append(Finding(
            NOTE, "stray_files",
            f"{len(stray)} disabled/backup file(s) in mods/",
            "These are ignored by Fabric but make the folder harder to reason "
            "about: " + ", ".join(j["file"] for j in stray[:8]),
            mods=[j["file"] for j in stray],
        ))
    return findings


def check_version_syntax(jars) -> list:
    bad = [j for j in _active(jars)
           if j["ok"] and j["version"] and not _loader_parseable(j["version"])]
    if not bad:
        return []
    return [Finding(
        WARNING, "version_not_semver",
        f"{len(bad)} mod(s) declare a version Fabric Loader cannot parse",
        "Loader falls back to string comparison for these, so any dependency "
        "range pointing at them is evaluated unreliably. Harmless on its own; "
        "misleading when you are chasing a dependency error.",
        mods=[f"{j['mod_id']} {j['version']}" for j in bad],
        evidence=[f"{j['file']}: version {j['version']!r}" for j in bad[:6]],
    )]


def check_duplicates(jars) -> list:
    seen = {}
    for j in _active(jars):
        if j["ok"] and j["mod_id"]:
            seen.setdefault(j["mod_id"], []).append(j)
    findings = []
    for mod_id, group in sorted(seen.items()):
        if len(group) < 2:
            continue
        findings.append(Finding(
            BLOCKER, "duplicate_mod",
            f"mod id '{mod_id}' is provided by {len(group)} jars",
            "Fabric refuses to start with two copies of the same mod. This is "
            "usually a half-finished update: the new jar landed but the old "
            "one was never deleted.",
            mods=[f"{j['file']} ({j['version']})" for j in group],
            fix={"action": "Delete the older jar",
                 "detail": "Keep " + max(
                     group, key=lambda j: _ver_key(j["version"]))["file"]},
        ))
    return findings


def check_loader_requirement(jars, gt) -> list:
    """The highest `depends: fabricloader` floor across every installed mod.

    Also establishes the ratchet: if no mod declares an upper bound, moving the
    loader forward cannot break anything, which turns 'which loader?' from a
    judgement call into a lookup.
    """
    # Disk first, and specifically the loader the launch jar will use. The
    # observed value is last: it comes from a log, which says what *did* run,
    # not what will — after a rebuild it is history, and trusting it reported
    # a loader blocker on a server that had already been fixed.
    installed = _running_loader(gt)
    findings  = []
    floors    = []   # (floor_version, mod_label, range)
    failing   = []
    unparsed  = []
    uppers    = []

    for j in _active(jars):
        if not j["ok"]:
            continue
        rng = j["depends"].get("fabricloader") or j["recommends"].get("fabricloader")
        if rng:
            floor = _min_from_range(rng)
            label = f"{j['mod_id']} {j['version']}".strip()
            if floor:
                floors.append((floor, label, rng))
            else:
                unparsed.append((label, rng))
            if installed and _COMPAT_AVAILABLE:
                try:
                    matcher = mod_compat.parse_version_range(rng)
                    if matcher.understood and not matcher(installed):
                        failing.append((label, rng, floor))
                except Exception:
                    pass
        for field in ("breaks", "conflicts"):
            rng2 = j[field].get("fabricloader")
            if rng2:
                uppers.append((f"{j['mod_id']} {j['version']}", field, rng2))
        if re.search(r"<", str(j["depends"].get("fabricloader") or "")):
            uppers.append((f"{j['mod_id']} {j['version']}", "depends", 
                           j["depends"]["fabricloader"]))

    required = max((f[0] for f in floors), key=_ver_key) if floors else None

    if failing:
        worst = max((f[2] or "0" for f in failing), key=_ver_key)
        findings.append(Finding(
            BLOCKER, "loader_too_old",
            f"Fabric Loader {installed} is older than {len(failing)} mod(s) require",
            "Fabric stops at mod resolution and never reaches world loading, "
            "so this error hides anything else that might be wrong.",
            mods=[f"{lbl} needs {rng}" for lbl, rng, _f in sorted(failing)],
            fix={"action": f"Rebuild Fabric with loader {worst} or newer",
                 "detail": f"The highest floor among installed mods is {required}."},
            evidence=[f"installed: {installed}", f"required: >= {required}"],
        ))

    if not uppers and floors:
        findings.append(Finding(
            NOTE, "loader_ratchet",
            "No mod sets an upper bound on the Fabric Loader",
            f"All {len(floors)} loader constraints are minimums, so the newest "
            "loader always satisfies every mod. The loader is never the thing "
            "you have to hold back.",
            evidence=[f"highest floor: {required}"],
        ))
    elif uppers:
        findings.append(Finding(
            WARNING, "loader_upper_bound",
            f"{len(uppers)} mod(s) constrain the loader from above",
            "Unusual, and it means the loader can no longer be moved forward "
            "freely. Satisfy these before raising it.",
            mods=[f"{lbl} ({field} {rng})" for lbl, field, rng in uppers],
        ))

    if unparsed:
        findings.append(Finding(
            NOTE, "loader_range_unparsed",
            f"{len(unparsed)} loader range(s) had no single lower bound",
            "Reported for completeness; these were not used to compute the "
            "required loader version.",
            mods=[f"{lbl}: {rng}" for lbl, rng in unparsed],
        ))

    return findings


def check_mc_requirement(jars, gt) -> list:
    """Every `depends: minecraft` against the installed Minecraft version."""
    mc = _running_mc(gt)
    if not mc or not _COMPAT_AVAILABLE:
        return []
    bad, unknown = [], []
    for j in _active(jars):
        if not j["ok"]:
            continue
        rng = j["depends"].get("minecraft")
        if not rng:
            continue
        try:
            matcher = mod_compat.parse_version_range(rng)
        except Exception:
            continue
        label = f"{j['mod_id']} {j['version']}".strip()
        if not matcher.understood:
            unknown.append((label, rng))
        elif not matcher(mc):
            bad.append((label, rng))
    findings = []
    if bad:
        findings.append(Finding(
            BLOCKER, "mc_mismatch",
            f"{len(bad)} mod(s) do not declare support for Minecraft {mc}",
            "Fabric refuses these outright. Either update the mod, or move the "
            "server to a Minecraft version they all accept.",
            mods=[f"{lbl} wants {rng}" for lbl, rng in sorted(bad)],
            fix={"action": "Update or remove these mods"},
        ))
    if unknown:
        findings.append(Finding(
            NOTE, "mc_range_unparsed",
            f"{len(unknown)} Minecraft range(s) could not be parsed",
            "Treated as compatible, per the advisory rule.",
            mods=[f"{lbl}: {rng}" for lbl, rng in unknown],
        ))
    return findings


def check_mod_dependencies(jars, gt, disabled_ids=None) -> list:
    """Inter-mod `depends` / `breaks` / `conflicts`.

    Nested jars and `provides` both count as present — without them this check
    invents missing mods that are sitting right there inside another jar.
    """
    provided = {}
    bundled = {}     # id -> newest version bundled inside any jar

    def bundle(nested):
        # Several mods can carry the same library; Fabric loads the newest.
        for n in nested:
            for i in [n["mod_id"], *n["provides"]]:
                if i and (i not in bundled
                          or _ver_key(n["version"]) > _ver_key(bundled[i])):
                    bundled[i] = n["version"]

    for j in _active(jars):
        if not j["ok"]:
            continue
        if j["mod_id"]:
            provided[j["mod_id"]] = j["version"]
        for p in j["provides"]:
            provided.setdefault(p, j["version"])
        bundle(j["nested"])
    bundle(gt.get("loader_bundled") or [])
    for i, ver in bundled.items():
        provided.setdefault(i, ver)

    mc = _running_mc(gt)
    loader = _running_loader(gt)
    for bid, ver in (("minecraft", mc), ("fabricloader", loader)):
        if ver:
            provided.setdefault(bid, ver)

    # Fabric disables client-only mods on a server rather than resolving
    # them, so their dependencies are not requirements here. Enforcing them
    # invents missing mods — which is exactly the kind of false alarm that
    # makes a checker get ignored.
    skip_ids = set(disabled_ids or ())

    missing, wrong, breaks_hit = [], [], []
    skipped = []
    for j in _active(jars):
        if not j["ok"]:
            continue
        if j["environment"] == "client" or (j["mod_id"] and j["mod_id"] in skip_ids):
            skipped.append(j["mod_id"] or j["file"])
            continue
        label = f"{j['mod_id']} {j['version']}".strip()
        for dep_id, rng in sorted(j["depends"].items()):
            if dep_id in _BUILTIN_IDS or dep_id in ("minecraft",):
                continue
            if dep_id not in provided:
                if dep_id not in _LOADER_BUNDLED_IDS:
                    missing.append((label, dep_id, rng))
                continue
            have = provided[dep_id]
            if have and _COMPAT_AVAILABLE:
                try:
                    matcher = mod_compat.parse_version_range(rng)
                    if matcher.understood and not matcher(have):
                        wrong.append((label, dep_id, rng, have))
                except Exception:
                    pass
        for field in ("breaks", "conflicts"):
            for dep_id, rng in sorted(j[field].items()):
                if dep_id not in provided:
                    continue
                have = provided[dep_id]
                try:
                    matcher = mod_compat.parse_version_range(rng)
                except Exception:
                    continue
                if matcher.understood and matcher(have):
                    breaks_hit.append((label, field, dep_id, have, rng))

    findings = []
    if missing:
        findings.append(Finding(
            BLOCKER, "dependency_missing",
            f"{len(missing)} hard dependency/ies are not installed",
            "Fabric treats a missing hard dependency as fatal.",
            mods=[f"{lbl} needs {dep} {rng}" for lbl, dep, rng in missing],
            fix={"action": "Install the missing mods"},
        ))
    if wrong:
        findings.append(Finding(
            BLOCKER, "dependency_version",
            f"{len(wrong)} dependency/ies are installed at the wrong version",
            "",
            mods=[f"{lbl} needs {dep} {rng}, found {have}"
                  for lbl, dep, rng, have in wrong],
            fix={"action": "Update the named dependencies"},
        ))
    if breaks_hit:
        sev = BLOCKER if any(f == "breaks" for _l, f, _d, _h, _r in breaks_hit) else WARNING
        findings.append(Finding(
            sev, "mod_conflict",
            f"{len(breaks_hit)} declared mod conflict(s) are active",
            "A mod has declared that it cannot run alongside what is installed.",
            mods=[f"{lbl} {field} {dep} {rng} (found {have})"
                  for lbl, field, dep, have, rng in breaks_hit],
        ))
    if skipped:
        findings.append(Finding(
            NOTE, "dependency_skipped_client",
            f"Dependencies of {len(skipped)} server-disabled mod(s) were not checked",
            "These are client-only and Fabric switches them off on a server, "
            "so what they ask for is not a requirement here.",
            mods=sorted(skipped),
        ))
    return findings


# Minecraft versions look like 1.21.11 or 26.1.2. Anchored so a mod's own
# version ("lithium-0.17.0") cannot masquerade as one.
_MC_TOKEN = re.compile(
    r"(?<![\d.])(1\.(?:1[6-9]|2\d)(?:\.\d+)?|2[0-9]\.\d(?:\.\d+)?)"
    r"(?!\d|\.\d)")


def check_mods_dir_contents(mods_dir, jars) -> list:
    """What is in mods/ that Fabric will never load.

    An unpacked mod folder is the nastiest version of this: it has a
    fabric.mod.json, it looks installed, every file browser shows it next to
    the real mods — and Fabric ignores it completely, because it only loads
    .jar files. You can sit looking at the folder that holds the build you
    need while the server runs a different one.
    """
    findings = []
    known = {j["file"] for j in jars}
    exploded, other = [], []
    try:
        entries = sorted(os.listdir(mods_dir))
    except Exception:
        return findings

    for fn in entries:
        full = os.path.join(mods_dir, fn)
        if os.path.isdir(full):
            if os.path.isfile(os.path.join(full, _FABRIC_MOD_JSON)):
                mod_id = version = ""
                try:
                    with open(os.path.join(full, _FABRIC_MOD_JSON),
                              encoding="utf-8-sig") as fh:
                        meta = json.load(fh)
                    mod_id  = str(meta.get("id") or "")
                    version = str(meta.get("version") or "")
                except Exception:
                    pass
                exploded.append({"name": fn, "mod_id": mod_id,
                                 "version": version})
            else:
                other.append(fn + "/")
        elif fn not in known:
            other.append(fn)

    if exploded:
        installed = {}
        for j in jars:
            if j["ok"] and j["mod_id"]:
                installed.setdefault(j["mod_id"], []).append(j)
        lines, shadowed = [], []
        for e in exploded:
            line = f"{e['name']}  (mod id {e['mod_id'] or '?'}, "                    f"version {e['version'] or '?'})"
            rivals = installed.get(e["mod_id"], [])
            if rivals:
                line += "  — a jar for this same mod IS loaded: " +                         ", ".join(f"{r['file']} ({r['version']})"
                                  for r in rivals)
                shadowed.append(e["mod_id"])
            lines.append(line)
        findings.append(Finding(
            WARNING 
            if shadowed else NOTE,
            "unpacked_mod_dir",
            f"{len(exploded)} unpacked mod folder(s) in mods/ — Fabric loads "
            f"none of them",
            "Fabric only loads .jar files from mods/. These folders are inert."
            + (" Worse, a different build of the same mod is loaded from a "
               "jar, so the folder looks like the installed version and is "
               "not." if shadowed else ""),
            mods=lines,
            fix={"action": "Re-zip the folder as a .jar, or delete it",
                 "detail": "If the folder holds the build you want, the jar "
                           "beside it is the one actually running."}
            if shadowed else None,
        ))
    if other:
        findings.append(Finding(
            NOTE, "mods_dir_other_files",
            f"{len(other)} item(s) in mods/ that Fabric will ignore",
            "Not loadable as mods.",
            mods=other[:20],
        ))
    return findings


def check_undeclared_mc(jars, gt) -> list:
    """Mods that declare no Minecraft version, and what their filenames say.

    A data-driven mod can ship with no `depends: minecraft` at all. No
    metadata check can place it on a version, so a build for the wrong
    Minecraft passes every structural test and then fails — or quietly
    misbehaves — at data loading. The filename is weak evidence, but when it
    is the only evidence there is, it is worth printing.
    """
    mc = _running_mc(gt)
    undeclared = [j for j in _active(jars)
                  if j["ok"] and not j["depends"].get("minecraft")]
    if not undeclared:
        return []

    findings = []
    suspect = []
    if mc:
        for j in undeclared:
            tokens = set(_MC_TOKEN.findall(j["file"]))
            # "Terralith_26.1_..." on a 26.1.2 server names the family, not a
            # different version. Only a token from another family is evidence.
            if tokens and not any(t == mc or mc.startswith(t + ".")
                                  or t.startswith(mc + ".")
                                  for t in tokens):
                suspect.append((j["file"], sorted(tokens)))

    if suspect:
        findings.append(Finding(
            WARNING, "filename_version_mismatch",
            f"{len(suspect)} mod(s) declare no Minecraft version, and their "
            f"filename points at a different one",
            f"These cannot be version-checked from their metadata — they ask "
            f"for nothing — so the filename is all there is. The server is "
            f"{mc}.",
            mods=[f"{fn}  (filename mentions {', '.join(toks)})"
                  for fn, toks in sorted(suspect)],
            fix={"action": "Confirm each of these is the build for this "
                           "Minecraft version",
                 "detail": "A filename is not a guarantee in either "
                           "direction; check the file you downloaded."},
        ))

    findings.append(Finding(
        NOTE, "mc_undeclared",
        f"{len(undeclared)} mod(s) declare no Minecraft version constraint",
        "Nothing can verify these against the installed Minecraft. They are "
        "mostly data packs and resource mods, and they are the blind spot of "
        "every compatibility check, this one included.",
        mods=[j["file"] for j in undeclared],
    ))
    return findings


def check_environment(jars) -> list:
    client_only = [j for j in _active(jars)
                   if j["ok"] and j["environment"] == "client"]
    if not client_only:
        return []
    return [Finding(
        NOTE, "client_only_mods",
        f"{len(client_only)} client-only mod(s) in a server mods folder",
        "Fabric disables these for the server environment rather than failing, "
        "so they are harmless here — but they are dead weight, and they do get "
        "counted in mod-update checks.",
        mods=[j["mod_id"] or j["file"] for j in client_only],
    )]


def check_version_drift(gt) -> list:
    """profile.json disagreeing with the server directory.

    This is the check that exists because of a real outage: a rebuild reads the
    loader version out of the profile, so a stale profile silently reinstalls an
    old loader over a working one.
    """
    findings = []
    disk_loader = gt.get("loader_installed")
    prof_loader = gt.get("profile_loader")
    if disk_loader and prof_loader and disk_loader != prof_loader:
        findings.append(Finding(
            WARNING, "drift_loader",
            f"profile.json says loader {prof_loader}, disk has {disk_loader}",
            "A Fabric rebuild uses the profile's value. While these disagree, "
            "rebuilding will install the profile's version — which can undo a "
            "loader upgrade you just made.",
            fix={"action": "Rebuild at the version you actually want",
                 "detail": "The rebuild writes both, bringing them back in step."},
        ))
    disk_mc = gt.get("mc_version")
    prof_mc = gt.get("profile_mc")
    if disk_mc and prof_mc and disk_mc != prof_mc:
        findings.append(Finding(
            WARNING, "drift_mc",
            f"profile.json says Minecraft {prof_mc}, disk has {disk_mc}",
            "Mod compatibility checks use the profile's value, so they are "
            "currently answering questions about the wrong version.",
        ))
    jars = gt.get("loader_jars") or []
    if len(jars) > 1:
        findings.append(Finding(
            WARNING, "multiple_loaders",
            f"{len(jars)} Fabric Loader jars are installed",
            "Leftovers from successive rebuilds. Harmless, but it makes the "
            "installed version ambiguous to read off disk."
            + (f" The launch jar is wired to {gt.get('loader_launch')}, so "
               "that is the one that runs."
               if gt.get("loader_launch") else ""),
            mods=[f"{d['version']} ({d['path']})" for d in jars],
        ))
    return findings


# ── Pack overlay audit ──────────────────────────────────────────────────────
#
# A mod jar can ship several copies of its data, each gated on a range of
# Minecraft data pack formats, via `overlays` in pack.mcmeta. When the gates
# are wrong — or merely overlap — the server silently loads data written for a
# different Minecraft version, and the failure surfaces as an unexplained
# registry error naming the *mod*, with nothing to suggest a version gate was
# involved.
#
# Priority: where several overlays match, the last one declared wins. Confirmed
# against this project's own 2026-12-07 failure, where `overlay_data_26_1`
# (declared after `overlay_data_26_2`, both matching format 101.1) supplied the
# data that was actually loaded.


def _overlay_entries(pack_meta):
    ov = (pack_meta or {}).get("overlays") or {}
    entries = ov.get("entries") or []
    return [e for e in entries
            if isinstance(e, dict) and isinstance(e.get("directory"), str)]


def _overlay_bounds(entry):
    """(lo, hi) as (major, minor) tuples, or (None, None) when undeclared."""
    lo = _fmt_lo(entry.get("min_format"))
    hi = _fmt_hi(entry.get("max_format"))
    if lo is None or hi is None:
        f = entry.get("formats")
        f_lo = f_hi = None
        if isinstance(f, int) and not isinstance(f, bool):
            f_lo, f_hi = (f, 0), (f, _INF)
        elif isinstance(f, dict):
            f_lo = _fmt_lo(f.get("min_inclusive"))
            f_hi = _fmt_hi(f.get("max_inclusive"))
        elif isinstance(f, (list, tuple)) and len(f) >= 2:
            try:
                f_lo, f_hi = (int(f[0]), 0), (int(f[1]), _INF)
            except Exception:
                f_lo = f_hi = None
        if lo is None:
            lo = f_lo
        if hi is None:
            hi = f_hi
    return lo, hi


def _overlay_key_diff(jar_path, overlay_dir, cap=_OVERLAY_DIFF_CAP):
    """Compare an overlay's data files against the jar's base `data/` copies.

    Reports top-level JSON keys the overlay version drops. We cannot know which
    keys the server *requires* without Minecraft's own codecs, so this is a
    suspicion list, not a verdict — it becomes a verdict when a crash log names
    one of these keys.
    """
    out, compared, truncated = [], 0, False
    by_key = {}
    try:
        with zipfile.ZipFile(jar_path) as zf:
            names = zf.namelist()
            prefix = overlay_dir.rstrip("/") + "/"
            base = {n for n in names
                    if n.startswith("data/") and n.endswith(".json")}
            for n in names:
                if not n.startswith(prefix) or not n.endswith(".json"):
                    continue
                rel = n[len(prefix):]
                if not rel.startswith("data/") or rel not in base:
                    continue
                if compared >= cap:
                    truncated = True
                    break
                compared += 1
                try:
                    a = json.loads(zf.read(rel).decode("utf-8-sig"))
                    b = json.loads(zf.read(n).decode("utf-8-sig"))
                except Exception:
                    continue
                if not isinstance(a, dict) or not isinstance(b, dict):
                    continue
                missing = sorted(set(a.keys()) - set(b.keys()))
                if missing:
                    out.append({"file": rel, "missing_keys": missing})
                    for k in missing:
                        by_key.setdefault(k, []).append(rel)
    except Exception:
        return out, truncated, by_key
    return out, truncated, by_key


def check_pack_overlays(jars, gt) -> list:
    server_fmt = gt.get("data_format")
    if not server_fmt:
        return [Finding(
            NOTE, "overlay_no_format",
            "Could not read the server's data pack format",
            "Skipping the overlay audit. The format comes from version.json "
            "inside the server jar.",
        )]

    findings = []
    for j in _active(jars):
        if not j["ok"] or not j["pack_meta"]:
            continue
        entries = _overlay_entries(j["pack_meta"])
        if not entries:
            continue

        # Only data overlays are judged against the data format. An assets
        # overlay's range is in resource-pack formats and is server-irrelevant.
        data_overlays = []
        for e in entries:
            d = e["directory"].rstrip("/")
            if any(n.startswith(d + "/data/") for n in
                   (j["data_files"] or [])):
                data_overlays.append(e)
        if not data_overlays:
            try:
                with zipfile.ZipFile(j["path"]) as zf:
                    names = zf.namelist()
                data_overlays = [
                    e for e in entries
                    if any(n.startswith(e["directory"].rstrip("/") + "/data/")
                           for n in names)]
            except Exception:
                continue
        if not data_overlays:
            continue

        applicable = []
        for e in data_overlays:
            lo, hi = _overlay_bounds(e)
            if lo is None or hi is None:
                continue
            if lo <= server_fmt <= hi:
                applicable.append((e, lo, hi))
        if not applicable:
            continue

        label = f"{j['mod_id']} {j['version']}".strip()
        winner, w_lo, w_hi = applicable[-1]
        w_dir = winner["directory"].rstrip("/")

        if len(applicable) > 1:
            findings.append(Finding(
                WARNING, "overlay_overlap",
                f"{label} has {len(applicable)} data overlays matching this server",
                "Overlapping version gates. The last one declared wins, which "
                "is rarely what the author intended when the ranges overlap.",
                mods=[label],
                evidence=[f"server data pack format: "
                          f"{server_fmt[0]}.{server_fmt[1]}"] +
                         [f"{e['directory']}: "
                          f"{lo[0]}.{lo[1]} .. "
                          f"{hi[0]}.{'*' if hi[1] >= _INF else hi[1]}"
                          + ("   <-- wins" if e is winner else "")
                          for e, lo, hi in applicable],
            ))

        boundary_exact = (w_hi == server_fmt)
        diffs, truncated, by_key = _overlay_key_diff(j["path"], w_dir)
        if diffs:
            keys = sorted({k for d in diffs for k in d["missing_keys"]})
            # A single, deliberately-scoped overlay dropping keys is a
            # correct backport, not a fault: `ancient_artifacts_mod` on this
            # same server does exactly that and works. Overlapping gates are
            # the real signal, because then the author did not choose which
            # data applies here — declaration order did.
            sev = WARNING if len(applicable) > 1 else NOTE
            detail = (
                f"The overlay that applies here ({w_dir}) omits "
                f"{len(keys)} key(s) that the mod's own newer data carries. "
                "If Minecraft requires any of them, loading fails with a "
                "registry error that names the mod but not the overlay."
            )
            if boundary_exact:
                detail += (
                    f" The overlay's upper bound is exactly this server's "
                    f"format ({server_fmt[0]}.{server_fmt[1]}), which is the "
                    "most error-prone case: it is where an author's 'supports "
                    "26.1' most often means 'supported 26.1 as it was'."
                )
            findings.append(Finding(
                sev, "overlay_drops_keys",
                f"{label}: version-gated data drops {len(keys)} key(s) "
                f"on this Minecraft",
                detail,
                mods=[label],
                fix={"action": f"Remove the stale {w_dir} copies from the jar",
                     "detail": "Deleting the overlay copies of the affected "
                               "files makes the jar's correct base data apply. "
                               "A Minecraft version past this overlay's upper "
                               "bound fixes it too, as does a mod update."},
                evidence=[f"dropped keys: {', '.join(keys)}"] +
                         [f"{k}  ({len(by_key[k])} file(s)) e.g. "
                          f"{by_key[k][0]}"
                          for k in sorted(by_key, key=lambda x: (
                              -len(by_key[x]), x))[:8]] +
                         (["(comparison truncated)"] if truncated else []),
            ))
    return findings


# ── Crash log signatures ────────────────────────────────────────────────────

_SIG_LOADER_REPLACE = re.compile(
    r"Replace mod '([^']+)' \(([^)]+)\) ([^\s]+) with version ([^\s]+) or later")
_SIG_REQUIRES = re.compile(
    r"Mod '([^']+)' \(([^)]+)\) ([^\s]+) requires version ([^\s]+) or later of "
    r"mod '([^']+)'")
_SIG_NO_KEY = re.compile(r"No key (\w+) in MapLike")
_SIG_PARSE_PACK = re.compile(r"Failed to parse (\S+) from pack (\S+)")
_SIG_MISSING_JAR = re.compile(
    r"NoSuchFileException: .*[\\/]mods[\\/](.+?\.jar)")
_SIG_ANALYZE = re.compile(r"Error analyzing \[(.+?)\]")
_SIG_CLASSFILE = re.compile(r"Unsupported class file major version (\d+)")


# A completed start. Minecraft's own line — Geyser prints a near-identical
# "Done (2.0s)! Run /geyser help", which is not the server being up.
_SIG_READY = re.compile(r'Done \([0-9.]+s\)! For help')


_SIG_SERVER_DISABLED = re.compile(
    r"SERVER environment disabled: \[([^\]]*)\]")


def _signatures(text, logname):
    """Known failure signatures in one log. Returns a list of Findings."""
    out = []

    reqs = _SIG_REQUIRES.findall(text)
    repl = _SIG_LOADER_REPLACE.findall(text)
    if repl or reqs:
        fix = None
        for _name, mid, have, want in repl:
            if mid == "fabricloader":
                fix = {"action": f"Rebuild Fabric with loader {want} or newer",
                       "detail": f"The log asked for this directly: "
                                 f"{have} -> {want}."}
        out.append(Finding(
            BLOCKER,
            "log_loader_too_old" if fix else "log_resolution_failed",
            "A start attempt failed at mod resolution",
            "Fabric could not satisfy the installed mods' declared "
            "dependencies, so the server never began loading the world.",
            mods=[f"{name} {ver} requires {dep} >= {want}"
                  for name, _mid, ver, want, dep in reqs],
            fix=fix,
            evidence=[f"{logname}:"] +
                     [f"  {name} {have} -> needs {want}"
                      for name, _mid, have, want in repl],
        ))

    keys = sorted(set(_SIG_NO_KEY.findall(text)))
    packs = sorted({pk for _el, pk in _SIG_PARSE_PACK.findall(text)})
    if keys:
        out.append(Finding(
            BLOCKER, "log_registry_key",
            f"A start attempt failed loading data from "
            f"{', '.join(packs) if packs else 'a data pack'}",
            f"Minecraft required the key(s) {', '.join(keys)} and the data "
            "supplied did not have them. That is a version-mismatched data "
            "file, not a corrupt one.",
            mods=packs,
            evidence=[f"{logname}:"] + [f"missing key: {k}" for k in keys],
        ))

    missing_jars = sorted(set(_SIG_MISSING_JAR.findall(text)))
    if missing_jars:
        out.append(Finding(
            WARNING, "log_jar_vanished",
            f"{len(missing_jars)} jar(s) disappeared while Fabric was scanning",
            "Usually harmless: a mod update deleted the old jar while the "
            "server was trying to start. It does mean that log describes a "
            "state which no longer exists.",
            mods=missing_jars,
            evidence=[f"{logname}"],
        ))

    m = _SIG_CLASSFILE.search(text)
    if m:
        out.append(Finding(
            BLOCKER, "log_java_version",
            f"A mod was built for a newer Java than this one "
            f"(class file {m.group(1)})",
            "Install a newer JDK and point the profile's java_path at it.",
            evidence=[f"{logname}"]))

    for needle, code, title, detail in (
        ("FAILED TO BIND TO PORT", "log_port_in_use",
         "The server port is already in use",
         "Another server instance is probably still running."),
        ("You need to agree to the EULA", "log_eula",
         "The EULA has not been accepted", "Set eula=true in eula.txt."),
        ("OutOfMemoryError", "log_oom", "The server ran out of memory",
         "Raise ram_max, or reduce the mod set."),
    ):
        if needle in text:
            out.append(Finding(BLOCKER, code, title, detail,
                               evidence=[f"{logname}"]))
    return out


def scan_logs(logs_dir: str, loop_window_seconds=600, max_logs=600,
              max_bytes=4_000_000, budget_bytes=64_000_000,
              extra_dirs=()) -> dict:
    """Read recent server logs for known failure signatures.

    Reading only the newest log is the trap this whole module exists to avoid.
    Fabric stops at its first failing stage, so when you fix that stage the
    *next* failure is already sitting in an older log — the one from before
    you changed anything. Scanning back through recent attempts recovers it,
    and `failure_moved` reports when an earlier attempt got further than the
    latest one did.

    `extra_dirs` are merged into the same pool. The manager's own log folder
    only has the attempts the manager launched; Minecraft writes its own
    logs/latest.log however it was started. Both are evidence, and a start
    that succeeded outside the manager still proves the server comes up, so
    reading only one directory can leave an old crash looking current.
    """
    result = {"findings": [], "newest": None, "newest_mtime": None,
              "observed_mc": None, "observed_loader": None, "log_count": 0,
              "logs_read": 0, "server_disabled": [], "stage_history": [],
              "budget_exhausted": False, "last_success": None,
              "last_success_mtime": None}
    entries = []
    seen_paths = set()
    for d in [logs_dir] + [x for x in extra_dirs if x]:
        try:
            if not os.path.isdir(d) or os.path.realpath(d) in seen_paths:
                continue
            seen_paths.add(os.path.realpath(d))
            for f in os.listdir(d):
                if f.lower().endswith(".log"):
                    full = os.path.join(d, f)
                    entries.append((os.path.getmtime(full), full))
        except Exception:
            continue
    if not entries:
        return result
    entries.sort()
    result["log_count"] = len(entries)
    newest_mtime, newest = entries[-1]
    result["newest"] = newest
    result["newest_mtime"] = newest_mtime

    recent = [e for e in entries if newest_mtime - e[0] <= loop_window_seconds]
    if len(recent) >= 10:
        span = max(1.0, newest_mtime - recent[0][0])
        result["findings"].append(Finding(
            WARNING, "restart_loop",
            f"{len(recent)} start attempts in the last "
            f"{int(span // 60)} minute(s)",
            "auto_restart is relaunching a server that fails immediately. "
            "Stop the server before diagnosing, or the logs you are reading "
            "will keep being replaced underneath you.",
            fix={"action": "Stop the server",
                 "detail": f"Roughly one attempt every "
                           f"{span / max(1, len(recent) - 1):.0f}s."},
        ))

    first_by_code = {}
    first_mtime_by_code = {}
    seen_in = {}
    spent = 0
    newest_stage = 0
    for idx, (mtime, path) in enumerate(reversed(entries[-max_logs:])):
        name = os.path.basename(path)
        try:
            size = os.path.getsize(path)
            if size > max_bytes:
                continue
            if spent + size > budget_bytes:
                result["budget_exhausted"] = True
                break
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            spent += size
        except Exception:
            continue
        result["logs_read"] += 1

        if result["observed_mc"] is None:
            mc, loader = observed_versions(text)
            if mc:
                result["observed_mc"] = mc
                result["observed_loader"] = loader

        # A completed start is the one piece of evidence that settles every
        # earlier failure at once, whatever its cause and whether or not a
        # static check can see it: the server demonstrably came up after it.
        if _SIG_READY.search(text):
            if (result["last_success_mtime"] is None
                    or mtime > result["last_success_mtime"]):
                result["last_success_mtime"] = mtime
                result["last_success"] = name

        if not result["server_disabled"]:
            m = _SIG_SERVER_DISABLED.search(text)
            if m:
                result["server_disabled"] = [
                    s.strip() for s in m.group(1).split(",") if s.strip()]

        codes = []
        for f in _signatures(text, name):
            codes.append(f.code)
            seen_in.setdefault(f.code, []).append(name)
            if f.code not in first_by_code:
                first_by_code[f.code] = f
                first_mtime_by_code[f.code] = mtime
        staged = [c for c in codes if c in _STAGE]
        if staged:
            stage = max(_STAGE[c] for c in staged)
            if idx == 0:
                newest_stage = stage
            result["stage_history"].append({
                "log": name, "stage": stage, "codes": sorted(set(staged)),
                "mtime": mtime,
            })

    success_mtime = result["last_success_mtime"]
    for code, f in first_by_code.items():
        others = seen_in.get(code, [])
        if len(others) > 1:
            f.evidence.append(f"(seen in {len(others)} recent attempts)")
        if (success_mtime is not None
                and first_mtime_by_code.get(code, 0) < success_mtime):
            _mark_settled(f, "The server started successfully after this, in "
                             f"{result['last_success']}, so this attempt is "
                             "history — whatever it failed on, the server got "
                             "past it afterwards.")
        result["findings"].append(f)

    # Did an earlier attempt get further than the latest one? If so, the
    # later-stage failure is still ahead and the newest log cannot show it.
    if result["stage_history"]:
        if not newest_stage:
            newest_stage = result["stage_history"][0]["stage"]
        deeper = [h for h in result["stage_history"] if h["stage"] > newest_stage]
        if deeper:
            worst = max(deeper, key=lambda h: h["stage"])
            moved = Finding(
                WARNING, "failure_moved",
                f"An earlier attempt got further: "
                f"{_STAGE_NAMES.get(worst['stage'], 'later stage')}",
                "The newest log fails earlier than a previous one did, so the "
                "newest log cannot show you the later problem — but it has not "
                "gone away. Expect to meet it again once the current blocker "
                "is cleared.",
                evidence=[f"newest: {result['stage_history'][0]['log']} "
                          f"(stage {newest_stage}: "
                          f"{_STAGE_NAMES.get(newest_stage, '?')})",
                          f"earlier: {worst['log']} (stage {worst['stage']}: "
                          f"{_STAGE_NAMES.get(worst['stage'], '?')})"] +
                         [f"  {c}" for c in worst["codes"]],
            )
            latest_fail = max(h.get("mtime") or 0
                              for h in result["stage_history"])
            if (result["last_success_mtime"] is not None
                    and result["last_success_mtime"] > latest_fail):
                _mark_settled(moved, "The server has started successfully "
                              f"since, in {result['last_success']}, so which "
                              "of two outlived failures got further is now "
                              "only history.")
            result["findings"].append(moved)
    return result


# ── Orchestration ───────────────────────────────────────────────────────────
#
# Fabric fails in stages and stops at the first one. Ordering the fix plan by
# stage is the whole point of this module: a loader error and a datapack error
# can both be present, but you will only ever see the loader error, so "fix
# what the log says" leaves you restarting into the next hidden failure.

_STAGE = {
    "jar_unreadable":        1,
    "duplicate_mod":         1,
    "loader_too_old":        2,
    "loader_upper_bound":    2,
    "mc_mismatch":           3,
    "dependency_missing":    3,
    "dependency_version":    3,
    "mod_conflict":          3,
    "log_resolution_failed": 3,
    "log_loader_too_old":    2,
    "overlay_drops_keys":    4,
    "unpacked_mod_dir":      1,
    "filename_version_mismatch": 3,
    "failure_moved":         4,
    "overlay_overlap":       4,
    "log_registry_key":      4,
    "log_java_version":      5,
    "log_port_in_use":       5,
    "log_eula":              5,
    "log_oom":               5,
}

_STAGE_NAMES = {
    1: "mods folder integrity",
    2: "Fabric Loader resolution",
    3: "mod dependency resolution",
    4: "data pack / registry loading",
    5: "server runtime",
    9: "other",
}


# A log-side fault, and the static findings that would mean it is still live.
# Only faults a static check covers *completely* belong here. The loader
# qualifies: its version is read straight off disk, so "no static finding"
# really does mean "not the loader any more". A registry failure does not —
# the overlay audit catches one cause of it, not all of them, so the absence
# of an overlay finding proves nothing and that code is settled only by the
# success watermark in scan_logs, which is evidence rather than inference.
_LOG_SETTLED_BY = {
    "log_loader_too_old": (
        ("loader_too_old",),
        "The Fabric Loader now installed is new enough for every mod that "
        "declares a minimum, so the loader is no longer what stops it."),
    "log_resolution_failed": (
        ("loader_too_old", "dependency_missing", "dependency_version",
         "mod_conflict"),
        "Nothing in the mods folder now declares a dependency that is "
        "missing, too old, or in conflict."),
}


def _settle_history(findings) -> list:
    """Settle a log-side fault that the disk now contradicts.

    This is the weaker of the two ways a finding gets settled, and the one
    that works before the server has been restarted at all: scan_logs can
    settle anything older than a completed start, but until there is one,
    only a static check can speak. So where a static check is complete cover
    for a fault (see _LOG_SETTLED_BY) and it did not fire, the fault is gone.

    Runs after _cross_reference — that is what creates overlay_confirmed.
    """
    present = {f.code for f in findings}
    for f in findings:
        entry = _LOG_SETTLED_BY.get(f.code)
        if not entry or f.severity != BLOCKER or f.settled:
            continue
        statics, why = entry
        if present.intersection(statics):
            continue                      # the disk still shows the cause
        _mark_settled(f, why + " It is kept here as the record of that crash.")

    # `failure_moved` only means anything while the deeper failure it points
    # at is live. Once nothing static is left and every log-side blocker has
    # settled, it is reporting a race between two fixed crashes.
    if not [f for f in findings if f.severity == BLOCKER]:
        for f in findings:
            if f.code == "failure_moved" and not f.settled:
                _mark_settled(f, "Both attempts failed on faults that are no "
                                 "longer on disk, so which of them got "
                                 "further is now only history.")
    return findings


def _cross_reference(findings) -> list:
    """Promote a suspicion to a diagnosis where two checks agree.

    The overlay audit cannot know which keys Minecraft requires; the crash log
    knows exactly which key it wanted but not why it was absent. Together they
    name the file to fix.
    """
    by_code = {}
    for f in findings:
        by_code.setdefault(f.code, []).append(f)

    log_keys, log_packs = set(), set()
    for f in by_code.get("log_registry_key", []):
        for line in f.evidence:
            m = re.match(r"missing key: (\w+)", line)
            if m:
                log_keys.add(m.group(1))
        log_packs.update(f.mods)

    if not log_keys:
        return findings

    for f in by_code.get("overlay_drops_keys", []):
        dropped = set()
        for line in f.evidence:
            m = re.match(r"dropped keys: (.+)$", line)
            if m:
                dropped.update(k.strip() for k in m.group(1).split(","))
        mod_ids = {m.split()[0] for m in f.mods if m}
        hit_keys = dropped & log_keys
        if hit_keys and (not log_packs or mod_ids & log_packs):
            overlay = ""
            m2 = re.search(r"overlay that applies here \(([^)]+)\)", f.detail)
            if m2:
                overlay = m2.group(1)
            f.severity = BLOCKER
            f.code = "overlay_confirmed"
            f.title = (f.title.split(":")[0] +
                       ": stale version-gated data is why the server "
                       "cannot load")
            f.detail = (
                "Confirmed, not inferred: a crash log shows Minecraft asking "
                "for " + ", ".join(sorted(hit_keys)) + ", and "
                + (f"this mod's `{overlay}` copies of those files are what "
                   "removed it. " if overlay else
                   "this mod's version-gated copies of those files are what "
                   "removed it. ")
                + "The mod's own base data has the key; a version gate is "
                  "substituting older data on this Minecraft. The mod is not "
                  "out of date — its gate is wrong for this exact version.")
            _STAGE["overlay_confirmed"] = 4
    return findings


def run_preflight(profile_id=None, server_dir=None, mods_dir=None,
                  logs_dir=None, profile=None) -> dict:
    """Run every check. Returns a JSON-serialisable diagnosis."""
    started = time.time()
    resolved = {"profile_id": profile_id, "source": "explicit paths"}

    if not mods_dir or not server_dir:
        try:
            import features_v10
            if profile is None:
                profile = features_v10._profile_or_none(profile_id)
            if profile is not None:
                mods_dir = mods_dir or features_v10._mods_dir(profile)
                resolved["source"] = "active profile"
                resolved["profile_id"] = profile.get("id") or profile_id
                resolved["profile_name"] = profile.get("name")
        except Exception as exc:
            resolved["warning"] = f"could not resolve profile: {exc}"

    if mods_dir and not server_dir:
        server_dir = os.path.dirname(os.path.abspath(mods_dir))

    # A profile.json sitting beside the server directory is as good a source
    # as the manager's own loader, and it is what makes the drift check work
    # when this module is run standalone.
    if profile is None and server_dir:
        cand = os.path.join(os.path.dirname(os.path.abspath(server_dir)),
                            "profile.json")
        try:
            with open(cand, "r", encoding="utf-8") as fh:
                profile = json.load(fh)
            resolved["source"] = "profile.json beside server dir"
            resolved.setdefault("profile_id", (profile or {}).get("id"))
            resolved["profile_name"] = (profile or {}).get("name")
        except Exception:
            profile = None
    if server_dir and not logs_dir:
        guess = os.path.join(os.path.dirname(os.path.abspath(server_dir)), "logs")
        logs_dir = guess if os.path.isdir(guess) else os.path.join(server_dir, "logs")

    if not server_dir or not os.path.isdir(server_dir):
        return {
            "success": False,
            "reason": "could not locate the server directory",
            "resolved": resolved,
        }

    gt = ground_truth(server_dir, profile)
    jars = read_mods_dir(mods_dir) if mods_dir and os.path.isdir(mods_dir) else []

    native_logs = os.path.join(server_dir, "logs") if server_dir else None
    scan_dirs = [d for d in (logs_dir, native_logs) if d and os.path.isdir(d)]
    log_info = scan_logs(scan_dirs[0], extra_dirs=scan_dirs[1:]) if scan_dirs \
        else {"findings": [], "newest": None, "observed_mc": None,
              "observed_loader": None, "log_count": 0, "newest_mtime": None,
              "last_success": None, "last_success_mtime": None}
    gt["mc_observed"]     = log_info.get("observed_mc")
    gt["loader_observed"] = log_info.get("observed_loader")

    findings = []
    findings += check_jar_health(jars)
    findings += check_duplicates(jars)
    findings += check_version_syntax(jars)
    findings += check_loader_requirement(jars, gt)
    findings += check_mc_requirement(jars, gt)
    findings += check_mod_dependencies(
        jars, gt, disabled_ids=log_info.get("server_disabled"))
    findings += check_pack_overlays(jars, gt)
    findings += check_environment(jars)
    findings += check_mods_dir_contents(mods_dir, jars) if mods_dir else []
    findings += check_undeclared_mc(jars, gt)
    findings += check_version_drift(gt)
    findings += list(log_info.get("findings") or [])

    findings = _cross_reference(findings)
    findings = _settle_history(findings)
    findings.sort(key=lambda f: (_SEVERITY_RANK.get(f.severity, 9),
                                 _STAGE.get(f.code, 9), f.code))

    blockers = [f for f in findings if f.severity == BLOCKER]
    warnings = [f for f in findings if f.severity == WARNING]

    plan = []
    seen_actions = set()
    for f in sorted(blockers, key=lambda f: _STAGE.get(f.code, 9)):
        if not f.fix:
            continue
        action = (f.fix.get("action") or "").strip().lower()
        if action in seen_actions:
            continue
        seen_actions.add(action)
        stage = _STAGE.get(f.code, 9)
        plan.append({
            "stage":      stage,
            "stage_name": _STAGE_NAMES.get(stage, "other"),
            "action":     f.fix.get("action"),
            "detail":     f.fix.get("detail", ""),
            "because":    f.title,
        })

    stages_blocked = sorted({_STAGE.get(f.code, 9) for f in blockers})
    verdict = "blocked" if blockers else ("likely_starts" if warnings else "clean")

    return {
        "success":        True,
        "schema_version": SCHEMA_VERSION,
        "generated_at":   time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_ms":     int((time.time() - started) * 1000),
        "resolved":       resolved,
        "verdict":        verdict,
        "installed": {
            "mc_version":       gt["mc_version"],
            "mc_source":        gt["mc_source"],
            "mc_launch":        gt["mc_launch"],
            "mc_observed":      gt["mc_observed"],
            "data_format":      list(gt["data_format"]) if gt["data_format"] else None,
            "resource_format":  list(gt["resource_format"]) if gt["resource_format"] else None,
            "loader_installed": gt["loader_installed"],
            "loader_launch":    gt["loader_launch"],
            "loader_observed":  gt["loader_observed"],
            "loader_jars":      gt["loader_jars"],
            "profile_mc":       gt["profile_mc"],
            "profile_loader":   gt["profile_loader"],
            "java_path":        gt["java_path"],
            "errors":           gt["errors"],
        },
        "mods": {
            "total":      len(jars),
            "readable":   len([j for j in jars if j["ok"]]),
            "unreadable": len([j for j in jars if not j["ok"] and not j["disabled"]]),
            "disabled":   len([j for j in jars if j["disabled"]]),
            "client_only": len([j for j in _active(jars)
                                if j["ok"] and j["environment"] == "client"]),
        },
        "logs": {
            "dir":        logs_dir,
            "newest":     os.path.basename(log_info["newest"]) if log_info.get("newest") else None,
            "count":      log_info.get("log_count", 0),
            "last_success": log_info.get("last_success"),
        },
        "counts": {
            "blocker": len(blockers),
            "warning": len(warnings),
            "note":    len([f for f in findings if f.severity == NOTE]),
        },
        "stages_blocked":      stages_blocked,
        "stages_blocked_names": [_STAGE_NAMES.get(s, "other") for s in stages_blocked],
        "fix_plan":            plan,
        "findings":            [f.to_dict() for f in findings],
    }


# ── Plain language ──────────────────────────────────────────────────────────
#
# The technical sections below are precise but they assume you already know
# what a loader, a pack format and a registry are. This layer says the same
# things in ordinary words. It is not a summary — every blocker gets a
# translation, so nothing is only explained in jargon.

_PLAIN = {
    "loader_too_old": (
        "Fabric Loader is the small program that lets mods run at all. Some "
        "of your mods have been updated to versions that need a newer Fabric "
        "Loader than the one installed, so the server gives up immediately — "
        "before it even opens the world.",
        "Install the newer Fabric Loader. Your mods are fine; only the "
        "Loader is behind. No mod anywhere sets a maximum, so a newer Loader "
        "cannot break anything.",
    ),
    "log_loader_too_old": (
        "The server's own crash message says the same thing: the Loader is "
        "too old for the mods installed.",
        "Same fix as above — this is not a second problem.",
    ),
    "overlay_confirmed": (
        "This mod is NOT out of date, which is why updating it did not help. "
        "Inside the mod file there are several copies of its data, one per "
        "Minecraft version, and the mod chooses which copy to use. On your "
        "exact Minecraft version it chooses an old copy, and that old copy is "
        "missing a detail Minecraft now insists on. Minecraft refuses to load "
        "and blames the mod, with nothing to hint that a version choice went "
        "wrong. This is a packaging mistake by the mod author.",
        "Delete the stale copies from inside the mod file so its correct, "
        "newer data gets used. Updating the mod will not fix it (you already "
        "have the newest). Moving the server to a later Minecraft version "
        "would also sidestep it.",
    ),
    "log_registry_key": (
        "A crash log shows Minecraft asking a mod for a piece of information "
        "the mod did not provide, and stopping.",
        "This is the same problem as the mod listed above — not a separate "
        "one.",
    ),
    "failure_moved": (
        "Your most recent crash is not your only problem. The server fails "
        "in stages and stops at the first one, so the newest crash message "
        "can only ever show you the earliest fault. An earlier attempt today "
        "got further and hit a different wall. That wall is still there, "
        "waiting behind the current one.",
        "Expect to fix two things, not one. The fix plan is in the order the "
        "server will hit them.",
    ),
    "unpacked_mod_dir": (
        "One item in your mods folder is an opened-up folder rather than a "
        "single .jar file. Minecraft only reads .jar files, so that folder is "
        "doing nothing at all — even though it looks installed and sits right "
        "next to the real mods.",
        "If that folder is the version you actually wanted, note that a "
        "different .jar of the same mod is the one really running. Delete the "
        "folder, or zip it back into a .jar.",
    ),
    "filename_version_mismatch": (
        "This mod does not state which Minecraft version it is for, so "
        "nothing can check it. Its filename mentions a different version "
        "from the one your server runs, which is a hint — not proof — that "
        "the wrong download is installed.",
        "Open the file name and check it against your server's version. This "
        "is worth a look precisely because no automatic check can cover it.",
    ),
    "overlay_overlap": (
        "This mod contains more than one copy of its data that both claim to "
        "fit your Minecraft version. When that happens the mod does not "
        "really choose — whichever was listed last silently wins. It may "
        "happen to be the right one today.",
        "Nothing to do right now. Worth remembering if this mod starts "
        "behaving oddly after a version change.",
    ),
    "duplicate_mod": (
        "The same mod is installed twice, as two different files. The server "
        "refuses to start rather than guess which you meant. This usually "
        "means an update downloaded the new file without deleting the old.",
        "Delete the older of the two files.",
    ),
    "dependency_missing": (
        "A mod needs another mod that is not installed, and treats that as "
        "essential rather than optional.",
        "Install the mods listed, or remove the mod that is asking for them.",
    ),
    "jar_unreadable": (
        "One file in your mods folder cannot be opened — usually an "
        "interrupted download. One damaged file stops the whole server.",
        "Delete it and download it again.",
    ),
    "restart_loop": (
        "The server is set to restart itself automatically when it stops. "
        "Because it is failing instantly, it is relaunching over and over, "
        "writing a new crash log every few seconds.",
        "Stop the server before trying to diagnose anything, or the logs you "
        "are reading will be replaced underneath you.",
    ),
    "version_not_semver": (
        "A few mods number their versions in a way Fabric cannot compare "
        "properly (for example '2.5.5n'). Harmless by itself, but it makes "
        "any dependency message about those mods unreliable.",
        "Nothing to do. Just do not fully trust version complaints naming "
        "these mods.",
    ),
    "drift_loader": (
        "The manager's saved note of which Fabric Loader you use disagrees "
        "with what is actually installed. This matters because rebuilding "
        "the server trusts the saved note — so a rebuild can quietly put the "
        "old Loader back and undo an upgrade you just made.",
        "Rebuild at the version you actually want; that writes both and "
        "brings them back into step.",
    ),
    "multiple_loaders": (
        "Several Fabric Loader versions are installed side by side, left "
        "over from past rebuilds. The newest is used, but it makes the "
        "installed version hard to read at a glance.",
        "Harmless. A clean rebuild tidies it.",
    ),
    "mc_mismatch": (
        "These mods say outright that they do not support your Minecraft "
        "version.",
        "Update them, remove them, or move the server to a version they all "
        "accept.",
    ),
    "mc_undeclared": (
        "These mods never say which Minecraft version they are for. No "
        "check — including this one — can verify them. They are the blind "
        "spot.",
        "Nothing to do. Worth knowing when a problem has no other "
        "explanation.",
    ),
    "client_only_mods": (
        "These mods only do anything on a player's own computer, not on the "
        "server. The server switches them off by itself.",
        "Harmless. They can be removed to tidy up.",
    ),
    "log_port_in_use": (
        "Something is already using the server's network port — almost "
        "always an older copy of the server still running.",
        "Close the other server, then start this one.",
    ),
    "log_oom": (
        "The server ran out of memory.",
        "Raise the memory limit, or run fewer mods.",
    ),
    "log_eula": (
        "Minecraft's licence agreement has not been accepted yet.",
        "Set eula=true in eula.txt.",
    ),
    "log_java_version": (
        "A mod was built for a newer version of Java than the one the server "
        "is using.",
        "Install a newer Java, then point the profile at it.",
    ),
}

# log-side finding -> the static finding that is the same fault
_LOG_TWIN = {
    "log_loader_too_old":    "loader_too_old",
    "log_resolution_failed": "loader_too_old",
    "log_registry_key":      "overlay_confirmed",
}


_GLOSSARY = [
    ("Fabric Loader",
     "the small program that lets mods run. Separate from Minecraft itself, "
     "and updated separately."),
    ("mod / .jar",
     "one mod is one .jar file in the mods folder. Folders and other files "
     "there are ignored."),
    ("data pack format",
     "a number Minecraft uses to say what shape its data files must be. It "
     "changes between versions, which is how a mod can be 'for' your version "
     "and still ship the wrong files."),
    ("stage",
     "the server starts in steps: check the files, check the Loader, check "
     "the mods fit together, load the world data, run. It stops at the first "
     "step that fails, which is why one crash message can hide another."),
]


def plain_summary(diag: dict) -> list:
    """The report in ordinary words. Returns markdown lines."""
    out = []
    w = out.append
    findings = diag.get("findings") or []
    blockers = [f for f in findings if f["severity"] == BLOCKER]
    warnings = [f for f in findings if f["severity"] == WARNING]

    w("## In plain words")
    w("")
    if not blockers:
        w("**Nothing here will stop the server starting.** There are some "
          "things worth knowing about further down, but none of them is "
          "holding you up.")
        w("")
    else:
        present = {f["code"] for f in blockers}
        items = []
        for f in blockers:
            key = f["code"]
            if key not in _PLAIN:
                continue
            # Drop the log-side view when the check that explains it is here.
            twin = _LOG_TWIN.get(key)
            if twin and twin in present:
                continue
            items.append(f)

        n = len(items)
        stages = diag.get("stages_blocked") or []
        w(f"**The server will not start.** There "
          f"{'is 1 thing' if n == 1 else f'are {n} things'} wrong"
          + (", and they happen at different points in the startup, so the "
             "crash message you saw could only ever show you the first one."
             if len(stages) > 1 else "."))
        w("")

        for i, f in enumerate(items, 1):
            means, todo = _PLAIN[f["code"]]
            w(f"**{i}. {f['title']}**")
            w("")
            w(means)
            w("")
            w(f"*What to do:* {todo}")
            w("")

    settled = [f for f in findings if f.get("settled")]
    if settled:
        w("### Already fixed since those crashes")
        w("")
        w("Earlier attempts died on these, which is why your crash message "
          "named them. The cause is gone from disk now, so there is nothing "
          "left to do about them \u2014 they are listed only so the old logs "
          "make sense.")
        w("")
        for f in settled:
            w(f"- {f['title']}")
        w("")

    if warnings:
        w("### Worth knowing, but not stopping you")
        w("")
        for f in warnings:
            entry = _PLAIN.get(f["code"])
            if not entry:
                continue
            w(f"- **{f['title']}** — {entry[0].split('. ')[0]}.")
        w("")

    w("### Words used here")
    w("")
    for term, meaning in _GLOSSARY:
        w(f"- **{term}** — {meaning}")
    w("")
    return out


# ── Report rendering ────────────────────────────────────────────────────────

_SEV_LABEL = {BLOCKER: "BLOCKER", WARNING: "WARNING", NOTE: "NOTE"}


def _fmt_format(pair):
    if not pair:
        return "unknown"
    return f"{pair[0]}.{pair[1]}"


def render_report(diag: dict) -> str:
    """A written report. This is the deliverable — the thing you read when the
    server is down and you have ten minutes before the players ask again."""
    if not diag.get("success"):
        return f"# Preflight failed\n\n{diag.get('reason', 'unknown error')}\n"

    inst = diag["installed"]
    res  = diag.get("resolved") or {}
    out  = []
    w    = out.append

    name = res.get("profile_name") or res.get("profile_id") or "server"
    w(f"# Server preflight — {name}")
    w("")
    w(f"Generated {diag['generated_at']} · {diag['elapsed_ms']} ms · "
      f"schema v{diag['schema_version']}")
    w("")

    verdict = diag["verdict"]
    if verdict == "blocked":
        stages = ", ".join(diag["stages_blocked_names"])
        w(f"## Verdict: **will not start** — blocked at: {stages}")
        w("")
        if len(diag["stages_blocked"]) > 1:
            w("> Fabric stops at the first failing stage, so **these were not "
              "all visible in the log**. Fixing only what the log named would "
              "have restarted you straight into the next one.")
            w("")
    elif verdict == "likely_starts":
        w("## Verdict: no blockers found")
        w("")
        w("Nothing here should stop startup. The warnings below are worth "
          "reading before the next version change.")
        w("")
    else:
        w("## Verdict: clean")
        w("")

    out.extend(plain_summary(diag))

    plan = diag.get("fix_plan") or []
    if plan:
        w("## Fix plan")
        w("")
        w("In the order Fabric will hit them:")
        w("")
        for i, step in enumerate(plan, 1):
            w(f"{i}. **{step['action']}**  _({step['stage_name']})_")
            if step.get("detail"):
                w(f"   - {step['detail']}")
            w(f"   - because: {step['because']}")
        w("")

    w("## Installed, as read from disk")
    w("")
    w("| | |")
    w("|---|---|")
    w(f"| Minecraft | {inst['mc_version'] or 'unknown'}"
      f"{'  (from ' + inst['mc_source'] + ')' if inst.get('mc_source') else ''} |")
    if inst.get("mc_observed") and inst["mc_observed"] != inst["mc_version"]:
        w(f"| Minecraft, per last log | {inst['mc_observed']} |")
    w(f"| Data pack format | {_fmt_format(inst['data_format'])} |")
    w(f"| Fabric Loader (newest on disk) | {inst['loader_installed'] or 'unknown'} |")
    if inst.get("loader_launch"):
        w(f"| Fabric Loader the launch jar uses | {inst['loader_launch']} |")
    if inst.get("loader_observed"):
        w(f"| Fabric Loader, per last log | {inst['loader_observed']} |")
    w(f"| profile.json says | MC {inst['profile_mc'] or '?'}, "
      f"loader {inst['profile_loader'] or '?'} |")
    mods = diag["mods"]
    w(f"| Mods | {mods['readable']} readable of {mods['total']}"
      f"{', ' + str(mods['unreadable']) + ' unreadable' if mods['unreadable'] else ''}"
      f"{', ' + str(mods['client_only']) + ' client-only' if mods['client_only'] else ''} |")
    logs = diag.get("logs") or {}
    if logs.get("newest"):
        w(f"| Newest log | {logs['newest']} (of {logs['count']}) |")
    w("")
    if len(inst.get("loader_jars") or []) > 1:
        w("Loader jars present: " +
          ", ".join(d["version"] for d in inst["loader_jars"]))
        w("")

    for sev in (BLOCKER, WARNING, NOTE):
        group = [f for f in diag["findings"] if f["severity"] == sev]
        if not group:
            continue
        heading = {BLOCKER: "Blockers", WARNING: "Warnings",
                   NOTE: "Notes"}[sev]
        w(f"## {heading}")
        w("")
        for f in group:
            w(f"### {f['title']}"
              + ("  _(already fixed)_" if f.get("settled") else ""))
            w("")
            w(f"`{f['code']}`")
            w("")
            # The plain-words gloss for a log code explains a live fault;
            # once settled, the detail text says the true thing instead.
            entry = None if f.get("settled") else _PLAIN.get(f["code"])
            if entry:
                w(f"**In plain words:** {entry[0]}")
                w("")
            if f.get("detail"):
                w(f["detail"])
                w("")
            if f.get("fix"):
                w(f"**Fix:** {f['fix'].get('action')}")
                if f["fix"].get("detail"):
                    w("")
                    w(f["fix"]["detail"])
                w("")
            if f.get("mods"):
                shown = f["mods"][:25]
                w("Mods involved:")
                w("")
                for m in shown:
                    w(f"- {m}")
                if len(f["mods"]) > len(shown):
                    w(f"- …and {len(f['mods']) - len(shown)} more")
                w("")
            if f.get("evidence"):
                w("```")
                for line in f["evidence"][:14]:
                    w(line)
                w("```")
                w("")
    return "\n".join(out) + "\n"


# ── CLI ─────────────────────────────────────────────────────────────────────

def main(argv=None):
    import argparse
    import sys

    # The report is typeset with en/em dashes; a Windows console defaults to
    # cp1252 and would mangle them.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(
        prog="preflight_v10",
        description="Diagnose why a Fabric server will not start, and in what "
                    "order to fix it.")
    ap.add_argument("--profile", dest="profile_id", default=None,
                    help="profile id (default: the active profile)")
    ap.add_argument("--server-dir", default=None,
                    help="server directory, for use outside the manager")
    ap.add_argument("--mods-dir", default=None,
                    help="mods directory (default: <server-dir>/mods)")
    ap.add_argument("--logs-dir", default=None,
                    help="manager log directory (default: alongside the "
                         "server directory)")
    ap.add_argument("--json", action="store_true",
                    help="emit the raw diagnosis as JSON")
    ap.add_argument("--out", default=None,
                    help="write the report to this file instead of stdout")
    args = ap.parse_args(argv)

    server_dir = args.server_dir
    mods_dir   = args.mods_dir
    if server_dir and not mods_dir:
        mods_dir = os.path.join(server_dir, "mods")

    diag = run_preflight(profile_id=args.profile_id, server_dir=server_dir,
                         mods_dir=mods_dir, logs_dir=args.logs_dir)

    text = json.dumps(diag, indent=2) if args.json else render_report(diag)

    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8") as fh:
                fh.write(text)
            print(f"Wrote {args.out}")
        except Exception as exc:
            print(f"Could not write {args.out}: {exc}")
            return 2
    else:
        print(text)

    if not diag.get("success"):
        return 2
    return 1 if diag.get("verdict") == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
