# Kellex Server Manager

Browser-based Minecraft server manager for Windows (Flask + a single-file HTML UI).
Current version: **1.0.0 build 11**.

## Where things live

| Path | What |
|---|---|
| `Documents\Kellex Minecraft Server Manager` | server data / workspace |
| `%APPDATA%\KellexServerManager` | settings, active profile, `install_path.txt` |

The manager listens on port 8765; `START.bat` runs `server_manager.py`.

**Private details never go in this repository**: real server, world and player names,
home addresses, or paths with someone's name. `CLAUDE.local.md` is for your own.

## Hard invariant: core.py is frozen

`core.py` must not be modified. Ever. Verify with:

```
python tools/check_invariants.py
```

Expected SHA-256 prefix: `6266557D0552C506` (293,841 bytes). The code is
identical across all eleven v1.0.0 builds; an example name in two comments was changed
for the public release, so older builds have a different hash.

> Note: `COMPAT_CHECK_SPEC.md` says core.py is "byte-identical to the legacy
> 9.20.1 version". That is **not true** — 9.20.1's core.py is 281,325 bytes
> with a different hash. The files diverged when v1.0.0 branched. The
> invariant that actually holds is the frozen hash above.

New code goes in `core_v10.py`, `features_v10.py`, `browser_gui.py`, or a
new module.

## Module map

| File | Role |
|---|---|
| `core.py` | legacy core — **frozen, never edit** |
| `core_v10.py` | managed-profile v10 core, profile management |
| `browser_gui.py` | Flask app — all HTTP endpoints |
| `features_v10.py` | v10 features incl. update checkers |
| `mod_compat.py` | Fabric version-range parser; *would* a target version break mods |
| `preflight_v10.py` | why the server won't start **now**, as an ordered fix plan |
| `mod_inspector.py` | jar manifest parser |
| `mods_modrinth.py` / `cf_api.py` | Modrinth / CurseForge APIs |
| `client_pack.py` | Prism pack with the server's exact jars; compares an instance to the server; publishes the list self-updating clients follow |
| `pack_host.py` | read-only web server for that list; runs without the manager, installed by `tools/client_updates.ps1` |
| `tools/rehearse/` | boots a **copy** of the server and tests Java + Bedrock joins |
| `tools/weekly_check.ps1` | installs the weekly check of every server; it reports to one GitHub issue, and repairs only what is already broken |
| `running_servers.py` | notes on disk which servers are running, so a restarted manager still knows |
| `scheduler_v10.py` | backup + restart scheduler |
| `kellex_updater.py` | self-updater UI (unrelated to *server* updates) |
| `_app.html` | the entire UI — one file, the main `<script>` block at the bottom |

### Update-checker naming trap

- `features_v10.check_server_versions()` — MC + Fabric loader versions.
  Frontend depends on its exact response shape; don't change it.
- `features_v10.check_all_updates()` — Modrinth mods only. Same name as
  legacy `core.check_all_updates`, different meaning. Cursed, but renaming
  would break too much frontend code.
- `features_v10.get_update_digest()` — Modrinth mod-update data.

## Conventions

Python: stdlib-first, defensive `try/except` around all I/O and network.
Frontend: `await api('path', body)`, `toast(msg, level)`, modals toggled via
`display: flex|none`, modal roots registered in the body-promotion list
(search `mc-modal-backdrop`). Check `!r` and `r.success === false` on every
response — the frontend has been burned by shape mismatches twice.

## Ship checks

```
python -m py_compile *.py
python tools/check_invariants.py
```

## Before any Minecraft or mod update

Rehearse it on a copy, then rebuild the client pack: `docs/UPDATES.md`.
Never boot or edit the real server folder to test something. Only the weekly check
applies anything, and only to what is broken (`docs/UPDATES.md`, section 0). Any
other update to a real server needs its owner's go-ahead and a backup first.
