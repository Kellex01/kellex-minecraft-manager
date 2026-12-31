"""How many servers may run, for a computer without the memory for all of them.

With one at a time, starting another server switches: players are warned, the running server saves
and stops, and the other one starts. Bedrock servers can all use one server's join
address, so one address outside the home leads to whichever is on.
"""

import threading

import core_v10
import scheduler_v10
import server_types

# What decides how a Bedrock player gets in.
ADDRESS = ("transport", "server-ip", "server-port", "server-portv6", "server-udp-ports", "server-public-ip",
           "enable-lan-visibility")


def settings():
    """{most, on, address_of}. most is 0 for no limit, and on means one at a time. address_of is the profile whose join address the others use, or ""."""
    s = core_v10.load_app_settings().get("rotation")
    s = s if isinstance(s, dict) else {}
    most = core_v10.get_max_running()
    return {"most": most, "on": most == 1, "address_of": str(s.get("address_of") or "")}


def save(most, address_of):
    if address_of:
        p = core_v10.load_profile(address_of) if address_of in core_v10.list_profile_ids() else None
        if not p or p["type"] != "bedrock":
            raise ValueError("Pick a Bedrock server for the join address")
    if int(most) and len(running()) > int(most):
        raise ValueError(f"{len(running())} servers are running. Stop some first, so that {int(most)} or fewer are left")
    core_v10.set_max_running(most)
    s = core_v10.load_app_settings()
    s["rotation"] = {"address_of": address_of or ""}
    core_v10.save_app_settings(s)
    return settings()


def running():
    return [i for i in core_v10.list_profile_ids() if core_v10.is_v10_server_running(i)]


def cannot_run_beside(profile_id):
    """The servers that must be off while this one runs: all others, or only those on its port."""
    me, everyone = core_v10.load_profile(profile_id), core_v10.list_profiles()
    one = settings()["on"]
    return [p["id"] for p in everyone if p["id"] != profile_id and (one or core_v10.port_clash(me, p))]


def use_shared_address(profile):
    """Before a Bedrock server starts: give it the shared join address. Returns a problem, or None."""
    s = settings()
    if not s["on"] or profile["type"] != "bedrock" or s["address_of"] in ("", profile["id"]):
        return None
    if core_v10.load_profile(s["address_of"]) is None:      # deleted since: every server keeps its own
        return None
    shared = core_v10.get_v10_server_properties(s["address_of"])["props"]
    shared["server-udp-ports"], shared["server-public-ip"] = server_types.public_address(
        shared.get("server-udp-ports", ""), shared.get("server-public-ip", ""), profile["runtime"].get("mc_version"))
    own = core_v10.get_v10_server_properties(profile["id"])["props"]
    # One that only this server has would lead players elsewhere, so it is emptied.
    change = {k: shared.get(k, "") for k in ADDRESS if (k in shared or k in own) and shared.get(k, "") != own.get(k)}
    if not change:
        return None
    r = core_v10.set_v10_server_properties(profile["id"], change)
    return None if r["success"] else f"Could not set the shared join address: {r['reason']}"


def switch_async(profile_id, warning=0):
    """Stop what cannot run beside this one, and start it. Returns a problem, or None once it has begun."""
    on = running()
    others = [i for i in cannot_run_beside(profile_id) if i in on]
    if core_v10.is_v10_server_running(profile_id) and not others:
        return "It is already running"
    claimed = []
    for i in (profile_id, *others):
        if not scheduler_v10.claim_maintenance(i, "switching"):
            for c in claimed:
                scheduler_v10.release_maintenance(c)
            return "A server is being backed up, updated or switched. Try again in a minute"
        claimed.append(i)
    threading.Thread(target=_switch, args=(profile_id, others, warning), daemon=True).start()
    return None


def _switch(profile_id, others, warning):
    ok, said = False, ""
    try:
        name = core_v10.load_profile(profile_id)["name"]
        for i in others:
            scheduler_v10._warn_players(i, warning, f"Switching to {name}")
            core_v10.stop_v10_server(i, timeout=60.0)
        r = core_v10.start_v10_server(profile_id)
        ok, said = r["success"], "Switched" if r["success"] else r["reason"]
        if not ok and others:       # better the old one than nothing
            back = core_v10.start_v10_server(others[0])
            old = core_v10.load_profile(others[0])["name"]
            said += f". {old} is on again" if back["success"] else f". {old} did not start again either: {back['reason']}"
    except Exception as e:
        said = str(e)
    finally:
        scheduler_v10.note_job(profile_id, ok, said)
        for i in (profile_id, *others):
            scheduler_v10.release_maintenance(i)
