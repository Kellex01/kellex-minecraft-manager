"""
Server Health Check — static analyzer for Kellex managed profiles (1.0).

Runs a set of checks against a profile's configuration files and surfaces
problems that would prevent the server from working correctly, BEFORE the
user tries to start it. Complements the runtime log analyzer (core.analyze_error)
which works on log text after the fact.

Each check is a function that takes a (profile, server_dir, context) tuple
and returns a list of Finding dicts. Findings have:
  - id          : stable string id, useful for de-duping and "don't show again"
  - severity    : "critical" | "error" | "warn" | "info"
  - title       : short human label
  - detail      : explanation in plain English
  - fix         : suggested fix (or specific steps)
  - context     : optional dict with extra debug info shown in expanded view
  - rule_scope  : "bedrock" | "java" | "both"

The engine collects findings from all applicable checks and returns them
grouped by severity.

Design notes:
- Checks are conservative: they only fire when we're confident the issue
  is real. False positives erode trust in the tool.
- Each check is self-contained and silent when it has nothing to say.
- Each check should fail-soft (try/except) so one broken check doesn't break
  the whole report.
- Checks that can offer an auto-fix include a `fix_action` key naming an
  endpoint or function name the UI can offer to invoke.
"""

import os
import re
import json


# ────────────────────────────────────────────────────────────────────────────
# Helpers
# ────────────────────────────────────────────────────────────────────────────

def _read_properties(path):
    """Parse a server.properties file. Returns dict of key→value, or None if
    the file doesn't exist. Values are strings; no type coercion."""
    if not os.path.isfile(path):
        return None
    out = {}
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" not in line:
                    continue
                k, _, v = line.partition("=")
                out[k.strip()] = v.strip()
    except OSError:
        return None
    return out


def _read_json_safe(path):
    """Read a JSON file, returning None on any failure."""
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _list_world_folders(server_dir):
    """List all subfolders under server_dir/worlds/."""
    worlds_dir = os.path.join(server_dir, "worlds")
    if not os.path.isdir(worlds_dir):
        return []
    try:
        return sorted([d for d in os.listdir(worlds_dir)
                       if os.path.isdir(os.path.join(worlds_dir, d))])
    except OSError:
        return []


def _finding(id_, severity, title, detail, fix, **extra):
    """Shorthand for building a finding dict."""
    f = {
        "id":       id_,
        "severity": severity,
        "title":    title,
        "detail":   detail,
        "fix":      fix,
    }
    f.update(extra)
    return f


# ────────────────────────────────────────────────────────────────────────────
# Bedrock checks
# ────────────────────────────────────────────────────────────────────────────

def check_bedrock_level_name_matches_folder(profile, server_dir, ctx):
    """The biggest silent-failure trap on Bedrock dedicated server: if
    level-name in server.properties doesn't exactly match a folder name in
    worlds/, BDS creates a fresh empty world by that name and loads it,
    leaving your real world (with packs registered and experiments set)
    untouched and unused."""
    props = _read_properties(os.path.join(server_dir, "server.properties"))
    if not props:
        return []
    level_name = props.get("level-name", "")
    if not level_name:
        return []
    worlds = _list_world_folders(server_dir)
    if level_name in worlds:
        return []  # Match — silent

    # Try to spot near-matches (trailing whitespace, case differences) so we
    # can give the user a concrete fix.
    near_matches = []
    for w in worlds:
        if w.strip().lower() == level_name.strip().lower():
            near_matches.append(w)
    if near_matches:
        nm = near_matches[0]
        return [_finding(
            "bedrock.level_name_mismatch_near",
            "critical",
            "World name in server.properties doesn't match a folder",
            f"server.properties has level-name='{level_name}' but the closest "
            f"folder name is '{nm}'. Bedrock will silently create a blank "
            f"folder named '{level_name}' and load that, ignoring your real "
            f"world data and packs.",
            f"Stop the server. Edit server.properties: change level-name to "
            f"exactly '{nm}' (preserving spaces and capitalization). Or rename "
            f"the '{nm}' folder to '{level_name}'.",
            context={"level_name": level_name, "near_match": nm,
                     "all_worlds": worlds},
        )]
    if worlds:
        return [_finding(
            "bedrock.level_name_mismatch",
            "critical",
            "World name in server.properties doesn't match any folder",
            f"server.properties has level-name='{level_name}' but no folder "
            f"with that name exists in worlds/. Bedrock will create a blank "
            f"world and load that, leaving your existing worlds untouched.",
            f"Stop the server. Either: change level-name to match one of these "
            f"existing folders: {', '.join(worlds)}. Or, if you want to start "
            f"fresh, this is normal on first launch.",
            context={"level_name": level_name, "all_worlds": worlds},
        )]
    # No worlds at all → this is a fresh server, expected
    return []


def check_bedrock_multiple_worlds(profile, server_dir, ctx):
    """Informational. Multiple worlds aren't a bug, but the user should know
    which one is active so they don't accidentally enable packs on the wrong
    one or wonder where their old builds went."""
    worlds = _list_world_folders(server_dir)
    if len(worlds) <= 1:
        return []
    props = _read_properties(os.path.join(server_dir, "server.properties"))
    active = (props or {}).get("level-name", "")
    others = [w for w in worlds if w != active]
    return [_finding(
        "bedrock.multiple_worlds",
        "info",
        f"Multiple worlds present ({len(worlds)})",
        f"Currently active: '{active or '(none)'}'. "
        f"Other worlds on disk: {', '.join(others)}.",
        "Each world has its own packs and experiments — they don't cross over. "
        "If you want to switch active worlds, use Packs → World Setup or "
        "edit level-name in server.properties. Old worlds can be safely deleted "
        "from the Worlds tab if you don't need them.",
        context={"active": active, "all_worlds": worlds},
    )]


def check_bedrock_content_logging(profile, server_dir, ctx):
    """When content-log-console-output-enabled is false (the default),
    Bedrock silently swallows script errors. This makes scripts appear to
    "not work" with no visible cause — one of the worst diagnostic traps
    on Bedrock."""
    props = _read_properties(os.path.join(server_dir, "server.properties"))
    if not props:
        return []
    val = props.get("content-log-console-output-enabled", "false").lower()
    if val == "true":
        return []
    return [_finding(
        "bedrock.content_logging_disabled",
        "warn",
        "Content logging to console is disabled",
        "When content logging is off, Bedrock doesn't print script errors to "
        "the console. Scripts that fail at runtime do so silently. This is "
        "the #1 reason script-based addons appear \"not to work\" with no "
        "visible cause.",
        "Edit server.properties: set content-log-console-output-enabled=true. "
        "Restart the server. You'll then see script errors in the Console tab.",
        fix_action={"type": "set_property",
                    "key": "content-log-console-output-enabled",
                    "value": "true"},
    )]


def check_bedrock_permissions_json(profile, server_dir, ctx):
    """If permissions.json is missing or doesn't include the standard set of
    script modules, behavior packs that try to import them will fail with the
    'Module is unrecognized' error."""
    perms_path = os.path.join(server_dir, "config", "default", "permissions.json")
    if not os.path.isfile(perms_path):
        return [_finding(
            "bedrock.permissions_missing",
            "warn",
            "permissions.json not present",
            "config/default/permissions.json doesn't exist yet. This file "
            "controls which @minecraft/* script modules behavior packs can "
            "import. It's normally created the first time the server runs.",
            "Start and stop the server once to generate the default config. "
            "Or create it manually with the standard contents (Server Health "
            "Check can offer an auto-fix once the path is writable).",
        )]
    data = _read_json_safe(perms_path)
    if not data or not isinstance(data, dict):
        return [_finding(
            "bedrock.permissions_unreadable",
            "error",
            "permissions.json is unreadable",
            "config/default/permissions.json exists but can't be parsed as JSON.",
            "Open the file and check for syntax errors (trailing commas, etc). "
            "Or delete it and start the server to regenerate defaults.",
        )]
    allowed = data.get("allowed_modules") or []
    if not isinstance(allowed, list):
        return [_finding(
            "bedrock.permissions_malformed",
            "error",
            "permissions.json has wrong shape",
            "The allowed_modules field exists but isn't an array.",
            "Check the file structure. The standard format is "
            '{"allowed_modules": ["@minecraft/server", "@minecraft/server-ui", ...]}',
        )]
    required = {"@minecraft/server", "@minecraft/server-ui"}
    missing = sorted(required - set(allowed))
    if missing:
        return [_finding(
            "bedrock.permissions_modules_missing",
            "error",
            "permissions.json is missing required script modules",
            f"The following @minecraft modules aren't in allowed_modules: "
            f"{', '.join(missing)}. Any behavior pack that imports these "
            f"will fail with 'Module is unrecognized' errors.",
            "Edit config/default/permissions.json and add the missing module "
            "names to the allowed_modules array.",
            context={"missing": missing, "current_allowed": allowed},
        )]
    return []


def check_bedrock_experiments_packs_alignment(profile, server_dir, ctx):
    """Cross-check: packs enabled on the active world that declare a script
    capability, vs experiments compound in level.dat. If a script pack is
    enabled but Beta APIs isn't on, the pack will fail to run scripts."""
    # This check requires reading both the bedrock pack index and the world's
    # level.dat. Keep it conservative — only fire on the active world.
    props = _read_properties(os.path.join(server_dir, "server.properties"))
    if not props:
        return []
    level_name = props.get("level-name", "")
    if not level_name:
        return []
    world_dir = os.path.join(server_dir, "worlds", level_name)
    if not os.path.isdir(world_dir):
        return []

    # Read the world's behavior pack list
    wbp_path = os.path.join(world_dir, "world_behavior_packs.json")
    wbp = _read_json_safe(wbp_path) or []
    if not isinstance(wbp, list) or not wbp:
        return []

    # Read the profile's pack index to look up capabilities
    pack_index_path = os.path.join(_profile_root(profile), "bedrock_packs.json")
    index = _read_json_safe(pack_index_path) or {}
    packs = index.get("packs", {}) if isinstance(index, dict) else {}

    # Read experiments from level.dat
    level_dat = os.path.join(world_dir, "level.dat")
    if not os.path.isfile(level_dat):
        return []
    experiments_state = {}
    try:
        import bedrock_nbt as nbt
        parsed = nbt.read_level_dat(level_dat)
        exp_comp = nbt.compound_get(parsed["root"], "experiments")
        if exp_comp and exp_comp.tag == nbt.TAG_COMPOUND:
            for name, val in exp_comp.value:
                if val.tag == nbt.TAG_BYTE:
                    experiments_state[name] = bool(val.value)
    except Exception:
        return []  # NBT parsing failed — silent, not the analyzer's job

    # Capability → required experiment key
    cap_to_exp = {
        "script_eval": "gametest",
        # pbr is client-only, doesn't need a server-side experiment toggle.
        # Don't flag it — too noisy.
    }

    # For each enabled BP, check its capabilities. If it needs an experiment
    # that isn't on, that's a finding.
    needs = {}  # exp_key → list of pack display names
    for entry in wbp:
        pack_uuid = (entry.get("pack_id") or "").lower()
        if not pack_uuid:
            continue
        info = packs.get(pack_uuid)
        if not info:
            continue
        if info.get("vanilla"):
            continue
        caps = info.get("capabilities") or []
        display = (info.get("alias") or info.get("resolved_name")
                   or info.get("folder") or pack_uuid)
        for c in caps:
            exp = cap_to_exp.get(c)
            if exp and not experiments_state.get(exp):
                needs.setdefault(exp, []).append(display)
        # Also check module dependencies — any @minecraft/server-gametest
        # or -beta version implies Beta APIs is needed.
        for dep in info.get("dependencies") or []:
            if not isinstance(dep, dict):
                continue
            mname = dep.get("module_name", "")
            mver = dep.get("version", "")
            if mname == "@minecraft/server-gametest":
                if not experiments_state.get("gametest"):
                    needs.setdefault("gametest", []).append(display)
            elif isinstance(mver, str) and mver.endswith("-beta"):
                if not experiments_state.get("gametest"):
                    needs.setdefault("gametest", []).append(display)

    out = []
    for exp_key, pack_names in needs.items():
        # Dedupe pack names
        seen = set()
        unique_packs = []
        for n in pack_names:
            if n not in seen:
                seen.add(n)
                unique_packs.append(n)
        # Trim to top 5 for display
        names_str = ', '.join(unique_packs[:5])
        if len(unique_packs) > 5:
            names_str += f" (and {len(unique_packs) - 5} more)"
        exp_friendly = {
            "gametest":           "Beta APIs",
            "data_driven_biomes": "Custom Biomes",
            "data_driven_items":  "Holiday Creator Features",
        }.get(exp_key, exp_key)
        out.append(_finding(
            f"bedrock.experiment_needed.{exp_key}",
            "error",
            f"{exp_friendly} experiment needed but not enabled",
            f"{len(unique_packs)} enabled pack(s) need the '{exp_friendly}' "
            f"experiment, but it's not turned on for the active world. "
            f"Packs: {names_str}.",
            f"Open Packs → World Setup, enable {exp_friendly}, click Save. "
            f"Restart the server.",
            context={"experiment": exp_key, "packs": unique_packs,
                     "world": level_name},
            fix_action={"type": "enable_experiment", "key": exp_key},
        ))
    return out


def check_bedrock_installed_packs_not_enabled(profile, server_dir, ctx):
    """Installed but not enabled on any world. Inform the user — usually a
    fixable oversight."""
    pack_index_path = os.path.join(_profile_root(profile), "bedrock_packs.json")
    index = _read_json_safe(pack_index_path) or {}
    packs = index.get("packs", {}) if isinstance(index, dict) else {}
    if not packs:
        return []

    # Build the set of all UUIDs enabled on any world
    enabled_anywhere = set()
    worlds_dir = os.path.join(server_dir, "worlds")
    if os.path.isdir(worlds_dir):
        try:
            for w in os.listdir(worlds_dir):
                wd = os.path.join(worlds_dir, w)
                if not os.path.isdir(wd):
                    continue
                for kind in ("behavior", "resource"):
                    j = _read_json_safe(os.path.join(wd, f"world_{kind}_packs.json"))
                    if isinstance(j, list):
                        for entry in j:
                            pid = (entry.get("pack_id") or "").lower()
                            if pid:
                                enabled_anywhere.add(pid)
        except OSError:
            pass

    not_enabled = []
    for uuid_lower, info in packs.items():
        if info.get("vanilla") or info.get("missing"):
            continue
        if uuid_lower not in enabled_anywhere:
            not_enabled.append(info.get("alias") or info.get("resolved_name")
                               or info.get("folder") or uuid_lower)
    if not not_enabled:
        return []
    # If only one or two are unenabled, don't bother — could be intentional.
    if len(not_enabled) < 3:
        return []
    return [_finding(
        "bedrock.installed_not_enabled",
        "info",
        f"{len(not_enabled)} packs installed but not enabled on any world",
        f"These packs are present in your profile but aren't activated on "
        f"any world: {', '.join(not_enabled[:5])}"
        + (f" (and {len(not_enabled) - 5} more)" if len(not_enabled) > 5 else "")
        + ". They take up disk space without running.",
        "If you want to use them, go to the Packs tab and click Enable on each. "
        "If you don't want them, delete them from the same tab to free disk space.",
    )]


# Modern Bedrock execute subcommands. A line starting with "execute" must use
# one of these as the first token after the keyword; anything else is the
# pre-1.19.50 syntax that no longer parses.
_BEDROCK_EXECUTE_SUBCOMMANDS = {
    "as", "at", "if", "unless", "positioned", "align", "facing",
    "in", "rotated", "anchored", "store", "run",
}

# Match `execute` (with optional leading whitespace) followed by something
# that ISN'T a modern subcommand. Conservative — only inspects the first
# token after `execute` so we don't false-positive on legitimate nested
# subcommands.
_RE_OLD_EXECUTE = re.compile(r"^\s*execute\s+(\S+)", re.I)
_RE_LEADING_SLASH = re.compile(r"^\s*/[a-zA-Z]")


def _scan_function_file(path):
    """Read a .mcfunction file and report any lines with known-broken syntax.

    Returns a dict with counts of each issue type and a small sample of
    offending lines (with line numbers) for context. Returns None if the
    file can't be read.
    """
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()
    except OSError:
        return None
    issues = {"leading_slash": 0, "old_execute": 0,
              "sample_slash": [], "sample_execute": []}
    for i, raw in enumerate(lines, 1):
        line = raw.rstrip("\r\n")
        # Skip blanks and comments
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if _RE_LEADING_SLASH.match(line):
            issues["leading_slash"] += 1
            if len(issues["sample_slash"]) < 3:
                issues["sample_slash"].append((i, line.strip()[:80]))
            continue  # If it has a leading slash, don't also flag execute
        m = _RE_OLD_EXECUTE.match(line)
        if m:
            first_token = m.group(1).lower().rstrip(",")
            # Strip selector chars to get the bare token
            bare = first_token.split("[")[0].split("@")[0] if first_token.startswith("@") else first_token
            # If the first token after 'execute' starts with @ (selector), it's old syntax.
            # If it's a known subcommand, it's modern.
            if first_token.startswith("@"):
                issues["old_execute"] += 1
                if len(issues["sample_execute"]) < 3:
                    issues["sample_execute"].append((i, line.strip()[:80]))
            elif first_token not in _BEDROCK_EXECUTE_SUBCOMMANDS:
                # Not a selector and not a subcommand — also old style
                issues["old_execute"] += 1
                if len(issues["sample_execute"]) < 3:
                    issues["sample_execute"].append((i, line.strip()[:80]))
    return issues


def check_bedrock_pack_function_syntax(profile, server_dir, ctx):
    """Scan .mcfunction files in installed behavior packs for known-broken
    syntax patterns. This is a proactive companion to the runtime patterns
    in core.ERROR_PATTERNS — it catches the same issues at config-check time
    rather than waiting for the user to start the server and see the warns.

    Only scans packs that are enabled on at least one world. Skipping
    installed-but-disabled packs avoids noise — those are flagged by a
    separate check, and their broken contents don't affect a running server.
    """
    bp_root = os.path.join(server_dir, "behavior_packs")
    if not os.path.isdir(bp_root):
        return []

    # Build the set of pack UUIDs enabled on any world
    enabled_uuids = set()
    worlds_dir = os.path.join(server_dir, "worlds")
    if os.path.isdir(worlds_dir):
        try:
            for w in os.listdir(worlds_dir):
                wd = os.path.join(worlds_dir, w)
                if not os.path.isdir(wd):
                    continue
                j = _read_json_safe(os.path.join(wd, "world_behavior_packs.json"))
                if isinstance(j, list):
                    for entry in j:
                        pid = (entry.get("pack_id") or "").lower()
                        if pid:
                            enabled_uuids.add(pid)
        except OSError:
            pass

    # Load the pack index so we can map folders → UUIDs → friendly names
    pack_index = _read_json_safe(
        os.path.join(_profile_root(profile), "bedrock_packs.json")) or {}
    packs_by_uuid = pack_index.get("packs", {}) if isinstance(pack_index, dict) else {}

    # Reverse map: folder name → (uuid_lower, info)
    folder_to_info = {}
    for uuid_lower, info in packs_by_uuid.items():
        folder = info.get("folder")
        if folder:
            folder_to_info[folder] = (uuid_lower, info)

    findings = []
    try:
        pack_dirs = sorted(os.listdir(bp_root))
    except OSError:
        return []

    for pack_name in pack_dirs:
        pack_dir = os.path.join(bp_root, pack_name)
        if not os.path.isdir(pack_dir):
            continue
        # Only scan if this pack is enabled somewhere
        uuid_info = folder_to_info.get(pack_name)
        if uuid_info:
            uuid_lower, info = uuid_info
            if uuid_lower not in enabled_uuids:
                continue
            display = (info.get("alias") or info.get("resolved_name")
                       or pack_name)
        else:
            # No index entry — be conservative and skip rather than scan
            # something we don't have metadata for.
            continue

        functions_dir = os.path.join(pack_dir, "functions")
        if not os.path.isdir(functions_dir):
            continue

        # Walk functions/ recursively. Tally per-pack issues and remember
        # which files were broken so we can name them in the finding.
        pack_totals = {"leading_slash": 0, "old_execute": 0}
        broken_files = []
        for root, dirs, files in os.walk(functions_dir):
            for fn in files:
                if not fn.lower().endswith(".mcfunction"):
                    continue
                fpath = os.path.join(root, fn)
                result = _scan_function_file(fpath)
                if not result:
                    continue
                if result["leading_slash"] or result["old_execute"]:
                    rel = os.path.relpath(fpath, functions_dir).replace(os.sep, "/")
                    broken_files.append({
                        "file":          rel,
                        "leading_slash": result["leading_slash"],
                        "old_execute":   result["old_execute"],
                        "sample_slash":  result["sample_slash"],
                        "sample_execute": result["sample_execute"],
                    })
                    pack_totals["leading_slash"] += result["leading_slash"]
                    pack_totals["old_execute"]   += result["old_execute"]

        if not broken_files:
            continue

        # Build one finding per broken pack. Detail names the files; context
        # carries the full per-file breakdown for the UI to expand.
        total_issues = pack_totals["leading_slash"] + pack_totals["old_execute"]
        kinds = []
        if pack_totals["leading_slash"]:
            kinds.append(f"{pack_totals['leading_slash']} command line(s) with leading '/'")
        if pack_totals["old_execute"]:
            kinds.append(f"{pack_totals['old_execute']} old-style execute statement(s)")
        kinds_str = " and ".join(kinds)

        file_list = ", ".join(b["file"] for b in broken_files[:3])
        if len(broken_files) > 3:
            file_list += f" (and {len(broken_files) - 3} more)"

        # Severity: error if the pack is actually broken at runtime. We
        # don't downgrade just because the issues are common — they will
        # cause function calls to fail silently when the pack runs.
        findings.append(_finding(
            f"bedrock.pack_function_syntax.{pack_name}",
            "error",
            f"Behavior pack '{display}' has {total_issues} function syntax issue(s)",
            f"This pack contains .mcfunction files with syntax Bedrock won't accept: "
            f"{kinds_str}. Affected files: {file_list}.\n\n"
            f"At runtime, the server will log WARN messages for each broken line "
            f"and silently skip the affected commands — features the pack provides "
            f"may not work even though the pack 'loaded' successfully.",
            "This is a pack-content problem, not a server-config problem. "
            "Fix options:\n"
            "1. Check if the pack author has a newer version that fixes these issues.\n"
            "2. Edit the .mcfunction files yourself: remove leading '/' from each "
            "command line, and rewrite 'execute @s ~ ~ ~ cmd' as 'execute as @s at @s run cmd'.\n"
            "3. Disable the pack on your world if the broken functions aren't needed.",
            context={
                "pack_folder":  pack_name,
                "pack_name":    display,
                "totals":       pack_totals,
                "broken_files": broken_files,
            },
        ))

    return findings


# ────────────────────────────────────────────────────────────────────────────
# Java checks
# ────────────────────────────────────────────────────────────────────────────

def check_java_eula_accepted(profile, server_dir, ctx):
    """If eula.txt is missing or says eula=false, the server won't start."""
    eula_path = os.path.join(server_dir, "eula.txt")
    if not os.path.isfile(eula_path):
        return []  # Will be created on first run — not actionable yet
    try:
        with open(eula_path, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
    except OSError:
        return []
    if re.search(r"eula\s*=\s*true", content, re.IGNORECASE):
        return []
    if re.search(r"eula\s*=\s*false", content, re.IGNORECASE):
        return [_finding(
            "java.eula_not_accepted",
            "critical",
            "Mojang EULA not accepted",
            "eula.txt says eula=false. The server will refuse to start until "
            "you accept Mojang's End User License Agreement.",
            "Open eula.txt and change eula=false to eula=true. By doing so "
            "you confirm you've read the EULA at https://aka.ms/MinecraftEULA.",
            fix_action={"type": "accept_eula"},
        )]
    return []


def check_java_server_jar_present(profile, server_dir, ctx):
    """Verify the server jar referenced in profile runtime config actually
    exists on disk."""
    runtime = profile.get("runtime") or {}
    jar_rel = runtime.get("server_jar") or "fabric-server-launch.jar"
    # Path might be absolute, relative to profile root, or just a filename
    if os.path.isabs(jar_rel):
        jar_path = jar_rel
    else:
        # Try relative to server_dir first, then profile root
        candidates = [
            os.path.join(server_dir, jar_rel),
            os.path.join(_profile_root(profile), jar_rel),
        ]
        jar_path = next((c for c in candidates if os.path.isfile(c)),
                        candidates[0])
    if os.path.isfile(jar_path):
        return []
    return [_finding(
        "java.server_jar_missing",
        "critical",
        "Server JAR not found",
        f"The server jar configured for this profile doesn't exist at "
        f"{jar_path}. The server cannot start without it.",
        "Re-run the profile wizard to install the server, or check "
        "Settings → Profiles → this profile's server jar configuration.",
        context={"expected_path": jar_path},
    )]


def check_java_ram_settings_reasonable(profile, server_dir, ctx):
    """Ensure max RAM is not less than min RAM, and that the values aren't
    obviously wrong."""
    runtime = profile.get("runtime") or {}
    ram_min = (runtime.get("ram_min") or "").strip()
    ram_max = (runtime.get("ram_max") or "").strip()
    if not ram_min or not ram_max:
        return []
    def _parse_ram(s):
        m = re.match(r"(\d+)\s*([GM]B?)?$", s, re.I)
        if not m:
            return None
        v = int(m.group(1))
        unit = (m.group(2) or "G").upper()
        if unit.startswith("M"):
            return v
        return v * 1024
    mn = _parse_ram(ram_min)
    mx = _parse_ram(ram_max)
    if mn is None or mx is None:
        return []
    if mn > mx:
        return [_finding(
            "java.ram_inverted",
            "error",
            "Minimum RAM is higher than maximum RAM",
            f"Profile sets ram_min={ram_min} and ram_max={ram_max}. "
            f"The server will refuse to start with min > max.",
            "Edit the profile and set ram_max to at least ram_min, or "
            "lower ram_min.",
        )]
    if mx < 2048:
        return [_finding(
            "java.ram_max_too_low",
            "warn",
            f"Maximum RAM seems low ({ram_max})",
            "Modern modded Minecraft servers need at least 2-4GB of RAM. "
            "Less may cause OutOfMemoryError crashes during gameplay.",
            "Edit the profile and set ram_max to at least 4G if you can.",
        )]
    # System RAM sanity: don't allocate more than physical RAM.
    # Best-effort — psutil might not be importable on every system.
    try:
        import psutil
        total_mb = int(psutil.virtual_memory().total / (1024 * 1024))
        if mx > total_mb:
            return [_finding(
                "java.ram_exceeds_system",
                "critical",
                f"Allocated RAM ({ram_max}) is more than the machine has",
                f"Profile sets ram_max={ram_max} ({mx} MB) but the system "
                f"only has {total_mb} MB of physical RAM. The JVM will fail "
                f"to start with 'Could not reserve enough space for object heap'.",
                f"Lower ram_max to at most {int(total_mb * 0.75 / 1024)}G to "
                f"leave headroom for the OS and other applications.",
                context={"requested_mb": mx, "system_mb": total_mb},
            )]
        # Soft warning: allocating > 80% of system RAM leaves the OS starved
        if mx > total_mb * 0.8:
            return [_finding(
                "java.ram_too_aggressive",
                "warn",
                f"Allocated RAM ({ram_max}) is close to system maximum",
                f"Profile sets ram_max={ram_max} ({mx} MB) on a system with "
                f"{total_mb} MB total. This leaves little room for the OS and "
                f"any other programs, which can cause swap thrashing or system "
                f"instability under load.",
                f"Consider lowering ram_max to around {int(total_mb * 0.6 / 1024)}G "
                f"for a more comfortable margin.",
                context={"requested_mb": mx, "system_mb": total_mb},
            )]
    except ImportError:
        pass  # psutil not available; skip system-RAM check
    except Exception:
        pass  # any other failure: skip silently
    return []


def check_java_executable_exists(profile, server_dir, ctx):
    """The runtime.java_path is set when the profile is created. If the user
    later uninstalls Java or moves it, this goes stale and the server fails
    to launch with an opaque error from the subprocess layer."""
    runtime = profile.get("runtime") or {}
    java_path = (runtime.get("java_path") or "").strip()
    if not java_path:
        # Empty path — manager will fall back to PATH-resolved 'java'.
        # That's a separate (looser) failure mode; not flagged here.
        return []
    if os.path.isfile(java_path):
        return []
    return [_finding(
        "java.executable_missing",
        "critical",
        "Java executable not found",
        f"The profile's java_path points at {java_path}, but no file exists "
        f"at that location. This usually happens after Java was uninstalled "
        f"or moved externally. The server will fail to start.",
        "Open Settings → Profiles → this profile and set java_path to a "
        "valid Java installation. The wizard's Java scan can re-detect "
        "installed Java versions.",
        context={"configured_path": java_path},
    )]


def check_java_version_vs_mc_version(profile, server_dir, ctx):
    """Modern Minecraft has strict Java version requirements. Mismatch causes
    UnsupportedClassVersionError at startup. This check runs the configured
    java executable with -version and parses the output, then compares to
    what the configured MC version actually needs.
    """
    runtime = profile.get("runtime") or {}
    java_path = (runtime.get("java_path") or "").strip()
    if not java_path or not os.path.isfile(java_path):
        return []  # Other check handles missing-java case

    # Get MC version. Prefer detected-from-log via mods_modrinth helper if
    # available; fall back to runtime field.
    mc_version = ""
    try:
        import mods_modrinth
        mc_version, _ = mods_modrinth._profile_mc_loader(profile)
    except Exception:
        mc_version = runtime.get("mc_version") or ""
    if not mc_version:
        return []

    # Parse MC version into (major, minor, patch).
    m = re.match(r"(\d+)\.(\d+)(?:\.(\d+))?", mc_version)
    if not m:
        return []
    mc_major = int(m.group(1))
    mc_minor = int(m.group(2))
    mc_patch = int(m.group(3) or 0)

    # Determine required Java major version for this MC version.
    # Reference: Mojang Java compatibility table.
    if mc_major < 1:
        return []
    required_java = None
    if (mc_major, mc_minor) >= (1, 21):
        required_java = 21
    elif (mc_major, mc_minor) == (1, 20) and mc_patch >= 5:
        required_java = 21
    elif (mc_major, mc_minor) >= (1, 18):
        required_java = 17
    elif (mc_major, mc_minor) == (1, 17):
        required_java = 16
    elif (mc_major, mc_minor) >= (1, 12):
        required_java = 8  # 8 or higher
    else:
        # Very old; not worth flagging
        return []

    # Run java -version to detect installed version.
    import subprocess
    try:
        result = subprocess.run(
            [java_path, "-version"],
            capture_output=True, text=True, timeout=5,
        )
        # -version writes to stderr, not stdout
        ver_text = (result.stderr or "") + (result.stdout or "")
    except (subprocess.TimeoutExpired, OSError):
        return []  # Can't query; don't make this analyzer's problem

    # Parse like 'openjdk version "21.0.2" 2024-01-16'
    # or 'java version "1.8.0_311"'
    vm = re.search(r'version\s*"([^"]+)"', ver_text)
    if not vm:
        return []
    ver_str = vm.group(1)
    # "1.8.0_311" → major=8; "21.0.2" → major=21
    if ver_str.startswith("1."):
        parts = ver_str.split(".")
        if len(parts) >= 2:
            try:
                installed_major = int(parts[1])
            except ValueError:
                return []
        else:
            return []
    else:
        try:
            installed_major = int(ver_str.split(".")[0])
        except ValueError:
            return []

    if installed_major >= required_java:
        return []
    return [_finding(
        "java.version_too_old",
        "critical",
        f"Java version too old for Minecraft {mc_version}",
        f"This profile's java_path runs Java {installed_major}, but "
        f"Minecraft {mc_version} requires Java {required_java} or newer. "
        f"The server will fail to start with UnsupportedClassVersionError.",
        f"Install Java {required_java} (Adoptium / Eclipse Temurin is a "
        f"common choice), then update java_path in this profile's settings "
        f"to point at the new installation.",
        context={
            "mc_version":      mc_version,
            "java_required":   required_java,
            "java_installed":  installed_major,
            "java_path":       java_path,
        },
    )]


def check_java_fabric_api_present(profile, server_dir, ctx):
    """Most Fabric mods depend on Fabric API. If there are mods in mods/ but
    no fabric-api jar, the server typically fails to boot with cascading
    ModResolutionException errors. The fix is one-click via the manager
    (which knows how to install Fabric API), so this check pays off.
    """
    import server_types
    if server_types.loader_of(profile) != "fabric":
        return []
    mods_dir = os.path.join(server_dir, "mods")
    if not os.path.isdir(mods_dir):
        return []
    try:
        jars = [f for f in os.listdir(mods_dir)
                if f.lower().endswith(".jar")]
    except OSError:
        return []
    if not jars:
        return []  # No mods, no problem
    # Look for a Fabric API jar by filename. The canonical filename starts
    # with "fabric-api-" but some bundled versions use different names.
    has_fabric_api = any(
        f.lower().startswith("fabric-api-") or f.lower() == "fabric-api.jar"
        for f in jars
    )
    if has_fabric_api:
        return []
    # No fabric-api but other mods present. This is almost always a problem.
    return [_finding(
        "java.fabric_api_missing",
        "error",
        "Fabric API not found, but other mods are installed",
        f"There are {len(jars)} mod(s) in the mods/ folder but no Fabric API "
        f"jar. Most Fabric mods depend on Fabric API; without it, the server "
        f"will fail to boot with mod-resolution errors.",
        "Install Fabric API: go to the Mods tab and use the Add Mod search "
        "to find 'Fabric API' on Modrinth, then install it. Or visit the "
        "Modrinth page directly and drop the jar into mods/.",
        context={"mod_count": len(jars), "sample": jars[:5]},
    )]


# ────────────────────────────────────────────────────────────────────────────
# Shared / cross-platform checks
# ────────────────────────────────────────────────────────────────────────────

def check_server_properties_present(profile, server_dir, ctx):
    """server.properties should exist for any server. Missing means the
    server has never been started or someone deleted it."""
    path = os.path.join(server_dir, "server.properties")
    if os.path.isfile(path):
        return []
    return [_finding(
        "shared.server_properties_missing",
        "warn",
        "server.properties not present",
        "server.properties doesn't exist in the server folder yet. It will be "
        "created on first run with default values.",
        "Start the server once to generate it — then come back to configure.",
    )]


# ────────────────────────────────────────────────────────────────────────────
# Helpers — module-level
# ────────────────────────────────────────────────────────────────────────────

def _profile_root(profile):
    """Resolve a profile's folder root using core_v10 if available."""
    try:
        import core_v10
        return core_v10.profile_folder(profile["id"])
    except Exception:
        return ""


# ────────────────────────────────────────────────────────────────────────────
# Engine
# ────────────────────────────────────────────────────────────────────────────

# Each entry: (check_fn, scope) where scope is "bedrock", "java", or "both"
_CHECKS = [
    # Bedrock checks
    (check_bedrock_level_name_matches_folder,         "bedrock"),
    (check_bedrock_multiple_worlds,                   "bedrock"),
    (check_bedrock_content_logging,                   "bedrock"),
    (check_bedrock_permissions_json,                  "bedrock"),
    (check_bedrock_experiments_packs_alignment,       "bedrock"),
    (check_bedrock_installed_packs_not_enabled,       "bedrock"),
    (check_bedrock_pack_function_syntax,              "bedrock"),
    # Java checks
    (check_java_eula_accepted,                        "java"),
    (check_java_server_jar_present,                   "java"),
    (check_java_ram_settings_reasonable,              "java"),
    (check_java_executable_exists,                    "java"),
    (check_java_version_vs_mc_version,                "java"),
    (check_java_fabric_api_present,                   "java"),
    # Shared
    (check_server_properties_present,                 "both"),
]


def run_health_check(profile_id=None):
    """Run all applicable checks for the active (or specified) profile and
    return a structured report:
      {
        "success":    bool,
        "profile":    {"id", "name", "type"},
        "summary":    {"critical": N, "error": N, "warn": N, "info": N, "total": N},
        "findings":   [<finding>, ...],   # sorted by severity then id
        "scoped":     "bedrock" | "java", # which scope was active
        "rule_count": N,                  # how many checks ran
      }
    """
    import datetime
    try:
        import core_v10
    except Exception:
        return {"success": False, "reason": "core_v10 unavailable"}

    if profile_id:
        try:
            profile = core_v10.load_profile(profile_id)
        except Exception:
            profile = None
    else:
        profile = core_v10.get_active_profile()
    if not profile:
        return {"success": False, "reason": "No active profile"}

    server_rel = profile.get("server_relative", "server")
    server_dir = os.path.join(_profile_root(profile), server_rel)

    profile_type = (profile.get("type") or "java-fabric").lower()
    is_bedrock = "bedrock" in profile_type

    ctx = {
        "is_bedrock": is_bedrock,
        "profile_type": profile_type,
        "now": datetime.datetime.now().isoformat(timespec="seconds"),
    }

    findings = []
    rules_ran = 0
    for fn, scope in _CHECKS:
        if scope == "bedrock" and not is_bedrock:
            continue
        if scope == "java" and is_bedrock:
            continue
        try:
            result = fn(profile, server_dir, ctx)
            rules_ran += 1
            if isinstance(result, list):
                findings.extend(result)
        except Exception as e:
            # Don't let a buggy check crash the whole report
            findings.append(_finding(
                f"engine.check_failed.{fn.__name__}",
                "info",
                f"Internal: check '{fn.__name__}' raised an exception",
                f"This is a manager bug, not a server issue. The check that "
                f"failed was '{fn.__name__}'. Other checks still ran.",
                f"Report this to Kellex with the message: {type(e).__name__}: {e}",
                context={"exception": f"{type(e).__name__}: {e}"},
            ))

    # Sort by severity then id
    sev_order = {"critical": 0, "error": 1, "warn": 2, "info": 3}
    findings.sort(key=lambda f: (sev_order.get(f["severity"], 99), f["id"]))

    summary = {"critical": 0, "error": 0, "warn": 0, "info": 0,
               "total": len(findings)}
    for f in findings:
        s = f.get("severity", "info")
        if s in summary:
            summary[s] += 1

    return {
        "success":    True,
        "generated_at": ctx["now"],
        "profile":    {
            "id":   profile.get("id"),
            "name": profile.get("name"),
            "type": profile_type,
        },
        "summary":    summary,
        "findings":   findings,
        "scoped":     "bedrock" if is_bedrock else "java",
        "rule_count": rules_ran,
    }


# Quick smoke test when run directly
if __name__ == "__main__":
    import sys
    pid = sys.argv[1] if len(sys.argv) > 1 else None
    r = run_health_check(pid)
    print(json.dumps(r, indent=2))
