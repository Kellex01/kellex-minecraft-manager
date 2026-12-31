"""
Kellex Server Manager v10 — Discord notifications (alpha22)

Per-profile webhook config and event dispatch. Each managed profile gets
its own discord_config.json inside its profile folder, so different
servers can post to different Discord channels.

Public API:
  load_config(profile_id)           -> dict
  save_config(profile_id, config)   -> None
  send_notification(profile_id, message, title=None, color=0x3282ff)
      -> bool                         # synchronous, returns True on 2xx
  maybe_notify(profile_id, event_key, message, title=None, color=0x3282ff)
      -> None                         # async, no-op if event disabled

Event keys (use these exact strings to match the saved config):
  server_start, server_stop, server_crash,
  player_join,  player_leave,
  backup_done,  backup_failed,
  mod_update_available, mod_update_applied
"""

import os
import json
import threading
import datetime
import urllib.request

import core_v10


# Default config returned when a profile has no discord_config.json yet.
# Events default to common ones on, noisy ones off — players joining and
# leaving spams channels quickly on a busy server, so those are opt-in.
DEFAULT_CONFIG = {
    "webhook_url": "",
    "enabled":     False,
    "events": {
        "server_start":         True,
        "server_stop":          True,
        "server_crash":         True,
        "player_join":          False,
        "player_leave":         False,
        "backup_done":          True,
        "backup_failed":        True,
        "mod_update_available": True,
        "mod_update_applied":   True,
    },
}

# Event → embed color. Greens for happy events, reds for failures.
EVENT_COLORS = {
    "server_start":         0x10b981,
    "server_stop":          0x6b7280,
    "server_crash":         0xef4444,
    "player_join":          0x3282ff,
    "player_leave":         0x9ca3af,
    "backup_done":          0x10b981,
    "backup_failed":        0xef4444,
    "mod_update_available": 0xf59e0b,
    "mod_update_applied":   0x10b981,
}


def _config_path(profile_id):
    """File path for a profile's Discord config."""
    return os.path.join(core_v10.profile_folder(profile_id), "discord_config.json")


def load_config(profile_id):
    """Return the saved config for this profile, merged over defaults so
    callers don't need to handle missing keys."""
    if not profile_id:
        return dict(DEFAULT_CONFIG, events=dict(DEFAULT_CONFIG["events"]))
    path = _config_path(profile_id)
    if not os.path.exists(path):
        return dict(DEFAULT_CONFIG, events=dict(DEFAULT_CONFIG["events"]))
    try:
        with open(path) as f:
            saved = json.load(f) or {}
    except Exception:
        return dict(DEFAULT_CONFIG, events=dict(DEFAULT_CONFIG["events"]))

    # Merge: saved.webhook_url + saved.enabled overlay onto defaults.
    # saved.events overlays event-by-event onto default events, so new
    # event keys we add later default to their DEFAULT_CONFIG value.
    merged = dict(DEFAULT_CONFIG)
    merged["events"] = dict(DEFAULT_CONFIG["events"])
    if isinstance(saved.get("webhook_url"), str):
        merged["webhook_url"] = saved["webhook_url"]
    if isinstance(saved.get("enabled"), bool):
        merged["enabled"] = saved["enabled"]
    saved_events = saved.get("events") or {}
    if isinstance(saved_events, dict):
        for k, v in saved_events.items():
            if k in merged["events"] and isinstance(v, bool):
                merged["events"][k] = v
    # alpha22: legacy alias for the single UI checkbox.
    merged["events"]["mod_update"] = bool(
        merged["events"].get("mod_update_available", False) or
        merged["events"].get("mod_update_applied",   False)
    )
    return merged


def save_config(profile_id, config):
    """Persist a config dict for this profile. Atomic write via core_v10."""
    if not profile_id:
        raise ValueError("profile_id is required")
    if not isinstance(config, dict):
        raise ValueError("config must be a dict")
    # Normalise — never trust frontend payloads to be the exact shape
    to_save = {
        "webhook_url": str(config.get("webhook_url", "") or ""),
        "enabled":     bool(config.get("enabled", False)),
        "events":      {},
    }
    incoming = config.get("events") or {}
    # alpha22: accept the legacy single key 'mod_update' as an alias that
    # toggles both new keys (mod_update_available + mod_update_applied) so
    # the existing UI checkbox keeps working without a frontend rewrite.
    if "mod_update" in incoming and isinstance(incoming["mod_update"], bool):
        v = incoming["mod_update"]
        incoming.setdefault("mod_update_available", v)
        incoming.setdefault("mod_update_applied",   v)
    for k in DEFAULT_CONFIG["events"]:
        to_save["events"][k] = bool(incoming.get(k, DEFAULT_CONFIG["events"][k]))

    path = _config_path(profile_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Use core_v10's atomic helper if available; fall back to plain write
    try:
        core_v10._atomic_write_json(path, to_save)
    except Exception:
        with open(path, "w") as f:
            json.dump(to_save, f, indent=2)


def _profile_name(profile_id):
    """Best-effort human label for embed footer."""
    try:
        p = core_v10.load_profile(profile_id)
        if p:
            return p.get("name") or profile_id
    except Exception:
        pass
    return profile_id or "Kellex"


def send_notification(profile_id, message, title=None, color=0x3282ff):
    """Synchronous webhook POST. Returns True on HTTP 2xx, False otherwise.

    Returns False (without throwing) if discord is disabled or the webhook
    URL is empty — callers don't need to check first."""
    config = load_config(profile_id)
    if not config.get("enabled") or not config.get("webhook_url"):
        return False
    label = _profile_name(profile_id)
    now   = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        payload = {
            "embeds": [{
                "title":       title or f"Kellex — {label}",
                "description": message,
                "color":       color,
                "footer":      {"text": f"Kellex Manager · {label} · {now}"},
            }]
        }
        data = json.dumps(payload).encode("utf-8")
        req  = urllib.request.Request(
            config["webhook_url"],
            data=data,
            headers={
                "Content-Type": "application/json",
                "User-Agent":   "KellexServerManager/v10",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status in (200, 204)
    except Exception:
        return False


def maybe_notify(profile_id, event_key, message, title=None, color=None):
    """Fire-and-forget. If the event is enabled for this profile, queue a
    webhook send on a daemon thread. Never blocks or raises into callers."""
    if not profile_id:
        return
    try:
        config = load_config(profile_id)
    except Exception:
        return
    if not config.get("enabled"):
        return
    events = config.get("events") or {}
    if not events.get(event_key):
        return
    use_color = color if color is not None else EVENT_COLORS.get(event_key, 0x3282ff)
    threading.Thread(
        target=send_notification,
        args=(profile_id, message, title, use_color),
        daemon=True,
        name=f"discord-{event_key}",
    ).start()
