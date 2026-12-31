"""
Kellex's Server Manager — Browser GUI v9
Tab-based web dashboard. Tailscale optimized.
"""
import ipaddress, re, socket
import threading, webbrowser, time, json, os, signal, sys
try:
    from flask import Flask, render_template_string, request, jsonify, redirect
except ImportError:
    import subprocess
    subprocess.check_call([sys.executable,"-m","pip","install","flask","--quiet"])
    from flask import Flask, render_template_string, request, jsonify
import auth
import core
import api_v1
import connection
import import_server
import rotation
import server_types
import usage
try:
    import mods_modrinth
    _MODRINTH_AVAILABLE = True
except Exception as _mr_err:
    print(f"[mods] mods_modrinth not loaded: {_mr_err}")
    _MODRINTH_AVAILABLE = False
app = Flask(__name__)
app.register_blueprint(auth.bp)
app.register_blueprint(api_v1.bp)


# ── WHO MAY ASK ──────────────────────────────────────────────────────────────
# Any website open in a browser on this network can send requests here. These
# checks turn away pages that are not ours. They are not a password: another
# device at home, using this page itself, still gets in unless sign-in is on.

_HOST_RE = re.compile(r"(\[[0-9a-f:.]+\]|[^\[\]:@/?#\\\s]+)(?::\d{1,5})?", re.I)


def _host_is_ours(host):
    """True if `host` (a Host header) is an address or name of this manager.

    A hostile website can point its own name at this PC (DNS rebinding), and
    the browser then treats it as the same site. It cannot do that with a bare
    IP address, so any IP address passes; a name must be one we know.
    """
    m = _HOST_RE.fullmatch(host or "")
    if not m:
        return False
    name = m.group(1).strip("[]").lower()
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    name = name.rstrip(".")
    pc = socket.gethostname().lower()
    if name in ("localhost", pc, pc + ".local"):
        return True
    extra = core_v10.load_app_settings().get("allowed_hosts") or []
    if isinstance(extra, str):
        extra = [extra]
    return isinstance(extra, list) and name in {str(h).strip().lower().rstrip(".") for h in extra}


@app.before_request
def _refuse_other_sites():
    host = request.headers.get("Host", "")
    # With sign-in on, a name pointed here by a hostile website gets nowhere: the
    # sign-in cookie belongs to the real name. So any name may be used, such as
    # the one of an HTTPS proxy (docs/HTTPS.md).
    if not (auth.enabled() or auth.REQUIRED) and not _host_is_ours(host):
        why = ("Kellex does not know the name in this address. Use this PC's IP address "
               "or name instead, or add the name to allowed_hosts (see README.txt).")
        print(f"[access] refused unknown Host {host!r}")
    else:
        # Browsers leave the port out of both headers or neither, so compare as text.
        # A proxy may pass the name on in X-Forwarded-Host, which no web page can send.
        here = {h.lower() for h in (host, request.headers.get("X-Forwarded-Host")) if h}
        origin = request.headers.get("Origin")
        scheme, _, origin_host = (origin or "").partition("://")
        foreign = origin is not None and not (
            scheme.lower() in ("http", "https") and origin_host.lower() in here)
        if not foreign and request.path.startswith("/api/"):
            foreign = request.headers.get("Sec-Fetch-Site", "").lower() == "cross-site"
        if not foreign:
            return None
        why = "Refused: this request came from another website."
        print(f"[access] refused {request.method} {request.path} from {origin or 'another website'!r}")
    if request.path.startswith("/api/"):
        return jsonify({"success": False, "reason": why}), 403
    return why, 403, {"Content-Type": "text/plain; charset=utf-8"}


app.before_request(auth.gate)       # after the check above, which it relies on for a sane Host


LOGO_SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 96" width="32" height="32" shape-rendering="crispEdges"><rect x="6" y="6" width="6" height="6" fill="#1e140c"/><rect x="12" y="6" width="6" height="6" fill="#1e140c"/><rect x="18" y="6" width="6" height="6" fill="#1e140c"/><rect x="24" y="6" width="6" height="6" fill="#1e140c"/><rect x="30" y="6" width="6" height="6" fill="#1e140c"/><rect x="54" y="6" width="6" height="6" fill="#1e140c"/><rect x="60" y="6" width="6" height="6" fill="#1e140c"/><rect x="66" y="6" width="6" height="6" fill="#1e140c"/><rect x="72" y="6" width="6" height="6" fill="#1e140c"/><rect x="78" y="6" width="6" height="6" fill="#1e140c"/><rect x="6" y="12" width="6" height="6" fill="#1e140c"/><rect x="12" y="12" width="6" height="6" fill="#7cb342"/><rect x="18" y="12" width="6" height="6" fill="#7cb342"/><rect x="24" y="12" width="6" height="6" fill="#7cb342"/><rect x="30" y="12" width="6" height="6" fill="#1e140c"/><rect x="48" y="12" width="6" height="6" fill="#1e140c"/><rect x="54" y="12" width="6" height="6" fill="#1e140c"/><rect x="60" y="12" width="6" height="6" fill="#7cb342"/><rect x="66" y="12" width="6" height="6" fill="#7cb342"/><rect x="72" y="12" width="6" height="6" fill="#7cb342"/><rect x="78" y="12" width="6" height="6" fill="#1e140c"/><rect x="6" y="18" width="6" height="6" fill="#1e140c"/><rect x="12" y="18" width="6" height="6" fill="#7cb342"/><rect x="18" y="18" width="6" height="6" fill="#7cb342"/><rect x="24" y="18" width="6" height="6" fill="#7cb342"/><rect x="30" y="18" width="6" height="6" fill="#1e140c"/><rect x="42" y="18" width="6" height="6" fill="#1e140c"/><rect x="48" y="18" width="6" height="6" fill="#1e140c"/><rect x="54" y="18" width="6" height="6" fill="#7cb342"/><rect x="60" y="18" width="6" height="6" fill="#7cb342"/><rect x="66" y="18" width="6" height="6" fill="#7cb342"/><rect x="72" y="18" width="6" height="6" fill="#1e140c"/><rect x="78" y="18" width="6" height="6" fill="#1e140c"/><rect x="6" y="24" width="6" height="6" fill="#1e140c"/><rect x="12" y="24" width="6" height="6" fill="#689f38"/><rect x="18" y="24" width="6" height="6" fill="#689f38"/><rect x="24" y="24" width="6" height="6" fill="#689f38"/><rect x="30" y="24" width="6" height="6" fill="#1e140c"/><rect x="36" y="24" width="6" height="6" fill="#1e140c"/><rect x="42" y="24" width="6" height="6" fill="#1e140c"/><rect x="48" y="24" width="6" height="6" fill="#689f38"/><rect x="54" y="24" width="6" height="6" fill="#689f38"/><rect x="60" y="24" width="6" height="6" fill="#689f38"/><rect x="66" y="24" width="6" height="6" fill="#1e140c"/><rect x="72" y="24" width="6" height="6" fill="#1e140c"/><rect x="6" y="30" width="6" height="6" fill="#1e140c"/><rect x="12" y="30" width="6" height="6" fill="#8b6239"/><rect x="18" y="30" width="6" height="6" fill="#8b6239"/><rect x="24" y="30" width="6" height="6" fill="#8b6239"/><rect x="30" y="30" width="6" height="6" fill="#1e140c"/><rect x="36" y="30" width="6" height="6" fill="#1e140c"/><rect x="42" y="30" width="6" height="6" fill="#8b6239"/><rect x="48" y="30" width="6" height="6" fill="#8b6239"/><rect x="54" y="30" width="6" height="6" fill="#8b6239"/><rect x="60" y="30" width="6" height="6" fill="#1e140c"/><rect x="66" y="30" width="6" height="6" fill="#1e140c"/><rect x="6" y="36" width="6" height="6" fill="#1e140c"/><rect x="12" y="36" width="6" height="6" fill="#8b6239"/><rect x="18" y="36" width="6" height="6" fill="#9c7248"/><rect x="24" y="36" width="6" height="6" fill="#8b6239"/><rect x="30" y="36" width="6" height="6" fill="#1e140c"/><rect x="36" y="36" width="6" height="6" fill="#8b6239"/><rect x="42" y="36" width="6" height="6" fill="#8b6239"/><rect x="48" y="36" width="6" height="6" fill="#8b6239"/><rect x="54" y="36" width="6" height="6" fill="#1e140c"/><rect x="60" y="36" width="6" height="6" fill="#1e140c"/><rect x="6" y="42" width="6" height="6" fill="#1e140c"/><rect x="12" y="42" width="6" height="6" fill="#8b6239"/><rect x="18" y="42" width="6" height="6" fill="#8b6239"/><rect x="24" y="42" width="6" height="6" fill="#6b4a2a"/><rect x="30" y="42" width="6" height="6" fill="#8b6239"/><rect x="36" y="42" width="6" height="6" fill="#8b6239"/><rect x="42" y="42" width="6" height="6" fill="#8b6239"/><rect x="48" y="42" width="6" height="6" fill="#1e140c"/><rect x="54" y="42" width="6" height="6" fill="#1e140c"/><rect x="6" y="48" width="6" height="6" fill="#1e140c"/><rect x="12" y="48" width="6" height="6" fill="#8b6239"/><rect x="18" y="48" width="6" height="6" fill="#8b6239"/><rect x="24" y="48" width="6" height="6" fill="#8b6239"/><rect x="30" y="48" width="6" height="6" fill="#9c7248"/><rect x="36" y="48" width="6" height="6" fill="#8b6239"/><rect x="42" y="48" width="6" height="6" fill="#8b6239"/><rect x="48" y="48" width="6" height="6" fill="#1e140c"/><rect x="54" y="48" width="6" height="6" fill="#1e140c"/><rect x="6" y="54" width="6" height="6" fill="#1e140c"/><rect x="12" y="54" width="6" height="6" fill="#6b4a2a"/><rect x="18" y="54" width="6" height="6" fill="#8b6239"/><rect x="24" y="54" width="6" height="6" fill="#8b6239"/><rect x="30" y="54" width="6" height="6" fill="#1e140c"/><rect x="36" y="54" width="6" height="6" fill="#8b6239"/><rect x="42" y="54" width="6" height="6" fill="#9c7248"/><rect x="48" y="54" width="6" height="6" fill="#8b6239"/><rect x="54" y="54" width="6" height="6" fill="#1e140c"/><rect x="60" y="54" width="6" height="6" fill="#1e140c"/><rect x="6" y="60" width="6" height="6" fill="#1e140c"/><rect x="12" y="60" width="6" height="6" fill="#9c7248"/><rect x="18" y="60" width="6" height="6" fill="#8b6239"/><rect x="24" y="60" width="6" height="6" fill="#8b6239"/><rect x="30" y="60" width="6" height="6" fill="#1e140c"/><rect x="36" y="60" width="6" height="6" fill="#1e140c"/><rect x="42" y="60" width="6" height="6" fill="#8b6239"/><rect x="48" y="60" width="6" height="6" fill="#8b6239"/><rect x="54" y="60" width="6" height="6" fill="#6b4a2a"/><rect x="60" y="60" width="6" height="6" fill="#1e140c"/><rect x="66" y="60" width="6" height="6" fill="#1e140c"/><rect x="6" y="66" width="6" height="6" fill="#1e140c"/><rect x="12" y="66" width="6" height="6" fill="#8b6239"/><rect x="18" y="66" width="6" height="6" fill="#6b4a2a"/><rect x="24" y="66" width="6" height="6" fill="#8b6239"/><rect x="30" y="66" width="6" height="6" fill="#1e140c"/><rect x="36" y="66" width="6" height="6" fill="#1e140c"/><rect x="42" y="66" width="6" height="6" fill="#1e140c"/><rect x="48" y="66" width="6" height="6" fill="#9c7248"/><rect x="54" y="66" width="6" height="6" fill="#8b6239"/><rect x="60" y="66" width="6" height="6" fill="#8b6239"/><rect x="66" y="66" width="6" height="6" fill="#1e140c"/><rect x="72" y="66" width="6" height="6" fill="#1e140c"/><rect x="6" y="72" width="6" height="6" fill="#1e140c"/><rect x="12" y="72" width="6" height="6" fill="#8b6239"/><rect x="18" y="72" width="6" height="6" fill="#8b6239"/><rect x="24" y="72" width="6" height="6" fill="#9c7248"/><rect x="30" y="72" width="6" height="6" fill="#1e140c"/><rect x="42" y="72" width="6" height="6" fill="#1e140c"/><rect x="48" y="72" width="6" height="6" fill="#1e140c"/><rect x="54" y="72" width="6" height="6" fill="#8b6239"/><rect x="60" y="72" width="6" height="6" fill="#6b4a2a"/><rect x="66" y="72" width="6" height="6" fill="#8b6239"/><rect x="72" y="72" width="6" height="6" fill="#1e140c"/><rect x="78" y="72" width="6" height="6" fill="#1e140c"/><rect x="6" y="78" width="6" height="6" fill="#1e140c"/><rect x="12" y="78" width="6" height="6" fill="#8b6239"/><rect x="18" y="78" width="6" height="6" fill="#8b6239"/><rect x="24" y="78" width="6" height="6" fill="#6b4a2a"/><rect x="30" y="78" width="6" height="6" fill="#1e140c"/><rect x="48" y="78" width="6" height="6" fill="#1e140c"/><rect x="54" y="78" width="6" height="6" fill="#1e140c"/><rect x="60" y="78" width="6" height="6" fill="#8b6239"/><rect x="66" y="78" width="6" height="6" fill="#8b6239"/><rect x="72" y="78" width="6" height="6" fill="#8b6239"/><rect x="78" y="78" width="6" height="6" fill="#1e140c"/><rect x="6" y="84" width="6" height="6" fill="#1e140c"/><rect x="12" y="84" width="6" height="6" fill="#1e140c"/><rect x="18" y="84" width="6" height="6" fill="#1e140c"/><rect x="24" y="84" width="6" height="6" fill="#1e140c"/><rect x="30" y="84" width="6" height="6" fill="#1e140c"/><rect x="54" y="84" width="6" height="6" fill="#1e140c"/><rect x="60" y="84" width="6" height="6" fill="#1e140c"/><rect x="66" y="84" width="6" height="6" fill="#1e140c"/><rect x="72" y="84" width="6" height="6" fill="#1e140c"/><rect x="78" y="84" width="6" height="6" fill="#1e140c"/></svg>'

import os as _os
_here     = _os.path.dirname(_os.path.abspath(__file__))
_html_path = _os.path.join(_here, "_app.html")
with open(_html_path, encoding="utf-8") as _f:
    HTML = _f.read()


@app.route("/")
def index():
    # alpha24: legacy /setup wizard removed. Fresh installs land on the
    # main app; the frontend detects "no workspace OR no profiles" on load
    # and auto-opens the v10 wizard (see _app.html v10WizardStart hook).
    me = auth.who()
    if me and me["role"] != "admin":
        return auth.view_page()
    return render_template_string(
        HTML, site_name=core_v10.get_site_name(),
        desktop="" if sys.platform in ("win32", "darwin") or os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
        else "no-desktop")

@app.route("/api/status")
def api_status():
    """Status of the active managed profile, shaped to match the legacy
    response that the existing UI dashboards expect.

    v10 rewrite: this endpoint used to ask core.py about a legacy active
    profile. Now it reads from core_v10's active managed profile. If no
    managed profile is active (e.g. first launch), returns a sensible
    empty status so the UI doesn't crash.
    """
    import os as _os
    p = core_v10.get_active_profile()
    if p is None:
        return jsonify({
            "running":       False, "pid": None, "type": "java-fabric",
            "profile":       "(no profile)", "disk": None, "server_gb": None,
            "backup_count":  0, "server_port": None, "server_port_v6": None,
            "level_name":    None, "uptime_s": None, "last_log_s": None,
            "generated_at":  core.now_str() if hasattr(core, "now_str") else "",
            "mc_version":    None, "fabric": None, "loader": None,
            "mod_count":     None, "disabled_mods": None,
        })

    pid_str = p["id"]
    server_dir = _os.path.join(core_v10.profile_folder(pid_str), p.get("server_relative", "server"))
    mods_dir   = _os.path.join(server_dir, server_types.mods_folder(p))
    ptype      = p.get("type", "java-fabric")
    rt         = p.get("runtime", {}) or {}

    # Running state from v10 process registry
    s = core_v10.get_v10_server_status(pid_str)
    running = (s["state"] == "running")

    # Read ports + level-name from server.properties for accuracy
    server_port_v4 = server_port_v6 = level_name = None
    try:
        props_r = core_v10.get_v10_server_properties(pid_str)
        props = props_r.get("props", {}) if props_r.get("success") else {}
        server_port_v4 = props.get("server-port")
        server_port_v6 = props.get("server-portv6")
        level_name     = props.get("level-name")
    except Exception:
        pass

    # Uptime — derive from v10 process if available
    uptime_s = None
    try:
        if running:
            with core_v10._v10_proc_lock:
                proc = core_v10._v10_processes.get(pid_str)
            if proc is not None:
                # Use the first console line's timestamp as an approximation.
                # We don't track start time explicitly in v10 yet — use the
                # buffer's age as a proxy. If no buffer, leave uptime None.
                buf = core_v10._v10_console_buffers.get(pid_str, [])
                if buf and pid_str in core_v10._v10_proc_start_times if hasattr(core_v10, '_v10_proc_start_times') else False:
                    pass  # placeholder for future enhancement
    except Exception:
        pass

    # Mod count for Java profiles
    mod_count = None
    disabled_mods = None
    if ptype != "bedrock":
        try:
            if _os.path.isdir(mods_dir):
                entries = _os.listdir(mods_dir)
                mod_count     = len([f for f in entries if f.endswith(".jar")])
                disabled_mods = len([f for f in entries if f.endswith(".jar.disabled")])
            else:
                mod_count = 0
                disabled_mods = 0
        except Exception:
            mod_count = 0
            disabled_mods = 0

    base = {
        "running":       running,
        "pid":           s.get("pid"),
        "type":          ptype,
        "profile":       p.get("name") or "Unknown",
        "disk":          None,    # disk free is global — leave for now
        "server_gb":     round(core_v10.get_folder_size_bytes(server_dir) / (1024**3), 2),
        "backup_count":  core_v10.get_backup_count(pid_str),
        "server_port":   server_port_v4,
        "server_port_v6": server_port_v6,
        "level_name":    level_name,
        "uptime_s":      uptime_s,
        "last_log_s":    None,
        "generated_at":  core.now_str() if hasattr(core, "now_str") else "",
    }

    if ptype == "bedrock":
        # Bedrock version: try to parse from the server folder name (Mojang
        # ships their binary as bedrock-server-<version>).
        import re as _re
        bedrock_ver = None
        try:
            folder_name = _os.path.basename(server_dir)
            m = _re.search(r"(\d+\.\d+\.\d+(?:\.\d+)?)", folder_name)
            if m: bedrock_ver = m.group(1)
        except Exception: pass
        base.update({
            "mc_version":    bedrock_ver or rt.get("mc_version"),
            "fabric":        None,
            "mod_count":     None,
            "disabled_mods": None,
        })
    else:
        base.update({
            "mc_version":    rt.get("mc_version"),
            "fabric":        rt.get("fabric_loader_version") or None,
            "loader":        server_types.LOADERS[server_types.loader_of(p)],
            "mod_count":     mod_count,
            "disabled_mods": disabled_mods,
        })

    return jsonify(base)

@app.route("/api/mods/changes")
def api_mod_changes():
    # Mod-change detection is not yet implemented for v10; return "no changes"
    # so the dashboard banner stays hidden. This is acceptable for the
    # vertical slice — the legacy implementation tracked changes via a
    # watcher we haven't ported.
    return jsonify({"has_changes": False, "details": None})

def _v10_active_id_or_error():
    """Return (profile_id, error_response). On success, error_response is None."""
    p = core_v10.get_active_profile()
    if p is None:
        return None, jsonify({"success": False, "reason": "No active managed profile"})
    return p["id"], None

@app.route("/api/server/start", methods=["POST"])
def api_start():
    pid, err = _v10_active_id_or_error()
    if err: return err
    return jsonify(core_v10.start_v10_server(pid))

@app.route("/api/server/stop", methods=["POST"])
def api_stop():
    pid, err = _v10_active_id_or_error()
    if err: return err
    return jsonify(core_v10.stop_v10_server(pid))

@app.route("/api/server/kill", methods=["POST"])
def api_kill():
    # v10 doesn't have a separate kill — stop_v10_server escalates to
    # terminate/kill internally if graceful stop times out. Pass a short
    # timeout so the kill happens promptly.
    pid, err = _v10_active_id_or_error()
    if err: return err
    return jsonify(core_v10.stop_v10_server(pid, timeout=2.0, force=True))

@app.route("/api/server/command", methods=["POST"])
def api_command():
    pid, err = _v10_active_id_or_error()
    if err: return err
    cmd = (request.json or {}).get("cmd", "")
    return jsonify(core_v10.send_v10_console_input(pid, cmd))

@app.route("/api/console/history")
def api_console():
    """Return console lines for the active managed profile.

    Frontend contract (from _app.html appendConsoleLine + pollConsole):
      response: {lines: [{idx, line}, ...], next: <int>}
      `idx` is a monotonically-increasing index used by the UI for dedup.
      `next` is the cursor the UI sends as `?since=` on the next poll.

    v10's tail buffer caps at 500 lines. We track a per-profile monotonic
    counter so the UI can advance its cursor and dedup correctly.
    """
    try:
        since = int(request.args.get("since", 0))
    except (ValueError, TypeError):
        since = 0
    p = core_v10.get_active_profile()
    if p is None:
        return jsonify({"lines": [], "next": since})
    pid = p["id"]
    entries = core_v10.get_v10_console_entries(pid, max_lines=500)

    # Track a per-profile cursor. The tail is rolling so the "real" index
    # of buf[0] grows over time. core_v10 increments a counter every time
    # a line is appended; we expose it as base_index.
    base = core_v10.get_v10_console_total_count(pid) - len(entries)
    out = []
    for offset, e in enumerate(entries):
        idx = base + offset
        if idx < since:
            continue
        out.append({"idx": idx, "line": e["line"], "time": e["time"]})
    next_cursor = base + len(entries)
    return jsonify({"lines": out, "next": next_cursor})


@app.route("/api/console/issues")
def api_console_issues():
    """Return real-time detected error patterns for the active profile.

    The console-line scanner (_v10_check_line_for_issues) runs inside
    _v10_console_append, so every line produces by the running server is
    matched against ERROR_PATTERNS. Hits accumulate in
    core_v10._v10_console_issues with deduplication by title and a 60s
    cooldown between same-title increments.

    Response shape:
      {issues: [{title, severity, fix, count, first_time, last_time,
                 context, age_seconds}, ...],
       total_issues, critical_count, error_count, warning_count}

    Sorted by severity (critical first), then by last_time desc.
    The UI polls this every few seconds while a server is running.
    """
    p = core_v10.get_active_profile()
    if p is None:
        return jsonify({"issues": [], "total_issues": 0,
                        "critical_count": 0, "error_count": 0, "warning_count": 0})
    pid = p["id"]
    import time as _time
    now_ts = int(_time.time())

    with core_v10._v10_proc_lock:
        raw = dict(core_v10._v10_console_issues.get(pid, {}))

    items = []
    sev_order = {"critical": 0, "error": 1, "warning": 2}
    for title, entry in raw.items():
        items.append({
            "title":        entry.get("title", title),
            "severity":     entry.get("severity", "error"),
            "fix":          entry.get("fix", ""),
            "count":        entry.get("count", 1),
            "first_time":   entry.get("first_time", ""),
            "last_time":    entry.get("last_time", ""),
            "context":      entry.get("context", ""),
            "age_seconds":  max(0, now_ts - entry.get("last_seen_at", now_ts)),
        })
    items.sort(key=lambda x: (sev_order.get(x["severity"], 9),
                              -(now_ts - len(x["last_time"]))))

    critical = sum(1 for x in items if x["severity"] == "critical")
    error    = sum(1 for x in items if x["severity"] == "error")
    warning  = sum(1 for x in items if x["severity"] == "warning")
    return jsonify({
        "issues":         items,
        "total_issues":   len(items),
        "critical_count": critical,
        "error_count":    error,
        "warning_count":  warning,
    })


@app.route("/api/console/issues/clear", methods=["POST"])
def api_console_issues_clear():
    """User-initiated dismissal of the current issues list.

    The UI calls this when the user clicks 'Dismiss' on the issues panel.
    Doesn't stop scanning — any new pattern hit will re-populate. Just
    clears the current accumulated state."""
    p = core_v10.get_active_profile()
    if p is None:
        return jsonify({"success": False, "reason": "No active profile"})
    pid = p["id"]
    with core_v10._v10_proc_lock:
        core_v10._v10_console_issues[pid] = {}
    return jsonify({"success": True})


@app.route("/api/mods/scan")
def api_scan():
    """Scan the active managed profile's mods folder against Modrinth.

    Returns the v9-shaped result with buckets compatible / has_update /
    wrong_version / not_on_modrinth, side labels, and update download
    URLs. The frontend's renderScan() is built around this shape.

    If mods_modrinth couldn't be imported (e.g. broken deploy), falls
    back to the alpha20 stub that just lists jars without compat info.
    """
    import os as _os, datetime as _dt
    p = core_v10.get_active_profile()
    if p is None:
        return jsonify({
            "compatible":      [], "has_update": [], "wrong_version": [],
            "not_on_modrinth": [],
            "mc_version": None, "fabric_version": None,
            "generated_at": "",
            "error": "No active profile",
        })

    if _MODRINTH_AVAILABLE:
        # Real scan with Modrinth lookups
        result = mods_modrinth.scan_mods(p)
        return jsonify(result)

    # Fallback: alpha20 stub that just lists jars (no compat info)
    mods_dir = _os.path.join(core_v10.profile_folder(p["id"]), p.get("server_relative", "server"), server_types.mods_folder(p))
    rt = p.get("runtime", {}) or {}
    base = {
        "compatible":      [], "has_update": [], "wrong_version": [],
        "not_on_modrinth": [],
        "mc_version":      rt.get("mc_version") or "?",
        "fabric_version":  rt.get("fabric_loader_version") or "?",
        "profile_id":      p["id"],
        "generated_at":    _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    if not _os.path.isdir(mods_dir):
        return jsonify(base)
    try:
        for entry in sorted(_os.listdir(mods_dir)):
            full = _os.path.join(mods_dir, entry)
            if not _os.path.isfile(full):
                continue
            if not (entry.endswith(".jar") or entry.endswith(".jar.disabled")):
                continue
            name_part = entry[:-len(".jar.disabled")] if entry.endswith(".jar.disabled") else entry[:-4]
            installed_ver = "?"
            import re as _re
            m = _re.search(r"^(.*?)-([0-9][0-9A-Za-z.\-+_]*)$", name_part)
            if m:
                friendly = m.group(1).replace("_", " ").replace("-", " ")
                installed_ver = m.group(2)
            else:
                friendly = name_part.replace("_", " ").replace("-", " ")
            try:
                mtime = _os.path.getmtime(full)
                file_date = _dt.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d")
            except OSError:
                file_date = "—"
            base["compatible"].append({
                "name":          friendly,
                "jar":           entry,
                "installed_ver": installed_ver,
                "side":          "both",
                "file_date":     file_date,
                "modrinth_url":  "#",
            })
    except OSError:
        pass
    return jsonify(base)

@app.route("/api/mods/cached_scan")
def api_cached_scan():
    """Return the last cached scan for the active profile, or trigger a live
    one if no cache exists. The cache is per-profile so switching profiles
    doesn't show stale data from another profile."""
    p = core_v10.get_active_profile()
    if p is None:
        return jsonify({"error": "No active profile"})

    if _MODRINTH_AVAILABLE:
        cached = mods_modrinth.load_scan_cache(p)
        if cached:
            # Stamp profile_id so the frontend can detect profile switches
            cached["profile_id"] = p["id"]
            return jsonify(cached)
        # No cache yet, also after every change to the mods. Find Mods still has to know what fits.
        mc, loader = mods_modrinth._profile_mc_loader(p)
        return jsonify({
            "compatible":      [], "has_update": [], "wrong_version": [],
            "not_on_modrinth": [],
            "mc_version": mc, "loader": loader, "fabric_version": None,
            "profile_id":   p["id"],
            "generated_at": "",
        })

    # Without mods_modrinth, fall back to the live scan
    return api_scan()

@app.route("/api/mods/toggle", methods=["POST"])
def api_toggle():
    """Enable/disable a mod by renaming foo.jar <-> foo.jar.disabled.
    Returns {success, action: 'enabled'|'disabled', new_jar}.
    Refuses while server is running (file locks)."""
    import os as _os
    body = request.get_json(silent=True) or {}
    jar  = (body.get("jar") or "").strip()
    if not jar:
        return jsonify({"success": False, "reason": "jar is required"})
    p = core_v10.get_active_profile()
    if p is None:
        return jsonify({"success": False, "reason": "No active profile"})
    # Refuse while running — Windows will lock the jar
    try:
        if core_v10.is_v10_server_running(p["id"]):
            return jsonify({"success": False,
                            "reason": "Stop the server before toggling mods"})
    except Exception:
        pass
    mods_dir = _os.path.join(core_v10.profile_folder(p["id"]), p.get("server_relative", "server"), server_types.mods_folder(p))
    full = _os.path.join(mods_dir, jar)
    try:
        if _os.path.commonpath([_os.path.abspath(full), _os.path.abspath(mods_dir)]) != _os.path.abspath(mods_dir):
            return jsonify({"success": False, "reason": "Invalid path"})
    except ValueError:
        return jsonify({"success": False, "reason": "Invalid path"})
    if not _os.path.isfile(full):
        return jsonify({"success": False, "reason": "Mod not found"})
    try:
        if jar.endswith(".jar"):
            new = full + ".disabled"
            _os.rename(full, new)
            if _MODRINTH_AVAILABLE:
                mods_modrinth.invalidate_scan_cache(p)
            return jsonify({"success": True, "action": "disabled", "new_jar": jar + ".disabled"})
        elif jar.endswith(".jar.disabled"):
            new = full[:-len(".disabled")]
            _os.rename(full, new)
            if _MODRINTH_AVAILABLE:
                mods_modrinth.invalidate_scan_cache(p)
            return jsonify({"success": True, "action": "enabled", "new_jar": jar[:-len(".disabled")]})
        else:
            return jsonify({"success": False, "reason": "Not a .jar"})
    except OSError as e:
        return jsonify({"success": False, "reason": str(e)})

@app.route("/api/mods/remove", methods=["POST"])
def api_remove_mod():
    import os as _os
    body = request.get_json(silent=True) or {}
    jar  = (body.get("jar") or "").strip()
    if not jar:
        return jsonify({"success": False, "reason": "jar is required"})
    p = core_v10.get_active_profile()
    if p is None:
        return jsonify({"success": False, "reason": "No active profile"})
    # Refuse while running — Windows will lock the jar
    try:
        if core_v10.is_v10_server_running(p["id"]):
            return jsonify({"success": False,
                            "reason": "Stop the server before removing mods"})
    except Exception:
        pass
    mods_dir = _os.path.join(core_v10.profile_folder(p["id"]), p.get("server_relative", "server"), server_types.mods_folder(p))
    full = _os.path.join(mods_dir, jar)
    try:
        if _os.path.commonpath([_os.path.abspath(full), _os.path.abspath(mods_dir)]) != _os.path.abspath(mods_dir):
            return jsonify({"success": False, "reason": "Invalid path"})
    except ValueError:
        return jsonify({"success": False, "reason": "Invalid path"})
    if not _os.path.isfile(full):
        return jsonify({"success": False, "reason": "Mod not found"})
    try:
        _os.remove(full)
        if _MODRINTH_AVAILABLE:
            mods_modrinth.invalidate_scan_cache(p)
        return jsonify({"success": True})
    except OSError as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/mods/upload_file", methods=["POST"])
def api_mods_upload_file():
    """Drop-in upload: place .jar files into the v10 active profile's mods folder."""
    try:
        files = request.files.getlist("file")
        if not files:
            return jsonify({"success": False, "reason": "No files received"})

        p = core_v10.get_active_profile()
        if p is None:
            return jsonify({"success": False, "reason": "No active managed profile"})
        mods_dir = os.path.join(core_v10.profile_folder(p["id"]),
                                p.get("server_relative", "server"), server_types.mods_folder(p))
        try:
            os.makedirs(mods_dir, exist_ok=True)
        except OSError as e:
            return jsonify({"success": False, "reason": f"Could not create mods folder: {e}"})

        results = []
        for f in files:
            fname = f.filename or "uploaded.jar"
            if not (fname.lower().endswith(".jar") or
                    fname.lower().endswith(".jar.disabled")):
                results.append({"filename": fname, "success": False,
                                "reason": "Only .jar files accepted (got " + fname + ")"})
                continue

            safe_name = os.path.basename(fname)
            target = os.path.join(mods_dir, safe_name)

            if os.path.exists(target):
                results.append({"filename": safe_name, "success": False,
                                "reason": "A mod with this filename already exists"})
                continue

            try:
                f.save(target)
                size_kb = round(os.path.getsize(target) / 1024.0, 1)
                results.append({"filename": safe_name, "success": True,
                                "size_kb": size_kb})
            except Exception as e:
                results.append({"filename": safe_name, "success": False,
                                "reason": "Save failed: " + str(e)})
        return jsonify({"success": True, "results": results})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/mods/update", methods=["POST"])
def api_update_mod():
    """Download a newer version of an installed mod into the active profile's
    mods folder. If the old jar is locked (server running), it's renamed to
    .jar.delete and cleaned up the next time the server starts."""
    p = core_v10.get_active_profile()
    if p is None:
        return jsonify({"success": False, "reason": "No active profile"})
    if not _MODRINTH_AVAILABLE:
        return jsonify({"success": False, "reason": "mods_modrinth not loaded"})
    d = request.json or {}
    return jsonify({"success": mods_modrinth.update_mod(
        p,
        d.get("slug"),
        d.get("url"),
        d.get("filename"),
        d.get("old_jar"),
    )})

@app.route("/api/mods/update_all", methods=["POST"])
def api_update_all():
    p = core_v10.get_active_profile()
    if p is None:
        return jsonify({"success": [], "failed": [], "reason": "No active profile"})
    if not _MODRINTH_AVAILABLE:
        return jsonify({"success": [], "failed": [], "reason": "mods_modrinth not loaded"})
    d = request.json or {}
    raw = d.get("mods", [])
    # Frontend sends {slug, url, filename, old_jar}; normalise to internal shape.
    normalised = []
    for m in raw:
        if not isinstance(m, dict): continue
        normalised.append({
            "slug":        m.get("slug"),
            "dl_url":      m.get("dl_url")      or m.get("url"),
            "dl_filename": m.get("dl_filename") or m.get("filename"),
            "old_jar":     m.get("old_jar"),
        })
    return jsonify(mods_modrinth.update_all_mods(p, normalised))

@app.route("/api/mods/search", methods=["POST"])
def api_search():
    """Search Modrinth scoped to the active profile's loader + MC version
    (overridable via request payload for Find-Mods filters)."""
    p = core_v10.get_active_profile()
    if p is None:
        return jsonify([])
    if not _MODRINTH_AVAILABLE:
        return jsonify([])
    d = request.json or {}
    return jsonify(mods_modrinth.search_mods(
        p,
        query=d.get("query", ""),
        sort=d.get("sort", "relevance"),
        categories=d.get("categories", []),
        limit=d.get("limit", 30),
        offset=d.get("offset", 0),
        loader=d.get("loader"),
        version=d.get("version"),
        env=d.get("env"),
    ))

@app.route("/api/mods/project", methods=["POST"])
def api_project():
    if not _MODRINTH_AVAILABLE:
        return jsonify({})
    slug = (request.json or {}).get("slug", "")
    data = mods_modrinth.modrinth_get(f"/project/{slug}")
    return jsonify(data or {})

@app.route("/api/mods/dependencies", methods=["POST"])
def api_deps():
    p = core_v10.get_active_profile()
    if p is None or not _MODRINTH_AVAILABLE:
        return jsonify([])
    slug = (request.json or {}).get("slug", "")
    return jsonify(mods_modrinth.get_mod_dependencies(p, slug))

@app.route("/api/mods/install", methods=["POST"])
def api_install():
    p = core_v10.get_active_profile()
    if p is None:
        return jsonify({"installed": [], "failed": [{"slug": "?", "reason": "No active profile"}]})
    if not _MODRINTH_AVAILABLE:
        return jsonify({"installed": [], "failed": [{"slug": "?", "reason": "mods_modrinth not loaded"}]})
    d = request.json or {}
    return jsonify(mods_modrinth.install_mod(p, d.get("slug"), d.get("include_deps", True)))

@app.route("/api/modpacks/diff")
def api_diff():
    """alpha23: per-profile diff via features_v10."""
    try:
        import features_v10
        p = core_v10.get_active_profile()
        if p:
            return jsonify(features_v10.get_modpack_diff(p["id"]))
    except Exception as e:
        print(f"[modpacks/diff] v10 error: {e}")
    return jsonify(core.get_modpack_diff())

@app.route("/api/modpacks/list", methods=["POST"])
def api_mp_list():
    t = request.json.get("type","required")
    mods = core.REQUIRED_MODS if t=="required" else core.REQUIRED_MODS + core.RECOMMENDED_MODS
    return jsonify({"mods": [m[1] for m in mods]})

@app.route("/api/modpacks/config")
def api_mp_config():
    """alpha23: per-profile modpack config."""
    try:
        import features_v10
        p = core_v10.get_active_profile()
        if p:
            return jsonify(features_v10.load_modpack_config(p["id"]))
    except Exception as e:
        print(f"[modpacks/config] v10 error: {e}")
    return jsonify(core.load_modpack_config())

@app.route("/api/modpacks/config/save", methods=["POST"])
def api_mp_config_save():
    """alpha23: per-profile modpack config save."""
    try:
        import features_v10
        p = core_v10.get_active_profile()
        if p:
            return jsonify(features_v10.save_modpack_config(p["id"], request.json or {}))
    except Exception as e:
        print(f"[modpacks/config/save] v10 error: {e}")
    try:
        core.save_modpack_config(request.json)
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})

@app.route("/api/modpacks/build", methods=["POST"])
def api_build():
    """alpha23: per-profile mrpack build."""
    d          = request.json or {}
    t          = d.get("type","required")
    cfg        = d.get("config", None)
    output_dir = d.get("output_dir","").strip() or None
    p = core_v10.get_active_profile()
    if not p:
        return jsonify({"success": False, "reason": "No active profile"})
    try:
        import features_v10
        if cfg:
            features_v10.save_modpack_config(p["id"], cfg)
        return jsonify(features_v10.generate_mrpack_from_config(p["id"], output_dir=output_dir, kind=t))
    except Exception as e:
        print(f"[modpacks/build] v10 error: {e}")
        return jsonify({"success": False, "reason": str(e)})

@app.route("/api/modpacks/download")
def api_modpacks_download():
    """A built pack from this server's own modpacks folder."""
    from flask import send_from_directory
    name, p = request.args.get("filename", ""), core_v10.get_active_profile()
    if not p or not name.endswith(".mrpack"):
        return jsonify({"success": False, "reason": "There is no such pack"}), 404
    return send_from_directory(os.path.join(core_v10.profile_folder(p["id"]), "modpacks"), name, as_attachment=True)

def _v10_server_dir():
    """Return the absolute path to the active managed profile's server folder, or None."""
    import os as _os
    p = core_v10.get_active_profile()
    if p is None: return None
    return _os.path.join(core_v10.profile_folder(p["id"]), p.get("server_relative", "server"))

def _v10_read_json_list(filename, default=None):
    """Read a Minecraft player list file (whitelist.json/ops.json/banned-players.json/banned-ips.json)
    from the active profile's server folder. Returns the parsed list (or default).
    """
    import os as _os, json as _json
    sd = _v10_server_dir()
    if sd is None: return default if default is not None else []
    path = _os.path.join(sd, filename)
    if not _os.path.isfile(path):
        return default if default is not None else []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = _json.load(f)
        return data if isinstance(data, list) else (default if default is not None else [])
    except (OSError, ValueError):
        return default if default is not None else []

def _v10_write_json_list(filename, data):
    """Write a Minecraft player list file to the active profile's server folder."""
    import os as _os, json as _json
    sd = _v10_server_dir()
    if sd is None:
        return {"success": False, "reason": "No active profile"}
    _os.makedirs(sd, exist_ok=True)
    path = _os.path.join(sd, filename)
    try:
        with open(path, "w", encoding="utf-8") as f:
            _json.dump(data, f, indent=2)
        return {"success": True}
    except OSError as e:
        return {"success": False, "reason": str(e)}

def _active_bedrock():
    """The active profile if it is a Bedrock server, which keeps its players in other files than Java."""
    p = core_v10.get_active_profile()
    return p if p and p.get("type") == "bedrock" else None

def _bedrock_ops(p):
    """Operators from permissions.json. That only has their ids, so names come from the allowlist."""
    names = {str(e.get("xuid")): e.get("name") for e in api_v1._entries(p) if e.get("xuid")}
    return [{"name": names.get(str(e.get("xuid"))) or f"Player {e.get('xuid')}", "xuid": e.get("xuid")}
            for e in _v10_read_json_list("permissions.json") if e.get("permission") == "operator"]

def _bedrock_op(p, word, name):
    if word == "deop" and not core_v10.is_v10_server_running(p["id"]):
        gone = {o["xuid"] for o in _bedrock_ops(p) if o["name"].lower() == name.lower()}
        return jsonify(_v10_write_json_list("permissions.json", [e for e in _v10_read_json_list("permissions.json") if e.get("xuid") not in gone]))
    if name.lower() not in (n.lower() for n in core_v10.get_v10_online_players(p["id"])):
        return jsonify({"success": False, "reason": f"{name} has to be in the game for this"})
    return jsonify(core_v10.send_v10_console_input(p["id"], f'{word} "{name}"'))

@app.route("/api/players/whitelist")
def api_wl():
    p = _active_bedrock()
    if p:
        return jsonify([{"name": n, "uuid": ""} for n in api_v1._names(p)])
    return jsonify(_v10_read_json_list("whitelist.json"))

@app.route("/api/players/whitelist/add", methods=["POST"])
def api_wl_add():
    p = _active_bedrock()
    if p:
        d = request.get_json(silent=True) or {}
        # Without the leading dot: that is Geyser's, for tablets on a Java server.
        return api_v1.change_list(p, "add", str(d.get("username") or "").strip().lstrip("."))
    d = request.get_json(silent=True) or {}
    username = (d.get("username") or "").strip()
    if not username:
        return jsonify({"success": False, "reason": "Username required"})
    p = core_v10.get_active_profile()
    running = bool(p) and core_v10.is_v10_server_running(p["id"])
    uuid = (d.get("uuid") or "").strip()
    if d.get("is_bedrock"):
        username = "." + username.lstrip(".")
        entry = {"name": username, "uuid": uuid}
        command = "whitelist reload"
    else:
        # Java ignores an entry without a UUID, so do not report one as added.
        uuid = uuid or core.lookup_java_uuid(username) or ""
        if not uuid and not running:
            return jsonify({"success": False, "reason":
                            f"Mojang has no Java player called {username}, or could not be reached"})
        entry = {"name": username, "uuid": uuid}
        command = f"whitelist add {username}"
    wl = _v10_read_json_list("whitelist.json")
    if any(x.get("name", "").lower() == username.lower() for x in wl):
        return jsonify({"success": False, "reason": "Already on the list"})
    wl.append(entry)
    r = _v10_write_json_list("whitelist.json", wl)
    if not r["success"]: return jsonify(r)
    # Also tell the running server, if any, so it picks up live
    if running:
        core_v10.send_v10_console_input(p["id"], command)
    return jsonify({"success": True})

@app.route("/api/players/whitelist/remove", methods=["POST"])
def api_wl_remove():
    p = _active_bedrock()
    if p:
        d = request.get_json(silent=True) or {}
        return api_v1.change_list(p, "remove", str(d.get("name") or "").strip())
    name = (request.get_json(silent=True) or {}).get("name", "").strip()
    if not name: return jsonify({"success": False, "reason": "name required"})
    wl = _v10_read_json_list("whitelist.json")
    new = [x for x in wl if x.get("name", "").lower() != name.lower()]
    r = _v10_write_json_list("whitelist.json", new)
    if not r["success"]: return jsonify(r)
    p = core_v10.get_active_profile()
    if p:
        core_v10.send_v10_console_input(p["id"], f"whitelist remove {name}")
    return jsonify({"success": True})

@app.route("/api/players/ops")
def api_ops():
    p = _active_bedrock()
    if p:
        return jsonify(_bedrock_ops(p))
    return jsonify(_v10_read_json_list("ops.json"))

@app.route("/api/players/ops/add", methods=["POST"])
def api_ops_add():
    d = request.get_json(silent=True) or {}
    username = (d.get("username") or "").strip()
    if not username: return jsonify({"success": False, "reason": "Username required"})
    if _active_bedrock():
        return _bedrock_op(_active_bedrock(), "op", username)
    ops = _v10_read_json_list("ops.json")
    if any(p.get("name", "").lower() == username.lower() for p in ops):
        return jsonify({"success": False, "reason": "Already an op"})
    entry = {"name": username, "uuid": d.get("uuid") or "", "level": int(d.get("level", 4)), "bypassesPlayerLimit": False}
    ops.append(entry)
    r = _v10_write_json_list("ops.json", ops)
    if not r["success"]: return jsonify(r)
    p = core_v10.get_active_profile()
    if p:
        core_v10.send_v10_console_input(p["id"], f"op {username}")
    return jsonify({"success": True})

@app.route("/api/players/ops/remove", methods=["POST"])
def api_ops_remove():
    name = (request.get_json(silent=True) or {}).get("name", "").strip()
    if not name: return jsonify({"success": False, "reason": "name required"})
    if _active_bedrock():
        return _bedrock_op(_active_bedrock(), "deop", name)
    ops = _v10_read_json_list("ops.json")
    new = [p for p in ops if p.get("name", "").lower() != name.lower()]
    r = _v10_write_json_list("ops.json", new)
    if not r["success"]: return jsonify(r)
    p = core_v10.get_active_profile()
    if p:
        core_v10.send_v10_console_input(p["id"], f"deop {name}")
    return jsonify({"success": True})

@app.route("/api/players/banned")
def api_banned():
    return jsonify(_v10_read_json_list("banned-players.json"))

@app.route("/api/players/banned/add", methods=["POST"])
def api_ban():
    d = request.get_json(silent=True) or {}
    username = (d.get("username") or "").strip()
    if not username: return jsonify({"success": False, "reason": "Username required"})
    bl = _v10_read_json_list("banned-players.json")
    if any(p.get("name", "").lower() == username.lower() for p in bl):
        return jsonify({"success": False, "reason": "Already banned"})
    import datetime as _dt
    entry = {
        "name":    username,
        "uuid":    d.get("uuid") or "",
        "created": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S %z").strip() or _dt.datetime.now().isoformat(),
        "source":  "Kellex Manager",
        "expires": "forever",
        "reason":  d.get("reason", "Banned by operator"),
    }
    bl.append(entry)
    r = _v10_write_json_list("banned-players.json", bl)
    if not r["success"]: return jsonify(r)
    p = core_v10.get_active_profile()
    if p:
        core_v10.send_v10_console_input(p["id"], f"ban {username} {d.get('reason','Banned by operator')}")
    return jsonify({"success": True})

@app.route("/api/players/banned/remove", methods=["POST"])
def api_unban():
    name = (request.get_json(silent=True) or {}).get("name", "").strip()
    if not name: return jsonify({"success": False, "reason": "name required"})
    bl = _v10_read_json_list("banned-players.json")
    new = [p for p in bl if p.get("name", "").lower() != name.lower()]
    r = _v10_write_json_list("banned-players.json", new)
    if not r["success"]: return jsonify(r)
    p = core_v10.get_active_profile()
    if p:
        core_v10.send_v10_console_input(p["id"], f"pardon {name}")
    return jsonify({"success": True})

@app.route("/api/players/banned-ips")
def api_banned_ips():
    return jsonify(_v10_read_json_list("banned-ips.json"))

@app.route("/api/players/banned-ips/add", methods=["POST"])
def api_ban_ip():
    d = request.get_json(silent=True) or {}
    ip = (d.get("ip") or "").strip()
    if not ip: return jsonify({"success": False, "reason": "ip required"})
    bl = _v10_read_json_list("banned-ips.json")
    if any(p.get("ip", "") == ip for p in bl):
        return jsonify({"success": False, "reason": "Already banned"})
    import datetime as _dt
    entry = {"ip": ip, "created": _dt.datetime.now().isoformat(),
             "source": "Kellex Manager", "expires": "forever",
             "reason": d.get("reason", "Banned by operator")}
    bl.append(entry)
    r = _v10_write_json_list("banned-ips.json", bl)
    if not r["success"]: return jsonify(r)
    p = core_v10.get_active_profile()
    if p:
        core_v10.send_v10_console_input(p["id"], f"ban-ip {ip}")
    return jsonify({"success": True})

@app.route("/api/players/banned-ips/remove", methods=["POST"])
def api_unban_ip():
    ip = (request.get_json(silent=True) or {}).get("ip", "").strip()
    if not ip: return jsonify({"success": False, "reason": "ip required"})
    bl = _v10_read_json_list("banned-ips.json")
    new = [p for p in bl if p.get("ip", "") != ip]
    r = _v10_write_json_list("banned-ips.json", new)
    if not r["success"]: return jsonify(r)
    p = core_v10.get_active_profile()
    if p:
        core_v10.send_v10_console_input(p["id"], f"pardon-ip {ip}")
    return jsonify({"success": True})

@app.route("/api/backup", methods=["POST"])
def api_backup():
    """Start a backup of the active managed profile (async)."""
    p = core_v10.get_active_profile()
    if p is None:
        return jsonify({"success": False, "reason": "No active profile"})
    r = core_v10.create_v10_backup_async(p["id"])
    if not r.get("started"):
        return jsonify({"success": False, "reason": r.get("reason", "Could not start")})
    return jsonify({"success": True, "started": True})

@app.route("/api/backups")
def api_backups():
    """List backups of the active managed profile.

    Translates the v10 raw shape (name/path/size_bytes/mtime_iso) into the
    legacy shape the frontend expects (date/size_mb/mod_count/profile_name/
    profile_type/is_legacy). The frontend was written for the legacy file
    layout; v10 backups are zip files so we adapt here.
    """
    import zipfile as _zip
    p = core_v10.get_active_profile()
    if p is None:
        return jsonify([])
    raw = core_v10.list_v10_backups(p["id"])

    profile_name = p.get("name", "")
    profile_type = (p.get("type") or "").split("-")[0]  # "java-fabric" → "java"
    is_bedrock = profile_type == "bedrock"

    def _format_date(iso):
        # ISO is "YYYY-MM-DDThh:mm:ss" — show it human-readable for display
        if not iso:
            return ""
        try:
            return iso.replace("T", " ")
        except Exception:
            return iso

    def _count_content_in_zip(path):
        """Peek inside a backup zip and count mods (Java) or packs (Bedrock).
        Reads only the zip's central directory — fast. Returns -1 on error
        so the UI can show '—' rather than a misleading 0."""
        try:
            with _zip.ZipFile(path, "r") as zf:
                names = zf.namelist()
            if is_bedrock:
                # Count distinct pack folders under behavior_packs/ + resource_packs/
                packs = set()
                for n in names:
                    for prefix in ("behavior_packs/", "resource_packs/",
                                   "server/behavior_packs/", "server/resource_packs/"):
                        if n.startswith(prefix):
                            parts = n[len(prefix):].split("/", 1)
                            if parts[0]:
                                packs.add(prefix + parts[0])
                            break
                return len(packs)
            else:
                return sum(1 for n in names
                           if n.endswith(".jar")
                           and ("/mods/" in n or n.startswith("mods/")))
        except Exception:
            return -1

    out = []
    for b in raw:
        count = _count_content_in_zip(b["path"])
        out.append({
            "name":         b["name"],
            "path":         b["path"],
            "size_mb":      round(b.get("size_bytes", 0) / 1e6, 1),
            "date":         _format_date(b.get("mtime_iso", "")),
            "profile_name": profile_name,
            "profile_type": profile_type,
            "is_legacy":    False,
            # mod_count is the field name the frontend uses, but the
            # meaning is "Java mods OR Bedrock packs" depending on profile.
            # Negative sentinel means "couldn't count" — frontend should
            # show "—" for that case.
            "mod_count":    count if count >= 0 else None,
        })
    return jsonify(out)

@app.route("/api/commands/registry")
def api_cmds():
    return jsonify(core.get_smart_command_registry())

@app.route("/api/commands/players")
def api_players():
    """Online + known players for the active managed profile."""
    p = core_v10.get_active_profile()
    if p is None:
        return jsonify({"online": [], "all": []})
    pid = p["id"]
    online = core_v10.get_v10_online_players(pid)
    # Known set = history union with current whitelist (so manually-whitelisted
    # players who haven't joined yet still appear in dropdowns).
    history_known = core_v10.get_v10_known_players(pid)
    wl = _v10_read_json_list("allowlist.json" if _active_bedrock() else "whitelist.json")
    seen = {x["name"] for x in history_known}
    for e in wl:
        n = e.get("name", "")
        if n and n not in seen:
            history_known.append({"name": n, "last_seen": "—"})
            seen.add(n)
    return jsonify({"online": online, "all": history_known})

@app.route("/api/players/history")
def api_player_history():
    """Per-player session history for the players-history UI."""
    p = core_v10.get_active_profile()
    if p is None:
        return jsonify({"players": [], "generated_at": ""})
    return jsonify(core_v10.get_v10_player_history_summary(p["id"]))

@app.route("/api/errors/analyze", methods=["POST"])
def api_analyze():
    return jsonify(core.analyze_error(request.json.get("text","")))

@app.route("/api/server/props")
def api_props():
    p = core_v10.get_active_profile()
    if p is None:
        return jsonify({})
    r = core_v10.get_v10_server_properties(p["id"])
    return jsonify(r.get("props", {}))

@app.route("/api/server/props/save", methods=["POST"])
def api_props_save():
    p = core_v10.get_active_profile()
    if p is None:
        return jsonify({"success": False, "error": "No active profile"})
    body = request.get_json(silent=True) or {}
    updates = body.get("props", {})
    if not isinstance(updates, dict):
        return jsonify({"success": False, "error": "props must be an object"})
    # v10's setter refuses if the server is running — propagate the error so
    # the UI can show it (this fixes the alpha16 bug where saving while
    # running silently succeeded in the old code path).
    normalized = {str(k): str(v) for k, v in updates.items()}
    r = core_v10.set_v10_server_properties(p["id"], normalized)
    if not r.get("success"):
        return jsonify({"success": False, "error": r.get("reason", "Save failed")})
    return jsonify({"success": True})

@app.route("/api/logs/stats")
def api_log_stats():
    return jsonify(core.get_log_stats())

@app.route("/api/logs/tail")
def api_log_tail():
    return jsonify({"content": core.get_latest_log_tail()})

@app.route("/api/logs/clean", methods=["POST"])
def api_log_clean():
    d = request.json
    return jsonify(core.clean_logs(d.get("keep_days",14)))

@app.route("/api/activity")
def api_activity():
    """Player activity history.

    alpha23: prefer v10 history for the active profile."""
    try:
        import features_v10
        p = core_v10.get_active_profile()
        if p:
            return jsonify(features_v10.get_player_activity(p["id"]))
    except Exception as e:
        print(f"[activity] v10 error: {e}")
    return jsonify(core.get_player_activity())

@app.route("/api/profiles")
def api_profiles():
    """Return the list of profiles for the header tabs.
    Now backed by v10 managed profiles. Each entry is shaped like the
    legacy entries so the existing UI works.
    """
    if not core_v10.is_workspace_configured():
        return jsonify([])
    out = []
    try:
        # alpha24: use list_profiles_ordered so the user's saved tab order
        # is preserved across requests.
        for p in core_v10.list_profiles_ordered():
            rt = p.get("runtime", {}) or {}
            ptype = p.get("type", "java-fabric")
            entry = {
                "name":  p.get("name", ""),
                "type":  ptype,
                "server_dir": os.path.join(core_v10.profile_folder(p["id"]),
                                           p.get("server_relative", "server")),
                "id": p["id"],
                "backup_dir": p.get("backup_path", ""),
            }
            if ptype == "bedrock":
                entry["server_exe"] = rt.get("server_exe", "bedrock_server.exe")
            else:
                entry["server_jar"] = rt.get("server_jar") or "fabric-server-launch.jar"
                entry["java_path"]  = rt.get("java_path", "")
                entry["ram_min"]    = rt.get("ram_min", "2G")
                entry["ram_max"]    = rt.get("ram_max", "8G")
                entry["auto_restart"]  = rt.get("auto_restart", False)
                entry["restart_delay"] = rt.get("restart_delay", 10)
            out.append(entry)
    except Exception:
        pass
    return jsonify(out)

@app.route("/api/profiles/active")
def api_profile_active():
    """The active managed profile (legacy shape)."""
    p = core_v10.get_active_profile()
    if p is None:
        return jsonify({})
    return jsonify({
        "name": p.get("name", ""),
        "type": p.get("type", "java-fabric"),
        "server_dir": os.path.join(core_v10.profile_folder(p["id"]),
                                   p.get("server_relative", "server")),
        "id": p["id"],
    })

# alpha24: profile tab reorder
@app.route("/api/profiles/tab_order", methods=["GET"])
def api_profile_tab_order_get():
    """Return the user's saved profile-id tab order."""
    try:
        return jsonify({"order": core_v10.get_tab_order()})
    except Exception as e:
        return jsonify({"order": [], "error": str(e)})

@app.route("/api/profiles/tab_order", methods=["POST"])
def api_profile_tab_order_set():
    """Persist a new profile-id tab order. Body: {order: [profile_id, ...]}.
    Unknown ids are silently dropped; missing ids fall to the end of the
    visible list (preserves stable behavior when profiles are added)."""
    try:
        body = request.json or {}
        order = body.get("order", [])
        if not isinstance(order, list):
            return jsonify({"success": False, "reason": "order must be a list"})
        core_v10.set_tab_order(order)
        return jsonify({"success": True, "order": core_v10.get_tab_order()})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


# alpha24: open-in-OS endpoints
@app.route("/api/profiles/open_server_folder", methods=["POST"])
def api_profile_open_server_folder():
    """Open the active or specified profile's server folder."""
    try:
        body = request.json or {}
        pid = body.get("profile_id")
        if not pid:
            p = core_v10.get_active_profile()
            pid = p["id"] if p else None
        if not pid:
            return jsonify({"success": False, "reason": "No profile"})
        return jsonify(core_v10.open_server_folder_v10(pid))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})

@app.route("/api/profiles/open_folder", methods=["POST"])
def api_profile_open_folder():
    """Open a profile's root folder (parent of server/, backups/, etc.)."""
    try:
        body = request.json or {}
        pid = body.get("profile_id")
        if not pid:
            p = core_v10.get_active_profile()
            pid = p["id"] if p else None
        if not pid:
            return jsonify({"success": False, "reason": "No profile"})
        return jsonify(core_v10.open_profile_folder_v10(pid))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})

@app.route("/api/profiles/open_properties", methods=["POST"])
def api_profile_open_properties():
    """Open the active profile's server.properties file."""
    try:
        body = request.json or {}
        pid = body.get("profile_id")
        if not pid:
            p = core_v10.get_active_profile()
            pid = p["id"] if p else None
        if not pid:
            return jsonify({"success": False, "reason": "No profile"})
        return jsonify(core_v10.open_server_properties_v10(pid))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})

@app.route("/api/profiles/running")
def api_profiles_running():
    """Return the names of currently-running managed profiles."""
    running = []
    try:
        for p in core_v10.list_profiles():
            if core_v10.is_v10_server_running(p["id"]):
                running.append(p.get("name", ""))
    except Exception:
        pass
    return jsonify({"running": running})

@app.route("/api/profiles/update", methods=["POST"])
def api_profile_update():
    """Update fields on the active managed profile (e.g. RAM, name)."""
    try:
        p = core_v10.get_active_profile()
        if p is None:
            return jsonify({"success": False, "reason": "No active profile"})
        d = request.json or {}
        # Apply allowed updates
        if "name" in d and d["name"]:
            p["name"] = d["name"]
        # ram_max / ram_min update runtime block
        rt = p.get("runtime", {}) or {}
        if "ram_max" in d: rt["ram_max"] = d["ram_max"]
        if "ram_min" in d: rt["ram_min"] = d["ram_min"]
        p["runtime"] = rt
        core_v10.save_profile(p)
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})

@app.route("/api/profiles/add", methods=["POST"])
def api_profile_add():
    """Adding profiles now goes through the v10 wizard. This endpoint is
    kept for backwards compatibility but returns an instruction to use the
    Managed Profiles wizard instead. Direct add of a managed profile
    bypasses the wizard which sets up Fabric install, etc."""
    return jsonify({
        "success": False,
        "reason": "Use Settings → Managed → + New Profile to create profiles.",
    })

@app.route("/api/profiles/activate", methods=["POST"])
def api_profile_activate():
    """Set the active managed profile by name."""
    name = (request.json or {}).get("name", "")
    try:
        for p in core_v10.list_profiles():
            if p.get("name") == name:
                core_v10.set_active_profile_id(p["id"])
                return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})
    return jsonify({"success": False, "reason": "Profile not found"})

@app.route("/api/updates/check")
def api_updates():
    """MC + Fabric loader version check for the active profile.
    Returns {mc, fabric, any_updates, checked_at, success, reason?}.
    See features_v10.check_server_versions for the exact shape.

    Note: this is DIFFERENT from features_v10.check_all_updates() which
    is about Modrinth mod updates. Same words, different features."""
    try:
        import features_v10
        p = core_v10.get_active_profile()
        if p:
            return jsonify(features_v10.check_server_versions(p["id"]))
    except Exception as e:
        print(f"[updates/check] v10 error: {e}")
    # Legacy fallback (no v10 profile active — pre-v10 install)
    try:
        result = core.check_all_updates()
        result["success"] = True
        return jsonify(result)
    except Exception as e:
        return jsonify({"success": False, "reason": f"Legacy check failed: {e}"})


@app.route("/api/updates/compat_check", methods=["POST"])
def api_updates_compat_check():
    """Would moving to a given Minecraft version break the installed mods?

    Body: {target_mc, target_fabric_loader?, profile_id?}
    Returns the CompatReport shape from mod_compat.CompatReport.to_dict():
    {success, target_mc, target_fabric_loader, compatible[], incompatible[],
     unknown[], errors[], counts{}, would_break, has_warnings}

    Advisory only — this endpoint never blocks anything. It reads jars off
    disk and makes no network calls, so it is safe to call before any
    version-changing action. Mods whose declared range we cannot parse land
    in `unknown`, never in `incompatible`.
    """
    try:
        body = request.json or {}
        target_mc = (body.get("target_mc") or "").strip()
        if not target_mc:
            return jsonify({"success": False, "reason": "target_mc required"})

        target_loader = (body.get("target_fabric_loader") or "").strip() or None
        profile_id = (body.get("profile_id") or "").strip() or None

        import mod_compat
        report = mod_compat.check_profile_compat(
            profile_id=profile_id,
            target_mc=target_mc,
            target_fabric_loader=target_loader,
        )
        return jsonify(report.to_dict())
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/server/preflight", methods=["GET", "POST"])
def api_server_preflight():
    """Why will this server not start, and in what order should it be fixed?

    Body (all optional): {profile_id?, save?}
    Query (GET): ?profile_id=...&format=report

    Returns preflight_v10.run_preflight()'s diagnosis:
    {success, verdict, installed{}, mods{}, logs{}, counts{},
     stages_blocked[], stages_blocked_names[], fix_plan[], findings[]}

    `verdict` is "blocked" / "likely_starts" / "clean". `fix_plan` is ordered
    by the stage Fabric fails at, which matters: Fabric stops at the first
    failing stage, so a server can have two blockers and only ever show one.

    With format=report (or save), the rendered Markdown report is included as
    `report`; `save` also writes it beside the profile's logs and returns the
    path as `report_path`.

    Read-only: it touches nothing in the server directory and makes no network
    calls, so it is safe to call while the server is running or mid-crash-loop.
    """
    try:
        body = request.json if request.method == "POST" else None
        body = body or {}
        profile_id = ((body.get("profile_id")
                       or request.args.get("profile_id") or "").strip()
                      or None)
        want_report = bool(body.get("save")) or bool(body.get("report")) or             request.args.get("format") == "report"
        want_save = bool(body.get("save"))

        import preflight_v10
        diag = preflight_v10.run_preflight(profile_id=profile_id)

        if want_report and diag.get("success"):
            diag["report"] = preflight_v10.render_report(diag)
            if want_save:
                try:
                    logs_dir = (diag.get("logs") or {}).get("dir")
                    target_dir = (os.path.dirname(logs_dir) if logs_dir
                                  else None)
                    if target_dir and os.path.isdir(target_dir):
                        stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
                        path = os.path.join(
                            target_dir, f"preflight-{stamp}.md")
                        with open(path, "w", encoding="utf-8") as fh:
                            fh.write(diag["report"])
                        diag["report_path"] = path
                except Exception as e:
                    diag["report_save_error"] = str(e)

        return jsonify(diag)
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/updates/compat_offramp", methods=["POST"])
def api_updates_compat_offramp():
    """Which of these mods have a version for the target Minecraft version?

    Body: {target_mc, files: [jar filenames], profile_id?}
    Returns {success, target_mc, checked, truncated, mods: [...]} — see
    features_v10.find_target_versions.

    Backs the compat modal's "Show me what's available" off-ramp. Makes one
    throttled Modrinth lookup per mod, capped, so a large pack cannot turn
    one click into a multi-minute stall.
    """
    try:
        body = request.json or {}
        target_mc = (body.get("target_mc") or "").strip()
        if not target_mc:
            return jsonify({"success": False, "reason": "target_mc required",
                            "mods": []})
        files = body.get("files") or []
        if not isinstance(files, list):
            return jsonify({"success": False, "reason": "files must be a list",
                            "mods": []})
        profile_id = (body.get("profile_id") or "").strip() or None

        import features_v10
        return jsonify(features_v10.find_target_versions(
            profile_id=profile_id, target_mc=target_mc, files=files))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e), "mods": []})


@app.route("/api/server/fabric_loaders")
def api_server_fabric_loaders():
    """Fabric loader versions for the rebuild dropdown, newest first.
    Returns {success, loaders: [{version, stable}]}. An empty list means
    Fabric's meta API was unreachable — the UI falls back to free text."""
    try:
        import features_v10
        return jsonify({"success": True,
                        "loaders": features_v10.list_fabric_loaders()})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e), "loaders": []})


@app.route("/api/server/rebuild_fabric", methods=["POST"])
def api_server_rebuild_fabric():
    """Rebuild the Fabric server at an explicit MC + loader version.

    Body: {mc_version, loader_version, restart_after?, profile_id?}
    Returns {success, started} immediately; the work runs in a background
    thread. Poll /api/server/rebuild_fabric/status for progress.

    This is the recovery tool from COMPAT_CHECK_SPEC.md feature 2 — manual
    and user-initiated. It stops the server, re-runs Fabric's installer
    against the requested versions, and restarts unless told not to.

    The caller is expected to have run the compat pre-flight first; this
    endpoint does not check compatibility itself, because the whole point
    is to let the user move to a version they have chosen deliberately.
    """
    try:
        body = request.json or {}
        mc_version = (body.get("mc_version") or "").strip()
        loader_version = (body.get("loader_version") or "").strip()
        if not mc_version:
            return jsonify({"success": False, "reason": "mc_version required"})
        if not loader_version:
            return jsonify({"success": False, "reason": "loader_version required"})

        restart_after = body.get("restart_after")
        restart_after = True if restart_after is None else bool(restart_after)
        profile_id = (body.get("profile_id") or "").strip() or None

        import features_v10
        return jsonify(features_v10.rebuild_fabric_server(
            profile_id=profile_id,
            mc_version=mc_version,
            loader_version=loader_version,
            restart_after=restart_after,
        ))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/server/rebuild_fabric/status")
def api_server_rebuild_fabric_status():
    """Progress for the running (or most recent) Fabric rebuild."""
    try:
        import features_v10
        return jsonify(features_v10.get_rebuild_status())
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


# ── PLAYER HISTORY: handled by v10 above ──────────────────────────────────────

# ── CHUNKY ROUTES ─────────────────────────────────────────────────────────────
@app.route("/api/chunky/status")
def api_chunky_status():
    """alpha22: prefer v10 active profile, fall back to legacy."""
    try:
        p = core_v10.get_active_profile()
        if p:
            return jsonify(core_v10.get_chunky_status_v10(p["id"]))
    except Exception:
        pass
    return jsonify(core.get_chunky_status())

@app.route("/api/chunky/start", methods=["POST"])
def api_chunky_start():
    d = request.json or {}
    try:
        p = core_v10.get_active_profile()
        if p:
            return jsonify(core_v10.start_chunky_v10(
                p["id"],
                radius   = d.get("radius", 1000),
                world    = d.get("world",  "world"),
                center_x = d.get("center_x", 0),
                center_z = d.get("center_z", 0),
            ))
    except Exception:
        pass
    return jsonify(core.start_chunky(
        radius   = d.get("radius", 1000),
        world    = d.get("world",  "world"),
        center_x = d.get("center_x", 0),
        center_z = d.get("center_z", 0),
    ))

@app.route("/api/chunky/stop", methods=["POST"])
def api_chunky_stop():
    try:
        p = core_v10.get_active_profile()
        if p:
            return jsonify(core_v10.stop_chunky_v10(p["id"]))
    except Exception:
        pass
    return jsonify(core.stop_chunky())

@app.route("/api/chunky/pause", methods=["POST"])
def api_chunky_pause():
    try:
        p = core_v10.get_active_profile()
        if p:
            return jsonify(core_v10.pause_chunky_v10(p["id"]))
    except Exception:
        pass
    return jsonify(core.pause_chunky())

# ── CRASH REPORT ROUTES ───────────────────────────────────────────────────────
@app.route("/api/crashes")
def api_crashes():
    """List crash reports for the active managed profile.

    alpha22: prefers v10 active profile. Falls back to legacy when none."""
    try:
        p = core_v10.get_active_profile()
        if p:
            return jsonify(core_v10.list_crash_reports_v10(p["id"]))
    except Exception:
        pass
    return jsonify(core.list_crash_reports())

@app.route("/api/crashes/read", methods=["POST"])
def api_crash_read():
    fn = request.json.get("filename","")
    try:
        p = core_v10.get_active_profile()
        if p:
            content_txt = core_v10.read_crash_report_v10(p["id"], fn)
            if content_txt is None:
                return jsonify({"error": "File not found"})
            return jsonify({"content": content_txt, "filename": fn})
    except Exception:
        pass
    content_txt = core.read_crash_report(fn)
    if content_txt is None:
        return jsonify({"error": "File not found"})
    return jsonify({"content": content_txt, "filename": fn})

# ── GEYSER ROUTES ─────────────────────────────────────────────────────────────
@app.route("/api/geyser/config")
def api_geyser_config():
    """alpha23: per-profile Geyser config read."""
    try:
        import features_v10
        p = core_v10.get_active_profile()
        if p:
            r = features_v10.get_geyser_config(p["id"])
            # Preserve the same response shape the frontend expects.
            # features_v10 returns {raw, config, path?, missing?}; the
            # frontend wants {config: <dict>, docs: <dict>}.
            return jsonify({
                "config":  r.get("config") or {},
                "raw":     r.get("raw", ""),
                "missing": r.get("missing", False),
                "path":    r.get("path", ""),
                "docs":    core.GEYSER_KEY_DOCS,
            })
    except Exception as e:
        print(f"[geyser/config] v10 error: {e}")
    cfg = core.get_geyser_config()
    return jsonify({"config": cfg, "docs": core.GEYSER_KEY_DOCS})

@app.route("/api/geyser/save", methods=["POST"])
def api_geyser_save():
    """alpha23: per-profile Geyser config save."""
    updates = request.json.get("updates", {}) if request.json else {}
    try:
        import features_v10
        p = core_v10.get_active_profile()
        if p:
            return jsonify(features_v10.save_geyser_config(p["id"], updates))
    except Exception as e:
        print(f"[geyser/save] v10 error: {e}")
    return jsonify(core.save_geyser_config(updates))

# ── TAILSCALE ROUTE ───────────────────────────────────────────────────────────
@app.route("/api/tailscale")
def api_tailscale():
    return jsonify(core.get_tailscale_status())

# ── DISCORD ROUTES ────────────────────────────────────────────────────────────
# alpha22: per-profile webhook config. When a v10 profile is active, config
# is read/written under <profile>/discord_config.json via discord_v10. Falls
# back to legacy global discord_config.json when no v10 profile is active.

@app.route("/api/discord/config")
def api_discord_config():
    try:
        p = core_v10.get_active_profile()
        if p:
            import discord_v10
            cfg = discord_v10.load_config(p["id"])
            cfg["profile_id"]   = p["id"]
            cfg["profile_name"] = p.get("name")
            cfg["scope"]        = "v10"
            return jsonify(cfg)
    except Exception as e:
        print(f"[discord/config] v10 path error: {e}")
    cfg = core.load_discord_config()
    cfg["scope"] = "legacy"
    return jsonify(cfg)

@app.route("/api/discord/save", methods=["POST"])
def api_discord_save():
    body = request.json or {}
    try:
        p = core_v10.get_active_profile()
        if p:
            import discord_v10
            discord_v10.save_config(p["id"], body)
            return jsonify({"success": True, "scope": "v10",
                            "profile_id": p["id"]})
    except Exception as e:
        print(f"[discord/save] v10 path error: {e}")
    core.save_discord_config(body)
    return jsonify({"success": True, "scope": "legacy"})

@app.route("/api/discord/test", methods=["POST"])
def api_discord_test():
    try:
        p = core_v10.get_active_profile()
        if p:
            import discord_v10
            ok = discord_v10.send_notification(
                p["id"],
                "🧪 Test message from Kellex Manager.",
                title="Test",
                color=0x3282ff,
            )
            return jsonify({"success": ok, "scope": "v10"})
    except Exception:
        pass
    ok = core.send_discord_notification(
        "🧪 Test message from Kellex Manager.",
        title="Test",
        color=0x3282ff,
    )
    return jsonify({"success": ok, "scope": "legacy"})

# ── WORLD SIZE ROUTE ──────────────────────────────────────────────────────────
@app.route("/api/world/sizes")
def api_world_sizes():
    """World folder sizes for the active managed profile.

    alpha22: when a v10 profile is active, returns sizes from the managed
    profile's server folder. Falls back to legacy core.get_world_sizes()
    when no v10 profile is active (preserves legacy install behavior).
    """
    try:
        p = core_v10.get_active_profile()
        if p:
            return jsonify(core_v10.get_world_sizes_v10(p["id"]))
    except Exception:
        pass
    return jsonify(core.get_world_sizes())

# ── BROADCAST RESTART ─────────────────────────────────────────────────────────
@app.route("/api/server/restart_warning", methods=["POST"])
def api_restart_warning():
    minutes = request.json.get("minutes", 5)
    return jsonify(core.broadcast_restart_warning(minutes))



@app.route("/api/modpacks/modlist", methods=["POST"])
def api_generate_modlist():
    """alpha23: per-profile modlist generation."""
    d          = request.json or {}
    output_dir = d.get("output_dir", "").strip() or None
    if output_dir and not os.path.isdir(output_dir):
        output_dir = None
    cfg = d.get("config", None)
    try:
        import features_v10
        p = core_v10.get_active_profile()
        if p:
            if cfg:
                features_v10.save_modpack_config(p["id"], cfg)
            return jsonify(features_v10.generate_modlist_md(p["id"], output_dir=output_dir))
    except Exception as e:
        print(f"[modpacks/modlist] v10 error: {e}")
    if cfg:
        core.save_modpack_config(cfg)
    return jsonify(core.generate_modlist_md(output_dir))


@app.route("/api/browse/folder", methods=["POST"])
def api_browse_folder():
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        path = filedialog.askdirectory(title="Select Folder")
        root.destroy()
        return jsonify({"path": path or None})
    except Exception as e:
        return jsonify({"path": None, "error": str(e)})


@app.route("/api/profiles/switch", methods=["POST"])
def api_profile_switch():
    """Alias for /api/profiles/activate — used by profile tab UI."""
    name = (request.json or {}).get("name", "")
    if not name:
        return jsonify({"success": False, "reason": "Missing name"})
    try:
        for p in core_v10.list_profiles():
            if p.get("name") == name:
                core_v10.set_active_profile_id(p["id"])
                return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})
    return jsonify({"success": False, "reason": "Profile not found"})


@app.route("/api/browse/file", methods=["POST"])
def api_browse_file():
    """Open a file-picker dialog. Accepts optional 'ext' to filter by extension."""
    try:
        ext = (request.json or {}).get("ext", "").strip().lower()
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        filetypes = []
        title = "Select File"
        if ext == "jar":
            title = "Select Server JAR"
            filetypes = [("JAR files", "*.jar"), ("All files", "*.*")]
        elif ext == "exe":
            title = "Select Java Executable"
            filetypes = [("Executables", "*.exe"), ("All files", "*.*")]
        else:
            filetypes = [("All files", "*.*")]
        path = filedialog.askopenfilename(title=title, filetypes=filetypes)
        root.destroy()
        return jsonify({"path": path or None})
    except Exception as e:
        return jsonify({"path": None, "error": str(e)})


@app.route("/api/players/online")
def api_players_online():
    """Return list of currently online players (live, from running server).

    alpha23: prefer v10 online tracker for the active profile."""
    try:
        try:
            p = core_v10.get_active_profile()
            if p:
                players = core_v10.get_v10_online_players(p["id"]) or []
                return jsonify({"players": [{"name": n} for n in players]})
        except Exception as e:
            print(f"[players/online] v10 error: {e}")
        players = core.get_online_players()
        result = []
        for p in players:
            if isinstance(p, dict):
                result.append(p)
            else:
                result.append({"name": str(p)})
        return jsonify({"players": result})
    except Exception as e:
        return jsonify({"players": [], "error": str(e)})


# ── MOD COMMANDS CATALOG ─────────────────────────────────────────────────────

@app.route("/api/mod-commands/catalog")
def api_mod_commands_catalog():
    """Return the full merged catalog (built-in + user) with a flag indicating source.

    alpha23: user catalog is per-profile via features_v10. Built-in catalog
    remains global (it's a static asset). Installed mod slugs come from
    the per-profile Modrinth scan."""
    try:
        import json as _json
        builtin = {}
        if os.path.exists(core.MOD_COMMANDS_BUILTIN_FILE):
            with open(core.MOD_COMMANDS_BUILTIN_FILE, "r", encoding="utf-8") as f:
                builtin = _json.load(f)

        user = {}
        installed = []
        uncovered = []
        try:
            import features_v10
            p = core_v10.get_active_profile()
            if p:
                user      = features_v10.load_user_mod_commands(p["id"])
                installed = features_v10.get_installed_mod_slugs(p["id"]).get("slugs", [])
                uncovered = features_v10.detect_uncovered_mods(p["id"])
        except Exception as e:
            print(f"[mod-commands/catalog] v10 error: {e}")

        # If v10 didn't supply, fall back to legacy
        if not user:
            user = core.load_user_mod_commands()
        if not installed:
            try:
                installed = list(core.get_installed_mod_slugs())
            except Exception:
                installed = []
        if not uncovered:
            try:
                uncovered = core.detect_uncovered_mods()
            except Exception:
                uncovered = []

        merged = {}
        for name, entry in builtin.items():
            merged[name] = {**entry, "source": "builtin"}
        for name, entry in user.items():
            merged[name] = {**entry, "source": "user"}
        return jsonify({
            "catalog":   merged,
            "installed": installed,
            "uncovered": uncovered,
        })
    except Exception as e:
        return jsonify({"catalog": {}, "installed": [], "uncovered": [], "error": str(e)})


@app.route("/api/mod-commands/user", methods=["GET"])
def api_mod_commands_user_get():
    """Return just the user-override file content.

    alpha23: per-profile via features_v10."""
    try:
        import features_v10
        p = core_v10.get_active_profile()
        if p:
            return jsonify(features_v10.load_user_mod_commands(p["id"]))
    except Exception as e:
        print(f"[mod-commands/user] v10 error: {e}")
    return jsonify(core.load_user_mod_commands())


@app.route("/api/mod-commands/user/save", methods=["POST"])
def api_mod_commands_user_save():
    """Replace the entire user-override file with the posted body.

    alpha23: per-profile via features_v10."""
    try:
        data = request.json or {}
        if not isinstance(data, dict):
            return jsonify({"success": False, "reason": "Body must be an object"})
        for name, entry in data.items():
            if not isinstance(entry, dict):
                return jsonify({"success": False, "reason": f"{name!r} entry must be an object"})
            if not entry.get("slug"):
                return jsonify({"success": False, "reason": f"{name!r} missing 'slug'"})
            cmds = entry.get("commands", [])
            if not isinstance(cmds, list):
                return jsonify({"success": False, "reason": f"{name!r} 'commands' must be a list"})
            for c in cmds:
                if not c.get("name") or not c.get("template"):
                    return jsonify({"success": False, "reason": f"{name!r} command missing name or template"})
        try:
            import features_v10
            p = core_v10.get_active_profile()
            if p:
                ok = features_v10.save_user_mod_commands(p["id"], data)
                return jsonify({"success": bool(ok)})
        except Exception as e:
            print(f"[mod-commands/user/save] v10 error: {e}")
        ok = core.save_user_mod_commands(data)
        return jsonify({"success": bool(ok)})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/mod-commands/user/upsert", methods=["POST"])
def api_mod_commands_user_upsert():
    """Add or replace a single mod entry in the user override file.

    alpha23: per-profile via features_v10.
    Body: {"name": display_name, "slug": slug, "commands": [...]}"""
    try:
        body = request.json or {}
        name = (body.get("name") or "").strip()
        slug = (body.get("slug") or "").strip()
        cmds = body.get("commands", [])
        if not name:
            return jsonify({"success": False, "reason": "Display name required"})
        if not slug:
            return jsonify({"success": False, "reason": "Mod slug required"})
        if not isinstance(cmds, list):
            return jsonify({"success": False, "reason": "Commands must be a list"})
        for c in cmds:
            if not c.get("name") or not c.get("template"):
                return jsonify({"success": False, "reason": "Each command needs name and template"})
        try:
            import features_v10
            p = core_v10.get_active_profile()
            if p:
                current = features_v10.load_user_mod_commands(p["id"])
                current[name] = {"slug": slug, "commands": cmds}
                ok = features_v10.save_user_mod_commands(p["id"], current)
                return jsonify({"success": bool(ok)})
        except Exception as e:
            print(f"[mod-commands/user/upsert] v10 error: {e}")
        current = core.load_user_mod_commands()
        current[name] = {"slug": slug, "commands": cmds}
        ok = core.save_user_mod_commands(current)
        return jsonify({"success": bool(ok)})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/mod-commands/user/delete", methods=["POST"])
def api_mod_commands_user_delete():
    """Remove a single mod entry from the user override file.

    alpha23: per-profile via features_v10."""
    try:
        body = request.json or {}
        name = (body.get("name") or "").strip()
        if not name:
            return jsonify({"success": False, "reason": "Display name required"})
        try:
            import features_v10
            p = core_v10.get_active_profile()
            if p:
                current = features_v10.load_user_mod_commands(p["id"])
                if name in current:
                    del current[name]
                    ok = features_v10.save_user_mod_commands(p["id"], current)
                    return jsonify({"success": bool(ok)})
                return jsonify({"success": False, "reason": "Not found in user overrides"})
        except Exception as e:
            print(f"[mod-commands/user/delete] v10 error: {e}")
        current = core.load_user_mod_commands()
        if name in current:
            del current[name]
            ok = core.save_user_mod_commands(current)
            return jsonify({"success": bool(ok)})
        return jsonify({"success": False, "reason": "Not found in user overrides"})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/mod-commands/debug")
def api_mod_commands_debug():
    """Diagnostic endpoint: show what slugs are detected as installed vs what
    the catalog expects, so the user can spot mismatches."""
    try:
        installed = sorted(core.get_installed_mod_slugs())
        catalog = core.load_mod_commands_catalog()
        installed_norm = {core._normalize_slug(s): s for s in installed}

        matched = []
        unmatched_catalog = []
        for name, entry in catalog.items():
            primary = entry.get("slug")
            aliases = entry.get("aliases", []) or []
            candidates = [primary] + list(aliases)
            hit = None
            for c in candidates:
                norm = core._normalize_slug(c)
                if norm in installed_norm:
                    hit = installed_norm[norm]
                    break
            if hit:
                matched.append({
                    "category": name,
                    "matched_slug": hit,
                    "via": primary if core._normalize_slug(primary) == core._normalize_slug(hit) else "alias",
                    "command_count": len(entry.get("commands", [])),
                })
            else:
                unmatched_catalog.append({
                    "category": name,
                    "primary_slug": primary,
                    "aliases": aliases,
                })

        # Slugs installed but no catalog entry matched
        all_catalog_norms = set()
        for entry in catalog.values():
            for s in [entry.get("slug")] + (entry.get("aliases", []) or []):
                if s:
                    all_catalog_norms.add(core._normalize_slug(s))
        uncovered_installed = [s for s in installed
                               if core._normalize_slug(s) not in all_catalog_norms]

        return jsonify({
            "installed_slugs":      installed,
            "matched_categories":   matched,
            "uncovered_installed":  uncovered_installed,
            "unmatched_catalog":    unmatched_catalog,
        })
    except Exception as e:
        return jsonify({"error": str(e)})


@app.route("/api/app/version")
def api_app_version():
    """Return the app version. Also exposes a 'fresh_update' flag set
    when the version on disk differs from what was last seen — the UI
    uses this to show a one-time 'Updated to vX.Y.Z' confirmation.

    Also surfaces 'interrupted_update' if the kellex_updater left a lock
    file in this folder, indicating the previous update didn't finish."""
    current = getattr(core, "APP_VERSION", "unknown")
    fresh_update = False
    previous = None
    try:
        settings = core_v10._read_json(core_v10.APP_SETTINGS_FILE, default={})
        previous = settings.get("last_seen_version")
        if previous and previous != current:
            fresh_update = True
        if previous != current:
            # Stamp the new version so we don't keep showing the toast
            settings["last_seen_version"] = current
            core_v10._atomic_write_json(core_v10.APP_SETTINGS_FILE, settings)
    except Exception:
        pass

    # Check for an interrupted update — the updater writes this lock file
    # at the start of a copy and removes it at the end. If it's still here,
    # the previous update didn't finish. Files may be a mix of old and new.
    interrupted = False
    try:
        install_dir = os.path.dirname(os.path.abspath(__file__))
        lock_path = os.path.join(install_dir, "__update_in_progress.lock")
        if os.path.isfile(lock_path):
            interrupted = True
    except Exception:
        pass

    return jsonify({
        "version":              current,
        "fresh_update":         fresh_update,
        "previous":             previous,
        "interrupted_update":   interrupted,
    })


@app.route("/api/profiles/edit", methods=["POST"])
def api_profile_edit():
    """Edit a managed profile by name. Body: {target_name, updates: {...}}.
    If `updates.name` differs from `target_name`, the profile is renamed
    in place (folder id stays — only the display name changes).

    Allowed update fields are mapped onto the v10 profile.json structure:
      name           -> profile.name
      ram_min/max    -> profile.runtime.ram_min/max
      java_path      -> profile.runtime.java_path
      auto_restart   -> profile.runtime.auto_restart
      restart_delay  -> profile.runtime.restart_delay
      backup_dir     -> profile.backup_path
    Legacy-only fields (server_dir, server_jar, server_exe) are ignored —
    those are derived from the managed folder structure.
    """
    try:
        body = request.json or {}
        target_name = body.get("target_name")
        updates     = body.get("updates") or {}
        if not target_name:
            return jsonify({"success": False, "reason": "target_name required"})

        target_id = None
        for p in core_v10.list_profiles():
            if p.get("name") == target_name:
                target_id = p["id"]; break
        if target_id is None:
            return jsonify({"success": False, "reason": f"Profile '{target_name}' not found"})

        if core_v10.is_v10_server_running(target_id):
            return jsonify({"success": False, "reason": "Stop the server before editing this profile"})

        profile = core_v10.load_profile(target_id)
        if profile is None:
            return jsonify({"success": False, "reason": "Profile data missing"})

        # Apply allowed updates
        new_name = updates.get("name")
        if new_name and new_name != target_name:
            # Check no other profile already has this name
            for other in core_v10.list_profiles():
                if other["id"] != target_id and other.get("name") == new_name:
                    return jsonify({"success": False, "reason": f"Name '{new_name}' already in use"})
            profile["name"] = new_name

        rt = profile.get("runtime", {}) or {}
        if "ram_min" in updates:       rt["ram_min"]       = updates["ram_min"]
        if "ram_max" in updates:       rt["ram_max"]       = updates["ram_max"]
        if "java_path" in updates:     rt["java_path"]     = updates["java_path"]
        if "auto_restart" in updates:  rt["auto_restart"]  = bool(updates["auto_restart"])
        if "restart_delay" in updates: rt["restart_delay"] = int(updates["restart_delay"] or 10)
        profile["runtime"] = rt

        if "backup_dir" in updates and updates["backup_dir"]:
            profile["backup_path"] = updates["backup_dir"]
        elif "backup_dir" in updates and not updates["backup_dir"]:
            profile.pop("backup_path", None)

        core_v10.save_profile(profile)
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/profiles/copy", methods=["POST"])
def api_profile_copy():
    """Duplicate a managed profile under a new name. Body: {source_name, new_name}.
    Routes to v10's copy_v10_profile_async which copies the entire folder.
    """
    try:
        body = request.json or {}
        src  = body.get("source_name")
        dst  = (body.get("new_name") or "").strip()
        if not src or not dst:
            return jsonify({"success": False, "reason": "source_name and new_name required"})
        src_id = None
        for p in core_v10.list_profiles():
            if p.get("name") == src:
                src_id = p["id"]; break
        if src_id is None:
            return jsonify({"success": False, "reason": f"Source '{src}' not found"})
        for p in core_v10.list_profiles():
            if p.get("name") == dst:
                return jsonify({"success": False, "reason": f"Name '{dst}' already in use"})

        r = core_v10.copy_profile_async(src_id, dst, copy_world=True, copy_backups=False)
        if not r.get("started"):
            return jsonify({"success": False, "reason": r.get("reason", "Could not start copy")})
        # Legacy UI expects immediate success — the v10 copy is async. Return
        # success and let the user observe completion via the managed cards.
        return jsonify({"success": True, "async": True})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/profiles/delete", methods=["POST"])
def api_profile_delete():
    """Delete a managed profile by name. Cannot delete a running one."""
    try:
        body = request.json or {}
        name = body.get("name")
        if not name:
            return jsonify({"success": False, "reason": "name required"})
        target_id = None
        for p in core_v10.list_profiles():
            if p.get("name") == name:
                target_id = p["id"]; break
        if target_id is None:
            return jsonify({"success": False, "reason": f"Profile '{name}' not found"})
        if core_v10.is_v10_server_running(target_id):
            return jsonify({"success": False, "reason": "Stop the server before deleting this profile"})
        # Use synchronous folder delete — v10 has delete_profile_folder.
        # If we deleted the active one, set the next available one as active.
        was_active = (core_v10.get_active_profile_id() == target_id)
        try:
            core_v10.delete_profile_folder(target_id)
        except Exception as e:
            return jsonify({"success": False, "reason": str(e)})
        if was_active:
            remaining = core_v10.list_profiles()
            if remaining:
                try:
                    core_v10.set_active_profile_id(remaining[0]["id"])
                except Exception:
                    pass
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/server/props/open", methods=["POST"])
def api_props_open():
    """Open the active profile's server.properties file in the OS default editor.

    alpha24: route to the v10 active profile's server folder. Falls back to
    the legacy global path only if no v10 profile is active.
    """
    try:
        p = core_v10.get_active_profile()
        if p:
            return jsonify(core_v10.open_server_properties_v10(p["id"]))
    except Exception as e:
        print(f"[server/props/open] v10 error: {e}")
    try:
        path = os.path.join(core.SERVER_DIR(), "server.properties")
        if not os.path.exists(path):
            return jsonify({"success": False, "error": "server.properties not found at " + path})
        import sys, subprocess as _sp
        if sys.platform == "win32":
            os.startfile(path)
        elif sys.platform == "darwin":
            _sp.run(["open", path], check=False)
        else:
            _sp.run(["xdg-open", path], check=False)
        return jsonify({"success": True, "path": path})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)})


# ── BEDROCK PACK MANAGEMENT (alpha25 rewrite) ────────────────────────────────
#
# New pack subsystem with a rich per-profile index file. Every endpoint here
# routes to features_v10 — no legacy fallbacks remain. The legacy core.py
# Bedrock functions are dead code; this file does not call them.
#
# Endpoint summary:
#   GET  /api/packs/list                 — status incl. issues block
#   POST /api/packs/validate_upload      — extract + parse, return preview
#   POST /api/packs/install_validated    — commit a previously-validated tmpdir
#   POST /api/packs/cancel_validation    — discard a tmpdir without installing
#   POST /api/packs/enable               — enable/disable a pack on active world
#   POST /api/packs/reorder              — reorder enabled packs
#   POST /api/packs/rename               — set/clear display alias
#   POST /api/packs/delete               — delete by uuid (folder + index + world refs)
#   POST /api/packs/delete_addon         — delete an entire addon group
#   POST /api/packs/scan                 — rebuild the index from disk
#   POST /api/packs/cleanup_orphans      — remove ghost UUIDs from world JSONs

def _require_profile():
    """Helper: return active profile or None. Caller emits the error response."""
    try:
        return core_v10.get_active_profile()
    except Exception:
        return None


@app.route("/api/packs/list")
def api_packs_list():
    """List installed Bedrock packs + issues for the active profile."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"resource": [], "behavior": [],
                            "active_world": None, "worlds": [],
                            "issues": {"unregistered": [], "missing": [], "orphans": []}})
        return jsonify(features_v10.list_bedrock_packs(p["id"]))
    except Exception as e:
        print(f"[packs/list] error: {e}")
        return jsonify({"resource": [], "behavior": [],
                        "active_world": None, "worlds": [],
                        "issues": {"unregistered": [], "missing": [], "orphans": []},
                        "error": str(e)})


@app.route("/api/packs/validate_upload", methods=["POST"])
def api_packs_validate_upload():
    """Step 1 of install: upload + extract + parse + preview.

    Accepts a multipart file under field 'pack' (single) or 'packs' (first).
    Returns the preview structure described in features_v10.validate_pack_upload.
    Caller follows up with /api/packs/install_validated to commit, or
    /api/packs/cancel_validation to discard.
    """
    try:
        import features_v10, tempfile as _tf, os as _os
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        f = request.files.get("pack") or (request.files.getlist("packs") or [None])[0]
        if not f:
            return jsonify({"success": False, "reason": "No file uploaded"})
        fname = f.filename or "uploaded.mcpack"
        # Save to a temp file. validate_pack_upload reads it then extracts to
        # its own persistent tmpdir, so we delete the upload file after.
        tmp_path = _os.path.join(_tf.gettempdir(), "kellex_upload_" + fname)
        f.save(tmp_path)
        try:
            return jsonify(features_v10.validate_pack_upload(p["id"], tmp_path, fname))
        finally:
            try: _os.remove(tmp_path)
            except Exception: pass
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/packs/install_validated", methods=["POST"])
def api_packs_install_validated():
    """Step 2 of install: commit a validated tmpdir. Always cleans up the
    tmpdir, success or failure."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        body = request.json or {}
        tmpdir = body.get("tmpdir")
        source_file = body.get("source_file", "")
        if not tmpdir:
            return jsonify({"success": False, "reason": "tmpdir required"})
        return jsonify(features_v10.install_validated_packs(p["id"], tmpdir, source_file))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/packs/cancel_validation", methods=["POST"])
def api_packs_cancel_validation():
    """Discard a validation tmpdir without installing."""
    try:
        import features_v10
        body = request.json or {}
        tmpdir = body.get("tmpdir")
        if not tmpdir:
            return jsonify({"success": False, "reason": "tmpdir required"})
        return jsonify(features_v10.cancel_validation(tmpdir))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/packs/enable", methods=["POST"])
def api_packs_enable():
    """Enable or disable a pack on the active world (or a named world).
    Body: {uuid, enabled, world_name?}."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        body = request.json or {}
        uuid = body.get("uuid")
        enabled = bool(body.get("enabled"))
        world_name = body.get("world_name") or None
        if not uuid:
            return jsonify({"success": False, "reason": "uuid required"})
        return jsonify(features_v10.set_pack_enabled(p["id"], uuid, enabled, world_name))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/packs/reorder", methods=["POST"])
def api_packs_reorder():
    """Reorder enabled packs in a world's pack list.
    Body: {kind, ordered_uuids, world_name?}."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        body = request.json or {}
        kind = body.get("kind")
        ordered = body.get("ordered_uuids", [])
        world_name = body.get("world_name") or None
        return jsonify(features_v10.reorder_packs(p["id"], kind, ordered, world_name))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/packs/rename", methods=["POST"])
def api_packs_rename():
    """Set or clear the display alias for a pack.
    Body: {uuid, alias}. Empty alias clears."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        body = request.json or {}
        uuid = body.get("uuid")
        alias = body.get("alias", "")
        if not uuid:
            return jsonify({"success": False, "reason": "uuid required"})
        return jsonify(features_v10.set_pack_alias(p["id"], uuid, alias))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/packs/delete", methods=["POST"])
def api_packs_delete():
    """Permanently delete a pack by UUID. Removes folder, index entry, and
    every world enable reference. Body: {uuid}."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        body = request.json or {}
        uuid = body.get("uuid")
        if not uuid:
            return jsonify({"success": False, "reason": "uuid required"})
        return jsonify(features_v10.delete_pack(p["id"], uuid))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


def _open_in_os_file_explorer(path):
    """Cross-platform 'open this folder in the file manager' helper.

    Returns {success, path} or {success: False, error}. Caller is
    responsible for confirming the path is allowed BEFORE calling this —
    we don't enforce path restrictions here, just shell out to the OS.
    """
    import sys, subprocess as _sp
    try:
        if sys.platform == "win32":
            os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            _sp.run(["open", path], check=False)
        else:
            _sp.run(["xdg-open", path], check=False)
        return {"success": True, "path": path}
    except Exception as e:
        return {"success": False, "error": str(e)}


def _resolve_inside_profile(profile, relative_subpath):
    """Resolve a user-supplied relative path against the active profile's
    server folder and ensure the resolved path is genuinely inside it.

    Defense in depth: even though our UI never sends `..` segments, this
    endpoint takes user-controllable input. We resolve symlinks (realpath)
    and check the result is a descendant of the profile's server folder
    before letting the OS open it.

    Returns the absolute resolved path on success, or None if the path
    escapes the profile (or doesn't exist).
    """
    server_dir = os.path.join(core_v10.profile_folder(profile["id"]),
                              profile.get("server_relative", "server"))
    server_real = os.path.realpath(server_dir)
    target = os.path.realpath(os.path.join(server_real, relative_subpath))
    # Must be the server dir or strictly inside it
    if target != server_real and not target.startswith(server_real + os.sep):
        return None
    if not os.path.exists(target):
        return None
    return target


@app.route("/api/packs/open_folder", methods=["POST"])
def api_packs_open_folder():
    """Open the file explorer to a specific pack's folder.
    Body: {uuid}. The UUID is resolved to the pack's folder on disk via
    the per-profile pack index, never accepting an absolute path from
    the client."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        body = request.json or {}
        uuid = (body.get("uuid") or "").lower()
        if not uuid:
            return jsonify({"success": False, "reason": "uuid required"})
        # Look up the pack's folder + kind from the index
        index = features_v10._load_index(p)
        entry = (index.get("packs") or {}).get(uuid)
        if not entry:
            return jsonify({"success": False, "reason": "Pack not in index"})
        kind_dir = "behavior_packs" if entry.get("kind") == "behavior" else "resource_packs"
        rel = os.path.join(kind_dir, entry.get("folder", ""))
        target = _resolve_inside_profile(p, rel)
        if not target:
            return jsonify({"success": False, "reason": "Pack folder not found on disk"})
        return jsonify(_open_in_os_file_explorer(target))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/mods/inspect", methods=["POST"])
def api_mods_inspect():
    """Open a single mod jar and return a digest of what's in it.
    Body: {filename} — basename only, must resolve inside the active
    profile's mods/ directory.

    Returns the shape produced by mod_inspector.inspect_jar(): mod metadata,
    function commands, items/blocks/entities inferred from translation keys,
    plus a warnings list for anything we couldn't extract.

    Same path-validation rules as open_folder: basename only, no path
    separators, must resolve inside the profile's server folder."""
    try:
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        body = request.json or {}
        filename = (body.get("filename") or "").strip()
        if not filename:
            return jsonify({"success": False, "reason": "filename required"})
        if "/" in filename or "\\" in filename or filename in (".", ".."):
            return jsonify({"success": False, "reason": "filename must be a basename"})
        target = _resolve_inside_profile(p, os.path.join(server_types.mods_folder(p), filename))
        if not target:
            return jsonify({"success": False, "reason": f"Mod not found: {filename}"})
        import mod_inspector
        return jsonify(mod_inspector.inspect_jar(target))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/mods/open_folder", methods=["POST"])
def api_mods_open_folder():
    """Open the file explorer to a specific mod's containing folder, with
    the mod jar selected if possible. Body: {filename} — must be a basename
    only, no path separators, and must be a file directly inside the active
    profile's mods/ directory.

    Why select-the-file: on Windows we can do `explorer /select,<path>`
    which opens the folder with that file highlighted, which is much
    nicer than just opening the whole mods folder."""
    try:
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        body = request.json or {}
        filename = (body.get("filename") or "").strip()
        if not filename:
            # No filename — just open the mods folder itself
            target = _resolve_inside_profile(p, server_types.mods_folder(p))
            if not target:
                return jsonify({"success": False, "reason": "mods folder not found"})
            return jsonify(_open_in_os_file_explorer(target))
        # Reject any path separators or .. components
        if "/" in filename or "\\" in filename or filename in (".", ".."):
            return jsonify({"success": False, "reason": "filename must be a basename"})
        target = _resolve_inside_profile(p, os.path.join(server_types.mods_folder(p), filename))
        if not target:
            return jsonify({"success": False, "reason": f"Mod not found: {filename}"})
        # On Windows we can highlight the specific file in Explorer.
        # The /select flag is finicky: the path must be attached directly
        # to "/select," with no space, otherwise Explorer ignores it and
        # just opens the parent folder. We pass them as a single argument
        # rather than two. Also normalize path separators — Explorer
        # prefers backslashes even though Python can resolve either.
        import sys, subprocess as _sp
        try:
            if sys.platform == "win32":
                native = os.path.normpath(target)
                _sp.Popen(["explorer", f"/select,{native}"])
                return jsonify({"success": True, "path": native})
            else:
                # Other platforms: open the parent folder
                return jsonify(_open_in_os_file_explorer(os.path.dirname(target)))
        except Exception as e:
            return jsonify({"success": False, "error": str(e)})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/packs/delete_addon", methods=["POST"])
def api_packs_delete_addon():
    """Delete every pack in an addon group as a single operation.
    Body: {addon_group}."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        body = request.json or {}
        ag = body.get("addon_group")
        if not ag:
            return jsonify({"success": False, "reason": "addon_group required"})
        return jsonify(features_v10.delete_addon_group(p["id"], ag))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/packs/enable_addon", methods=["POST"])
def api_packs_enable_addon():
    """Enable or disable every pack in an addon group on the active world.
    Body: {addon_group, enabled: bool, world_name?}."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        body = request.json or {}
        ag = body.get("addon_group")
        if not ag:
            return jsonify({"success": False, "reason": "addon_group required"})
        enabled = bool(body.get("enabled"))
        world = body.get("world_name")
        return jsonify(features_v10.set_addon_group_enabled(
            p["id"], ag, enabled, world_name=world))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/packs/export_addon", methods=["POST"])
def api_packs_export_addon():
    """Export every pack in an addon group as a single .mcaddon archive.
    Body: {addon_group}. Returns: {success, filename, ...}."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        body = request.json or {}
        ag = body.get("addon_group")
        if not ag:
            return jsonify({"success": False, "reason": "addon_group required"})
        return jsonify(features_v10.export_addon_group(p["id"], ag))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/packs/export", methods=["POST"])
def api_packs_export():
    """Export a single installed pack as a .mcpack file. Body: {uuid}.
    The file lands under <profile>/exports/ and can be downloaded via
    /api/worlds/download_export?filename=<name>.mcpack (the download endpoint
    is shared between world and pack exports)."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        body = request.json or {}
        uuid = body.get("uuid")
        if not uuid:
            return jsonify({"success": False, "reason": "uuid required"})
        return jsonify(features_v10.export_bedrock_pack(p["id"], uuid.lower()))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


# ── CurseForge integration (1.0+) ──────────────────────────────────────────
# Per-user API key in app_settings.json; per-pack mod_id stored in the
# pack index. Updates flow: link → check → install. The check and install
# operations are explicit user actions; nothing polls automatically.

@app.route("/api/curseforge/status")
def api_cf_status():
    """Is a CurseForge API key configured?"""
    try:
        import cf_api
        return jsonify({"configured": cf_api.is_configured()})
    except Exception as e:
        return jsonify({"configured": False, "error": str(e)})


@app.route("/api/curseforge/set_key", methods=["POST"])
def api_cf_set_key():
    """Save (or clear) the CurseForge API key. Body: {api_key}.
    Empty string clears the saved key."""
    try:
        import cf_api
        body = request.json or {}
        key = (body.get("api_key") or "").strip()
        cf_api.configure(key)
        return jsonify({"success": True, "configured": cf_api.is_configured()})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/curseforge/test")
def api_cf_test():
    """Verify the saved API key works against the CurseForge API.
    Returns {ok: bool, game?, reason?}."""
    try:
        import cf_api
        return jsonify(cf_api.test_connection())
    except Exception as e:
        return jsonify({"ok": False, "reason": str(e)})


@app.route("/api/curseforge/search")
def api_cf_search():
    """Search CurseForge for Bedrock content. Query params:
        q              required, search string
        page_size      optional, max 20 (CurseForge's hard limit per page)
        index          optional, offset for pagination
        class_id       optional, filter to a CurseForge class
                       (6552=Addons, 6553=Maps, 6554=Texture Packs, etc)
        game_version   optional, Minecraft version filter (e.g. "1.20")
        hide_non_redist optional, "1" to drop mods whose author disabled distribution

    Returns: {success, results, query, raw_count, filtered_count, filter_method}.
    """
    try:
        import cf_api
        q = (request.args.get("q") or "").strip()
        if not q:
            return jsonify({"success": False, "reason": "q query param required"})
        try:
            page_size = max(1, min(20, int(request.args.get("page_size", "20"))))
        except ValueError:
            page_size = 20
        try:
            index = max(0, int(request.args.get("index", "0")))
        except ValueError:
            index = 0
        class_id = (request.args.get("class_id") or "").strip() or None
        if class_id:
            try:
                class_id = int(class_id)
            except ValueError:
                class_id = None
        game_version = (request.args.get("game_version") or "").strip() or None
        hide_non_redist = request.args.get("hide_non_redist") in ("1", "true", "yes")

        search_result = cf_api.search_bedrock(
            q,
            page_size=page_size,
            index=index,
            class_id=class_id,
            game_version=game_version,
            hide_non_redistributable=hide_non_redist,
        )
        results = search_result.get("results") or []
        # Trim each result to the fields the frontend needs.
        trimmed = []
        for m in results:
            trimmed.append({
                "id":            m.get("id"),
                "name":          m.get("name"),
                "slug":          m.get("slug"),
                "summary":       m.get("summary"),
                "download_count": m.get("downloadCount"),
                "website_url":   (m.get("links") or {}).get("websiteUrl"),
                "logo_url":      ((m.get("logo") or {}).get("thumbnailUrl")
                                  or (m.get("logo") or {}).get("url")),
                "authors":       [a.get("name") for a in (m.get("authors") or [])
                                  if a.get("name")],
                "date_modified": m.get("dateModified"),
                "categories":    [c.get("name") for c in (m.get("categories") or [])
                                  if c.get("name")][:3],
                "allow_distribution": m.get("allowModDistribution"),
            })
        return jsonify({
            "success":        True,
            "results":        trimmed,
            "query":          q,
            "raw_count":      search_result.get("raw_count", 0),
            "filtered_count": search_result.get("filtered_count", 0),
            "filter_method":  search_result.get("filter_method", "unknown"),
        })
    except cf_api.CurseForgeNotConfigured as e:
        return jsonify({"success": False, "reason": str(e), "configured": False})
    except cf_api.CurseForgeError as e:
        return jsonify({"success": False, "reason": str(e)})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/packs/install_from_curseforge", methods=["POST"])
def api_packs_install_from_curseforge():
    """Install a pack directly from a CurseForge project. Body: {mod_id,
    file_id?}. If file_id is omitted, installs the latest release.
    The new pack is auto-linked to the project for future update checks."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        body = request.json or {}
        mod_id = body.get("mod_id")
        file_id = body.get("file_id")
        if not mod_id:
            return jsonify({"success": False, "reason": "mod_id required"})
        try:
            mod_id = int(mod_id)
        except (TypeError, ValueError):
            return jsonify({"success": False, "reason": "mod_id must be an integer"})
        file_id_int = None
        if file_id:
            try:
                file_id_int = int(file_id)
            except (TypeError, ValueError):
                return jsonify({"success": False, "reason": "file_id must be an integer"})
        return jsonify(features_v10.install_from_curseforge(p["id"], mod_id, file_id_int))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/packs/link_curseforge", methods=["POST"])
def api_packs_link_curseforge():
    """Link an installed pack to a CurseForge project.
    Body: {uuid, mod_input}. mod_input can be a numeric project ID or
    a CurseForge URL containing a slug."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        body = request.json or {}
        uuid = (body.get("uuid") or "").lower()
        mod_input = body.get("mod_input")
        if not uuid:
            return jsonify({"success": False, "reason": "uuid required"})
        if not mod_input:
            return jsonify({"success": False, "reason": "mod_input required (ID or URL)"})
        return jsonify(features_v10.link_pack_to_curseforge(p["id"], uuid, mod_input))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/packs/unlink_curseforge", methods=["POST"])
def api_packs_unlink_curseforge():
    """Remove a pack's CurseForge link. Body: {uuid}."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        body = request.json or {}
        uuid = (body.get("uuid") or "").lower()
        if not uuid:
            return jsonify({"success": False, "reason": "uuid required"})
        return jsonify(features_v10.unlink_pack_from_curseforge(p["id"], uuid))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/packs/check_update", methods=["POST"])
def api_packs_check_update():
    """Check a linked pack against CurseForge for newer versions.
    Body: {uuid}. Returns {success, has_update, latest_name, ...}."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        body = request.json or {}
        uuid = (body.get("uuid") or "").lower()
        if not uuid:
            return jsonify({"success": False, "reason": "uuid required"})
        return jsonify(features_v10.check_pack_update(p["id"], uuid))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/packs/check_all_updates", methods=["POST"])
def api_packs_check_all_updates():
    """Check every linked pack for updates. No body required.
    Returns {success, checked, with_updates, errors, results, summary}."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        return jsonify(features_v10.bulk_check_pack_updates(p["id"]))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/packs/install_update", methods=["POST"])
def api_packs_install_update():
    """Download and install the latest version of a linked pack.
    Body: {uuid}. If the mod can't be downloaded due to author opt-out,
    returns {success: False, needs_manual: True, website_url}."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        body = request.json or {}
        uuid = (body.get("uuid") or "").lower()
        if not uuid:
            return jsonify({"success": False, "reason": "uuid required"})
        return jsonify(features_v10.install_pack_update(p["id"], uuid))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/packs/scan", methods=["POST"])
def api_packs_scan():
    """Rebuild the pack index from disk. Picks up packs added/removed outside
    the manager."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        return jsonify(features_v10.scan_packs(p["id"]))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/packs/cleanup_orphans", methods=["POST"])
def api_packs_cleanup_orphans():
    """Remove orphan UUIDs (UUIDs in world JSONs with no corresponding pack)."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        return jsonify(features_v10.cleanup_orphan_world_refs(p["id"]))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


# ── BEDROCK EXPERIMENTS EDITOR (alpha26) ─────────────────────────────────────
#
# Three endpoints power the World Setup section inside the Packs tab:
#   GET  /api/experiments/read         — current state for active world
#   POST /api/experiments/write        — apply changes (mandatory backup)
#   GET  /api/experiments/recommended  — what packs need based on capabilities

@app.route("/api/experiments/read")
def api_experiments_read():
    """Return the active world's current experiment toggles, the full
    catalog of editable experiments, and any unknown keys present in the file."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        return jsonify(features_v10.read_world_experiments(p["id"]))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/experiments/write", methods=["POST"])
def api_experiments_write():
    """Apply a new experiments state to the active world's level.dat.
    Body: {experiments: {key: bool, ...}, create_backup: bool (default True)}."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        body = request.json or {}
        experiments = body.get("experiments") or {}
        create_backup = body.get("create_backup", True)
        return jsonify(features_v10.write_world_experiments(
            p["id"], experiments, create_backup=bool(create_backup)))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/experiments/recommended")
def api_experiments_recommended():
    """Return the experiments recommended for the user's installed packs."""
    try:
        import features_v10
        p = _require_profile()
        if not p:
            return jsonify({"recommended": {}, "catalog": []})
        return jsonify(features_v10.recommended_experiments_for_profile(p["id"]))
    except Exception as e:
        return jsonify({"recommended": {}, "error": str(e)})


@app.route("/api/worlds/list")
def api_worlds_list():
    """List Bedrock worlds for the active profile."""
    try:
        import features_v10
        p = core_v10.get_active_profile()
        if not p:
            return jsonify({"worlds": [], "active": None})
        return jsonify(features_v10.list_bedrock_worlds(p["id"]))
    except Exception as e:
        return jsonify({"worlds": [], "active": None, "error": str(e)})


@app.route("/api/worlds/upload_mcworld", methods=["POST"])
def api_worlds_upload_mcworld():
    """Upload a .mcworld file. Installs alongside existing worlds; does NOT
    auto-switch. Server must be stopped."""
    try:
        import features_v10, tempfile as _tempfile, os as _os
        p = core_v10.get_active_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        f = request.files.get("mcworld") or request.files.get("file")
        if not f:
            return jsonify({"success": False, "reason": "No file uploaded"})
        fname = f.filename or "uploaded.mcworld"
        if not (fname.lower().endswith(".mcworld") or fname.lower().endswith(".zip")):
            return jsonify({"success": False,
                            "reason": "Expected a .mcworld or .zip file"})
        # Save to a temp file, then hand off to features_v10
        tmp_path = _os.path.join(_tempfile.gettempdir(), "kellex_mcworld_" + fname)
        f.save(tmp_path)
        try:
            r = features_v10.install_mcworld(p["id"], tmp_path)
        finally:
            try: _os.remove(tmp_path)
            except Exception: pass
        return jsonify(r)
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/worlds/switch", methods=["POST"])
def api_worlds_switch():
    """Switch the active world (updates level-name in server.properties).
    Mandatory pre-switch backup. Server must be stopped.
    Body: {world_folder: '<folder name>'}"""
    try:
        import features_v10
        body = request.json or {}
        folder = body.get("world_folder")
        if not folder:
            return jsonify({"success": False, "reason": "world_folder required"})
        p = core_v10.get_active_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        return jsonify(features_v10.switch_bedrock_world(p["id"], folder))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/worlds/export", methods=["POST"])
def api_worlds_export():
    """Export a world as a .mcworld file. Server must be stopped.
    Body: {world_folder: '<folder name>'} — if omitted, exports the active world.
    Returns: {success, path, filename, name, size_bytes, file_count} on success.
    The file is saved under <profile>/exports/ and can be downloaded via
    /api/worlds/download_export?filename=<name>."""
    try:
        import features_v10
        body = request.json or {}
        folder = body.get("world_folder")  # optional; defaults to active world
        p = core_v10.get_active_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        return jsonify(features_v10.export_mcworld(p["id"], folder))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/worlds/download_export")
def api_worlds_download_export():
    """Download a previously exported file from <profile>/exports/ by filename.
    Accepts .mcworld (world export) and .mcpack (pack export). No traversal."""
    try:
        from flask import send_file, abort
        filename = request.args.get("filename", "")
        if not filename or "/" in filename or "\\" in filename or filename.startswith("."):
            return abort(400)
        lower = filename.lower()
        if not (lower.endswith(".mcworld") or lower.endswith(".mcpack")
                or lower.endswith(".mcaddon")):
            return abort(400)
        p = core_v10.get_active_profile()
        if not p:
            return abort(404)
        exports_dir = os.path.join(core_v10.profile_folder(p["id"]), "exports")
        full_path = os.path.join(exports_dir, filename)
        if not os.path.isfile(full_path):
            return abort(404)
        return send_file(full_path, as_attachment=True,
                         download_name=filename,
                         mimetype="application/octet-stream")
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)}), 500


@app.route("/api/worlds/delete", methods=["POST"])
def api_worlds_delete():
    """Delete a world folder. Active world is protected."""
    try:
        import features_v10
        body = request.json or {}
        folder = body.get("world_folder")
        if not folder:
            return jsonify({"success": False, "reason": "world_folder required"})
        p = core_v10.get_active_profile()
        if not p:
            return jsonify({"success": False, "reason": "No active profile"})
        return jsonify(features_v10.delete_bedrock_world(p["id"], folder))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/setup/mc_versions")
def api_setup_mc_versions():
    loader = request.args.get("loader") or "fabric"
    try:
        return jsonify({"versions": server_types.list_versions(loader)})
    except Exception as e:
        return jsonify({"versions": [], "reason": str(e)})


@app.route("/api/setup/detect_java")
def api_setup_detect_java():
    # Java's first run on a slow PC can outlast core's 5 seconds. The second is quick.
    return jsonify({"javas": core.detect_java_installs() or core.detect_java_installs()})


@app.route("/api/setup/install_progress")
def api_setup_install_progress():
    return jsonify(core.get_setup_progress())


@app.route("/api/setup/skip", methods=["POST"])
def api_setup_skip():
    """Mark setup as explicitly skipped — / will no longer redirect to /setup
    even though no profiles exist yet."""
    try:
        core.mark_setup_skipped()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/backups/schedule")
def api_backup_schedule():
    """Return backup schedule status for all profiles.

    alpha24: v10-only via scheduler_v10. The legacy schedule was removed."""
    out = []
    try:
        import scheduler_v10
        for s in scheduler_v10.get_status_all():
            out.append({
                "profile":        s.get("profile_name"),
                "profile_id":     s.get("profile_id"),
                "interval_hours": s.get("interval_hours") or 0,
                "retention":      s.get("retention"),
                "last_backup":    s.get("last_success"),
                "next_due_in_h":  s.get("next_due_in_h"),
                "nightly_time":   s.get("nightly_time"),
                "nightly_update": s.get("nightly_update"),
                "last_job":       s.get("last_job"),
            })
    except Exception as e:
        print(f"[backups/schedule] v10 status failed: {e}")
    return jsonify({"profiles": out})


@app.route("/api/backups/schedule/set", methods=["POST"])
def api_backup_schedule_set():
    """Set backup interval + retention.

    alpha24: v10-only. Accepts profile (name) or profile_id for lookup.
    Body: {profile|profile_id, interval_hours, retention}. With nightly_time ("HH:MM", or ""
    for off) and nightly_update, also sets the nightly backup.
    """
    try:
        import scheduler_v10
        body = request.json or {}
        profile_name = body.get("profile")
        profile_id   = body.get("profile_id")

        target_id = None
        if profile_id and core_v10.load_profile(profile_id) is not None:
            target_id = profile_id
        elif profile_name:
            for p in (core_v10.list_profiles() or []):
                if p.get("name") == profile_name:
                    target_id = p["id"]
                    break

        if target_id is None:
            return jsonify({"success": False,
                            "reason": f"Profile not found: {profile_name or profile_id!r}"})

        r = scheduler_v10.set_schedule(
            target_id,
            body.get("interval_hours", 0),
            body.get("retention", 7),
        )
        if "error" not in r and "nightly_time" in body:
            r = scheduler_v10.set_nightly(target_id, str(body["nightly_time"] or ""), body.get("nightly_update") is True)
        if "error" in r:
            return jsonify({"success": False, "reason": r["error"]})
        return jsonify({"success": True, "status": r})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/updates/digest")
def api_updates_digest():
    """Cached summary of available mod updates for the active profile.
    Returns None for Bedrock profiles.

    alpha23: prefers per-profile digest via features_v10. Falls back to
    legacy when no v10 profile is active.
    """
    try:
        import features_v10
        p = core_v10.get_active_profile()
        if p:
            return jsonify({"digest": features_v10.get_update_digest(p["id"])})
    except Exception as e:
        print(f"[updates/digest] v10 error: {e}")
    try:
        digest = core.get_update_digest()
        return jsonify({"digest": digest})
    except Exception as e:
        return jsonify({"digest": None, "error": str(e)})


@app.route("/api/restart/schedule")
def api_restart_schedule():
    """Return restart schedule status for all v10 profiles.

    alpha24: per-profile via scheduler_v10. The legacy implementation is
    gone; v10 is the only path."""
    try:
        import scheduler_v10
        out = []
        for s in scheduler_v10.get_restart_status_all():
            out.append({
                "profile":         s.get("profile_name"),
                "profile_id":      s.get("profile_id"),
                "interval_hours":  s.get("interval_hours") or 0,
                "warning_minutes": s.get("warning_minutes"),
                "last_restart":    s.get("last_restart"),
                "next_due_in_h":   s.get("next_due_in_h"),
            })
        return jsonify({"profiles": out})
    except Exception as e:
        return jsonify({"profiles": [], "error": str(e)})


@app.route("/api/restart/schedule/set", methods=["POST"])
def api_restart_schedule_set():
    """Set restart_interval_hours and restart_warning_minutes on a profile.

    alpha24: per-profile via scheduler_v10. Accepts either profile_id or
    profile (name) for lookup.
    Body: {profile|profile_id, interval_hours, warning_minutes}."""
    try:
        import scheduler_v10
        body = request.json or {}
        profile_name = body.get("profile")
        profile_id   = body.get("profile_id")

        target_id = None
        if profile_id and core_v10.load_profile(profile_id) is not None:
            target_id = profile_id
        elif profile_name:
            for p in (core_v10.list_profiles() or []):
                if p.get("name") == profile_name:
                    target_id = p["id"]
                    break

        if target_id is None:
            return jsonify({"success": False,
                            "reason": f"Profile not found: {profile_name or profile_id!r}"})

        r = scheduler_v10.set_restart_schedule(
            target_id,
            body.get("interval_hours", 0),
            body.get("warning_minutes", 5),
        )
        if "error" in r:
            return jsonify({"success": False, "reason": r["error"]})
        return jsonify({"success": True, "status": r})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/player_site/config")
def api_player_site_config():
    """Return the current Player Site configuration.

    alpha23: per-profile via features_v10."""
    try:
        import features_v10
        p = core_v10.get_active_profile()
        if p:
            return jsonify(features_v10.load_player_site_config(p["id"]))
    except Exception as e:
        print(f"[player_site/config] v10 error: {e}")
    try:
        return jsonify(core.load_player_site_config())
    except Exception as e:
        return jsonify({"error": str(e)})


@app.route("/api/player_site/config/save", methods=["POST"])
def api_player_site_config_save():
    """Save player site configuration.

    alpha23: per-profile via features_v10."""
    try:
        body = request.json or {}
        try:
            import features_v10
            p = core_v10.get_active_profile()
            if p:
                # Merge body over current saved config
                current = features_v10.load_player_site_config(p["id"])
                for k, v in body.items():
                    current[k] = v
                r = features_v10.save_player_site_config(p["id"], current)
                r["config"] = current
                return jsonify(r)
        except Exception as e:
            print(f"[player_site/config/save] v10 error: {e}")
        existing = core.load_player_site_config()
        for k, v in body.items():
            existing[k] = v
        ok = core.save_player_site_config(existing)
        return jsonify({"success": ok, "config": existing})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/player_site/generate", methods=["POST"])
def api_player_site_generate():
    """Generate index.html and return path information.

    alpha23: per-profile via features_v10."""
    try:
        import features_v10
        p = core_v10.get_active_profile()
        if p:
            return jsonify(features_v10.generate_player_site(p["id"]))
    except Exception as e:
        print(f"[player_site/generate] v10 error: {e}")
    try:
        return jsonify(core.generate_player_site())
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/player_site/reveal", methods=["POST"])
def api_player_site_reveal():
    """Open the player_site output folder in the OS file manager.

    alpha23: per-profile via features_v10."""
    try:
        import features_v10
        p = core_v10.get_active_profile()
        if p:
            return jsonify(features_v10.reveal_player_site_folder(p["id"]))
    except Exception as e:
        print(f"[player_site/reveal] v10 error: {e}")
    try:
        return jsonify(core.reveal_player_site_folder())
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})




@app.route("/api/backups/reveal", methods=["POST"])
def api_backups_reveal():
    """Open the backup folder (or a specific backup) in the OS file manager."""
    try:
        body = request.json or {}
        path = body.get("path") or None
        p = core_v10.get_active_profile()
        if p is None:
            return jsonify({"success": False, "reason": "No active profile"})
        if not path:
            # Default to the profile's backup folder
            path = p.get("backup_path") or os.path.join(core_v10.profile_folder(p["id"]), "backups")
            # Create it on the fly if it doesn't exist so File Explorer has somewhere to open
            try: os.makedirs(path, exist_ok=True)
            except OSError: pass
        if not os.path.exists(path):
            return jsonify({"success": False, "reason": f"Path not found: {path}"})
        import sys, subprocess as _sp
        if sys.platform == "win32":
            os.startfile(path)
        elif sys.platform == "darwin":
            _sp.run(["open", path], check=False)
        else:
            _sp.run(["xdg-open", path], check=False)
        return jsonify({"success": True, "path": path})
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/backups/root")
def api_backups_root():
    """Return the resolved backup root folder path for the active managed profile."""
    try:
        p = core_v10.get_active_profile()
        if p is None:
            return jsonify({"path": ""})
        path = p.get("backup_path") or os.path.join(core_v10.profile_folder(p["id"]), "backups")
        return jsonify({"path": path})
    except Exception as e:
        return jsonify({"path": "", "error": str(e)})


# ── LEGACY DATA CLEANUP (1.0) ──────────────────────────────────────────────
# Older Kellex versions wrote a handful of JSON files into the per-user
# app config folder alongside what v10 uses. Those files are no longer read
# by any v10 code path but they linger on disk and clutter %APPDATA%. These
# endpoints let the user scan for them and delete the ones they pick.
#
# Critical: we ONLY consider files inside USER_DATA_DIR (the per-user config
# folder), never the workspace. The workspace is the user's profile data and
# is not touched.

# Files known to be legacy. The list is conservative — anything not on this
# list is left alone, even if it looks unfamiliar, because forward-compat
# means we might add new files later that an older build doesn't know about.
_LEGACY_USER_DATA_FILES = [
    ("profiles.json",          "Legacy single-profile config (v9.x)"),
    ("active_profile.json",    "Legacy active-profile pointer (v9.x; v10 uses active_profile_v10.json)"),
    ("modpack_config.json",    "Legacy global modpack config (now per-profile)"),
    ("modpack_state.json",     "Legacy global modpack drag state (now per-profile)"),
    ("last_scan_cache.json",   "Legacy global Modrinth scan cache (now per-profile)"),
    ("mod_commands_user.json", "Legacy global user-command catalog (now per-profile)"),
    ("player_history.json",    "Legacy global player history (now per-profile)"),
    ("player_site_config.json","Legacy global player site config (now per-profile)"),
    ("backup_schedule.json",   "Legacy global backup schedule (now per-profile)"),
]


@app.route("/api/legacy/scan")
def api_legacy_scan():
    """Scan USER_DATA_DIR for legacy files we know are unused in v10.
    Returns a list of {name, description, path, size_bytes, modified} entries
    for each one found. Does not delete anything."""
    try:
        found = []
        for fname, desc in _LEGACY_USER_DATA_FILES:
            fpath = os.path.join(core.USER_DATA_DIR, fname)
            if os.path.isfile(fpath):
                try:
                    st = os.stat(fpath)
                    found.append({
                        "name":        fname,
                        "description": desc,
                        "path":        fpath,
                        "size_bytes":  st.st_size,
                        "modified":    int(st.st_mtime),
                    })
                except OSError:
                    pass
        return jsonify({
            "user_data_dir": core.USER_DATA_DIR,
            "files":         found,
        })
    except Exception as e:
        return jsonify({"files": [], "error": str(e)})


@app.route("/api/legacy/cleanup", methods=["POST"])
def api_legacy_cleanup():
    """Delete the named legacy files from USER_DATA_DIR. Only files in our
    known legacy list are considered — anything else is rejected even if
    requested. Body: {names: ["profiles.json", ...]}."""
    try:
        body = request.json or {}
        names = body.get("names") or []
        if not isinstance(names, list):
            return jsonify({"success": False, "reason": "names must be a list"})
        allowed = {fname for fname, _ in _LEGACY_USER_DATA_FILES}
        deleted = []
        skipped = []
        for n in names:
            if not isinstance(n, str):
                continue
            if n not in allowed:
                skipped.append({"name": n, "reason": "not in legacy list"})
                continue
            fpath = os.path.join(core.USER_DATA_DIR, n)
            if not os.path.isfile(fpath):
                skipped.append({"name": n, "reason": "not present"})
                continue
            try:
                os.remove(fpath)
                deleted.append(n)
                print(f"[legacy/cleanup] deleted {fpath}")
            except OSError as e:
                skipped.append({"name": n, "reason": str(e)})
        return jsonify({
            "success": True,
            "deleted": deleted,
            "skipped": skipped,
        })
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


# ── SERVER HEALTH CHECK (1.0) ──────────────────────────────────────────────
# Static config analysis. Reads server.properties, level.dat, pack JSONs and
# returns a structured report of issues the user should know about BEFORE
# starting the server. Complements analyze_error which works on log text.

@app.route("/api/health/check")
def api_health_check():
    """Run the static health check against the active managed profile.
    Returns a structured report: see analyzer_v1.run_health_check() for shape."""
    try:
        import analyzer_v1
        # profile_id optional via ?profile_id=...; defaults to active
        pid = request.args.get("profile_id") or None
        return jsonify(analyzer_v1.run_health_check(pid))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/backups/metadata", methods=["POST"])
def api_backups_metadata():
    """Return metadata for a specific backup folder. Body: {"path": "..."}."""
    try:
        body = request.json or {}
        path = body.get("path")
        if not path:
            return jsonify({"error": "path required"})
        return jsonify(core.read_backup_metadata(path))
    except Exception as e:
        return jsonify({"error": str(e)})


@app.route("/api/backups/restore", methods=["POST"])
def api_backups_restore():
    """Restore a backup.

    Legacy body: {path, mode, skip_safety_backup}.
    v10 body:    {backup_name, mode} — restores the named backup from the
                                  active profile's backup folder. Mode is
                                  "world_only" (default) or "full".
    Both paths refuse if the server is running.
    """
    try:
        body = request.json or {}
        backup_name = body.get("backup_name")
        path        = body.get("path")
        mode        = body.get("mode", "world_only")
        skip        = bool(body.get("skip_safety_backup", False))

        # v10 path: prefer if active profile + backup_name supplied, OR if
        # path was supplied but turns out to be inside the active profile's
        # backup folder (frontend sometimes sends path instead of name).
        try:
            p = core_v10.get_active_profile()
            if p:
                # Translate path -> backup_name if backup_name not given
                if not backup_name and path:
                    backup_name = os.path.basename(path)
                if backup_name:
                    return jsonify(core_v10.restore_v10_backup(p["id"], backup_name, mode=mode))
        except Exception as e:
            print(f"[backups/restore] v10 error: {e}")

        # Legacy fallback
        if not path:
            return jsonify({"success": False, "reason": "path or backup_name required"})
        if mode not in ("world_only", "full"):
            return jsonify({"success": False, "reason": "mode must be 'world_only' or 'full'"})
        return jsonify(core.restore_backup(path, mode=mode, skip_safety_backup=skip))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/backups/safety_list")
def api_backups_safety_list():
    """List the .kellex_pre_restore_* safety folders in the active server dir."""
    try:
        return jsonify(core.list_pre_restore_safety_backups())
    except Exception as e:
        return jsonify([])


@app.route("/api/backups/safety_reveal", methods=["POST"])
def api_backups_safety_reveal():
    """Open a .kellex_pre_restore_* folder in the OS file manager."""
    try:
        body = request.json or {}
        return jsonify(core.reveal_safety_backup(body.get("path")))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/server/safe_stop", methods=["POST"])
def api_server_safe_stop():
    """Initiate a graceful stop with player warning + save-all flush.
    Body: {"warning_minutes": int}. Returns immediately; the actual stop
    runs in a background thread. Poll /api/server/safe_stop/status."""
    try:
        body = request.json or {}
        try:    warn = int(body.get("warning_minutes", 1))
        except Exception: warn = 1
        pid, err = _v10_active_id_or_error()
        if err: return err
        return jsonify(core_v10.safe_stop_v10_server(pid, warning_minutes=warn))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


@app.route("/api/server/safe_stop/status")
def api_server_safe_stop_status():
    """Whether a safe stop is currently in progress for the active profile."""
    try:
        p = core_v10.get_active_profile()
        return jsonify(core_v10.get_v10_safe_stop_status(p["id"]) if p else {"in_progress": False})
    except Exception as e:
        return jsonify({"in_progress": False, "error": str(e)})


@app.route("/api/players/lookup", methods=["POST"])
def api_players_lookup():
    """Look up a player profile via mcprofile.io.
    Body: {"edition": "java"|"bedrock", "mode": "username"|"uuid"|"gamertag"|"xuid"|"fuid", "query": "..."}.

    alpha23 note: this is genuinely global (Mojang / mcprofile.io don't vary
    by server profile), so it stays on the legacy core implementation. No
    per-profile rewrite needed.
    """
    try:
        body = request.json or {}
        return jsonify(core.lookup_player_profile(
            edition=body.get("edition", ""),
            mode=body.get("mode", ""),
            query=body.get("query", ""),
        ))
    except Exception as e:
        return jsonify({"success": False, "reason": str(e)})


# ─────────────────────────────────────────────────────────────────────────────
# v10 REBUILD — Phase 3 routes
#
# These routes serve the new managed-profile system. They live under /api/v10/
# to keep them visibly separated from the legacy API. The legacy v9.20.1
# functionality (everything above this comment) is unchanged.
#
# Phase 3 deliberately does NOT wire managed profiles into server start/stop,
# console, or backup operations. Managed profiles in this phase are inspectable
# and creatable (as stubs), but the "active server" concept stays a legacy thing.
# Phases 4-7 progressively integrate managed profiles into real operations.
# ─────────────────────────────────────────────────────────────────────────────

try:
    import core_v10
    _V10_AVAILABLE = True
except Exception as _v10_err:
    # If core_v10 can't be imported for any reason, the v10 routes simply
    # don't register. Legacy still works.
    print(f"[v10] core_v10 not loaded: {_v10_err}")
    _V10_AVAILABLE = False


if _V10_AVAILABLE:

    @app.route("/api/v10/workspace", methods=["GET"])
    def api_v10_workspace_get():
        """Return the current workspace status."""
        try:
            return jsonify({
                "configured":      core_v10.is_workspace_configured(),
                "workspace_path":  core_v10.get_workspace(),
                "default_suggestion": core_v10._platform_default_workspace(),
            })
        except Exception as e:
            return jsonify({"configured": False, "error": str(e)})

    @app.route("/api/v10/workspace", methods=["POST"])
    def api_v10_workspace_set():
        """Set the workspace path. Body: {path: str}."""
        body = request.json or {}
        path = body.get("path", "").strip()
        if not path:
            return jsonify({"success": False, "reason": "Path is required"})
        try:
            core_v10.set_workspace(path)
            return jsonify({"success": True, "workspace_path": path})
        except core_v10.WorkspaceError as e:
            return jsonify({"success": False, "reason": str(e)})
        except Exception as e:
            return jsonify({"success": False, "reason": f"Unexpected error: {e}"})

    @app.route("/api/v10/site_name", methods=["POST"])
    def api_v10_site_name():
        """Name the web pages. Body: {name: str}, empty for the usual one."""
        try:
            return jsonify({"success": True, "name": core_v10.set_site_name((request.json or {}).get("name"))})
        except (ValueError, OSError) as e:
            return jsonify({"success": False, "reason": str(e)})

    @app.route("/api/v10/rotation", methods=["GET", "POST"])
    def api_v10_rotation():
        """How many servers may run. Body: {most: int, 0 for no limit; address_of: a Bedrock profile id or ""}"""
        try:
            if request.method == "POST":
                body = request.json or {}
                rotation.save(body.get("most"), str(body.get("address_of") or ""))
            return jsonify({"success": True, **rotation.settings(),
                            "bedrock": [{"id": p["id"], "name": p["name"]} for p in core_v10.list_profiles_ordered() if p["type"] == "bedrock"]})
        except (ValueError, TypeError, OSError) as e:
            return jsonify({"success": False, "reason": str(e)})

    @app.route("/api/v10/connection", methods=["GET", "POST"])
    def api_v10_connection():
        """How friends join the selected server. Body: {via, address}, both "" to work it out."""
        p = core_v10.get_active_profile()
        if not p:
            return jsonify({"success": False, "reason": "Pick a server first"})
        try:
            if request.method == "POST":
                body = request.json or {}
                connection.save(p, str(body.get("via") or ""), str(body.get("address") or ""))
            return jsonify({"success": True, **connection.describe(p)})
        except (ValueError, OSError, core_v10.ProfileError) as e:
            return jsonify({"success": False, "reason": str(e)})

    @app.route("/api/v10/profiles/<profile_id>/switch", methods=["POST"])
    def api_v10_profile_switch_to(profile_id):
        """Stop the running server and start this one. Body: {warning_minutes}. Watch /job for the end."""
        minutes = (request.get_json(silent=True) or {}).get("warning_minutes", 0)
        if core_v10.load_profile(profile_id) is None or type(minutes) is not int or not 0 <= minutes <= 30:
            return jsonify({"success": False, "reason": "There is no such server"})
        problem = rotation.switch_async(profile_id, minutes)
        return jsonify({"success": not problem, "reason": problem})

    @app.route("/api/v10/profiles/<profile_id>/job")
    def api_v10_profile_job(profile_id):
        """What is being done to a server (backup, update, switch), and how the last one ended."""
        import scheduler_v10
        return jsonify({"busy": scheduler_v10.maintaining(profile_id), "last_job": scheduler_v10.last_maintenance(profile_id)})

    @app.route("/api/v10/import", methods=["POST"])
    def api_v10_import():
        """Bring over a whole Bedrock server. A form with `file` (a zip of its folder) and `name`."""
        import tempfile as _tempfile
        f = request.files.get("file")
        if not f:
            return jsonify({"success": False, "reason": "Pick a zip file"})
        try:
            with _tempfile.TemporaryDirectory(dir=core_v10.get_workspace()) as tmp:
                path = _os.path.join(tmp, "server.zip")
                f.save(path)
                profile, notes = import_server.import_server(path, request.form.get("name"))
            return jsonify({"success": True, "profile": profile, "notes": notes})
        except (ValueError, OSError) as e:
            return jsonify({"success": False, "reason": str(e)})

    @app.route("/api/v10/workspace/validate", methods=["POST"])
    def api_v10_workspace_validate():
        """Pre-validate a candidate workspace path (no side effects)."""
        body = request.json or {}
        path = body.get("path", "").strip()
        ok, reason = core_v10.validate_workspace_path(path)
        return jsonify({"ok": ok, "reason": reason})

    @app.route("/api/v10/create_folder", methods=["POST"])
    def api_v10_create_folder():
        """Create a new subfolder inside an existing folder. Used by the
        folder browser's 'New Folder' button.

        Body: {parent: str, name: str}

        Returns:
          {success: true, path: <new folder absolute path>}
          {success: false, reason: str}
        """
        import os as _os
        body = request.json or {}
        parent = (body.get("parent") or "").strip()
        name   = (body.get("name") or "").strip()

        if not parent:
            return jsonify({"success": False, "reason": "Parent folder is required"})
        if not name:
            return jsonify({"success": False, "reason": "Folder name is required"})
        if not _os.path.isabs(parent):
            return jsonify({"success": False, "reason": "Parent must be an absolute path"})
        if not _os.path.isdir(parent):
            return jsonify({"success": False, "reason": "Parent folder does not exist"})

        # Reject names that contain path separators or invalid filesystem chars
        bad_chars = set('/\\:*?"<>|')
        if any(c in bad_chars for c in name):
            return jsonify({"success": False, "reason": "Folder name contains invalid characters"})
        if name in (".", ".."):
            return jsonify({"success": False, "reason": "Invalid folder name"})

        new_path = _os.path.join(parent, name)
        if _os.path.exists(new_path):
            return jsonify({"success": False, "reason": "A folder or file with that name already exists"})

        try:
            _os.makedirs(new_path, exist_ok=False)
        except PermissionError:
            return jsonify({"success": False, "reason": "Permission denied"})
        except OSError as e:
            return jsonify({"success": False, "reason": f"Could not create folder: {e}"})

        return jsonify({"success": True, "path": new_path})

    @app.route("/api/v10/browse_folder", methods=["POST"])
    def api_v10_browse_folder():
        """Folder browser endpoint.

        Body: {path: str | null}
          - null or empty: returns a "roots" view (drives on Windows, home/root on POSIX)
          - absolute path: returns subfolders of that path

        Returns:
        {
          "path":     <absolute path of folder being shown, or null for roots view>,
          "parent":   <parent path, or null if at root>,
          "is_roots": <true if this is the roots view>,
          "writable": <whether the path is writable (only meaningful for non-roots)>,
          "entries":  [
            {"name": "folder-name", "path": "absolute path", "is_root": false}
          ]
        }
        """
        import os as _os
        import string as _string
        body = request.json or {}
        path = (body.get("path") or "").strip()

        # Roots view: when no path is given, show drives (Windows) or sensible
        # starting points (POSIX). Keep it simple — user can type a path to
        # navigate anywhere.
        if not path:
            entries = []
            if sys.platform == "win32":
                # Enumerate drive letters that actually exist
                for letter in _string.ascii_uppercase:
                    drive = f"{letter}:\\"
                    if _os.path.isdir(drive):
                        entries.append({"name": drive, "path": drive, "is_root": True})
                # Also offer Home as a shortcut
                home = _os.path.expanduser("~")
                if _os.path.isdir(home):
                    entries.append({"name": f"~ ({home})", "path": home, "is_root": False})
            else:
                # POSIX: just offer home and root
                home = _os.path.expanduser("~")
                if _os.path.isdir(home):
                    entries.append({"name": f"~ ({home})", "path": home, "is_root": False})
                if _os.path.isdir("/"):
                    entries.append({"name": "/", "path": "/", "is_root": True})
            return jsonify({
                "path":     None,
                "parent":   None,
                "is_roots": True,
                "writable": False,
                "entries":  entries,
            })

        # Resolve to absolute (in case the user typed a relative path)
        if not _os.path.isabs(path):
            return jsonify({"error": "Path must be absolute"}), 400

        # Existence check
        if not _os.path.isdir(path):
            return jsonify({"error": f"Not a directory: {path}"}), 400

        # Listing
        try:
            raw_entries = _os.listdir(path)
        except PermissionError:
            return jsonify({"error": "Permission denied", "path": path, "parent": _os.path.dirname(path), "entries": []}), 200
        except OSError as e:
            return jsonify({"error": str(e), "path": path, "parent": _os.path.dirname(path), "entries": []}), 200

        subfolders = []
        for entry in sorted(raw_entries, key=lambda s: s.lower()):
            # Skip hidden folders by default
            if entry.startswith("."):
                continue
            full = _os.path.join(path, entry)
            try:
                if _os.path.isdir(full) and not _os.path.islink(full):
                    subfolders.append({"name": entry, "path": full, "is_root": False})
            except OSError:
                # Symlink loops or broken entries — skip silently
                continue

        # Parent calc — handle drive roots on Windows so we don't go infinite
        parent = _os.path.dirname(path)
        if parent == path:  # we're at the filesystem root
            parent = None

        # Writability check (best-effort)
        try:
            writable = _os.access(path, _os.W_OK)
        except OSError:
            writable = False

        return jsonify({
            "path":     path,
            "parent":   parent,
            "is_roots": False,
            "writable": writable,
            "entries":  subfolders,
        })

    @app.route("/api/v10/profiles", methods=["GET"])
    def api_v10_profiles_list():
        """List managed profiles and any folders that look broken.

        Returns:
          {
            "profiles":  [profile dict, ...],
            "issues":    [{id, issue}, ...],
            "workspace_configured": bool,
          }
        """
        try:
            if not core_v10.is_workspace_configured():
                return jsonify({
                    "profiles":  [],
                    "issues":    [],
                    "workspace_configured": False,
                })
            return jsonify({
                "profiles":  [{**p, "ports": sorted(core_v10.server_ports(p))[:3]} for p in core_v10.list_profiles()],
                "issues":    core_v10.list_profile_issues(),
                "workspace_configured": True,
            })
        except Exception as e:
            return jsonify({
                "profiles":  [],
                "issues":    [],
                "workspace_configured": False,
                "error": str(e),
            })

    @app.route("/api/v10/profiles/<profile_id>", methods=["GET"])
    def api_v10_profiles_get(profile_id):
        """Return a single managed profile by id, or 404."""
        try:
            p = core_v10.load_profile(profile_id)
            if p is None:
                return jsonify({"success": False, "reason": "Not found"}), 404
            return jsonify({"success": True, "profile": p})
        except core_v10.ProfileError as e:
            return jsonify({"success": False, "reason": str(e)}), 400
        except Exception as e:
            return jsonify({"success": False, "reason": str(e)}), 500

    @app.route("/api/v10/profiles/<profile_id>", methods=["DELETE"])
    def api_v10_profiles_delete(profile_id):
        """Delete a managed profile.

        Body (optional): {confirm_name: str}

        For safety, the caller should pass `confirm_name` — must equal the
        profile's CURRENT display name. The frontend uses this to require
        the user to type the name before deletion. Backend-only callers can
        pass `force: true` to skip.

        Returns success/reason as usual.
        """
        body = request.json or {}
        confirm_name = (body.get("confirm_name") or "").strip()
        force = bool(body.get("force"))

        try:
            p = core_v10.load_profile(profile_id)
        except core_v10.ProfileError as e:
            return jsonify({"success": False, "reason": str(e)})

        if p is not None and not force:
            if not confirm_name:
                return jsonify({"success": False, "reason": "Confirmation name required"})
            if confirm_name != p["name"]:
                return jsonify({"success": False, "reason": "Confirmation name did not match the profile's name"})

        try:
            core_v10.delete_profile_folder(profile_id)
            return jsonify({"success": True})
        except core_v10.ProfileError as e:
            return jsonify({"success": False, "reason": str(e)})
        except Exception as e:
            return jsonify({"success": False, "reason": f"Unexpected error: {e}"})

    @app.route("/api/v10/profiles/<profile_id>/rename", methods=["POST"])
    def api_v10_profiles_rename(profile_id):
        """Rename a managed profile (changes display name only, folder name
        unchanged). Body: {name: str}."""
        body = request.json or {}
        name = (body.get("name") or "").strip()
        if not name:
            return jsonify({"success": False, "reason": "Name is required"})
        try:
            updated = core_v10.rename_profile(profile_id, name)
            return jsonify({"success": True, "profile": updated, "in_game": core_v10.name_in_game(profile_id)})
        except core_v10.ProfileError as e:
            return jsonify({"success": False, "reason": str(e)})
        except Exception as e:
            return jsonify({"success": False, "reason": f"Unexpected error: {e}"})

    @app.route("/api/v10/profiles/<profile_id>/details", methods=["GET"])
    def api_v10_profiles_details(profile_id):
        """Return a profile plus computed metrics (folder size, backup count).

        Used by the delete confirmation dialog to show what's at stake.
        Folder size can take a moment for big worlds; this is intentionally
        a separate endpoint so the profile list itself doesn't pay that cost.
        """
        import os as _os
        try:
            p = core_v10.load_profile(profile_id)
        except core_v10.ProfileError as e:
            return jsonify({"success": False, "reason": str(e)}), 400
        if p is None:
            return jsonify({"success": False, "reason": "Not found"}), 404

        folder = core_v10.profile_folder(profile_id)
        size_bytes = core_v10.get_folder_size_bytes(folder)
        backup_count = core_v10.get_backup_count(profile_id)
        return jsonify({
            "success":       True,
            "profile":       p,
            "folder":        folder,
            "size_bytes":    size_bytes,
            "backup_count":  backup_count,
        })

    # ── Copy ──────────────────────────────────────────────────────────────
    @app.route("/api/v10/profiles/<profile_id>/copy_start", methods=["POST"])
    def api_v10_profiles_copy_start(profile_id):
        """Kick off an async copy of a managed profile.

        Body:
        {
          "new_name":    "Kellex Creative",
          "copy_world":  true,        # if false, only profile.json + config files copy
          "copy_backups": true,       # if false, dest starts with no backups
          "backup_path": null | str   # optional backup_path override for dest
        }

        Returns:
        {
          "success": true,
          "started": true,
          "src_id":  "...",
        }

        The frontend polls /api/v10/copy/progress until done.
        On error after start, the partial dest folder is auto-cleaned by the worker.
        """
        body = request.json or {}
        new_name      = (body.get("new_name") or "").strip()
        copy_world    = bool(body.get("copy_world", False))
        copy_backups  = bool(body.get("copy_backups", False))
        backup_path   = body.get("backup_path") or None

        if not new_name:
            return jsonify({"success": False, "reason": "New name is required"})

        # Verify source exists
        try:
            src = core_v10.load_profile(profile_id)
        except core_v10.ProfileError as e:
            return jsonify({"success": False, "reason": str(e)})
        if src is None:
            return jsonify({"success": False, "reason": "Source profile not found"})

        # Refuse to overlap with another running copy
        pg = core_v10.get_copy_progress()
        if pg.get("running"):
            return jsonify({"success": False, "reason": "Another copy is already running"})

        r = core_v10.copy_profile_async(
            src_id=profile_id,
            new_name=new_name,
            copy_world=copy_world,
            copy_backups=copy_backups,
            dest_backup_path=backup_path,
        )
        if not r.get("started"):
            return jsonify({"success": False, "reason": r.get("reason", "Could not start copy")})

        return jsonify({"success": True, "started": True, "src_id": profile_id})

    @app.route("/api/v10/copy/progress", methods=["GET"])
    def api_v10_copy_progress():
        """Return the current copy progress (for the wizard to poll)."""
        return jsonify(core_v10.get_copy_progress())

    # ── Phase 7a: managed profile server lifecycle ────────────────────────
    @app.route("/api/v10/profiles/<profile_id>/start", methods=["POST"])
    def api_v10_profile_start(profile_id):
        """Start a managed profile's server."""
        # Even though we don't need a body, accept absent body gracefully
        _body = request.get_json(silent=True) or {}
        try:
            r = core_v10.start_v10_server(profile_id)
            return jsonify(r)
        except Exception as e:
            return jsonify({"success": False, "reason": f"Unexpected error: {e}"})

    @app.route("/api/v10/profiles/<profile_id>/stop", methods=["POST"])
    def api_v10_profile_stop(profile_id):
        """Stop a managed profile's server."""
        # silent=True so an empty body returns None instead of raising 400
        body = request.get_json(silent=True) or {}
        timeout = float(body.get("timeout", 30.0))
        try:
            r = core_v10.stop_v10_server(profile_id, timeout=timeout)
            return jsonify(r)
        except Exception as e:
            return jsonify({"success": False, "reason": f"Unexpected error: {e}"})

    @app.route("/api/v10/profiles/<profile_id>/status", methods=["GET"])
    def api_v10_profile_status(profile_id):
        """Return the current run-status of a managed profile."""
        try:
            s = core_v10.get_v10_server_status(profile_id)
            return jsonify({"success": True, **s})
        except Exception as e:
            return jsonify({"success": False, "reason": str(e)})

    @app.route("/api/v10/profiles/<profile_id>/console", methods=["GET"])
    def api_v10_profile_console(profile_id):
        """Return the tail of the console buffer for a managed profile."""
        max_lines = int(request.args.get("max_lines", 200))
        try:
            lines = core_v10.get_v10_console_lines(profile_id, max_lines=max_lines)
            return jsonify({"success": True, "lines": lines})
        except Exception as e:
            return jsonify({"success": False, "reason": str(e), "lines": []})

    @app.route("/api/v10/profiles/<profile_id>/console_input", methods=["POST"])
    def api_v10_profile_console_input(profile_id):
        body = request.get_json(silent=True) or {}
        cmd = (body.get("command") or "").strip()
        if not cmd:
            return jsonify({"success": False, "reason": "Empty command"})
        return jsonify(core_v10.send_v10_console_input(profile_id, cmd))

    @app.route("/api/v10/profiles/<profile_id>/backups", methods=["GET"])
    def api_v10_profile_backups_list(profile_id):
        return jsonify({"success": True, "backups": core_v10.list_v10_backups(profile_id)})

    @app.route("/api/v10/profiles/<profile_id>/backup_create", methods=["POST"])
    def api_v10_profile_backup_create(profile_id):
        r = core_v10.create_v10_backup_async(profile_id)
        if not r.get("started"):
            return jsonify({"success": False, "reason": r.get("reason", "Could not start")})
        return jsonify({"success": True, "started": True})

    @app.route("/api/v10/backup/progress", methods=["GET"])
    def api_v10_backup_progress():
        return jsonify(core_v10.get_v10_backup_progress())

    @app.route("/api/v10/profiles/<profile_id>/backup_restore", methods=["POST"])
    def api_v10_profile_backup_restore(profile_id):
        body = request.get_json(silent=True) or {}
        name = (body.get("backup_name") or "").strip()
        if not name:
            return jsonify({"success": False, "reason": "backup_name is required"})
        return jsonify(core_v10.restore_v10_backup(profile_id, name))

    @app.route("/api/v10/profiles/<profile_id>/backup_delete", methods=["POST"])
    def api_v10_profile_backup_delete(profile_id):
        body = request.get_json(silent=True) or {}
        name = (body.get("backup_name") or "").strip()
        if not name:
            return jsonify({"success": False, "reason": "backup_name is required"})
        return jsonify(core_v10.delete_v10_backup(profile_id, name))

    @app.route("/api/v10/profiles/<profile_id>/server_properties", methods=["GET"])
    def api_v10_profile_server_properties_get(profile_id):
        return jsonify(core_v10.get_v10_server_properties(profile_id))

    @app.route("/api/v10/profiles/<profile_id>/server_properties", methods=["POST"])
    def api_v10_profile_server_properties_set(profile_id):
        body = request.get_json(silent=True) or {}
        updates = body.get("updates") or {}
        if not isinstance(updates, dict):
            return jsonify({"success": False, "reason": "updates must be an object"})
        # Coerce values to strings — server.properties is text
        normalized = {str(k): str(v) for k, v in updates.items()}
        return jsonify(core_v10.set_v10_server_properties(profile_id, normalized))

    # ── Header focus + unified header (Phase 8 — Option A) ────────────────
    @app.route("/api/v10/header/focus", methods=["GET"])
    def api_v10_header_focus_get():
        return jsonify(core_v10.get_header_focus())

    @app.route("/api/v10/header/focus", methods=["POST"])
    def api_v10_header_focus_set():
        body = request.get_json(silent=True) or {}
        kind = body.get("kind")
        ident = body.get("id")
        if kind not in ("legacy", "v10"):
            return jsonify({"success": False, "reason": "kind must be 'legacy' or 'v10'"})
        try:
            core_v10.set_header_focus(kind, ident)
            # When the user picks a v10 tab, also set v10 active profile so
            # other v10 code (managed profile cards) reflects the choice.
            if kind == "v10" and ident:
                try:
                    core_v10.set_active_profile_id(ident)
                except Exception:
                    pass
            return jsonify({"success": True})
        except Exception as e:
            return jsonify({"success": False, "reason": str(e)})

    @app.route("/api/v10/header/profiles", methods=["GET"])
    def api_v10_header_profiles():
        """Return the unified list for the top tab bar:
        legacy profiles + managed profiles, with a kind marker.
        """
        # Legacy profiles (use core's existing helper)
        legacy = []
        try:
            for p in core.list_profiles():
                legacy.append({
                    "kind":  "legacy",
                    "id":    p.get("name"),       # legacy uses name as the id
                    "name":  p.get("name", ""),
                    "type":  p.get("type", "java-fabric"),
                })
        except Exception:
            pass
        # Managed profiles
        managed = []
        try:
            if core_v10.is_workspace_configured():
                for p in core_v10.list_profiles():
                    managed.append({
                        "kind":  "v10",
                        "id":    p["id"],
                        "name":  p.get("name", ""),
                        "type":  p.get("type", "java-fabric"),
                    })
        except Exception:
            pass
        focus = core_v10.get_header_focus()
        return jsonify({
            "success":  True,
            "legacy":   legacy,
            "managed":  managed,
            "focus":    focus,
        })

    @app.route("/api/v10/header/start", methods=["POST"])
    def api_v10_header_start():
        """Master Start button dispatcher. Routes to legacy or v10 based on
        the current header focus."""
        focus = core_v10.get_header_focus()
        if focus["kind"] == "v10" and focus.get("id"):
            return jsonify(core_v10.start_v10_server(focus["id"]))
        elif focus["kind"] == "legacy":
            # Fall through to legacy: call core.start_server() and report
            try:
                ok = core.start_server()
                return jsonify({"success": bool(ok), "reason": "" if ok else "Legacy start_server returned false"})
            except Exception as e:
                return jsonify({"success": False, "reason": str(e)})
        else:
            return jsonify({"success": False, "reason": "No profile selected in header"})

    @app.route("/api/v10/header/stop", methods=["POST"])
    def api_v10_header_stop():
        focus = core_v10.get_header_focus()
        if focus["kind"] == "v10" and focus.get("id"):
            return jsonify(core_v10.stop_v10_server(focus["id"]))
        elif focus["kind"] == "legacy":
            try:
                core.stop_server()
                return jsonify({"success": True})
            except Exception as e:
                return jsonify({"success": False, "reason": str(e)})
        else:
            return jsonify({"success": False, "reason": "No profile selected in header"})

    @app.route("/api/v10/header/status", methods=["GET"])
    def api_v10_header_status():
        """Combined status for the header. Returns the focus + the running
        state of the focused profile, plus the MC/loader if known."""
        focus = core_v10.get_header_focus()
        result = {"focus": focus, "running": False, "pid": None, "type": None,
                  "name": "", "mc_version": "", "fabric_loader": ""}
        if focus["kind"] == "v10" and focus.get("id"):
            try:
                p = core_v10.load_profile(focus["id"])
                if p:
                    result["name"] = p.get("name", "")
                    result["type"] = p.get("type", "java-fabric")
                    rt = p.get("runtime", {}) or {}
                    result["mc_version"]    = rt.get("mc_version", "")
                    result["fabric_loader"] = rt.get("fabric_loader_version", "")
                s = core_v10.get_v10_server_status(focus["id"])
                result["running"] = s["state"] == "running"
                result["pid"]     = s.get("pid")
            except Exception:
                pass
        return jsonify(result)

    # ─────────────────────────────────────────────────────────────────────

    # ─────────────────────────────────────────────────────────────────────
    # Phase 4: setup wizard endpoints for managed profiles
    #
    # The wizard collects values across many UI steps, then submits one
    # finalize call. We reuse the existing /api/setup/* endpoints for
    # passive data (Java detection, MC version list) — they accept arbitrary
    # server_dir parameters so they work fine for managed profiles too.
    #
    # NEW endpoints below:
    #   POST /api/v10/wizard/preview_id     — show what id will be generated
    #                                          for a given name (so the user
    #                                          sees the folder name before they
    #                                          commit)
    #   POST /api/v10/wizard/finalize       — create the profile folder,
    #                                          write profile.json with all
    #                                          collected values, write eula.txt
    #                                          and server.properties seeds,
    #                                          set the nightly backup if requested
    # ─────────────────────────────────────────────────────────────────────

    @app.route("/api/v10/wizard/preview_id", methods=["POST"])
    def api_v10_wizard_preview_id():
        """Show the id that will be generated for a given profile name.

        Lets the wizard's Summary step display the folder name before the
        user commits. We compute against the current set of existing ids
        so collision-disambiguation is reflected too.
        """
        body = request.json or {}
        name = (body.get("name") or "").strip()
        if not name:
            return jsonify({"success": False, "reason": "Name is required"})
        try:
            pid = core_v10.generate_profile_id(name)
            return jsonify({"success": True, "id": pid})
        except Exception as e:
            return jsonify({"success": False, "reason": str(e)})

    @app.route("/api/v10/wizard/finalize", methods=["POST"])
    def api_v10_wizard_finalize():
        """Create a managed profile from collected wizard values.

        Body shape:
        {
          "name":        "Kellex Creative",
          "type":        "java-fabric" | "bedrock",
          "loader":      "fabric",     (java only; a key of server_types.LOADERS)
          "mc_version":  "1.21.4",     (java only)
          "fabric_loader_version": "0.16.5",  (java only, optional)
          "java_path":   "C:\\...",     (java only)
          "ram_min":     "2G",
          "ram_max":     "8G",
          "auto_restart": true,
          "restart_delay": 10,
          "backup_path": null | "absolute path",
          "backup_schedule": {"hour": 4} | null,   (every night at that hour)
          "server_properties": { ... } | null,  (optional initial values)
          "install_jar": true | false,   (Phase 4b: kick off Fabric server jar
                                          install. Default true for java-fabric.
                                          Ignored for bedrock — Mojang doesn't
                                          publish a stable Bedrock download URL.)
        }

        Returns:
        {
          "success": true,
          "profile": <profile dict>,
          "profile_folder": <absolute path>,
          "installing": true | false,   (true if a Fabric install was kicked off;
                                          the frontend should poll
                                          /api/setup/install_progress and call
                                          /api/v10/wizard/install_cleanup if the
                                          install errors out)
        }

        ON FAILURE during folder/file creation: any partially-created folder is
        cleaned up. If the install KICK-OFF fails, the partial folder is also
        cleaned up. If the install itself fails ASYNCHRONOUSLY, the frontend
        observes that via install_progress and calls install_cleanup explicitly.
        """
        import os as _os
        import json as _json
        import sys as _sys

        body = request.json or {}
        name = (body.get("name") or "").strip()
        ptype = body.get("type") or "java-fabric"

        # Validate up front
        if not name:
            return jsonify({"success": False, "reason": "Name is required"})
        if ptype not in ("java-fabric", "bedrock"):
            return jsonify({"success": False, "reason": "Invalid profile type"})
        loader = body.get("loader") or "fabric"
        if ptype == "java-fabric" and loader not in server_types.LOADERS:
            return jsonify({"success": False, "reason": "Invalid server type"})
        if not core_v10.is_workspace_configured():
            return jsonify({"success": False, "reason": "Workspace not configured"})

        install_jar = bool(body.get("install_jar", True))

        # Build the profile dict from collected values
        try:
            pid = core_v10.generate_profile_id(name)
            profile = core_v10.make_profile_dict(pid, name, ptype)

            # Override defaults with wizard input where provided
            rt = profile["runtime"]
            if isinstance(body.get("ram_min"), str): rt["ram_min"] = body["ram_min"]
            if isinstance(body.get("ram_max"), str): rt["ram_max"] = body["ram_max"]
            if isinstance(body.get("java_path"), str): rt["java_path"] = body["java_path"]
            if isinstance(body.get("auto_restart"), bool): rt["auto_restart"] = body["auto_restart"]
            if isinstance(body.get("restart_delay"), int): rt["restart_delay"] = body["restart_delay"]
            if isinstance(body.get("mc_version"), str):
                rt["mc_version"] = body["mc_version"]
            if isinstance(body.get("fabric_loader_version"), str):
                rt["fabric_loader_version"] = body["fabric_loader_version"]
            if ptype == "java-fabric":
                rt["loader"] = loader
                rt["server_jar"] = server_types.SERVER_JAR.get(loader, "")

            # Backup path override
            bp = body.get("backup_path")
            if isinstance(bp, str) and bp.strip():
                profile["backup_path"] = bp.strip()
        except Exception as e:
            return jsonify({"success": False, "reason": f"Could not build profile: {e}"})

        # Pre-flight: if we're about to install, make sure the install
        # parameters are actually present. Don't create a folder for a wizard
        # that's missing required fields.
        if install_jar:
            if ptype == "bedrock":
                try:
                    problem = server_types.bedrock_problem()
                    rt["mc_version"] = rt.get("mc_version") or (None if problem else server_types.latest_bedrock())
                except Exception as e:
                    problem = f"Could not find the newest Bedrock server: {e}"
                if problem:
                    return jsonify({"success": False, "reason": problem})
            if not rt.get("mc_version"):
                return jsonify({"success": False, "reason": "Minecraft version is required"})
            if ptype == "java-fabric" and not rt.get("java_path"):
                return jsonify({"success": False, "reason": "Java path is required"})
            # Refuse if another install is already running. (Module-global
            # state — only one install at a time across the whole manager.)
            try:
                pg = core.get_setup_progress()
                if pg.get("running"):
                    return jsonify({"success": False, "reason": "Another install is already running. Wait for it to finish."})
            except Exception:
                pass  # If get_setup_progress fails for any reason, proceed.
            problem = None if ptype == "bedrock" else server_types.java_problem(rt["java_path"], rt["mc_version"])
            if not problem and body.get("install_geyser"):
                problem = server_types.geyser_problem(loader, rt["mc_version"])
            if problem:
                return jsonify({"success": False, "reason": problem})

        # Create the folder + write profile.json
        try:
            folder = core_v10.create_profile_folder(profile)
        except (core_v10.WorkspaceError, core_v10.ProfileError) as e:
            return jsonify({"success": False, "reason": str(e)})

        # From here on, any error should clean up the partially-created folder.
        try:
            server_dir = _os.path.join(folder, profile["server_relative"])
            _os.makedirs(server_dir, exist_ok=True)

            # Placeholder README only when we are NOT going to install a jar.
            # If we ARE installing, the Fabric installer populates the folder
            # with the real server files and no placeholder is needed.
            if not install_jar:
                placeholder_path = _os.path.join(server_dir, "README.txt")
                with open(placeholder_path, "w", encoding="utf-8") as f:
                    if ptype == "bedrock":
                        f.write(
                            "Bedrock managed profile.\n\n"
                            f"Profile: {profile['name']}\n"
                            f"ID:      {profile['id']}\n\n"
                            "The server download was skipped. You can get it from Mojang:\n"
                            "  https://www.minecraft.net/en-us/download/server/bedrock\n\n"
                            "Download bedrock_server.exe (Windows) or bedrock_server (Linux)\n"
                            "and place it directly inside this server/ folder. Then the manager\n"
                            "will be able to start the profile.\n"
                        )
                    else:
                        f.write(
                            f"Profile: {profile['name']}\n"
                            f"ID:      {profile['id']}\n\n"
                            f"{server_types.LOADERS[loader]} server jar download was skipped during the wizard.\n"
                            f"To install the server later, drop {rt['server_jar'] or 'fabric-server-launch.jar'} into\n"
                            "this folder, or recreate the profile without skipping install.\n"
                        )

            # Seed eula.txt (Java profiles only — Bedrock has no EULA file)
            if ptype == "java-fabric":
                with open(_os.path.join(server_dir, "eula.txt"), "w", encoding="utf-8") as f:
                    f.write(
                        "# Accepted via Kellex managed profile wizard.\n"
                        "# By accepting, the user agreed to the Minecraft EULA at\n"
                        "# https://aka.ms/MinecraftEULA\n"
                        "eula=true\n"
                    )

            # Seed server.properties with collected initial values if provided
            sp = body.get("server_properties")
            if isinstance(sp, dict) and sp:
                sp = {**sp, "motd": sp.get("motd") or profile["name"]}
                if ptype == "bedrock":     # Bedrock's word for it, and it cannot hold a semicolon
                    sp = {**sp, "server-name": str(sp["motd"]).replace(";", ",")}
                    del sp["motd"]
                with open(_os.path.join(server_dir, "server.properties"), "w", encoding="utf-8") as f:
                    f.write("# Kellex managed profile — initial server.properties\n")
                    for k, v in sp.items():
                        # Sanitize: keys are property names, values must be strings
                        if not isinstance(k, str) or "\n" in k or "=" in k:
                            continue
                        f.write(f"{k}={v}\n")
            core_v10.give_own_port(profile)

            # Save profile.json again now that all runtime overrides are in.
            core_v10.save_profile(profile)

            sched = body.get("backup_schedule")
            if isinstance(sched, dict) and sched:
                import scheduler_v10
                r = scheduler_v10.set_nightly(profile["id"], f"{int(sched.get('hour') or 0):02d}:00")
                if "error" in r:
                    raise ValueError(r["error"])
                profile = core_v10.load_profile(profile["id"])

        except Exception as e:
            # Cleanup partial folder so we don't leave a broken profile
            try:
                core_v10.delete_profile_folder(profile["id"])
            except Exception:
                pass
            return jsonify({"success": False, "reason": f"Wizard finalize failed: {e}"})

        # Kick off Fabric install if requested. This is async — it runs in a
        # background thread and reports progress via core.get_setup_progress().
        # We return immediately; the frontend polls /api/setup/install_progress
        # to watch the install. If the install fails, the frontend should call
        # /api/v10/wizard/install_cleanup with the profile id to remove the
        # partially-installed profile folder.
        installing = False
        if install_jar:
            try:
                if ptype == "bedrock":
                    server_types.bedrock_async(profile["id"], server_dir, rt["mc_version"], is_new=True)
                elif loader == "fabric":
                    core.install_fabric_server_async(
                        server_dir=server_dir,
                        mc_version=rt["mc_version"],
                        java_path=rt["java_path"],
                        loader_version=rt.get("fabric_loader_version") or None,
                    )
                else:
                    server_types.install_async(loader, server_dir, rt["mc_version"], rt["java_path"])
                installing = True
            except Exception as e:
                # Install couldn't even start — clean up.
                try:
                    core_v10.delete_profile_folder(profile["id"])
                except Exception:
                    pass
                return jsonify({"success": False, "reason": f"Could not start install: {e}"})

        return jsonify({
            "success":        True,
            "profile":        profile,
            "profile_folder": folder,
            "installing":     installing,
        })

    @app.route("/api/v10/profiles/<profile_id>/usage")
    def api_v10_profile_usage(profile_id):
        """CPU and memory over the last hour or day."""
        if usage.psutil is None:
            return jsonify({"success": False, "reason": "To see these graphs, run: python -m pip install psutil"})
        return jsonify({"success": True, **usage.computer(),
                        **usage.history(profile_id, 24 if request.args.get("hours") == "24" else 1)})

    @app.route("/api/v10/profiles/<profile_id>/bedrock_update", methods=["GET", "POST"])
    def api_v10_profile_bedrock_update(profile_id):
        """GET: is there a newer Bedrock server? POST: back up, then install it.
        Progress is at /api/setup/install_progress."""
        p = core_v10.load_profile(profile_id)
        if p is None or p.get("type") != "bedrock":
            return jsonify({"success": False, "reason": "This is not a Bedrock server"})
        try:
            current, latest = p["runtime"].get("mc_version") or None, server_types.latest_bedrock()
            if request.method == "POST":
                server_types.bedrock_async(profile_id, _os.path.join(
                    core_v10.profile_folder(profile_id), p.get("server_relative", "server")), latest)
        except Exception as e:
            return jsonify({"success": False, "reason": str(e)})
        return jsonify({"success": True, "current": current, "latest": latest, "has_update": current != latest})

    @app.route("/api/v10/profiles/<profile_id>/install_geyser", methods=["POST"])
    def api_v10_profile_install_geyser(profile_id):
        """Install/repair Geyser + fabric-api on an EXISTING managed profile.

        Useful when a profile was created with an earlier wizard that didn't
        install fabric-api, leaving Geyser broken. Hits the same code as
        the wizard's post-finalize phase.

        Body:
        {
          "install_floodgate":  bool (default true)
          "install_fabric_api": bool (default true)
        }
        Poll /api/v10/wizard/geyser_progress for progress.
        """
        import os as _os
        body = request.json or {}
        install_floodgate  = bool(body.get("install_floodgate",  True))
        install_fabric_api = bool(body.get("install_fabric_api", True))
        try:
            p = core_v10.load_profile(profile_id)
        except core_v10.ProfileError as e:
            return jsonify({"success": False, "reason": str(e)})
        if p is None:
            return jsonify({"success": False, "reason": "Profile not found"})
        if server_types.loader_of(p) not in server_types.GEYSER_LOADERS:
            return jsonify({"success": False, "reason": "There is no Geyser for this server type"})
        server_dir = _os.path.join(
            core_v10.profile_folder(profile_id),
            p.get("server_relative", "server"),
        )
        mc_version = (p.get("runtime") or {}).get("mc_version") or ""
        r = core_v10.install_geyser_async(
            server_dir,
            install_floodgate=install_floodgate,
            install_fabric_api=install_fabric_api,
            mc_version=mc_version,
            loader=server_types.loader_of(p),
        )
        if not r.get("started"):
            return jsonify({"success": False, "reason": r.get("reason", "Could not start")})
        return jsonify({"success": True, "started": True})

    @app.route("/api/v10/wizard/install_geyser", methods=["POST"])
    def api_v10_wizard_install_geyser():
        """Kick off Geyser + Floodgate + fabric-api install into a profile's mods folder.

        Body:
        {
          "profile_id":         str (required)
          "install_floodgate":  bool (default true)
          "install_fabric_api": bool (default true — needed for Geyser to load)
        }
        Returns: {"success": bool, "started": bool, "reason"?: str}
        Poll /api/v10/wizard/geyser_progress for progress.
        """
        import os as _os
        body = request.json or {}
        pid = (body.get("profile_id") or "").strip()
        install_floodgate  = bool(body.get("install_floodgate",  True))
        install_fabric_api = bool(body.get("install_fabric_api", True))
        if not pid:
            return jsonify({"success": False, "reason": "profile_id is required"})
        try:
            p = core_v10.load_profile(pid)
        except core_v10.ProfileError as e:
            return jsonify({"success": False, "reason": str(e)})
        if p is None:
            return jsonify({"success": False, "reason": "Profile not found"})
        if server_types.loader_of(p) not in server_types.GEYSER_LOADERS:
            return jsonify({"success": False, "reason": "There is no Geyser for this server type"})
        server_dir = _os.path.join(
            core_v10.profile_folder(pid),
            p.get("server_relative", "server"),
        )
        mc_version = (p.get("runtime") or {}).get("mc_version") or ""
        r = core_v10.install_geyser_async(
            server_dir,
            install_floodgate=install_floodgate,
            install_fabric_api=install_fabric_api,
            mc_version=mc_version,
            loader=server_types.loader_of(p),
        )
        if not r.get("started"):
            return jsonify({"success": False, "reason": r.get("reason", "Could not start")})
        return jsonify({"success": True, "started": True})

    @app.route("/api/v10/wizard/geyser_progress", methods=["GET"])
    def api_v10_wizard_geyser_progress():
        """Return current Geyser install progress for polling."""
        return jsonify(core_v10.get_geyser_progress())

    @app.route("/api/v10/wizard/install_cleanup", methods=["POST"])
    def api_v10_wizard_install_cleanup():
        """Delete a managed profile whose install failed.

        Body: {profile_id: str}

        Called by the frontend when the install progress reports an error
        AND the user chooses to clean up rather than salvage the partial
        install. Safe to call multiple times — succeeds if the folder
        doesn't exist anymore.
        """
        body = request.json or {}
        pid = (body.get("profile_id") or "").strip()
        if not pid:
            return jsonify({"success": False, "reason": "profile_id is required"})
        try:
            core_v10.delete_profile_folder(pid)
        except core_v10.ProfileError:
            # Already gone — that's fine, idempotent
            pass
        except Exception as e:
            return jsonify({"success": False, "reason": str(e)})
        return jsonify({"success": True})


def main():
    port    = 8765
    url     = f"http://localhost:{port}"
    no_open = "--no-browser" in sys.argv
    print(f"\n  Kellex's Server Manager v9")
    if auth.REQUIRED and not auth.enabled():
        print(f"  Setup code: {auth.setup_code()}", flush=True)
    print(f"  Browser UI: {url}")
    print(f"  Tailscale:  http://[tailscale-ip]:{port}\n")
    if not no_open:
        threading.Timer(2.0, lambda: webbrowser.open(url)).start()
    # Start the background backup scheduler so any profile with
    # backup_interval_hours set in its config gets periodic backups.
    try:
        core.start_backup_scheduler()
    except Exception as e:
        print(f"[startup] Could not start backup scheduler: {e}")

    # alpha22: start the v10 per-profile backup scheduler. Walks managed
    # profiles and runs scheduled backups (only when server is stopped).
    try:
        import scheduler_v10
        scheduler_v10.start_scheduler()
    except Exception as e:
        print(f"[startup] Could not start v10 scheduler: {e}")

    usage.start()

    # `docker stop` and systemd ask with SIGTERM. Turn it into a normal exit so
    # the worlds are saved below, and ignore a second one while that happens.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        if "--resume" in sys.argv:
            # In the background: a server may have to wait for its port.
            threading.Thread(target=core_v10.resume_v10_servers, daemon=True).start()
        app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        core_v10.shutdown_v10_servers()

if __name__ == "__main__":
    main()
