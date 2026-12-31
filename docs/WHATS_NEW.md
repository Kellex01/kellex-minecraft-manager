# What's new

This makes the manager run on its own server as well as on Windows, adds every common
server type, and tests all of it with real Minecraft servers. `core.py` is unchanged.

The names, players and graph numbers in the pictures are examples.

## If you only use it on Windows

It starts the same way, from `START.bat`. Sign-in stays off until you turn it on, and
existing profiles stay as they are. `START.bat` now also tries to install two optional
Python packages, for the graphs and for passkeys.

## Servers

**Seven kinds of Java server.** Before, the wizard only made Fabric. The mod browser
finds mods or plugins to match.

![Choosing a server type](screenshots/server-types.png)

**Bedrock downloads itself.** Before, you had to get it from Mojang by hand.

![The last step of the wizard for Bedrock](screenshots/bedrock-install.png)

**Bedrock updates with one button**, after a backup. Worlds, settings and packs stay. From
1.26.70 on, the public address has its own setting, and an update moves it there.

![The Bedrock update card](screenshots/bedrock-update.png)

**Bedrock players on a Java server are optional.** Geyser is off unless you tick it, and
works on Fabric, NeoForge, Paper and Purpur.

On a NeoForge beta the manager refuses Geyser. NeoForge 26.4.1.4 to 26.4.1.7 changed something that
Geyser uses, and the server crashed as soon as a Bedrock player joined. 26.4.1.3 was fine.

![The Geyser step](screenshots/geyser-optional.png)

Also:

- Game rule buttons work on Minecraft 1.21.11 and newer, which renamed every rule
- The first Fabric or Quilt mod brings Fabric API with it, because some mods need it
  without saying so
- Shutting the manager down stops every server properly first
- On Windows, saving no longer fails when something reads the same file at that moment

## More than one server

- The servers are in a list at the top instead of buttons, so many of them fit
- **Settings** on each server's card opens that server's own settings, with its port
- New and copied servers get a port that no other server here uses
- Starting a server whose port is taken says which server has it, and suggests a free one
- You can set how many servers may run at once, in Settings > Profiles. The next section is about 1

- One name everywhere: renaming a server also changes the name players see, and the other way round on
  Bedrock. A running server shows it after its next restart. New, copied and imported servers get
  their name too. A Java server keeps a message (MOTD) that someone wrote. World names never change

![The servers, each with its port](screenshots/servers.png)

## How friends join

The Dashboard says how friends get in to each server: through PlayIT, through Cloudflare and
PlayIT, over Tailscale, at your own address, or only at home. It is worked out from the settings, and **Change** sets it by hand. Every
server keeps its own address. Tailscale is no longer a tile of its own.

## Java servers update themselves

Management > Backups > Automatic Backups: pick a time and tick **Update the server, mods and
plugins then too**. Every night the manager then

1. looks for newer versions of the server, its mods or plugins, and Geyser,
2. backs up and installs them,
3. starts the server and checks that it runs, with every plugin and Geyser. If not, it puts the
   backup back and waits for newer files.

A new Minecraft version waits until the server type calls it stable, and Java, Geyser and every
mod or plugin are ready for it. The page says what it is waiting for. A mod that is not on
Modrinth holds new Minecraft versions back, because nobody can say whether it fits.

Tried on real servers, from 26.2: Paper, Purpur and NeoForge went to 26.3, their newest stable
version. Fabric, Forge and Vanilla went to 26.4.1. Quilt went to 26.4.1 without mods. With Fabric
API it did not start there, so the manager put the backup back, and settled on 26.3.

## Mods can be turned off and on again

Tried through the page on a real server of every type: search, install, start, turn off, turn on,
remove. That found and fixed:

- A mod that was turned off could not be turned on or removed there, and a new scan hid it
- Before the first scan, and after every change to the mods, Find Mods looked for Fabric mods for
  26.1.2, whatever the server was
- Mods without a newer version had an Update button too
- An install that failed did not say why

A mod's own Modrinth page can leave out something it needs. Biomes O' Plenty for Forge does not
mention TerraBlender there, so the server stops at the start and its console names what is missing.

## The Modpack Builder makes packs again

Every button made a pack with 0 mods, and forgot which mod belonged where. Now:

- **Choices are kept.** Pick a group from a list, which also works on a phone, or drag as before
- **Each button makes its own pack**, with the exact files the server runs and the real version of
  Fabric, Quilt, Forge or NeoForge. Launchers refused the old `*`
- **Needed mods come along**, and the page names them. It also names mods that are not on Modrinth,
  which you have to give players yourself
- **A download button**, so the pack also reaches you when the manager runs on another computer
- A new mod starts under Required, unless the mod itself says that only servers need it. If only
  Modrinth says so, it stays in Required with a "(check)" mark, because Modrinth is sometimes wrong
  and players cannot join without a needed mod. You can move it to Server only yourself

A real Minecraft client joined a 95-mod Cobblemon server with a pack from **Build Required**.

![The Modpack Builder](screenshots/modpack-builder.png)

Uploaded mods now also show in the list right away.

## Buttons look and read the same everywhere

- One height for all buttons and fields in a row, larger on touch screens
- Blue is the main action, green starts, red removes or stops hard. Everything else is outlined.
  Before, Save was yellow on one page and blue on another
- Words instead of only a symbol, and no text smaller than 12 px
- On phones all tabs are in view with their names

## My account and Sign-in settings look like the rest

- They open inside Settings > Sign-in, with a small menu for the two, instead of a page of their own
- The same colors and lettering everywhere
- My account says who is signed in, and what is on: the authenticator app, and how many passkeys
- Each form stays closed until you open it, so there are no longer three password boxes in a row
- On a phone, the menu and the buttons for each person fit side by side

![My account](screenshots/account.png)

## Passkeys are easier to find

Settings > Sign-in points to them. At an address where they cannot work, My account now says why
instead of leaving them out. They need the manager's `https://` name, such as one from
[Nginx Proxy Manager](HTTPS.md).

## A Bedrock server shows what Bedrock has

- The Players page works on Bedrock's own files. Before, its Allowlist and Operators read the
  Java ones, so they looked empty, and adding a player while the server was off did nothing
- Bans, Java players and Geyser filters are hidden there, because Bedrock has none
- World size shows MB for small worlds. Before, one under 5 MB showed as a dash
- On a server without a screen, buttons that open a window on that computer are hidden

## CPU and memory

The Dashboard graphs the last hour or day of the selected server.

![The Dashboard](screenshots/dashboard.png)

## One server at a time

For a computer without the memory for more. With the limit at 1, starting a server offers to switch:
players get a warning, the running server saves and stops, and the other one starts. If that
one cannot start, the old one comes back. Bedrock servers can share one join address, so
players outside the home always use the same name.

With a higher limit, servers on the same port still take turns. So with two addresses, two servers
can be on, and each address can have several worlds to switch between.

## Nightly backup

A backup needs the server stopped, so one that runs day and night never got any unless it was
also restarted on a schedule. Now Management > Backups has a time for every night: it warns
players, stops the server, backs it up and starts it again. It can also install a newer
Bedrock then. An idle server is not copied again.

The wizard's "Enable automatic backups" uses this. Before, it saved the choice and nothing
read it, so **anyone who ticked that box has had no automatic backups from it**.

## Moving from another manager, such as Crafty

Settings > Profiles > **Bring over a Bedrock server** takes a zip of the server's folder, with
its worlds, packs, settings and allowlist. For a folder already on the computer:
`python import_server.py FOLDER "Name"`.

## Keys for other programs

A dashboard or script can get its own key, to look, to change the allowlist, or to manage
servers. [API.md](API.md) lists what they can do.

## Light, dark and easier to use

- The page can have your own name, in Settings > Profiles. It shows at the top, in the
  browser tab and on the sign-in page
- Light and dark colors. It follows your device, or the button at the top chooses
- Everything can be reached and pressed with the keyboard alone, and Escape closes a popup
- Fields, buttons and popups have names that screen readers can say
- Text is easier to read in both, and phones can zoom in again

The browser tests check the main screens in both colors with
[axe](https://github.com/dequelabs/axe-core), an automatic accessibility checker. It found
559 problems before this and none now.

![The Dashboard in light colors](screenshots/dashboard-light.png)

## Sign-in

Off until someone makes the first admin account. There are passwords, authenticator apps,
passkeys, and single sign-on for people who run their own (OpenID Connect).

![Signing in](screenshots/login.png)

![Accounts and single sign-on](screenshots/accounts.png)

![Password, authenticator app and passkeys](screenshots/passkeys.png)

**A viewer can look but not touch.** This is the only page they get.

![The viewer's page](screenshots/viewer.png)

## Running it on a server

One command makes a new Proxmox container, installs it on Debian 13, or starts it in
Docker. See the README. Nothing works on these until someone enters the setup code that
the installer shows. It works once, and the README says where to find it again.

![First start on a server](screenshots/setup-code.png)

`deploy/install.sh` updates it from unpacked files. `kellex-update`, which that installs,
gets the newest files from GitHub instead. A private repository needs a read-only key: the
first run makes one and says where to paste it.

```bash
kellex-update git@github.com:OWNER/REPO.git main
```

Worlds and settings stay. Servers that were running are saved, stopped and started again.

[PLAYIT.md](PLAYIT.md) explains how friends can join from outside for free. Server
Properties has the two Bedrock settings that needs.

[HTTPS.md](HTTPS.md) explains how to give the manager a padlock with Nginx Proxy Manager,
which passkeys need.

![Bedrock's connection settings](screenshots/bedrock-settings.png)

## New runners

The repository had one workflow with three jobs on Windows: the ship checks, the unit
tests and the browser tests. Now there are three workflows with 34 jobs. They all use
GitHub's own machines, so nothing runs on anyone's computer at home.

| Workflow | Jobs | What it does |
|---|---|---|
| `test` | 5 | The three from before, plus the unit tests on Linux and single sign-on against a real Keycloak |
| `real servers` (new) | 27 | See below |
| `deploy` (new) | 2 | Builds the Docker image, and runs the Proxmox script against a real LXC container. In each, a player joins, everything restarts, and the world must still be there |

Each `real servers` job makes a server with the manager's own wizard and starts it. A
scripted player joins and stays, and then the server must save and stop cleanly.

| Server | Minecraft | On |
|---|---|---|
| Bedrock, including an update | 1.26.70, then the newest | Linux, Windows |
| Fabric, Paper, Purpur, NeoForge, Forge, Quilt, Vanilla | 26.1 | Linux, Windows |
| Fabric | 1.21.11 and 1.20.1 | Linux |
| Paper | 1.21.11 | Linux |
| NeoForge | 1.21.1 | Linux |
| Forge | 1.20.1 | Linux, Windows |
| Paper with a Bedrock player | 26.1 and 1.21.11 | Linux |
| Purpur with a Bedrock player | 26.1 | Linux |
| Fabric with a Bedrock player | The newest that Geyser supports | Linux |
| NeoForge with a Bedrock player | The newest that Geyser supports, once that NeoForge is stable | Linux |

They run on every pull request and on `main`. **One full run uses about
130 of GitHub's free minutes**, because Windows minutes count double. A free account gets
2,000 a month for private repositories, so about 15 runs. If that is too few, `real
servers` can run only when someone starts it.

## Not tested yet

- VoiceOver, TalkBack and Windows screen readers. Orca on Linux reads the pages, but in quick
  repeated tries it said messages such as "wrong password" only about half the time
- Passkeys on a real phone or computer. The tests use a simulated one
- Consoles, and the PlayIT guide from start to finish
- A player with mods on NeoForge, Forge or Quilt. On Fabric a real client joined
- A long session on the 95-mod server. Only the join was tried

## Known, and left as it was

- **Import data from a previous install** (Settings > Profiles, on Windows) finds nothing. The page
  asks for `/api/data/previous_installs`, `/api/data/inspect_folder` and `/api/data/import`, which
  were already missing. `core.py` still has the code behind them. Connect them again, or remove the card
- `world-switch-modal` in `_app.html` never opens. Switching worlds works without it

## Ideas for later, not in here

- Simple on/off switches for kid-friendly rules, and a notice when an update changes a rule
- Setting up PlayIT and Cloudflare from inside the manager
- Letting children switch servers themselves, without an admin account
- Showing which mods also work for Bedrock players, with a "show me all" switch
