# Let friends join from outside your home

[PlayIT](https://playit.gg) gives your server a public address for free, without
opening ports on your router. Its free plan lists 4 UDP and 4 TCP ports, so up to
four Bedrock worlds and four Java servers.

| You run | You need | Players type |
|---|---|---|
| Java | PlayIT | the address PlayIT gives you |
| Bedrock | PlayIT, and a name of your own on Cloudflare (its free plan is enough) | your name, port `443` |
| Bedrock, no name of your own | PlayIT and an extra program | see the end of this page |

Before you start:

- **Turn on the allowlist** in Settings > Server Properties, and add your players.
  Anyone who finds a public address can try to join.
- **Never point a tunnel at port 8765.** That is the manager itself, not a game.

## 1. Install PlayIT where the servers run

**Proxmox container or Debian**, as root in the container:

```bash
curl -fsSL https://packages.playit.gg/install.sh | bash
```

```bash
playit setup
```

Open the link it shows and sign in. Then keep it running:

```bash
systemctl enable --now playit
```

**Docker:** make a secret key for a Docker agent on playit.gg, then run this on the
same computer:

```bash
read -rsp "Secret key: " SECRET_KEY; export SECRET_KEY
docker run -d --name playit --restart unless-stopped --network host -e SECRET_KEY ghcr.io/playit-cloud/playit-agent:latest
```

**Windows:** install it from [playit.gg/download](https://playit.gg/download) and
open the link it shows.

## 2a. Java

1. On playit.gg, add a tunnel of the type **Minecraft Java**.
2. Local address `127.0.0.1`, local port: the server's port (`25565` unless you changed it).
3. Give players the address PlayIT shows.

**With your own name on Cloudflare** (nobody has tried this with PlayIT yet): add a DNS
record, and players can type `mc.example.com` with no port. No Cloudflare Tunnel is needed.

| Field | Value |
|---|---|
| Type | SRV |
| Name | `_minecraft._tcp.mc` |
| Priority, Weight | `0`, `0` |
| Port | the tunnel's public port |
| Target | the tunnel's name at PlayIT, without the port |

Only Java players can use such a record.

## 2b. Bedrock with your own name

Bedrock joins in two steps. The game first asks the server over the web (TCP) how to
connect, then plays over UDP. Cloudflare carries the first and PlayIT the second.

This example uses server port `19132`. A second world needs its own port, its own
name and its own PlayIT tunnel.

**PlayIT, for playing**

1. Add a tunnel of the type **UDP** with one port.
2. Local address `127.0.0.1`, local port `19132`.
3. Note the tunnel's public **port** and **IP address**. If you only see a name,
   `nslookup that-name` shows the address.

**The manager**

Stop the server. In Settings > Server Properties, set these and save. Say PlayIT gave
you `203.0.113.25` and port `41234`:

| Setting | Value |
|---|---|
| Game Port (UDP) | `41234:19132` (PlayIT's port, a colon, your port) |
| Public IP Address | `203.0.113.25` |

Start the server again. Players at home can still join directly.

Bedrock before 1.26.70 has no public IP setting. Update it in Settings > Updates.

**Cloudflare, for joining**

1. Make a [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/)
   and install its connector where the servers run.
2. Add a public hostname to it, such as `minecraft.example.com`, with the service
   `http://127.0.0.1:19132`.
3. Do not put a Cloudflare Access login in front of this name. The game cannot sign in.

Check it with your own name. It should say `200`:

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://minecraft.example.com/v1/join
```

In Minecraft, players add a server with your name and port `443`.

## When it stops working

| What happens | Look at |
|---|---|
| The server does not show up at all | The Cloudflare Tunnel, and whether the server is running |
| The server shows up, then joining fails | PlayIT. Compare the tunnel's port and IP address with the two settings above. If PlayIT changed them, change them here too and restart the server |
| It works at home but not elsewhere | The Public IP Address setting is empty or wrong |
| Only one player cannot join | The allowlist |

## Bedrock without your own name

PlayIT also has a **Minecraft Bedrock (NetherNet)** tunnel with an address of its own.
Mojang's server cannot use it directly. PlayIT's guide puts another program,
WaterdogPE, in between, which needs Java and Bedrock's `online-mode` turned off. The
manager does not set that up. Follow
[PlayIT's guide](https://playit.gg/support/minecraft-bedrock-nethernet/) if you want it.
A Java server with Geyser can use the same kind of tunnel:
[PlayIT and Geyser](https://playit.gg/support/use-geyser-with-playit/).
