<div align="center">

<img src="assets/kellex_mc_128.png" width="96" alt="">

# Kellex Server Manager

**Run Minecraft servers for your family and friends, without babysitting them.**

Bedrock and Java, side by side, from one page in your browser.<br>
Free and open source, for Windows, Proxmox, Debian and Docker.

[Install](#install) · [What it does](#what-it-does) · [Let friends join](docs/PLAYIT.md) · [What's new](docs/WHATS_NEW.md)

</div>

![The Dashboard: a running server, how friends join, and CPU and memory graphs](docs/screenshots/dashboard.png)

## Why

You sit down to play, something needs an update, the update breaks it, and nobody can connect.
Kellex Server Manager started in a house where that kept happening. It is built for people who want
to play, not look after a server.

- **Know before you update.** On Fabric, it tells you which mods a new Minecraft version would break.
- **Updates that undo themselves.** Java servers can update at night. It backs up first, checks that
  the server really starts, and puts the backup back if it doesn't.
- **Everyone gets in.** It builds the mod pack your players need from the files the server really
  runs. Phones and tablets can join a Java server through Geyser.
- **Problems in plain language.** The Health Check and Error Analyzer say what is wrong and what to try.

## What it does

| | What you get |
|---|---|
| **Servers** | Bedrock, Fabric, Paper, Purpur, NeoForge, Forge, Quilt and Vanilla. The wizard downloads and sets them up |
| **Mods and plugins** | Find, install, update and turn them off, from Modrinth. Bedrock add-ons from CurseForge |
| **Backups** | Every night at a time you pick, and restore them from the page |
| **Players** | Allowlist, operators, bans, and who is playing |
| **Sign-in** | Passwords, authenticator apps, passkeys and single sign-on. Viewers can look but not touch |
| **Small computers** | Limit how many servers run at once, and switch between them from the page |
| **For everyone** | Light and dark, on a phone, and with only a keyboard |

<table>
<tr>
<td width="50%"><img src="docs/screenshots/server-types.png" alt="Choosing a server type in the setup wizard"></td>
<td width="50%"><img src="docs/screenshots/viewer.png" alt="The page a viewer sees: servers, who is playing, and time played"></td>
</tr>
<tr>
<td align="center">Pick a server type</td>
<td align="center">What a viewer sees</td>
</tr>
</table>

<details>
<summary><b>More pictures</b></summary>

**The Modpack Builder**

![Mods sorted into Required, Optional, Server only and Excluded](docs/screenshots/modpack-builder.png)

**Light colors**

![The Dashboard in light colors](docs/screenshots/dashboard-light.png)

The names, players and numbers in the pictures are examples.

</details>

## Install

Setting up a server means you accept [Minecraft's license agreement](https://aka.ms/MinecraftEULA).

### Windows

1. Install [Python](https://www.python.org/downloads/) 3.10 or newer, and tick **Add Python to PATH**.
2. [Download the zip](https://github.com/Kellex01/kellex-minecraft-manager/archive/refs/heads/main.zip) and unpack it.
3. Double-click `START.bat`. Your browser opens the manager, and the wizard sets up your first server.

Java servers also need [Java](https://adoptium.net/). The newest Minecraft needs Java 25.

Sign-in is off until you turn it on in **Settings > Sign-in**. Until then, anyone on your home
network can open the manager.

### Proxmox, Debian or Docker

Download the files first:

```bash
curl -fsSL https://github.com/Kellex01/kellex-minecraft-manager/archive/refs/heads/main.tar.gz | tar xz
```

```bash
cd kellex-minecraft-manager-main
```

Then run **one** of these:

**Proxmox**, on the host. It makes a new container, here with 4 GB of memory:

```bash
JAVA=1 MEMORY=4096 bash deploy/proxmox.sh
```

**Debian 13**, as root:

```bash
JAVA=1 bash deploy/install.sh
```

**Docker**, on Linux:

```bash
JAVA=1 docker compose -f deploy/compose.yml up -d --build
```

Only want Bedrock? Leave out `JAVA=1`. On Proxmox, you can leave out `MEMORY=4096` too, which gives it 2 GB.

Open `http://<its address>:8765` and enter the setup code to make your admin account. Proxmox and
Debian print the code at the end. Docker shows it with `docker compose -f deploy/compose.yml logs`.

## Guides

- [Let friends join from outside your home](docs/PLAYIT.md), for free and without opening ports
- [Give it a padlock and use passkeys](docs/HTTPS.md), with Nginx Proxy Manager
- [Connect a dashboard or script](docs/API.md)
- [Everything else](README.txt): all features, where files live, and lost passwords

**Never make port 8765 public.** That is the manager itself, not a game.

## Tested with real Minecraft

Changes are tested by starting real servers of every type, on Linux and Windows, and having a
scripted player join. [What has not been tested yet](docs/WHATS_NEW.md#not-tested-yet) is written down too.

## Help and ideas

Something broken, or an idea? [Open an issue](https://github.com/Kellex01/kellex-minecraft-manager/issues).
Say which system you use, and add what the manager's window and the server's log say. Issues are
public, so take out passwords, addresses and names first.

## Thanks

Made by [Kellex01](https://github.com/Kellex01), with a lot of help from
[Josh](https://github.com/joshua-d-miller).

[GPL-3.0](LICENSE.txt). Not an official Minecraft product, and not approved by or connected with Mojang or Microsoft.
