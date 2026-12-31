"""How friends get in to a server: through PlayIT (with or without Cloudflare), Tailscale, an address of your own, or only at home.

It is worked out from the settings, and the person can say otherwise. Kept per server.
"""

import ipaddress
import re

import core
import core_v10
import import_server
import server_types

WAYS = ("playit", "cloudflare", "tailscale", "own", "home")
# shortcut: the one range PlayIT's shared tunnels were seen on. Others are called "own" until someone picks PlayIT.
PLAYIT = ipaddress.ip_network("147.185.221.0/24")


def _public_ip(props):
    """The public address that a Bedrock server is told about, or ""."""
    ip = server_types.public_address(props.get("server-udp-ports", ""), props.get("server-public-ip", ""), "1.26.70")[1].strip()
    try:
        return str(ipaddress.ip_address(ip))
    except ValueError:
        return ""


def describe(profile):
    """{via, guessed, address, typed, home, tailscale, crossplay}. address is what friends type, or "" if unknown."""
    bedrock = profile["type"] == "bedrock"
    props = core_v10.get_v10_server_properties(profile["id"])["props"]
    port = core_v10._port_in(props.get("server-port"), core_v10.DEFAULT_PORT.get(profile["type"], 25565))
    saved = profile.get("connection") or {}
    public = _public_ip(props) if bedrock else ""
    tail = core.get_tailscale_status().get("ip") or ""
    here = import_server._this_address()
    home, tailscale = (f"{ip}:{port}" if ip else "" for ip in (here, tail))
    if public:
        guess = "playit" if ipaddress.ip_address(public) in PLAYIT else "own"
    else:
        guess = "tailscale" if tail else "home"
    via = saved.get("via") or guess
    # Behind PlayIT, players type a name. The tunnel's own IP address only carries the game.
    known = {"tailscale": tailscale, "home": home, "own": f"{public}:{port}" if public else "", "playit": "", "cloudflare": ""}
    address = saved.get("address") or known[via]
    if bedrock and via == "cloudflare" and address and ":" not in address:
        address += ":443"       # Cloudflare answers there, whatever port the server has
    others = [] if bedrock else sorted(core_v10.server_ports(profile) - {port})
    return {"via": via, "guessed": not saved.get("via"), "typed": saved.get("address", ""),
            "address": address, "home": home, "tailscale": tailscale,
            "crossplay": others[0] if others else None}


def save(profile, via, address):
    """via "" goes back to working it out."""
    if via and via not in WAYS:
        raise ValueError("Pick how friends join")
    address = address.strip()
    if not re.fullmatch(r"[\w.\-:\[\]]{0,255}", address):
        raise ValueError("Type only the address, such as mc.example.com or mc.example.com:19132")
    profile["connection"] = {"via": via, "address": address}
    core_v10.save_profile(profile)
