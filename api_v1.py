"""A small, steady API for other programs, such as a home dashboard or a script.

Each program gets its own key at /accounts, sent as `Authorization: Bearer KEY`.
A key reaches only the addresses in this file, never the rest of the manager.
docs/API.md describes it. Addresses and answers here should not change.
"""

import json
import os
import re
import threading
import time

from flask import Blueprint, jsonify, request

import core_v10
import rotation
import scheduler_v10
import server_types

bp = Blueprint("api_v1", __name__, url_prefix="/api/v1")
# What each kind of key may do. Each also has everything before it.
SCOPES = ("look", "players", "manage")
# Letters of any language, digits, space, _ and -. Nothing that could end the quotes or the line in the console.
PLAYER = re.compile(r"\w[\w \-]{0,31}")
_list_lock = threading.Lock()


def scope_for(path, method):
    """The least a key needs for this request, or None if no key may make it."""
    if not path.startswith("/api/v1/"):
        return None
    if method in ("GET", "HEAD"):
        return "look"
    return "players" if "/allowlist/" in path else "manage"


def allows(role, path, method):
    need = scope_for(path, method)
    return need is not None and role in SCOPES and SCOPES.index(role) >= SCOPES.index(need)


def _no(reason, status=400):
    return jsonify({"success": False, "reason": reason}), status


def _profile(server):
    return core_v10.load_profile(server) if server in core_v10.list_profile_ids() else None


def _describe(p):
    pid, runtime = p["id"], p.get("runtime") or {}
    props = core_v10.get_v10_server_properties(pid)["props"]
    running = core_v10.is_v10_server_running(pid)
    backups = core_v10.list_v10_backups(pid)
    bedrock = p["type"] == "bedrock"
    return {"id": pid, "name": p["name"], "type": "bedrock" if bedrock else server_types.loader_of(p),
            "version": runtime.get("mc_version") or None, "running": running,
            "players": core_v10.get_v10_online_players(pid) if running else [],
            "max_players": props.get("max-players"), "port": props.get("server-port"),
            "allowlist_on": props.get("allow-list" if bedrock else "white-list") == "true",
            "last_backup": backups[0]["mtime_iso"] if backups else None,
            "busy": scheduler_v10.maintaining(pid), "last_job": scheduler_v10.last_maintenance(pid)}


@bp.get("/servers")
def servers():
    return jsonify({"success": True, "one_at_a_time": rotation.settings()["on"], "servers": [_describe(p) for p in core_v10.list_profiles_ordered()]})


@bp.get("/servers/<server>")
def one(server):
    p = _profile(server)
    return jsonify({"success": True, "server": _describe(p)}) if p else _no("There is no such server", 404)


# ── Who may join ─────────────────────────────────────────────────────────────

def _list_file(p):
    return os.path.join(core_v10.profile_folder(p["id"]), p.get("server_relative", "server"),
                        "allowlist.json" if p["type"] == "bedrock" else "whitelist.json")


def _entries(p, writing=False):
    """The list on disk. A damaged file is an error, so that it is never replaced by a shorter one.
    So is an empty one while the server is `writing` it."""
    try:
        with open(_list_file(p), encoding="utf-8-sig") as f:
            data = json.loads(f.read() or ("" if writing else "[]"))
    except FileNotFoundError:
        return []
    if data is None:        # what Bedrock writes once nobody is left on it
        return []
    if not isinstance(data, list) or not all(isinstance(e, dict) for e in data):
        raise ValueError("not a list of players")
    return data


def _names(p, writing=False):
    return sorted((str(e["name"]) for e in _entries(p, writing) if e.get("name")), key=str.lower)


@bp.get("/servers/<server>/allowlist")
def allowlist(server):
    p = _profile(server)
    if not p:
        return _no("There is no such server", 404)
    try:
        return jsonify({"success": True, "players": _names(p)})
    except ValueError as e:
        return _no(f"The allowlist file is damaged: {e}", 500)


@bp.post("/servers/<server>/allowlist/<any(add, remove):what>")
def change_allowlist(server, what):
    p, body = _profile(server), request.get_json(silent=True)
    if not p:
        return _no("There is no such server", 404)
    name = str(body.get("name") or "").strip() if isinstance(body, dict) else ""
    return change_list(p, what, name)


def change_list(p, what, name):
    if not PLAYER.fullmatch(name):
        return _no("Send the player's name: letters, digits, spaces, _ and -")
    add, on_list = what == "add", lambda writing=False: name.lower() in (n.lower() for n in _names(p, writing))
    try:
        with _list_lock:
            if on_list() == add:
                return jsonify({"success": True, "changed": False, "players": _names(p)})
            if not add:     # Bedrock only finds a name written the way it is on the list
                name = next(n for n in _names(p) if n.lower() == name.lower())
            if core_v10.is_v10_server_running(p["id"]):
                # The server owns the file while it runs, so it is asked. It writes the file itself.
                word = "allowlist" if p["type"] == "bedrock" else "whitelist"
                r = core_v10.send_v10_console_input(p["id"], f'{word} {what} "{name}"' if word == "allowlist" else f"{word} {what} {name}")
                if not r["success"]:
                    return _no(r["reason"], 409)
                for _ in range(50):
                    if _written(p, on_list) == add:
                        break
                    time.sleep(0.1)
                else:
                    return _no("The server did not change its list. Look at its console", 502)
            elif p["type"] == "bedrock":
                kept = [e for e in _entries(p) if str(e.get("name", "")).lower() != name.lower()]
                core_v10._atomic_write_json(_list_file(p), kept + ([{"ignoresPlayerLimit": False, "name": name}] if add else []))
            else:
                return _no("Start the server first. Java looks the player up itself", 409)
            return jsonify({"success": True, "changed": True, "players": _names(p)})
    except ValueError as e:
        return _no(f"The allowlist file is damaged: {e}", 500)


def _written(p, on_list):
    """on_list, or None while the server is halfway through writing the file."""
    try:
        return on_list(writing=True)
    except ValueError:
        return None


# ── Start, stop, back up, update ─────────────────────────────────────────────

@bp.post("/servers/<server>/<any(start, stop, backup, update, switch):what>")
def act(server, what):
    """Answers at once for backup, update and switch. Watch `busy` and `last_job` for the rest."""
    p = _profile(server)
    if not p:
        return _no("There is no such server", 404)
    if scheduler_v10.maintaining(p["id"]):
        return _no("The server is being backed up, updated or switched", 409)
    if what in ("start", "stop"):
        r = getattr(core_v10, f"{what}_v10_server")(p["id"])
        return jsonify({"success": True}) if r["success"] else _no(r["reason"], 409)
    body = request.get_json(silent=True)
    minutes = body.get("warning_minutes", 0) if isinstance(body, dict) else 0
    if type(minutes) is not int or not 0 <= minutes <= 30:
        return _no("warning_minutes must be 0 to 30")
    if what == "switch":
        problem = rotation.switch_async(p["id"], minutes)
    else:
        problem = None if scheduler_v10.maintain_async(p["id"], what == "update", minutes) else "It is already being backed up or updated"
    if problem:
        return _no(problem, 409)
    return jsonify({"success": True, "started": True}), 202
