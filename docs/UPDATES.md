# Updating without locking players out

A weekly check looks for trouble by itself and repairs a few broken things (section
0). Two tools answer two questions by hand, and change nothing real. Any other update
is a separate step that you start (section 4), after a backup.

## 0. The weekly check: `tools/rehearse/weekly.py`

Every Thursday at 5 AM, or once the PC is on, a scheduled task tests the server on
copies: as it is, with the newest mods, and on the newest Minecraft. It also compares
the newest Bedrock version with what the server accepts. The result is in `report.md`.
With `-ReportTo`, it also goes to the issue "Minecraft server: weekly check" in that
repository, which comments (and so notifies) only when the headline changes. Use a
private repository: the report names your servers and mods. If the real server is on, it waits up to 12 hours.

Then it starts a copy of each Bedrock server in the same `profiles` folder
(`tools/rehearse/bedrock.py`) and lists the add-ons whose scripts do not start, and
whether the server is too old for current tablets. Other Java servers are only named.

**What it repairs by itself**, after the repair passed on a copy, and only while that
server is off:

| Broken | Repair | Kept in the profile folder |
|---|---|---|
| A Bedrock add-on that does not start | the maker's newest file from CurseForge | `addons.replaced-<date>`: the old add-ons and the whole world |
| Tablets locked out of the main server | newer Geyser and Floodgate, nothing else | `mods.replaced-<date>` |

An add-on is replaced only by a file with the same add-on id and a matching published
hash, and only if every other add-on still starts. Nothing is replaced on a Bedrock
server that is itself too old: update the server first. It never updates Minecraft,
Bedrock, or a mod that works. It needs the CurseForge key saved in the manager. If it
cannot find an add-on, link it to its CurseForge page on the manager's Packs page. The
kept folders are never deleted; remove old ones by hand.

Every Bedrock copy runs from `Documents\Kellex Weekly Check\bedrock-copies\copy`, so
Windows Firewall shows its alert once, the first time. Either answer is fine. Testing
by hand with another `--work` folder brings a new alert for each folder.

```
powershell -ExecutionPolicy Bypass -File tools\weekly_check.ps1 -ServerProfile "<profile folder>"
powershell -ExecutionPolicy Bypass -File tools\weekly_check.ps1 -ServerProfile "<profile folder>" -ReportOnly
powershell -ExecutionPolicy Bypass -File tools\weekly_check.ps1 -ServerProfile "<profile folder>" -ReportTo "<owner/repo>"
powershell -ExecutionPolicy Bypass -File tools\weekly_check.ps1 -Undo
```

Installing copies the check to `Documents\Kellex Weekly Check\app`, so **rerun it
after changing the check**. `report.md` and `weekly.log` are beside it. It runs
as you, so it can read Documents; `server-report.yml` only publishes what it sends,
and comments when no report has come for 9 days.

A pass means the test players joined, or that an add-on started, not that real sign-in,
NetherNet, outside connections or modded clients work, or that the add-on plays well.

## 1. Can players join? `tools/rehearse/rehearse.py`

```
cd tools/rehearse
npm install
cd ../..
python tools/rehearse/rehearse.py --profile "<profile folder>" --work "<new folder>"
python tools/rehearse/rehearse.py --profile "<profile folder>" --work "<new folder>" --to 26.3
python tools/rehearse/rehearse.py --profile "<profile folder>" --work "<new folder>" --update
```

Copies the server folder, binds the copy to this PC on spare ports (25665 and
19232), boots it, and joins as an unmodded Java player and a Bedrock player.
`--to` first moves the copy to another Minecraft version with matching mods and
lists every mod it had to leave out. `--update` stays on the same version and takes
the newest release of each mod. It hashes the real server folder before and
after, and refuses to start while the real server is running. The `--work` folder
is left behind for inspection; delete it when done (about 650 MB).

| Exit | Meaning |
|---|---|
| 0 | everyone joined and stayed |
| 1 | someone was refused or dropped; the reason is printed |
| 2 | the rehearsal could not run |
| 3 | nothing failed, but a check could not be made (UNKNOWN) |

**UNKNOWN is not a pass.** Real sign-in, the whitelist, other devices, Bedrock's
new connection method (NetherNet) and modded clients are never tested.

The test players are pinned in `tools/rehearse/package.json` and must be bumped
as Minecraft moves. Two quirks cost time: the Java library does not answer
Fabric's setup pings, and only the `raknet-native` Bedrock backend works.

## 2. Does a Prism client match? `client_pack.py`

```
python client_pack.py --profile "<profile folder>" --out Kellex.mrpack
python client_pack.py --profile "<profile folder>" --compare "%APPDATA%\PrismLauncher\instances\<name>"
```

`--out` writes a pack holding the server's exact jars, with Minecraft and Fabric
Loader pinned. In Prism: **Add Instance > Import**, choose the file. It makes a
new instance, so the old one still works. For a rehearsed version, use
`--mods <work>/server/mods --mc 26.3 --loader <version printed by the rehearsal>`.

`--compare` lists what an instance is missing, has at the wrong version, or has
that the server does not. Exit 0 means it matches.

The Modpack Builder's own buttons do the same for every loader: they take the files the
server runs, and pin the loader.

## 3. Clients that update themselves

A one-time import per computer; after that Prism follows this PC.

```
python client_pack.py --profile "<profile folder>" --publish "<publish folder>"
python pack_host.py "<publish folder>"
python client_pack.py --profile "<profile folder>" --prism-zip Kellex-Setup.zip --url http://<this PC's address>:8766/pack.toml
```

1. `--publish` writes the list of the server's exact mods. **Run it only once the
   real server is on those mods**, so clients never get ahead of it.
2. `pack_host.py` serves that folder, read only. It does not need the manager.
   It has no sign-in: home network only.
3. Import the zip in Prism on each computer. It holds no mods, only the updater
   and the commands that run it. Do not turn an old instance into one of these:
   the updater removes only files it installed, so old copies would clash.

On every Play the client adds, updates and removes mods to match, and moves to a
new Minecraft or Fabric version, without asking. Other mods in the folder are left
alone, but a personal mod is never updated, so it may break after a Minecraft
update.

| When | What happens |
|---|---|
| This PC is unreachable | the game starts with the mods already there |
| An update fails, or a file does not match its hash | the game does not start; Play tries again |
| An update failed and this PC then goes away | the game does not start: it may be half updated |

**Prism 12 changed the order.** Its Pre-Launch command runs after the Minecraft
version is read, so a version change needs the newer Pre-Load command. The setup
file sets both; Prism 11 ignores the one it does not know.

**On a computer's first Play, Prism 12 gives the commands no usable Java.** It fills
in `INST_JAVA` before it picks or downloads Java. So the updater also looks in `instance.cfg`, in Prism's own
`java` folder and on PATH. If there is none at all it says which two settings to tick.
`tests/test_first_launch.py` replays that order with the real updater on every PR.
Setup files made before this fix need Play pressed twice on a new computer.

**Prism 12 also signs people out.** Moving from 11 to 12 needs one new Microsoft
sign-in per computer ("The launcher's client identification has changed").

**Client-only mods can stop the game while the server runs fine**, because the
server never loads them. Both commands check the versions each mod asks for,
leave out a client-only mod that would not start, and print a NOTE. Read the
NOTEs: that mod is missing on the clients until the server folder is fixed.

The updater is packwiz-installer v0.5.14 (MIT), pinned by hash in
`client_pack.py`. The setup file is for Windows.

Tested in Prism 12.0.0 with a real account, against copies of a server: import, first
launch, joining with sign-in and the whitelist on, a removed mod, a cancelled update, a
Minecraft update and back, and Play with the list unreachable. **Not tested:** Prism 11
itself with this setup, or the real Prism on a computer that has never had Java (the
test plays Prism's part).

### Starting it with the PC

`tools/client_updates.ps1` starts the host at sign-in (scheduled task "Kellex
Client Updates") and opens TCP 8766 to the home network only. Everything is in
`Documents\Kellex Client Updates`: the published `site`, `Kellex-Setup.zip`, and
`TURN ON.bat` / `TURN OFF.bat`. It runs its own copy of `pack_host.py`, so rerun
the script after changing that file.

**After every change to the real server's mods or version, publish again**, or
clients stay on the old list:

```
python client_pack.py --profile "<profile folder>" --publish "%USERPROFILE%\Documents\Kellex Client Updates\site"
```

**Mods only the computers should have** go in `extra-mods` beside `site`, never in
the server's folder; publishing picks them up. An example is Xaero's Minimap and World
Map: on the server they made it refuse every tablet and unmodded player. Extras need replacing by hand for a new Minecraft version;
one that does not fit is left out with a NOTE.

The setup file holds this PC's address. Reserve that address in your router; if it
changes, clients quietly stop updating.

## 4. Apply it, or undo it: `tools/rehearse/upgrade.py`

Copy the script to a new folder that will be kept, with a `tested` folder beside it
taken from a rehearsal that passed: `mods/`, `fabric-server-launch.jar` (the new
version's launcher), `geyser-config.yml`, and `versions.json`
(`{"from", "to", "loader", "mods": {file: sha256}}`). Try apply, start and undo on a
copy of the profile first. Then, with the server stopped and the manager
closed:

```
python upgrade.py apply "<profile folder>"
python upgrade.py undo  "<profile folder>"
```

`apply` copies the server and profile.json to `backup`, checks every file by hash,
then swaps the mods, launcher, Geyser settings and version. `undo` puts it all back
and keeps the upgraded server under another name; anything built since is lost. The
manager's own Restore does not put back the version in profile.json. Afterwards,
publish the client list again (section 3).

## Tablets need these ports

Since 26.40, Bedrock connects in a new way (NetherNet). The router must forward to
this PC:

| Port | For |
|---|---|
| TCP 25565 | Java |
| UDP 19132 | the old Bedrock connection |
| TCP 19132 | the new one, to start a connection |
| UDP 19133 | the new one, for play |

Outside players also need `stun-discovery: true` in Geyser's `config.yml`, so the
server tells them its public address. Without TCP 19132 a tablet shows "error
terracotta ... initial connection -149" and **nothing appears in the server log**.
At home, a device using the public address goes through the router too, so test both
that address and the PC's own. A test on the PC's own address alone missed this.

## Findings

- 26.1.2 with Geyser 2.10.1-b1184 accepts Bedrock 26.0 to 26.33 only, and that is
  the newest Geyser for 26.1.2. Bedrock 26.70 is refused.
- 26.3 with Geyser 2.12.2-b1350 accepts Bedrock 26.40 to 26.71. Its default
  `transport: nethernet` turned the old-method test player away; `both` let it in.
- Reese's Sodium Options can ask for another Sodium than the one in the folder. Then no
  client starts with both, so it is left out of the client list.
- `minecraft-protocol` 1.68.0 stops at 26.1, so the Java test player cannot join 26.3.
- A world opened in a newer Minecraft cannot go back. Restore a backup instead.
