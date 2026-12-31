"""
Java mod inspector — open a single .jar and extract a digest of what's in it.

Designed for on-demand use (one mod at a time, triggered by a UI button) rather
than background scanning. The extracted data is heuristic for some fields and
authoritative for others; the digest format flags each section's source so the
UI can label results honestly.

Sources we read (in rough order of reliability):
    META-INF/mods.toml          Forge / NeoForge metadata (authoritative)
    fabric.mod.json             Fabric metadata (authoritative)
    META-INF/manifest.mf        Fallback for Forge mod ID / version
    assets/<id>/lang/en_us.json Translation keys → infer items/blocks/entities
    data/<id>/functions/*.mcfunction  Callable /function commands (authoritative)
    data/<id>/recipes/*.json    Recipe-referenced items (corroborates lang)
    data/<id>/loot_tables/      Loot-referenced items (corroborates lang)

Sources we DON'T read:
    Compiled .class files — bytecode analysis is out of scope
    Mod-specific config schemas — every mod has its own format
    Custom command registrations — only visible in source code

We're explicit about the inference. Lang-derived IDs are tagged "inferred"
in the response so the UI can label them. Items registered in code without
a translation entry won't be discoverable here — that's a known limit.
"""

import io
import json
import os
import re
import zipfile

# Manifest filenames we know about. Order matters: we try them in this order
# and stop at the first one we find that yields a usable mod ID.
_MANIFEST_FILES = (
    "META-INF/mods.toml",
    "META-INF/neoforge.mods.toml",   # NeoForge 1.20.5+ moved the file
    "fabric.mod.json",
    "quilt.mod.json",
)


def inspect_jar(jar_path: str) -> dict:
    """Open a .jar and return a structured digest of what's in it.

    Returns:
        {
          "success":    True,
          "jar":        basename,
          "size_bytes": int,
          "loader":     "forge" | "neoforge" | "fabric" | "quilt" | "unknown",
          "metadata":   {mod_id, name, version, authors, description,
                          dependencies, minecraft_version, license, url},
          "functions":  [{namespace, name, command, body_preview}, ...],
          "items":      [{id, name, source}, ...],
          "blocks":     [{id, name, source}, ...],
          "entities":   [{id, name, source}, ...],
          "recipe_ids": [string, ...],  # raw recipe identifiers (rarely
                                         # useful directly, but surfaced for
                                         # completeness)
          "warnings":   [string, ...],  # non-fatal issues during extraction
        }

    Or {"success": False, "reason": "..."} on failure.

    None of the extractions raise — we collect issues in "warnings" and
    return whatever we got. A jar that's missing one file shouldn't lose
    you the rest of the data.
    """
    if not os.path.isfile(jar_path):
        return {"success": False, "reason": f"File not found: {jar_path}"}
    if not jar_path.lower().endswith((".jar", ".jar.disabled", ".zip")):
        return {"success": False, "reason": "Not a .jar file"}

    result = {
        "success":    True,
        "jar":        os.path.basename(jar_path),
        "size_bytes": os.path.getsize(jar_path),
        "loader":     "unknown",
        "metadata":   {},
        "functions":  [],
        "items":      [],
        "blocks":     [],
        "entities":   [],
        "recipe_ids": [],
        "warnings":   [],
    }

    try:
        with zipfile.ZipFile(jar_path, "r") as zf:
            names = set(zf.namelist())

            # ── Metadata ──────────────────────────────────────────────────
            metadata, loader = _extract_metadata(zf, names, result["warnings"])
            result["loader"]   = loader
            result["metadata"] = metadata

            # The manifest mod ID is a starting point, not a source of truth.
            # Some mods declare `id = "foo_mod"` in the manifest but ship
            # assets under `assets/foo/` (no suffix). To handle this, we
            # discover the *actual* asset namespaces by walking the jar
            # contents, then use those for lang/data path resolution.
            mod_id = metadata.get("mod_id")
            namespaces = _discover_namespaces(names, mod_id, result["warnings"])
            if not namespaces:
                if not mod_id:
                    result["warnings"].append(
                        "No mod ID found in any manifest file. Items, blocks, "
                        "and functions can't be extracted without it."
                    )
                else:
                    result["warnings"].append(
                        f"No asset or data namespaces found in jar. The mod may "
                        f"be code-only with no translation file or data pack."
                    )
                return result

            # If the asset namespace differs from the declared mod ID, note it
            # — useful for the user to know which ID will work in commands.
            # Only mention the top candidate (most similar to mod_id) to avoid
            # noisy lists for mods bundling library namespaces (smithed, load, etc).
            if mod_id and mod_id not in namespaces:
                top = namespaces[0]
                result["warnings"].append(
                    f"Mod manifest declares ID '{mod_id}' but main namespace is '{top}'. "
                    f"Use '{top}:<item>' in /give and similar commands."
                )

            # ── Function commands ─────────────────────────────────────────
            for ns in namespaces:
                result["functions"].extend(
                    _extract_functions(zf, names, ns, result["warnings"])
                )

            # ── Lang-derived items/blocks/entities ────────────────────────
            for ns in namespaces:
                items, blocks, entities = _extract_from_lang(zf, names, ns, result["warnings"])
                result["items"].extend(items)
                result["blocks"].extend(blocks)
                result["entities"].extend(entities)

            # ── Data-driven items/blocks/entities (1.21.4+ format) ────────
            # Many modern Fabric mods, especially "data-driven content"
            # mods that use the fabric-resource-loader, ship items as
            # data/<ns>/items/*.json files where the filename IS the ID.
            # This is the most reliable source — present whenever the
            # mod uses Minecraft's data-driven registration system.
            for ns in namespaces:
                d_items, d_blocks, d_entities = _extract_from_data_files(zf, names, ns)
                result["items"].extend(d_items)
                result["blocks"].extend(d_blocks)
                result["entities"].extend(d_entities)

            # ── Recipe-derived IDs (secondary source) ─────────────────────
            recipe_ids = []
            recipe_items = set()
            for ns in namespaces:
                rids, ritems = _extract_from_recipes(zf, names, ns, result["warnings"])
                recipe_ids.extend(rids)
                recipe_items.update(ritems)
            result["recipe_ids"] = recipe_ids

            # Merge any recipe-referenced items that weren't in lang.
            # Mark them as "inferred from recipes" so the UI can show the
            # source. This catches items that lack translation entries.
            existing_ids = {i["id"] for i in result["items"]}
            for rid in sorted(recipe_items):
                if rid not in existing_ids:
                    result["items"].append({
                        "id":     rid,
                        "name":   "",  # no human-readable name without lang
                        "source": "recipes",
                    })

            # Final tidy: dedupe within sections, sort by id
            result["items"]    = _dedupe_sorted(result["items"])
            result["blocks"]   = _dedupe_sorted(result["blocks"])
            result["entities"] = _dedupe_sorted(result["entities"])

            # Surface a single high-level warning if we found content from
            # data files but couldn't get human-readable names. Tells the
            # user "the IDs are real, just no names alongside them."
            total_content = len(result["items"]) + len(result["blocks"]) + len(result["entities"])
            from_data_files = sum(
                1 for entries in (result["items"], result["blocks"], result["entities"])
                for e in entries if e.get("source") == "data_file"
            )
            if total_content > 0 and from_data_files == total_content:
                result["warnings"].append(
                    "All items/blocks/entities were discovered from data files. "
                    "Human-readable names aren't available without a translation file — "
                    "IDs alone are still valid in commands."
                )
            elif total_content == 0:
                # We found namespaces but no actual content in any of them
                result["warnings"].append(
                    "No items, blocks, or entities found. This mod may register its "
                    "content in compiled code (not extractable here), or this jar may "
                    "be a library/dependency with no user-facing content."
                )

    except zipfile.BadZipFile:
        return {"success": False, "reason": "Not a valid zip/jar file"}
    except Exception as e:
        return {"success": False, "reason": f"Inspection failed: {type(e).__name__}: {e}"}

    return result


def _discover_namespaces(names, declared_mod_id, warnings):
    """Find the real asset/data namespace(s) this mod uses.

    Walks every file path in the jar and collects unique `assets/<name>/`
    and `data/<name>/` directory prefixes. Filters out known-irrelevant
    namespaces (minecraft, shader compat shims, etc), then ranks the
    remaining candidates by similarity to the declared mod ID.

    Returns a list of namespace strings, most-likely-relevant first.
    Empty list if nothing usable is found.
    """
    asset_namespaces = set()
    data_namespaces  = set()
    for name in names:
        # assets/<ns>/...
        if name.startswith("assets/"):
            parts = name.split("/", 2)
            if len(parts) >= 2 and parts[1]:
                asset_namespaces.add(parts[1])
        # data/<ns>/...
        elif name.startswith("data/"):
            parts = name.split("/", 2)
            if len(parts) >= 2 and parts[1]:
                data_namespaces.add(parts[1])

    candidates = (asset_namespaces | data_namespaces)

    # Filter known-vanilla and known-non-mod-content namespaces.
    # These appear in many mods as vanilla overrides or compatibility shims.
    EXCLUDE = {
        "minecraft",           # vanilla overrides — items that already exist
        "forge",               # Forge framework namespace
        "fabric",              # Fabric framework
        "neoforge",            # NeoForge framework
        "c",                   # common tag namespace
        "realms",              # vanilla Realms namespace
    }
    # Also exclude anything that looks like a known compat shim by name pattern
    EXCLUDE_PATTERNS = ("shader", "_compat", "compat_")
    filtered = []
    for ns in candidates:
        if ns in EXCLUDE:
            continue
        if any(p in ns.lower() for p in EXCLUDE_PATTERNS):
            continue
        filtered.append(ns)

    if not filtered:
        return []

    # Rank by relevance to the declared mod ID. If declared is
    # "ancient_artifacts_mod" and namespaces are ["ancient_artifacts",
    # "ancient_artifacts_extras"], prefer "ancient_artifacts" first.
    if declared_mod_id:
        def similarity(ns):
            # Exact match wins
            if ns == declared_mod_id:
                return 1000
            # Substring match (either direction) — common case here
            if ns in declared_mod_id or declared_mod_id in ns:
                # Closer length means closer match
                return 500 - abs(len(ns) - len(declared_mod_id))
            # Shared prefix length
            common = 0
            for a, b in zip(ns, declared_mod_id):
                if a == b:
                    common += 1
                else:
                    break
            return common
        filtered.sort(key=lambda ns: -similarity(ns))
    else:
        filtered.sort()
    return filtered


# ─── Metadata extraction ──────────────────────────────────────────────────

def _extract_metadata(zf, names, warnings):
    """Try each known manifest file in order. Returns (metadata_dict, loader)."""
    if "fabric.mod.json" in names:
        try:
            data = json.loads(zf.read("fabric.mod.json").decode("utf-8", errors="replace"))
            return _parse_fabric_metadata(data), "fabric"
        except Exception as e:
            warnings.append(f"fabric.mod.json failed to parse: {e}")

    if "quilt.mod.json" in names:
        try:
            data = json.loads(zf.read("quilt.mod.json").decode("utf-8", errors="replace"))
            return _parse_quilt_metadata(data), "quilt"
        except Exception as e:
            warnings.append(f"quilt.mod.json failed to parse: {e}")

    for toml_path in ("META-INF/neoforge.mods.toml", "META-INF/mods.toml"):
        if toml_path in names:
            try:
                raw = zf.read(toml_path).decode("utf-8", errors="replace")
                loader = "neoforge" if "neoforge" in toml_path else "forge"
                # Heuristic: NeoForge mods can use either file. Look at the TOML
                # content for a NeoForge-specific dependency to be more accurate.
                if loader == "forge" and "neoforge" in raw.lower():
                    loader = "neoforge"
                return _parse_forge_toml(raw, warnings), loader
            except Exception as e:
                warnings.append(f"{toml_path} failed to parse: {e}")

    return {}, "unknown"


def _parse_fabric_metadata(data: dict) -> dict:
    """Fabric's fabric.mod.json is structured JSON. Pull the fields we care
    about. https://fabricmc.net/wiki/documentation:fabric_mod_json_spec"""
    contact = data.get("contact") or {}
    return {
        "mod_id":      data.get("id"),
        "name":        data.get("name") or data.get("id"),
        "version":     data.get("version"),
        "authors":     _names_only(data.get("authors") or []),
        "description": (data.get("description") or "").strip(),
        "dependencies": _flatten_deps(data.get("depends") or {}),
        "minecraft_version": (data.get("depends") or {}).get("minecraft"),
        "license":     data.get("license"),
        "url":         contact.get("homepage") or contact.get("sources") or "",
        # Keep contact fields separately so the help UI can surface them
        # as distinct links (homepage = docs, sources = code, issues = bugs).
        "homepage":    contact.get("homepage") or "",
        "sources":     contact.get("sources") or "",
        "issues":      contact.get("issues") or "",
    }


def _parse_quilt_metadata(data: dict) -> dict:
    """Quilt's quilt.mod.json wraps everything under quilt_loader."""
    ql = data.get("quilt_loader") or {}
    metadata = ql.get("metadata") or {}
    contact = metadata.get("contact") or {}
    return {
        "mod_id":      ql.get("id"),
        "name":        metadata.get("name") or ql.get("id"),
        "version":     ql.get("version"),
        "authors":     _names_only((metadata.get("contributors") or {}).keys() if isinstance(metadata.get("contributors"), dict)
                                    else metadata.get("contributors") or []),
        "description": (metadata.get("description") or "").strip(),
        "dependencies": _flatten_deps((ql.get("depends") or [])),
        "minecraft_version": None,
        "license":     metadata.get("license"),
        "url":         contact.get("homepage") or "",
        "homepage":    contact.get("homepage") or "",
        "sources":     contact.get("sources") or "",
        "issues":      contact.get("issues") or "",
    }


def _parse_forge_toml(raw: str, warnings) -> dict:
    """Parse a Forge/NeoForge mods.toml. We can't rely on `tomllib` being
    available (Python 3.11+ stdlib), and `tomli` may not be installed in
    the user's environment. So we use a deliberately permissive regex
    parser that handles the common shapes.

    Forge TOML structure is documented at:
    https://docs.minecraftforge.net/en/latest/gettingstarted/modfiles/
    Key things we want:
        modId = "ancient_artifacts_2"
        version = "2.1.0"
        displayName = "Ancient Artifacts 2"
        authors = "..."
        description = '''...'''
        [[dependencies.<modId>]]
            modId = "minecraft"
            mandatory = true
            versionRange = "[1.20,)"
    """
    # First try the real TOML parser if available
    parsed = None
    try:
        import tomllib  # Python 3.11+
        parsed = tomllib.loads(raw)
    except ImportError:
        try:
            import tomli
            parsed = tomli.loads(raw)
        except ImportError:
            parsed = None
    except Exception as e:
        warnings.append(f"tomllib parse failed: {e}")
        parsed = None

    if parsed:
        return _from_parsed_forge_toml(parsed)

    # Fallback regex parser — covers the 80% case for inspection
    return _regex_parse_forge_toml(raw)


def _from_parsed_forge_toml(parsed: dict) -> dict:
    """Map a fully-parsed Forge TOML dict to our metadata shape."""
    mods = parsed.get("mods") or []
    first_mod = mods[0] if isinstance(mods, list) and mods else {}
    mod_id = first_mod.get("modId")

    # Dependencies — Forge nests them under [[dependencies.<modId>]]
    deps_section = (parsed.get("dependencies") or {}).get(mod_id) or []
    deps_list = []
    minecraft_ver = None
    if isinstance(deps_section, list):
        for d in deps_section:
            if not isinstance(d, dict):
                continue
            dep_id = d.get("modId")
            ver = d.get("versionRange") or "*"
            if dep_id == "minecraft":
                minecraft_ver = ver
            if dep_id:
                deps_list.append(f"{dep_id} {ver}".strip())

    return {
        "mod_id":      mod_id,
        "name":        first_mod.get("displayName") or mod_id,
        "version":     first_mod.get("version"),
        "authors":     _split_authors(first_mod.get("authors")),
        "description": (first_mod.get("description") or "").strip(),
        "dependencies": deps_list,
        "minecraft_version": minecraft_ver,
        "license":     parsed.get("license"),
        "url":         first_mod.get("displayURL") or first_mod.get("homepage") or "",
        "homepage":    first_mod.get("displayURL") or first_mod.get("homepage") or "",
        "sources":     first_mod.get("sourceURL") or "",
        "issues":      first_mod.get("issueTrackerURL") or "",
    }


def _regex_parse_forge_toml(raw: str) -> dict:
    """Last-resort TOML parser. Handles the common shapes used by real-world
    mods.toml files. Misses edge cases like multi-line dependency tables, but
    catches mod_id, version, displayName, authors, description."""
    def find_value(key, multiline_ok=True):
        # Try single-line first: key = "value" or key='value'
        m = re.search(rf'^\s*{re.escape(key)}\s*=\s*["\']([^"\']+)["\']', raw, re.M)
        if m:
            return m.group(1).strip()
        # Try triple-quoted multi-line
        if multiline_ok:
            m = re.search(rf'^\s*{re.escape(key)}\s*=\s*\'{{3}}(.+?)\'{{3}}', raw, re.M | re.S)
            if m:
                return m.group(1).strip()
            m = re.search(rf'^\s*{re.escape(key)}\s*=\s*"{{3}}(.+?)"{{3}}', raw, re.M | re.S)
            if m:
                return m.group(1).strip()
        return None

    mod_id = find_value("modId", False)
    return {
        "mod_id":      mod_id,
        "name":        find_value("displayName", False) or mod_id,
        "version":     find_value("version", False),
        "authors":     _split_authors(find_value("authors")),
        "description": find_value("description") or "",
        "dependencies": [],  # too complex to regex-parse reliably
        "minecraft_version": None,
        "license":     find_value("license", False),
        "url":         find_value("displayURL", False) or "",
    }


# ─── Function commands ───────────────────────────────────────────────────

def _extract_functions(zf, names, mod_id, warnings):
    """List .mcfunction files under data/<mod_id>/functions/ and convert
    each one to a /function command string. Reads the first few lines of
    each to give the user a preview (useful for spotting reset hooks).
    """
    prefix = f"data/{mod_id}/functions/"
    funcs = []
    for name in sorted(names):
        if not name.startswith(prefix) or not name.endswith(".mcfunction"):
            continue
        # Convert path back to function ID: data/aa2/functions/reset/all.mcfunction
        # → namespace "aa2", name "reset/all"
        func_name = name[len(prefix):-len(".mcfunction")]
        if not func_name:
            continue
        # Body preview — first 3 non-comment lines, truncated
        preview_lines = []
        try:
            raw = zf.read(name).decode("utf-8", errors="replace")
            for line in raw.split("\n"):
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                preview_lines.append(line[:120])
                if len(preview_lines) >= 3:
                    break
        except Exception as e:
            warnings.append(f"Couldn't read function {name}: {e}")
        funcs.append({
            "namespace":    mod_id,
            "name":         func_name,
            "command":      f"/function {mod_id}:{func_name}",
            "body_preview": preview_lines,
        })
    return funcs


# ─── Lang-derived items/blocks/entities ──────────────────────────────────

# Translation key prefixes we care about. Each maps to the result section it
# populates. We also include "death.attack" patterns intentionally excluded —
# those aren't items, they're death messages.
_LANG_PREFIXES = {
    "item.":   "items",
    "block.":  "blocks",
    "entity.": "entities",
}

# Keys we explicitly DON'T want to surface even though they match a prefix
_LANG_EXCLUDE_PATTERNS = (
    re.compile(r"^item\.minecraft\."),       # vanilla items in mod's lang file
    re.compile(r"^block\.minecraft\."),
    re.compile(r"^entity\.minecraft\."),
    re.compile(r"\.tooltip$"),               # tooltip strings, not item names
    re.compile(r"\.description$"),
    re.compile(r"\.desc\.\d+$"),             # numbered description lines
    re.compile(r"\.subtitle$"),              # sound subtitles
    re.compile(r"\.advancement\."),          # advancement titles
)


def _extract_from_lang(zf, names, namespace, warnings):
    """Read assets/<namespace>/lang/en_us.json and turn its keys into item/
    block/entity entries.

    `namespace` is the asset namespace this mod ships under, which may
    differ from the manifest's declared mod ID (see _discover_namespaces).

    Translation keys look like:
        "item.<namespace>.kraken_eye": "Kraken Eye"
        "block.<namespace>.ritual_altar": "Ritual Altar"
        "entity.<namespace>.kraken": "Kraken"

    We convert these to IDs like "<namespace>:kraken_eye" — usable directly
    in /give, /setblock, /summon. The namespace in the resulting ID matches
    the asset folder name, which is what Minecraft uses to look up content.
    """
    lang_path = f"assets/{namespace}/lang/en_us.json"
    if lang_path not in names:
        # Some mods use different casing on the file itself (en_US.json) or
        # the folder. Be permissive.
        found = False
        for n in names:
            if n.lower() == lang_path.lower():
                lang_path = n
                found = True
                break
        if not found:
            # Silent miss — we'll surface a single rolled-up warning at the
            # top level only if NO source yielded any content. Per-namespace
            # "no lang file" warnings produce too much noise for mods with
            # many shared/utility namespaces (smithed, load, etc).
            return [], [], []

    try:
        raw = zf.read(lang_path).decode("utf-8", errors="replace")
        data = json.loads(raw)
    except Exception as e:
        warnings.append(f"{lang_path} failed to parse: {e}")
        return [], [], []

    if not isinstance(data, dict):
        warnings.append(f"{lang_path} is not a JSON object")
        return [], [], []

    items, blocks, entities = [], [], []
    buckets = {"items": items, "blocks": blocks, "entities": entities}

    for key, value in data.items():
        if not isinstance(value, str):
            continue
        # Skip excluded patterns (tooltips, descriptions, advancements, etc)
        if any(p.search(key) for p in _LANG_EXCLUDE_PATTERNS):
            continue
        for prefix, section in _LANG_PREFIXES.items():
            if not key.startswith(prefix):
                continue
            # key shape: <prefix><namespace>.<thing_name>
            rest = key[len(prefix):]
            # Prefer the namespace match, but also accept the case where the
            # mod uses a sub-namespace ("item.ancient_artifacts.charms.foo").
            # We always treat the LAST segment as the "thing name" for the
            # purposes of building an ID — but extract the FULL path-after-
            # namespace so commands work correctly.
            if rest.startswith(namespace + "."):
                thing_name = rest[len(namespace) + 1:]
            else:
                # Some mods put everything directly under "item.<name>" with
                # no namespace segment. We can't be sure this is *our* item,
                # so skip these. The cost of including them would be lots of
                # false positives from vanilla overrides.
                continue
            if not thing_name:
                continue
            # Sub-namespaced items (item.ns.tier1.foo): treat tier1.foo as the
            # ID's "path" portion. Minecraft 1.13+ allows slashes in IDs to
            # mirror this, but most mods just use the flat form. We'll keep
            # the original dotted form in the display ID and let the user
            # judge — they're going to paste it verbatim.
            full_id = f"{namespace}:{thing_name.replace('.', '/')}"
            buckets[section].append({
                "id":     full_id,
                "name":   value,
                "source": "lang",
            })
            break

    return items, blocks, entities


# ─── Recipe-derived IDs (corroborates lang) ──────────────────────────────

def _extract_from_data_files(zf, names, namespace):
    """Discover items/blocks/entities defined as data files under
    `data/<namespace>/items/`, `data/<namespace>/blocks/`, and
    `data/<namespace>/entity_types/`.

    This is the Minecraft 1.21.4+ data-driven registration format, used
    by mods that ship content without compiled item-registration code.
    The filename (minus .json) is the ID's path portion.

    Example:
        data/ancient_artifacts/items/kraken_eye.json → ancient_artifacts:kraken_eye
        data/ancient_artifacts/items/charms/sea_breeze.json → ancient_artifacts:charms/sea_breeze

    Returns (items, blocks, entities). Each entry has no `name` field
    populated — for that we'd need a corresponding lang file. The IDs
    alone are still useful for /give, /setblock, /summon commands.
    """
    items, blocks, entities = [], [], []
    targets = (
        (f"data/{namespace}/items/",        items,    "data_file"),
        (f"data/{namespace}/blocks/",       blocks,   "data_file"),
        (f"data/{namespace}/entity_types/", entities, "data_file"),
    )
    for prefix, bucket, source in targets:
        for name in names:
            if not name.startswith(prefix) or not name.endswith(".json"):
                continue
            # path-after-prefix becomes the ID's name segment
            rest = name[len(prefix):-len(".json")]
            if not rest:
                continue
            bucket.append({
                "id":     f"{namespace}:{rest}",
                "name":   "",  # no human-readable name from a JSON definition alone
                "source": source,
            })
    return items, blocks, entities


def _extract_from_recipes(zf, names, mod_id, warnings):
    """Walk data/<mod_id>/recipes/ and pull out unique item IDs referenced
    in result/ingredients fields. Returns (recipe_ids, referenced_item_ids).

    We're not trying to fully understand the recipe — just collect IDs that
    look like real items so we have a backup source when lang misses them.
    """
    prefix = f"data/{mod_id}/recipes/"
    recipe_ids = []
    referenced = set()

    for name in sorted(names):
        if not name.startswith(prefix) or not name.endswith(".json"):
            continue
        recipe_name = name[len(prefix):-len(".json")]
        recipe_ids.append(f"{mod_id}:{recipe_name}")
        try:
            data = json.loads(zf.read(name).decode("utf-8", errors="replace"))
        except Exception:
            continue
        _collect_item_refs(data, mod_id, referenced)

    return recipe_ids, sorted(referenced)


def _collect_item_refs(node, mod_id, out_set):
    """Walk a parsed recipe JSON and pluck out anything that looks like a
    `<mod_id>:<name>` identifier. Recipe schemas vary by Minecraft version
    so we go by shape rather than expected field names."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k in ("item", "id", "tag") and isinstance(v, str) and v.startswith(mod_id + ":"):
                out_set.add(v)
            else:
                _collect_item_refs(v, mod_id, out_set)
    elif isinstance(node, list):
        for v in node:
            _collect_item_refs(v, mod_id, out_set)


# ─── Helpers ─────────────────────────────────────────────────────────────

def _names_only(authors):
    """Normalize authors which can be strings, dicts, or a mix."""
    out = []
    for a in authors:
        if isinstance(a, str) and a.strip():
            out.append(a.strip())
        elif isinstance(a, dict) and a.get("name"):
            out.append(str(a["name"]).strip())
    return out


def _split_authors(value):
    """Forge mods.toml authors are usually a comma-separated string."""
    if not value:
        return []
    if isinstance(value, list):
        return _names_only(value)
    if isinstance(value, str):
        return [a.strip() for a in re.split(r"[,;]", value) if a.strip()]
    return []


def _flatten_deps(deps):
    """Turn a dependency dict or list into a flat ["modid >=1.0", ...] form."""
    out = []
    if isinstance(deps, dict):
        for mod_id, version in deps.items():
            if isinstance(version, str):
                out.append(f"{mod_id} {version}")
            elif isinstance(version, list):
                out.append(f"{mod_id} {','.join(str(v) for v in version)}")
    elif isinstance(deps, list):
        for d in deps:
            if isinstance(d, str):
                out.append(d)
            elif isinstance(d, dict):
                out.append(d.get("id") or str(d))
    return out


def _dedupe_sorted(items):
    """Deduplicate a list of {id, ...} dicts by id, then sort by id."""
    seen = {}
    for item in items:
        existing = seen.get(item["id"])
        if existing is None:
            seen[item["id"]] = item
        else:
            # If we have a duplicate from a less authoritative source, keep
            # the one with a name. lang > recipes > others.
            if not existing.get("name") and item.get("name"):
                seen[item["id"]] = item
    return sorted(seen.values(), key=lambda x: x["id"])
