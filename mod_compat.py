"""
Mod compatibility checking — will a version change break the installed mods?

Feature 1 of COMPAT_CHECK_SPEC.md. Given a target Minecraft (and optionally
Fabric loader) version, read every jar in the active profile's mods folder,
pull its declared `depends: minecraft` / `depends: fabricloader` ranges, and
sort the mods into compatible / incompatible / unknown.

This is **advisory only**. Nothing here ever blocks an update. When a range
cannot be parsed the mod lands in `unknown`, never in `incompatible` — we
warn, we do not guess.

Version-range grammar (Fabric's, which looks like semver but isn't quite):
https://fabricmc.net/wiki/documentation:fabric_mod_json_spec

    *  or (empty)     any version
    26.1.2           exact match
    26.1.x  26.1.*   x-range: any 26.1.z
    ~26.1.2          tilde: >=26.1.2 <26.2.0
    ~26.1            >=26.1.0 <26.2.0
    ~26.1-           as above, prereleases allowed
    ^26.1.2          caret: >=26.1.2 <27.0.0
    >=26.1 <26.3     space-separated comparators are AND-ed
    [26.1,26.3)      interval, inclusive [ ] / exclusive ( )
    [26.1,)          open upper bound
    a,b              top-level commas are OR (Fabric list semantics)

The comma is OR because `_flatten_deps` in mod_inspector joins a manifest's
list-of-ranges with commas, and Fabric satisfies a list if ANY entry matches.
Commas inside brackets are interval separators and are not split on.
"""

from __future__ import annotations

import os
import re

try:
    import mod_inspector
    _INSPECTOR_AVAILABLE = True
except Exception:
    _INSPECTOR_AVAILABLE = False


# ── Version parsing ──────────────────────────────────────────────────────────

# Leading dotted-numeric run. Deliberately lenient: "2.5.5m" yields 2.5.5 and
# "fabric-2.1.2+mc26.1.2" yields 2.1.2, which is what we want for ordering.
_NUMERIC_RUN = re.compile(r"\d+(?:\.\d+)*")


class Version:
    """A parsed version. Comparable. Tolerates non-semver input by keeping
    whatever numeric prefix it can find and stashing the rest."""

    __slots__ = ("release", "pre", "raw", "numeric")

    def __init__(self, raw: str):
        self.raw = (raw or "").strip()
        self.release = ()
        self.pre = ()
        self.numeric = False

        body = self.raw
        # Strip build metadata — never affects ordering.
        if "+" in body:
            body = body.split("+", 1)[0]

        # Prerelease is whatever follows the first '-' after the numbers.
        pre_str = ""
        match = _NUMERIC_RUN.search(body)
        if match:
            self.numeric = True
            self.release = tuple(int(p) for p in match.group(0).split("."))
            tail = body[match.end():]
            if tail.startswith("-"):
                pre_str = tail[1:]

        if pre_str:
            self.pre = tuple(_pre_key(p) for p in pre_str.split("."))

    def _padded(self, width: int):
        return self.release + (0,) * (width - len(self.release))

    def _cmp_key(self, other: "Version"):
        width = max(len(self.release), len(other.release), 3)
        # A version with a prerelease sorts BEFORE the same release without
        # one: 26.1.0-beta < 26.1.0. () sorts before any non-empty tuple, so
        # the flag inverts it.
        return (self._padded(width), 0 if self.pre else 1, self.pre)

    def __eq__(self, other):
        if not isinstance(other, Version):
            return NotImplemented
        return self._cmp_key(other) == other._cmp_key(self)

    def __lt__(self, other):
        return self._cmp_key(other) < other._cmp_key(self)

    def __le__(self, other):
        return self._cmp_key(other) <= other._cmp_key(self)

    def __gt__(self, other):
        return self._cmp_key(other) > other._cmp_key(self)

    def __ge__(self, other):
        return self._cmp_key(other) >= other._cmp_key(self)

    def __hash__(self):
        return hash((self.release, self.pre))

    def __repr__(self):
        return f"Version({self.raw!r})"


def _pre_key(part: str):
    """Semver prerelease ordering: numeric identifiers compare numerically and
    rank below alphanumeric ones."""
    if part.isdigit():
        return (0, int(part), "")
    return (1, 0, part)


def parse_version(raw: str) -> Version:
    return Version(raw)


# ── Range parsing ────────────────────────────────────────────────────────────

class Matcher:
    """Callable range test. `understood` is False when the range used syntax we
    could not parse — such a matcher answers True for everything, because this
    system is advisory and must err toward allowing."""

    __slots__ = ("_fn", "understood", "source")

    def __init__(self, fn, understood: bool, source: str):
        self._fn = fn
        self.understood = understood
        self.source = source

    def __call__(self, version: str) -> bool:
        if not self.understood:
            return True
        try:
            return bool(self._fn(parse_version(version)))
        except Exception:
            return True

    def __repr__(self):
        state = "ok" if self.understood else "unparsed"
        return f"Matcher({self.source!r}, {state})"


_ALWAYS = lambda v: True  # noqa: E731

_WILDCARD_PART = ("x", "X", "*")


def _split_top_level(text: str, sep: str = ","):
    """Split on `sep`, ignoring separators inside [] or ()."""
    parts, depth, current = [], 0, []
    for ch in text:
        if ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
        if ch == sep and depth <= 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))
    return [p.strip() for p in parts if p.strip()]


def _bump(release: tuple, index: int) -> tuple:
    """Increment `release` at `index`, zeroing everything after it."""
    padded = list(release) + [0] * (index + 1 - len(release))
    padded[index] += 1
    return tuple(padded[: index + 1])


def _as_version(parts: tuple) -> Version:
    v = Version("")
    v.release = parts
    v.numeric = True
    return v


def _numeric_prefix(text: str):
    """Leading dotted-int parts of `text`, stopping at the first wildcard.
    Returns (parts, saw_wildcard) or (None, _) if nothing numeric is there."""
    chunks = text.split(".")
    parts, saw_wildcard = [], False
    for chunk in chunks:
        if chunk in _WILDCARD_PART:
            saw_wildcard = True
            break
        if not chunk.isdigit():
            return None, saw_wildcard
        parts.append(int(chunk))
    return tuple(parts), saw_wildcard


def _release_only(a: Version, b: Version):
    """Compare two versions on their release numbers alone, ignoring any
    prerelease tag. Returns -1, 0 or 1."""
    width = max(len(a.release), len(b.release), 3)
    pa, pb = a._padded(width), b._padded(width)
    return (pa > pb) - (pa < pb)


def _range_between(low, high_exclusive, allow_pre: bool):
    """low <= v < high_exclusive. Either bound may be None (open)."""
    def test(v: Version) -> bool:
        if v.pre and not allow_pre:
            # A prerelease only counts when the range explicitly allows it or
            # the bound itself is a prerelease.
            if not (low is not None and low.pre):
                return False

        # When prereleases are allowed, compare on release numbers alone.
        # Otherwise 26.1.0-beta would fall below a lower bound of 26.1.0 —
        # correct semver ordering, but not what "~26.1-" is asking for.
        loose = allow_pre and bool(v.pre)

        if low is not None:
            below = _release_only(v, low) < 0 if loose else v < low
            if below:
                return False
        if high_exclusive is not None:
            above = (_release_only(v, high_exclusive) >= 0 if loose
                     else v >= high_exclusive)
            if above:
                return False
        return True
    return test


def _parse_comparator(token: str):
    """One comparator/tilde/caret/x-range term. Returns a predicate or None."""
    token = token.strip()
    if not token:
        return None

    if token in ("*", "any", "ANY"):
        return _ALWAYS

    # Trailing '-' means "prereleases are acceptable" (e.g. "~26.1-").
    allow_pre = token.endswith("-")
    if allow_pre:
        token = token[:-1].strip()

    # ~ tilde and ^ caret
    if token[:1] in ("~", "^"):
        op, body = token[0], token[1:].strip()
        parts, _ = _numeric_prefix(body)
        if not parts:
            return None
        low = _as_version(parts)
        if op == "~":
            # ~26.1.2 and ~26.1 both cap at the next minor; ~26 caps at major.
            index = 0 if len(parts) == 1 else 1
        else:
            index = 0
        return _range_between(low, _as_version(_bump(parts, index)), allow_pre)

    # >= > <= < = ==
    match = re.match(r"^(>=|<=|==|=|>|<)\s*(.+)$", token)
    if match:
        op, body = match.group(1), match.group(2).strip()
        parts, wildcard = _numeric_prefix(body)
        if not parts:
            return None
        bound = _as_version(parts) if wildcard else parse_version(body)
        if not bound.numeric:
            return None
        if op == ">=":
            return lambda v: v >= bound
        if op == ">":
            return lambda v: v > bound
        if op == "<=":
            return lambda v: v <= bound
        if op == "<":
            return lambda v: v < bound
        return lambda v: v == bound

    # Bare version, possibly an x-range: 26.1.x / 26.1.* / 26.1.2
    parts, wildcard = _numeric_prefix(token)
    if parts is None:
        return None
    if wildcard:
        if not parts:
            return _ALWAYS  # "x" or "*.*" — everything
        return _range_between(_as_version(parts),
                              _as_version(_bump(parts, len(parts) - 1)),
                              allow_pre)
    exact = parse_version(token)
    if not exact.numeric:
        return None
    return lambda v: v == exact


def _parse_interval(token: str):
    """Maven-style interval: [26.1,26.3) (26.1,26.3] [26.1,) [26.1]"""
    open_ch, close_ch = token[0], token[-1]
    if open_ch not in "[(" or close_ch not in "])":
        return None
    inner = token[1:-1]
    bounds = [b.strip() for b in inner.split(",")]

    if len(bounds) == 1:
        # [26.1] — a single pinned version.
        if open_ch != "[" or close_ch != "]":
            return None
        parts, _ = _numeric_prefix(bounds[0])
        if not parts:
            return None
        pinned = _as_version(parts)
        return lambda v: v == pinned

    if len(bounds) != 2:
        return None

    low_txt, high_txt = bounds
    low = high = None
    if low_txt:
        parts, _ = _numeric_prefix(low_txt)
        if parts is None or not parts:
            return None
        low = _as_version(parts)
    if high_txt:
        parts, _ = _numeric_prefix(high_txt)
        if parts is None or not parts:
            return None
        high = _as_version(parts)
    if low is None and high is None:
        return None

    low_inclusive = open_ch == "["
    high_inclusive = close_ch == "]"

    def test(v: Version) -> bool:
        if low is not None:
            if v < low or (not low_inclusive and v == low):
                return False
        if high is not None:
            if v > high or (not high_inclusive and v == high):
                return False
        return True
    return test


def parse_version_range(range_str: str) -> Matcher:
    """Compile a Fabric version range into a callable `is_compatible(str)`.

    Ranges we cannot parse produce a Matcher with `understood == False` that
    returns True for every input — advisory system, err toward allowing.
    """
    source = (range_str or "").strip()
    if source in ("", "*", "any"):
        return Matcher(_ALWAYS, True, source or "*")

    or_terms = _split_top_level(source, ",")
    predicates = []
    for term in or_terms:
        if term.startswith(("[", "(")) and term.endswith(("]", ")")):
            built = _parse_interval(term)
        else:
            # Space-separated comparators are AND-ed: ">=26.1 <26.3"
            conjuncts = [_parse_comparator(t) for t in term.split()]
            if any(c is None for c in conjuncts) or not conjuncts:
                built = None
            else:
                built = (lambda cs: lambda v: all(c(v) for c in cs))(conjuncts)
        if built is None:
            return Matcher(_ALWAYS, False, source)
        predicates.append(built)

    if not predicates:
        return Matcher(_ALWAYS, False, source)

    fn = (lambda ps: lambda v: any(p(v) for p in ps))(predicates)
    return Matcher(fn, True, source)


def is_compatible(range_str: str, version: str) -> bool:
    """Convenience one-shot. Unparseable ranges answer True."""
    return parse_version_range(range_str)(version)


# ── Reading declared dependencies out of a jar ───────────────────────────────

def extract_dependency(dependencies, dep_id: str):
    """Pull the range declared for `dep_id` out of the flattened dependency
    list mod_inspector produces (["minecraft ~26.1", "fabricloader >=0.19"]).
    Returns the range string, or None when the mod declares no such dep."""
    if not dependencies:
        return None
    prefix = dep_id.lower()
    for entry in dependencies:
        if not isinstance(entry, str):
            continue
        entry = entry.strip()
        lowered = entry.lower()
        if lowered == prefix:
            return "*"          # declared with no constraint
        if lowered.startswith(prefix + " "):
            return entry[len(dep_id):].strip()
    return None


# ── The report ───────────────────────────────────────────────────────────────

class CompatReport:
    """Result of checking a profile's mods against a target version.

    Each bucket holds dicts shaped for direct JSON serialisation to the UI:
        {file, mod_id, name, version, mc_range, loader_range, reason, url}
    """

    def __init__(self, target_mc: str, target_fabric_loader=None):
        self.target_mc = target_mc
        self.target_fabric_loader = target_fabric_loader
        self.compatible = []
        self.incompatible = []
        self.unknown = []
        self.errors = []

    @property
    def would_break(self) -> int:
        return len(self.incompatible)

    @property
    def total(self) -> int:
        return len(self.compatible) + len(self.incompatible) + len(self.unknown)

    def to_dict(self) -> dict:
        return {
            "success": True,
            "target_mc": self.target_mc,
            "target_fabric_loader": self.target_fabric_loader,
            "compatible": self.compatible,
            "incompatible": self.incompatible,
            "unknown": self.unknown,
            "errors": self.errors,
            "counts": {
                "compatible": len(self.compatible),
                "incompatible": len(self.incompatible),
                "unknown": len(self.unknown),
                "total": self.total,
            },
            "would_break": self.would_break,
            "has_warnings": bool(self.incompatible or self.unknown),
        }


def check_jar_compat(jar_path: str, target_mc: str, target_fabric_loader=None):
    """Check a single jar. Returns (bucket_name, entry_dict) where bucket_name
    is one of "compatible" / "incompatible" / "unknown"."""
    if not _INSPECTOR_AVAILABLE:
        raise RuntimeError("mod_inspector is not importable")

    info = mod_inspector.inspect_jar(jar_path) or {}
    # inspect_jar reports failure in-band rather than raising.
    if info.get("success") is False:
        raise ValueError(info.get("reason") or "could not inspect jar")

    meta = info.get("metadata") or {}
    deps = meta.get("dependencies") or []

    entry = {
        "file": os.path.basename(jar_path),
        "mod_id": meta.get("mod_id") or "",
        "name": meta.get("name") or os.path.basename(jar_path),
        "version": meta.get("version") or "",
        "url": meta.get("url") or meta.get("homepage") or "",
        "mc_range": extract_dependency(deps, "minecraft"),
        "loader_range": extract_dependency(deps, "fabricloader"),
        "reason": "",
    }

    unparsed = []

    # Minecraft — the range that actually matters for the incident this
    # feature exists to prevent.
    if entry["mc_range"] is not None:
        matcher = parse_version_range(entry["mc_range"])
        if not matcher.understood:
            unparsed.append(f"could not parse minecraft range {entry['mc_range']!r}")
        elif not matcher(target_mc):
            entry["reason"] = (f"requires Minecraft {entry['mc_range']}, "
                               f"target is {target_mc}")
            return "incompatible", entry
    else:
        unparsed.append("declares no minecraft dependency")

    # Fabric loader — only checked when a target loader version was supplied.
    if target_fabric_loader and entry["loader_range"] is not None:
        matcher = parse_version_range(entry["loader_range"])
        if not matcher.understood:
            unparsed.append(
                f"could not parse fabricloader range {entry['loader_range']!r}")
        elif not matcher(target_fabric_loader):
            entry["reason"] = (f"requires Fabric loader {entry['loader_range']}, "
                               f"target is {target_fabric_loader}")
            return "incompatible", entry

    if unparsed:
        entry["reason"] = "; ".join(unparsed)
        return "unknown", entry

    entry["reason"] = f"compatible with Minecraft {target_mc}"
    return "compatible", entry


def check_mods_dir(mods_dir: str, target_mc: str, target_fabric_loader=None) -> CompatReport:
    """Check every .jar in `mods_dir`. Never raises for a single bad jar —
    those land in `report.errors` so one corrupt file cannot hide the rest."""
    report = CompatReport(target_mc, target_fabric_loader)

    if not mods_dir or not os.path.isdir(mods_dir):
        report.errors.append({"file": "", "error": f"mods folder not found: {mods_dir}"})
        return report

    try:
        names = sorted(os.listdir(mods_dir))
    except OSError as exc:
        report.errors.append({"file": "", "error": f"could not read mods folder: {exc}"})
        return report

    for name in names:
        if not name.lower().endswith(".jar"):
            continue
        path = os.path.join(mods_dir, name)
        try:
            bucket, entry = check_jar_compat(path, target_mc, target_fabric_loader)
            getattr(report, bucket).append(entry)
        except Exception as exc:
            report.errors.append({"file": name, "error": str(exc)})

    return report


def check_profile_compat(profile_id=None, target_mc=None,
                         target_fabric_loader=None) -> CompatReport:
    """Check the named profile (or the active one) against a target version.

    This is the entry point the HTTP endpoint and the pre-flight checks call.
    """
    report = CompatReport(target_mc, target_fabric_loader)

    if not target_mc:
        report.errors.append({"file": "", "error": "no target Minecraft version given"})
        return report

    try:
        import features_v10
        profile = features_v10._profile_or_none(profile_id)
        if profile is None:
            report.errors.append({"file": "", "error": "no active profile"})
            return report
        mods_dir = features_v10._mods_dir(profile)
    except Exception as exc:
        report.errors.append({"file": "", "error": f"could not resolve profile: {exc}"})
        return report

    return check_mods_dir(mods_dir, target_mc, target_fabric_loader)
