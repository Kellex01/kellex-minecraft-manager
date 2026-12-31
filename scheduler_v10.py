"""
Kellex Server Manager v10 — Backup scheduler (alpha22)

Per-profile, "only when stopped" backup scheduler with retention rotation.

A due backup is never dropped: _is_due reads only last_success, which a
skip never writes, so the backup stays due until it actually runs. For a
server that is up 24/7 and so never offers a stopped window on its own,
_run_scheduled_restart takes the due backup inside the restart's existing
downtime (see that function).
Walks every v10 profile every minute; for each, if the configured
interval has elapsed AND the server is stopped, fires off a backup using
core_v10.create_v10_backup_async() and prunes older backups beyond the
retention limit.

Schedule config lives on each profile's profile.json under:
  profile["runtime"]["backup_interval_hours"]   # 0 disables
  profile["runtime"]["backup_retention"]        # integer, default 7

Last-run timestamps live in a single workspace-level file alongside the
v10 active-profile state, keyed by profile id.

Public API:
  start_scheduler()                 -> None    # idempotent
  stop_scheduler()                  -> None
  get_status_all()                  -> list    # for the Backups tab UI
  get_status(profile_id)            -> dict
  set_schedule(profile_id, interval_hours, retention) -> dict
"""

import os
import json
import re
import time
import threading
import datetime

import core_v10
try:
    import discord_v10
    _DISCORD_AVAILABLE = True
except Exception:
    _DISCORD_AVAILABLE = False


# State file lives next to the app's other v10 state files. Survives restarts
# so we don't double-back-up after a manager reboot.
_STATE_FILE = os.path.join(core_v10.APP_CONFIG_DIR, "backup_schedule_v10.json")

# Loop tick. A tick only reads a few small files, and a nightly backup should
# start at the time people picked, not up to ten minutes later.
_TICK_SECONDS = 60

_scheduler_thread = None
_scheduler_stop   = threading.Event()
_state_lock       = threading.Lock()


# ── PERSISTED STATE ──────────────────────────────────────────────────────────

def _load_state():
    if not os.path.exists(_STATE_FILE):
        return {}
    try:
        with open(_STATE_FILE) as f:
            data = json.load(f) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(data):
    try:
        core_v10._atomic_write_json(_STATE_FILE, data)
    except Exception:
        # Fall back to plain write — never let state-saving crash the loop
        try:
            os.makedirs(os.path.dirname(_STATE_FILE), exist_ok=True)
            with open(_STATE_FILE, "w") as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass


def _mark_run(profile_id, ok):
    """Record the latest backup attempt for a profile."""
    with _state_lock:
        data = _load_state()
        entry = data.get(profile_id) or {}
        now_iso = datetime.datetime.now().isoformat(timespec="seconds")
        if ok:
            entry["last_success"] = now_iso
        else:
            entry["last_failure"] = now_iso
        entry["last_attempt"] = now_iso
        data[profile_id] = entry
        _save_state(data)


# ── DUE-CHECK ────────────────────────────────────────────────────────────────

def _interval_for(profile):
    rt = profile.get("runtime", {}) or {}
    try:
        return float(rt.get("backup_interval_hours", 0) or 0)
    except Exception:
        return 0.0


def _retention_for(profile):
    rt = profile.get("runtime", {}) or {}
    try:
        n = int(rt.get("backup_retention", 7) or 7)
    except Exception:
        n = 7
    # Cap somewhere sensible. UI uses 1–50.
    return max(1, min(n, 50))


def _is_due(profile, state):
    interval = _interval_for(profile)
    if interval <= 0:
        return False
    last_iso = (state.get(profile["id"]) or {}).get("last_success")
    if not last_iso:
        return True  # never run; first tick wins
    try:
        last_dt = datetime.datetime.fromisoformat(last_iso)
    except Exception:
        return True
    elapsed_h = (datetime.datetime.now() - last_dt).total_seconds() / 3600.0
    return elapsed_h >= interval


# ── ROTATION ─────────────────────────────────────────────────────────────────

def _prune_old_backups(profile, retention):
    """Remove backups beyond the retention count, corrupt ones first.

    Uses core_v10.list_v10_backups (which returns newest-first) and
    delete_v10_backup so the deletion path matches manual-delete behavior.

    Corrupt archives are evicted before any healthy one, whatever their age.
    A file that cannot be restored from is not a backup, and letting one
    hold a retention slot means a *good* backup gets deleted to make room
    for it — which is how you end up with a full retention set and nothing
    to restore. Verification is central-directory only (deep=False) so
    pruning stays cheap; the full CRC pass happens once, at write time.
    """
    pid = profile["id"]
    try:
        backups = core_v10.list_v10_backups(pid)
    except Exception:
        return 0

    healthy, corrupt = [], []
    for b in backups:
        try:
            ok, reason = core_v10.verify_backup_file(b["path"], deep=False)
        except Exception:
            ok, reason = False, "verification raised"
        if ok:
            healthy.append(b)
        else:
            b["_reason"] = reason
            corrupt.append(b)

    # Always drop corrupt archives; then trim healthy ones oldest-first.
    to_delete = list(corrupt)
    if len(healthy) > retention:
        to_delete += healthy[retention:]
    if not to_delete:
        return 0

    pruned = 0
    for b in to_delete:
        try:
            r = core_v10.delete_v10_backup(pid, b["name"])
            if r and r.get("success"):
                pruned += 1
                if "_reason" in b:
                    print(f"[scheduler] removed unusable backup {b['name']}: "
                          f"{b['_reason']}")
        except Exception:
            pass
    return pruned


# ── BACKUP TRIGGER (BLOCKING WAIT) ───────────────────────────────────────────

def _wait_for_backup_completion(timeout=1800):
    """Poll core_v10.get_v10_backup_progress() until done or timeout.

    The async backup writes status into a single shared progress dict:
      running   -- True while archiving, False after done
      done      -- True once finished (success or fail)
      error     -- None on success, error string on failure
      backup_path -- path to the .zip on success
    Returns (ok: bool, location_or_reason: str).
    """
    deadline = time.time() + timeout

    # The progress dict is shared across all profiles' backups. Snapshot
    # the timestamp we expect to see updated; if the loop comes back with
    # running=False AND done=True we're our run.
    # First, wait briefly for the worker thread to flip running=True so
    # we don't immediately see done=True from a previous run.
    start_wait_until = time.time() + 3
    while time.time() < start_wait_until:
        try:
            prog = core_v10.get_v10_backup_progress() or {}
        except Exception:
            break
        if prog.get("running"):
            break
        time.sleep(0.25)

    # Now wait for completion
    while time.time() < deadline:
        try:
            prog = core_v10.get_v10_backup_progress() or {}
        except Exception:
            return (False, "Could not read backup progress")
        if not prog.get("running") and prog.get("done"):
            err = prog.get("error")
            if err:
                return (False, err)
            return (True, prog.get("backup_path") or "")
        time.sleep(2)
    return (False, "Timed out waiting for backup to finish")


def _run_backup_for(profile):
    """Trigger a backup and wait for it to finish. Honors the 'only when
    stopped' policy by refusing if the server is running.

    Returns (ok, message)."""
    pid = profile["id"]

    # Hard guard: never back up a running server
    try:
        if core_v10.is_v10_server_running(pid):
            return (False, "Server is running; scheduled backup skipped")
    except Exception:
        pass

    try:
        r = core_v10.create_v10_backup_async(pid)
    except Exception as e:
        return (False, f"Backup launch failed: {e}")
    if not r or not r.get("started"):
        return (False, r.get("reason", "Backup did not start"))

    ok, info = _wait_for_backup_completion()
    return (ok, info)


# ── MAIN LOOP ────────────────────────────────────────────────────────────────

def _loop():
    """Walk all v10 profiles every tick, run any due+stopped backups,
    prune to retention, mark state.
    """
    print("[scheduler-v10] Started.")
    while not _scheduler_stop.is_set():
        try:
            profiles = core_v10.list_profiles() or []
            state    = _load_state()

            for p in profiles:
                if _scheduler_stop.is_set():
                    break

                pid = p["id"]

                # Establish a restart baseline on first sight so a freshly
                # enabled schedule doesn't trigger immediately
                if _restart_interval_for(p) > 0:
                    _mark_restart_baseline(pid)
                    state = _load_state()  # refresh after potential write

                # Backup check ("only when stopped")
                if _is_due(p, state):
                    try:
                        if not core_v10.is_v10_server_running(pid):
                            print(f"[scheduler-v10] Backup due for {p.get('name', pid)}, running...")
                            ok, info = _run_backup_for(p)
                            _mark_run(pid, ok)
                            if ok:
                                retention = _retention_for(p)
                                try:
                                    pruned = _prune_old_backups(p, retention)
                                    if pruned:
                                        print(f"[scheduler-v10] Pruned {pruned} old backup(s) "
                                              f"for {p.get('name', pid)} (retention={retention})")
                                except Exception as e:
                                    print(f"[scheduler-v10] Prune failed for {pid}: {e}")
                    except Exception as e:
                        print(f"[scheduler-v10] backup error for {pid}: {e}")
                    state = _load_state()  # refresh

                # Restart check ("only when running")
                if _restart_due(p, state):
                    try:
                        ok, info = _run_scheduled_restart(p)
                        _mark_restart_run(pid)
                        print(f"[scheduler-v10] restart for {p.get('name', pid)}: "
                              f"{'OK' if ok else 'FAIL'} ({info})")
                    except Exception as e:
                        print(f"[scheduler-v10] restart error for {pid}: {e}")
                    state = _load_state()

                if _nightly_due(p, state):
                    ok, info = maintain(pid, _nightly_update_for(p), _restart_warning_for(p))
                    print(f"[scheduler-v10] nightly backup for {p.get('name', pid)}: {'OK' if ok else 'FAIL'} ({info})")
                    state = _load_state()

        except Exception as e:
            print(f"[scheduler-v10] loop error: {e}")

        # Interruptible sleep
        _scheduler_stop.wait(_TICK_SECONDS)
    print("[scheduler-v10] Stopped.")


# ── PUBLIC CONTROL ───────────────────────────────────────────────────────────

def start_scheduler():
    """Start the background thread. Idempotent."""
    global _scheduler_thread
    if _scheduler_thread and _scheduler_thread.is_alive():
        return
    _scheduler_stop.clear()
    _scheduler_thread = threading.Thread(
        target=_loop, daemon=True, name="kellex-scheduler-v10",
    )
    _scheduler_thread.start()


def stop_scheduler():
    """Signal the loop to exit. Returns once flagged; thread may take up to
    one tick to actually return."""
    _scheduler_stop.set()


# ── STATUS (FOR UI) ──────────────────────────────────────────────────────────

def _next_due_in_hours(profile, state):
    interval = _interval_for(profile)
    if interval <= 0:
        return None
    last_iso = (state.get(profile["id"]) or {}).get("last_success")
    if not last_iso:
        return 0.0  # due now
    try:
        last_dt = datetime.datetime.fromisoformat(last_iso)
    except Exception:
        return 0.0
    elapsed_h = (datetime.datetime.now() - last_dt).total_seconds() / 3600.0
    return round(max(0.0, interval - elapsed_h), 2)


def get_status(profile_id):
    """Return per-profile schedule status for the UI."""
    p = core_v10.load_profile(profile_id)
    if p is None:
        return {"profile_id": profile_id, "error": "Profile not found"}
    state = _load_state()
    entry = state.get(profile_id) or {}
    return {
        "profile_id":      profile_id,
        "profile_name":    p.get("name"),
        "interval_hours":  _interval_for(p),
        "retention":       _retention_for(p),
        "last_success":    entry.get("last_success"),
        "last_failure":    entry.get("last_failure"),
        "last_attempt":    entry.get("last_attempt"),
        "next_due_in_h":   _next_due_in_hours(p, state),
        "nightly_time":    _nightly_time_for(p),
        "nightly_update":  _nightly_update_for(p),
        "last_job":        last_maintenance(profile_id),
    }


def get_status_all():
    """Return per-profile schedule status for every profile."""
    out = []
    try:
        ids = core_v10.list_profile_ids() or []
    except Exception:
        ids = []
    for pid in ids:
        try:
            out.append(get_status(pid))
        except Exception:
            pass
    return out


def set_schedule(profile_id, interval_hours, retention):
    """Persist schedule fields onto profile.json.runtime. Returns the
    updated status dict on success, or {error: ...}."""
    p = core_v10.load_profile(profile_id)
    if p is None:
        return {"error": "Profile not found"}
    try:
        interval = float(interval_hours)
    except Exception:
        return {"error": "interval_hours must be a number"}
    if interval < 0:
        return {"error": "interval_hours must be >= 0"}
    try:
        ret = int(retention)
    except Exception:
        return {"error": "retention must be an integer"}
    ret = max(1, min(ret, 50))

    rt = p.get("runtime") or {}
    rt["backup_interval_hours"] = interval
    rt["backup_retention"]      = ret
    p["runtime"] = rt
    try:
        core_v10.save_profile(p)
    except Exception as e:
        return {"error": f"Save failed: {e}"}
    return get_status(profile_id)


# ── RESTART SCHEDULING (alpha24) ─────────────────────────────────────────────
#
# Like backups, but for scheduled graceful restarts. Stored on
# profile["runtime"]:
#   restart_interval_hours    # 0 disables
#   restart_warning_minutes   # countdown warning sent to players in-game
#
# The scheduler loop checks both backup_due AND restart_due each tick.
# Restart is "only when running" — opposite of backup's "only when stopped".


def _restart_interval_for(profile):
    rt = profile.get("runtime", {}) or {}
    try:
        return float(rt.get("restart_interval_hours", 0) or 0)
    except Exception:
        return 0.0


def _restart_warning_for(profile):
    rt = profile.get("runtime", {}) or {}
    try:
        m = int(rt.get("restart_warning_minutes", 5) or 5)
    except Exception:
        m = 5
    return max(0, min(m, 30))


def _restart_due(profile, state):
    interval = _restart_interval_for(profile)
    if interval <= 0:
        return False
    last_iso = (state.get(profile["id"]) or {}).get("last_restart")
    if not last_iso:
        # No baseline yet — set it on first sight rather than firing
        # immediately. The main loop calls _mark_restart_baseline below.
        return False
    try:
        last_dt = datetime.datetime.fromisoformat(last_iso)
    except Exception:
        return False
    elapsed_h = (datetime.datetime.now() - last_dt).total_seconds() / 3600.0
    return elapsed_h >= interval


def _mark_restart_baseline(profile_id):
    """If a profile has restart scheduling but no last_restart recorded,
    stamp now() so the clock starts from setup time."""
    with _state_lock:
        data = _load_state()
        entry = data.get(profile_id) or {}
        if "last_restart" not in entry:
            entry["last_restart"] = datetime.datetime.now().isoformat(timespec="seconds")
            data[profile_id] = entry
            _save_state(data)


def _mark_restart_run(profile_id):
    with _state_lock:
        data = _load_state()
        entry = data.get(profile_id) or {}
        entry["last_restart"] = datetime.datetime.now().isoformat(timespec="seconds")
        data[profile_id] = entry
        _save_state(data)


def _warn_players(pid, warning, what="Server restarting"):
    """Count down in the game's chat. Takes `warning` minutes."""
    if warning > 0:
        core_v10.send_v10_console_input(pid,
            f"say {what} in {warning} minute{'s' if warning != 1 else ''}!")
        if warning >= 4:
            time.sleep((warning // 2) * 60)
            core_v10.send_v10_console_input(pid,
                f"say {what} in {warning - warning // 2} minute"
                f"{'s' if (warning - warning // 2) != 1 else ''}!")
            time.sleep((warning - warning // 2) * 60)
        else:
            time.sleep(warning * 60)
    core_v10.send_v10_console_input(pid, f"say {what} NOW.")


def _run_scheduled_restart(profile):
    """Execute a graceful restart with in-game warning."""
    import time as _t
    pid = profile["id"]
    if not core_v10.is_v10_server_running(pid):
        return (False, "Server not running")
    if core_v10.get_v10_server_status(pid).get("detached"):
        return (False, "Server was started before the manager restarted; its console cannot be reached")

    warning = _restart_warning_for(profile)
    name    = profile.get("name", pid)
    print(f"[scheduler-v10] {name}: graceful restart in {warning}m")

    try:
        _warn_players(pid, warning)
        _t.sleep(3)
        core_v10.send_v10_console_input(pid, "save-all")
        _t.sleep(2)
        # Stop
        core_v10.stop_v10_server(pid, timeout=60.0)
        _t.sleep(2)

        # The server is down and the world has just been saved — the only
        # moment a 24/7 server is ever backup-eligible.
        #
        # Backups are "only when stopped", and a server that never stops
        # never presents that window, so an overdue backup could wait
        # forever. The restart's downtime is already budgeted for and the
        # players are already warned, so spending it on a due backup costs
        # no extra outage event, only a longer one.
        backed_up = False
        try:
            if _is_due(profile, _load_state()):
                print(f"[scheduler-v10] {name}: backup is due — taking it "
                      f"during the restart window")
                ok, info = _run_backup_for(profile)
                _mark_run(pid, ok)
                backed_up = ok
                if ok:
                    retention = _retention_for(profile)
                    try:
                        pruned = _prune_old_backups(profile, retention)
                        if pruned:
                            print(f"[scheduler-v10] Pruned {pruned} old backup(s) "
                                  f"for {name} (retention={retention})")
                    except Exception as e:
                        print(f"[scheduler-v10] Prune failed for {pid}: {e}")
                else:
                    print(f"[scheduler-v10] {name}: restart-window backup "
                          f"failed: {info}")
        except Exception as e:
            # A backup problem must never prevent the server coming back up.
            print(f"[scheduler-v10] {name}: restart-window backup error: {e}")

        # Start back up
        r = core_v10.start_v10_server(pid)
        if r.get("success"):
            return (True, "Restarted (with backup)" if backed_up else "Restarted")
        return (False, r.get("reason", "Restart start failed"))
    except Exception as e:
        return (False, str(e))


def set_restart_schedule(profile_id, interval_hours, warning_minutes):
    """Persist restart-schedule fields onto profile.json.runtime."""
    p = core_v10.load_profile(profile_id)
    if p is None:
        return {"error": "Profile not found"}
    try:
        interval = float(interval_hours)
    except Exception:
        return {"error": "interval_hours must be a number"}
    if interval < 0:
        return {"error": "interval_hours must be >= 0"}
    try:
        warning = int(warning_minutes)
    except Exception:
        return {"error": "warning_minutes must be an integer"}
    warning = max(0, min(warning, 30))

    rt = p.get("runtime") or {}
    rt["restart_interval_hours"]  = interval
    rt["restart_warning_minutes"] = warning
    p["runtime"] = rt
    try:
        core_v10.save_profile(p)
    except Exception as e:
        return {"error": f"Save failed: {e}"}
    # If they just enabled scheduling, stamp baseline so we don't immediately fire
    if interval > 0:
        _mark_restart_baseline(profile_id)
    return get_restart_status(profile_id)


def get_restart_status(profile_id):
    p = core_v10.load_profile(profile_id)
    if p is None:
        return {"profile_id": profile_id, "error": "Profile not found"}
    state = _load_state()
    entry = state.get(profile_id) or {}
    interval = _restart_interval_for(p)
    last_iso = entry.get("last_restart")
    next_in = None
    if interval > 0 and last_iso:
        try:
            last_dt = datetime.datetime.fromisoformat(last_iso)
            elapsed = (datetime.datetime.now() - last_dt).total_seconds() / 3600.0
            next_in = round(max(0.0, interval - elapsed), 2)
        except Exception:
            next_in = 0.0
    elif interval > 0:
        next_in = round(interval, 2)
    return {
        "profile_id":       profile_id,
        "profile_name":     p.get("name"),
        "interval_hours":   interval,
        "warning_minutes":  _restart_warning_for(p),
        "last_restart":     last_iso,
        "next_due_in_h":    next_in,
    }


def get_restart_status_all():
    out = []
    try:
        ids = core_v10.list_profile_ids() or []
    except Exception:
        ids = []
    for pid in ids:
        try:
            out.append(get_restart_status(pid))
        except Exception:
            pass
    return out


# ── NIGHTLY BACKUP, AND BACKUP OR UPDATE ON REQUEST ──────────────────────────
#
# For a server that runs day and night: stop it, back it up, install newer
# versions if asked (java_updates.py for Java), and start it again. Stored on profile["runtime"]:
#   nightly_time      # "HH:MM" on this computer's clock, "" is off
#   nightly_update    # also install newer versions
# The countdown in the game is restart_warning_minutes.

_NIGHTLY_LATE = datetime.timedelta(hours=2)     # was the manager off for longer? Then wait for the next night
_maintaining: dict = {}         # profile id -> what is being done
_maintain_lock = threading.Lock()


def _nightly_time_for(profile):
    t = str((profile.get("runtime") or {}).get("nightly_time") or "")
    return t if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t) else ""


def _nightly_update_for(profile):
    return (profile.get("runtime") or {}).get("nightly_update") is True


def _nightly_due(profile, state, now=None):
    t = _nightly_time_for(profile)
    if not t:
        return False
    now = now or datetime.datetime.now()
    planned = datetime.datetime.combine(now.date(), datetime.time.fromisoformat(t))
    if planned > now:
        planned -= datetime.timedelta(days=1)
    try:
        last = datetime.datetime.fromisoformat((state.get(profile["id"]) or {}).get("last_nightly") or "")
    except ValueError:
        last = datetime.datetime.min
    return last < planned and now - planned < _NIGHTLY_LATE


def set_nightly(profile_id, at, update=False):
    """Pick the time of the nightly backup. Starts with the next one, never at once."""
    p = core_v10.load_profile(profile_id)
    if p is None:
        return {"error": "Profile not found"}
    p["runtime"] = {**(p.get("runtime") or {}), "nightly_time": at, "nightly_update": update is True}
    if at and not _nightly_time_for(p):
        return {"error": "The time must look like 01:30"}
    try:
        core_v10.save_profile(p)
    except Exception as e:
        return {"error": f"Save failed: {e}"}
    _note(profile_id, last_nightly=_now())
    return get_status(profile_id)


def _now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def _note(profile_id, **values):
    with _state_lock:
        data = _load_state()
        data[profile_id] = {**(data.get(profile_id) or {}), **values}
        _save_state(data)


def maintaining(profile_id):
    """What is being done to this server right now, or None."""
    return _maintaining.get(profile_id)


def last_maintenance(profile_id):
    """{ok, said, at} of the last nightly or requested backup or update, or None."""
    return (_load_state().get(profile_id) or {}).get("last_job")


def note_job(profile_id, ok, said):
    _note(profile_id, last_job={"ok": ok, "said": said, "at": _now()})


def claim_maintenance(profile_id, doing):
    """Keep others from starting or stopping this server for now. False if somebody already does."""
    with _maintain_lock:
        if profile_id in _maintaining:
            return False
        _maintaining[profile_id] = doing
        return True


def release_maintenance(profile_id):
    with _maintain_lock:
        _maintaining.pop(profile_id, None)


def _played_since_backup(profile_id):
    """False if no file changed since the newest backup. Copies of an idle server would push out the older ones."""
    backups = core_v10.list_v10_backups(profile_id)
    if not backups:
        return True
    made = os.path.getmtime(backups[0]["path"])
    return any(os.lstat(os.path.join(root, f)).st_mtime > made
               for root, _, files in os.walk(core_v10._server_dir_for(profile_id)) for f in files)


def maintain(profile_id, update=False, warning=0):
    """The nightly round: back up a server, running or not, and update it if asked. Returns (ok, message)."""
    if not claim_maintenance(profile_id, "updating" if update else "backing up"):
        return False, "It is already being backed up or updated"
    return _maintain(profile_id, update, warning, nightly=True)


def maintain_async(profile_id, update=False, warning=0):
    if not claim_maintenance(profile_id, "updating" if update else "backing up"):
        return False
    threading.Thread(target=_maintain, args=(profile_id, update, warning), daemon=True).start()
    return True


def _maintain(profile_id, update, warning, nightly=False):
    ok, said = False, ""
    try:
        # Noted first: if the manager is cut off halfway, it must not stop the server again a minute later.
        _note(profile_id, last_nightly=_now())
        was_running = core_v10.is_v10_server_running(profile_id)
        if was_running:
            _warn_players(profile_id, warning)
            core_v10.stop_v10_server(profile_id, timeout=60.0)
        try:
            ok, said = _back_up_and_update(profile_id, update, nightly, was_running)
        except Exception as e:
            said = str(e)
        if was_running and not core_v10.is_v10_server_running(profile_id):      # whatever happened above, people can play again
            r = core_v10.start_v10_server(profile_id)
            if not r.get("success"):
                ok, said = False, f"{said}. It did not start again: {r.get('reason')}"
    except Exception as e:
        ok, said = False, str(e)
    finally:
        _mark_run(profile_id, ok)
        note_job(profile_id, ok, said)
        release_maintenance(profile_id)
    return ok, said


def _update_java(profile, was_running, back_up):
    """(what was updated or "", what the person should know)"""
    import java_updates
    failed = (_load_state().get(profile["id"]) or {}).get("failed_updates") or []
    todo, waits = java_updates.plan(profile, failed)
    if not todo:
        return "", waits
    try:
        return java_updates.update(profile, todo, back_up, was_running), waits
    except java_updates.RolledBack:
        _note(profile["id"], failed_updates=[*failed, java_updates._mark(todo)][-20:])
        raise


def _back_up_and_update(profile_id, update, nightly, was_running):
    import core
    import server_types
    profile, problem, waits, made = core_v10.load_profile(profile_id), "", "", []

    def back_up():
        made.append(_run_backup_for(profile))
        return made[-1]

    if update and profile["type"] != "bedrock":
        try:
            did, waits = _update_java(profile, was_running, back_up)
            if did:
                _prune_old_backups(profile, _retention_for(profile))
                return True, f"Backed up and updated {did}" + (f". {waits}" if waits else "")
        except Exception as e:
            problem = str(e)
    elif update:
        try:
            latest, current = server_types.latest_bedrock(), profile["runtime"].get("mc_version") or "0"
            if server_types._key(latest) > server_types._key(current):
                server_types.bedrock_async(profile_id, core_v10._server_dir_for(profile_id), latest)    # backs up first
                while (p := core.get_setup_progress())["running"]:
                    time.sleep(1)
                if not p["error"]:
                    _prune_old_backups(profile, _retention_for(profile))
                    return True, f"Backed up and updated to {latest}"
                problem = p["error"]
        except Exception as e:
            problem = str(e)
    if not made and nightly and not _played_since_backup(profile_id):
        ok, said = True, "Nothing changed since the last backup"
    else:
        ok, said = made[0] if made else back_up()
        if ok:
            _prune_old_backups(profile, _retention_for(profile))
            said = "Backed up"
    if waits:
        said = f"{said}. {waits}"
    return ok and not problem, f"{said}. The update failed: {problem}" if problem else said
