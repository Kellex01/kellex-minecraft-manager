Kellex Server Manager 1.0
==========================
A Minecraft server manager that runs in your browser. It does Bedrock and Java
(Fabric, Paper, Purpur, NeoForge, Forge, Quilt and Vanilla), side by side, on
Windows, Proxmox, Debian or Docker.


WHY I BUILT IT
--------------
I run a small Minecraft server for my family. It helps me manage multiple servers at once.
The base problem is that we don't play it that often. So we go to play, something needs 
an update, the update breaks it, then nobody can connect - and I spend more time fixing 
it than anyone spends playing.

Mods, Fabric and Minecraft all update at their own pace, and there was no good
way to tell what to update, what to leave alone, and what would break it. Then
add tablets, which only run Bedrock, trying to get into a Java server.

So that's what this is for:

- It tells you which mods a new Minecraft version would break BEFORE you
  update (Fabric).
- Java servers can update themselves at night. It backs up first, checks that
  the server really starts, and puts the backup back if it doesn't.
- It builds the mod pack your players need from the files the server is
  actually running, so they can get in too.
- Tablets, phones and consoles can join a Java server through Geyser, or you
  can just run a Bedrock server next to it.
- When something does break, the Health Check and Error Analyzer tell you
  what's wrong in plain language.

It started as something for our house, so it's built for regular people who 
want to play and not babysit a server.


QUICK START
-----------
1. Extract this zip anywhere (e.g. C:\Kellex\)
2. Double-click START.bat
3. Your browser opens at http://localhost:8765
4. The setup wizard walks you through creating your first profile.

Need Python 3.10+ installed with "Add Python to PATH" checked. The script
will install Flask on first run if it's missing.


OPENING IT FROM ANOTHER DEVICE
------------------------------
Use this PC's IP address or its name, for example http://192.168.1.20:8765
or http://MY-PC:8765. While sign-in is off, other names are refused, because a
hostile website could use one to reach the manager. To allow another name, such as a
Tailscale name, add it to app_settings.json (see KEY FILE LOCATIONS):

  "allowed_hosts": ["my-pc.my-tailnet.ts.net"]


ON A SERVER
-----------
Each of these prints or logs a setup code. Open http://<its address>:8765 and
use the code to make your admin account. Nothing works before that. The code works
once: after the first admin account it is deleted, and only a sign-in opens the page.

Lost the code? It is in setup-code.txt; the page says in which folder. In Docker:
  docker compose -f deploy/compose.yml logs
Forgot the password? This forgets all accounts, but no worlds or settings. Then open
the page again: it asks for a new code, and says where that is.
  Debian or LXC: runuser -u kellex -- env HOME=/data /opt/kellex/venv/bin/python /opt/kellex/auth.py reset
  Windows:       python auth.py reset         in the manager's folder

- Proxmox:   bash deploy/proxmox.sh          a new LXC, run on the Proxmox host
- Debian 13: bash deploy/install.sh          as root; run it again to update
- Docker:    docker compose -f deploy/compose.yml up -d --build     on Linux

Friends outside your home: docs/PLAYIT.md shows how to let them join for free.
A padlock and passkeys: docs/HTTPS.md, with Nginx Proxy Manager.

They run Bedrock. Put JAVA=1 in front of the command for Java servers too.
On Windows, sign-in is off until you turn it on in Settings > Sign-in.


WHAT'S IN 1.0
-------------
Server management
- Multi-profile workspace (Java and Bedrock side by side)
- Per-profile servers, configs, worlds, packs, backups, mods
- Console streaming that survives server restarts
- Crash detection and report management
- Restart and backup schedulers with Discord webhook notifications
- Player tracking, Geyser configuration, Player Site generation

Worlds (Bedrock)
- Worlds tab with list, switch, delete per world
- .mcworld upload with mandatory pre-switch backup
- .mcworld export of any world (server must be stopped) — downloads to
  the browser as a single file. Round-trip safe.

Packs (Bedrock)
- Rich pack index with integrity checks and atomic install
- .mcpack / .mcaddon / .zip upload with content-aware routing
- Per-pack export as .mcpack
- Addon Group bulk operations: enable all / disable all / export .mcaddon /
  delete all in one click for packs that came in together
- Drag-to-reorder pack stack on the active world
- Display alias support (rename without touching pack files)
- Experiments editor (no external NBT tools needed)
- Drift detection: warns when Bedrock silently drops an experiment after
  save
- CurseForge linking: paste a project URL or ID to associate any pack with
  its CurseForge page. Click "Visit page" to check for updates manually.
  With an optional API key (free, from console.curseforge.com), the
  manager can also check for updates and install them automatically —
  per pack or in bulk. Semantic version comparison when CurseForge file
  names include a version (e.g. "Pack v2.1.3.mcpack").
- CurseForge discovery (Bedrock): with an API key, Browse CurseForge from
  the Packs tab to search for and install new Bedrock add-ons. Installed
  packs are auto-linked for future update checks.

Mods (Java)
- Modpack Builder with Modrinth integration
- Find Mods Updates with one-click upgrade
- Per-profile mod commands and disabled-mod tracking
- World pre-generation via Chunky

Diagnostics (1.0)
- Server Health Check (Dashboard button): static analysis of your profile
  configuration with 14 rules covering common Bedrock and Java pitfalls.
  Catches level-name mismatches, missing Fabric API, EULA, RAM
  misconfigurations, Java version mismatches, broken pack function files,
  and more. Findings include suggested fixes and one-click auto-fix for
  some.
- Error Analyzer (Console tab → "Analyze recent errors"): 38 patterns
  matching common Java and Bedrock server log errors with plain-English
  explanations.
- Real-time issue monitoring: while a server runs, the same 38 patterns
  also scan each console line as it arrives. Critical or error matches
  bump a badge on the Console tab so you don't miss problems that happen
  while you're on another tab. Each finding shows the matched line and
  the suggested fix. Click "Dismiss all" to clear after handling.

Backups
- Per-profile backup folder; backups include the world, server.properties,
  pack folders, AND the pack index (so aliases and addon groupings
  survive a restore).
- Restore moves the current server folder to server.replaced-<timestamp>
  as a one-undo safety.


WHAT KELLEX DOES NOT DO
-----------------------
Some pack-side issues are not in scope for the manager, and 1.0 is honest
about that. If a pack doesn't work after install and enable, the manager
has done its job; the problem is between Bedrock and the pack:

- Pack-internal bugs (malformed manifests, outdated block JSON, old-style
  `execute` syntax in .mcfunction files) are pack-author issues. The
  health check and error analyzer surface these but cannot rewrite the
  pack contents.
- Bedrock module resolution quirks across @minecraft/server API versions
  vary by server build. The manager surfaces a pack's declared
  dependencies but does not try to resolve compatibility for you.
- Some experimental toggles in level.dat are silently dropped by Bedrock
  after save. The experiments editor flags this when it happens.
- Pack capability hints (pbr, script_eval, beta_apis) are surfaced for
  context but don't always translate to a working pack on a dedicated
  server — Bedrock's own behavior here is inconsistent.


KEY FILE LOCATIONS
------------------
App settings (per-machine):
  %APPDATA%\KellexServerManager\app_settings.json
  %APPDATA%\KellexServerManager\active_profile_v10.json
  %APPDATA%\KellexServerManager\profile_tab_order.json

Profile contents (in your chosen workspace):
  <workspace>\profiles\<profile-id>\
    profile.json              per-profile config (NO absolute paths)
    server\                   actual server files (jar/exe, worlds, packs)
    bedrock_packs.json        Bedrock pack index, aliases, addon groups
    backups\                  per-profile backup archives
    exports\                  exported .mcworld / .mcpack / .mcaddon files
    logs\                     server console logs

Because profile.json contains no absolute paths, you can move your entire
workspace folder to a different drive. Stop the manager, copy the folder,
then point Settings → Profiles → Change workspace at the new location.


UPGRADING FROM AN ALPHA
-----------------------
The on-disk format is unchanged since alpha25. Drop the new files in over
your previous install. Your workspace, profiles, and backups are
preserved.

Backups created by older versions still restore in 1.0 — they just won't
carry pack alias data (since older versions didn't capture the pack
index in backups). New 1.0 backups carry everything.

Legacy v9 leftovers:
If you have legacy files in %APPDATA%\KellexServerManager\ with names
like profiles.json, active_profile.json (without _v10), modpack_config.json,
player_history.json, player_site_config.json, mod_commands_user.json,
last_scan_cache.json, backup_schedule.json, modpack_state.json — those
are no longer read by 1.0 and are safe to delete.

Use Settings → Profiles → Legacy data cleanup to see and remove them
from inside the manager.


OPTIONAL DEPENDENCIES
---------------------
The Server Health Check uses `psutil` to compare requested JVM RAM
(ram_max) against the machine's physical RAM. If psutil isn't installed,
that single check silently skips — every other check still runs.

To enable it:
  python -m pip install psutil


CHANGELOG (1.0)
---------------
Headline features added since the alpha cycle:
- Server Health Check with 14 static-analysis rules
- Error Analyzer with 38 log patterns (Java + Bedrock)
- Real-time issue monitoring: while a server runs, every console line
  is scanned against the same patterns and any hits show up as a badge
  on the Console tab with full finding details (severity, context, fix).
- .mcworld export with round-trip support
- Per-pack .mcpack export
- Addon Group bulk ops (enable all / disable all / export .mcaddon /
  delete all)
- Pack index now travels with backups (aliases survive restore)
- Legacy %APPDATA% cleanup tool
- CurseForge integration: per-pack linking by URL or ID, "Visit page"
  button works without any account. Optional API key (free from
  CurseForge) unlocks automated update checking — per-pack and bulk —
  with semantic version comparison. Also includes a Browse CurseForge
  search + install flow for finding new Bedrock add-ons directly inside
  the manager.

Quality / bug fixes:
- CSS palette fixed (missing --accent variables were rendering UI
  invisible in several places)
- Performance mode preset highlighting works correctly
- Multiple "undefined" toast messages fixed
- Worlds tab is no longer a stub — list, switch, export, delete all
  functional
- MCSS terminology purged from UI and code
- Workspace move is now documented and confirmed safe
- Improved Bedrock pattern coverage: function file syntax errors,
  missing registry entries, world version downgrades, datapack errors,
  authentication failures, Forge/NeoForge bootstrap failures


SUPPORT
-------
Issue reports: include the manager terminal output AND the relevant
server log from <profile>\logs\


THANKS
------
Josh (https://github.com/joshua-d-miller) built a huge part of this: sign-in
and user accounts, Paper, Purpur, NeoForge, Forge, Quilt and Vanilla servers,
Java servers that update themselves at night, and running it on Linux, Docker
and Proxmox. Josh also tests and reviews my changes. Thank you!


LICENSE
-------
Kellex Server Manager
Copyright (C) 2025 Kellex Minecraft

This program is free software: you can redistribute it and/or modify it under
the terms of the GNU General Public License as published by the Free Software
Foundation, either version 3 of the License, or (at your option) any later
version. It comes with NO WARRANTY. The full text is in LICENSE.txt.
