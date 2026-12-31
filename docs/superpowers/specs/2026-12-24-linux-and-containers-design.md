# Run on Linux, LXC and Docker

Status: PR 1 in progress. PR 2 not started.

## Goal
Run the manager on a Linux home server, in an LXC or a Docker container, from the
same Python code as Windows. Windows behaviour stays the same. `core.py` is not
touched.

The first user is a Bedrock-only home server that is short on memory, so Bedrock
comes first and Java is optional.

## What we know today
The manager starts on Linux and its unit and browser tests pass there. No Minecraft
server has been started through it on Linux yet. From reading the code:

| Finding | Effect on Linux |
|---|---|
| Nothing handles a shutdown request | Stopping a container ends the manager without sending `stop` to the servers. Recent world changes could be lost |
| "Should be running" is only kept in memory | After a reboot or update, every server stays off |
| `bedrock_server` is run as it is found | It fails if the file lost its "executable" mark, which Python's unzip drops |
| Java is only looked up on `PATH` | Fine in a container that ships Java |
| Settings and worlds live under the home folder | One data folder holds everything |
| `kellex_updater.py` is started only by `START.bat` | Not used on Linux; nothing to change |
| There is no login | Keep it on the home network until logins exist |

## PR 1: Linux works, and tests prove it
1. **Clean shutdown.** On a stop request, stop every running server the normal way,
   all at once, then exit. Uses the existing `stop_v10_server`.
2. **Back on after a restart.** Remember which servers were running and start those
   when the manager starts. Off by default, turned on by a `--resume` option, so
   Windows does not change. Pressing Stop still means stay stopped.
3. **Bedrock can start.** Mark `bedrock_server` as executable before launching it.
4. **Bedrock waits for its port.** Linux holds the join port for a minute after a stop.
   A real Bedrock server restarted in that time says "Server started" but nobody can
   join, and it never tries again. The manager waits until the port is free.
5. **The setup wizard's missing addresses.** The page asks for the Minecraft version
   list, installed Java and install progress at addresses that do not exist, so the
   Fabric setup cannot finish properly on any system. The functions behind them do.
6. **Real server tests** on `ubuntu-latest` and `windows-latest`:

| Check | Bedrock | Fabric |
|---|---|---|
| Manager creates a profile and starts the server | yes | yes |
| Scripted player joins | yes | yes |
| Manager's Stop saves and exits cleanly | yes | yes |
| Manager is told to shut down; the world survives | Linux | Linux |
| Server returns after a restart with `--resume` | Linux | Linux |
| Every game rule the manager offers is accepted | yes | yes |

The game rule check may fail at first: `core.py` still offers the old Java names,
which changed in 1.21.11. It reports without failing the run until the kid-friendly
switches PR fixes it.

The tests download Mojang's servers, so running them accepts Minecraft's EULA. They
use pinned versions and a temporary folder, never a real server folder. The Java
player is the one in `tools/rehearse`, which speaks Minecraft up to 26.1.

## PR 2: LXC and Docker
- **A new LXC in one command**, run on the Proxmox host: creates the container, runs
  the installer inside it and prints the address to open.
- **Bedrock downloads itself.** The wizard installs the Bedrock server after the person
  accepts Minecraft's EULA. Without this a new container still needs files copied in.
Both use the same command, `python browser_gui.py --no-browser --resume`, and one
data folder, `/data`, set as the home folder.

- **LXC:** `deploy/install.sh` for Debian 13. Installs Python and Flask, adds a
  `kellex` user and a systemd service. Running it again updates the app and leaves
  `/data` alone.
- **Docker:** a `Dockerfile` and `compose.yml`. The app runs as a normal user, not
  root. Updating means building the new image; `/data` is a volume.
- **Stop time:** both allow two minutes for worlds to save. Docker's default is ten
  seconds.
- **Network:** Docker uses host networking. Bedrock tells players which address to
  use, and inside Docker's own network it would give one they cannot reach. This means
  Docker on a Linux host; Docker Desktop is not a target.
- **Java:** left out unless asked for, to save space and memory. Bedrock does not need it.
- **Test:** build the image, start a Bedrock server in it, join, run `docker stop`, and
  check the world was saved. Run `install.sh` on a clean Debian 13 system.

## Which to use
LXC on Proxmox: one less layer, and memory and backups are handled there. Docker for
anyone who already runs it. Neither is a lesser version.

## Not in these PRs
Logins, moving worlds over from Crafty, the remote access
page, Paper and other server types, a
published image, and importing data from an older install (its three addresses are
missing too).

## Risks
- The scripted player is young and its 0.30.0 package needs a small workaround. If it
  breaks on a new Minecraft version, the tests stay on the last version that works.
- Ctrl+C in the manager's window now saves and stops the servers first, on Windows too.
- Two Bedrock worlds plus a modded Java server need more memory than a 4 GB container.
