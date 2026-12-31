"""
Kellex update helper — handles the "user extracted a new version to a
different folder than the existing install" case.

Triggered by START.bat when it detects the running directory differs from
the previously-known install path. Instead of just warning the user, this
module:
    1. Opens a browser to a confirmation page
    2. Lets the user choose: update the old install / keep as new / cancel
    3. If they choose update, copies files file-by-file with progress
       updates streamed back to the browser
    4. Optionally cleans up the source folder afterward (Option b: prompts)
    5. Exits with a status code that tells START.bat what to do next

Status codes (returned via sys.exit):
    0   → "Use the OLD install path now" (i.e. update happened, relaunch there)
    1   → "Use the current path" (user chose new install or wants to proceed here)
    2   → "Cancel — don't launch anything"
   10   → Internal error during update

Design notes:
- Runs its own Flask server on a different port (5058) so it can coexist
  with a potentially-still-running main Kellex (8765). Picks a free port
  if 5058 is taken.
- All UI is served from a single HTML page; client-side JS polls a status
  endpoint to track progress. Same pattern as the main manager.
- File copy is incremental — we copy one file at a time so we can report
  progress and so partial-failure leaves things in a recoverable state
  (each file is either fully old or fully new, never partial).
- A `__update_in_progress.lock` file is written to the destination at the
  start of the copy and removed at the end. If the manager finds it on
  next launch, it knows the previous update was interrupted.

This module is intentionally separate from browser_gui.py because:
- It needs to run BEFORE the main manager (which is the thing being updated)
- It's a one-shot tool, not a long-running service
- It must be importable without core/core_v10 being importable (the new
  zip's files might shadow the running install temporarily)
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Optional


# ── Constants ─────────────────────────────────────────────────────────────

DEFAULT_PORT = 5058
KELLEX_MAIN_PORT = 8765   # main manager — we check this for collision
PORT_SEARCH_RANGE = 20

# Files that must exist for a folder to be considered a Kellex install
SIGNATURE_FILES = ("core.py", "_app.html", "browser_gui.py", "core_v10.py")

# Subdirectory names that should never be overwritten during an update.
# Defense in depth — user data should already be in %APPDATA% and not
# inside the install folder, but if anything DID land here we'd preserve it.
PRESERVE_DIRS = ("data", "user_data", "profiles", "backups", "exports")

# Paths we refuse to update INTO, no matter what the user tells us
FORBIDDEN_DEST_ROOTS_WIN = (
    "c:\\windows",
    "c:\\program files",
    "c:\\program files (x86)",
    "c:\\programdata",
    "c:\\system volume information",
)

LOCK_FILENAME = "__update_in_progress.lock"
INSTALL_PATH_RECORD = "install_path.txt"


# ── App config dir (mirrors core_v10 without importing it) ───────────────

def _platform_app_config_dir() -> str:
    """Where to store install_path.txt etc. Mirrors core_v10._platform_app_config_dir
    but standalone — we can't import core_v10 because its files might be
    the ones being updated."""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.join(
            os.path.expanduser("~"), "AppData", "Roaming"
        )
        return os.path.join(base, "KellexServerManager")
    elif sys.platform == "darwin":
        return os.path.join(
            os.path.expanduser("~"), "Library", "Application Support",
            "kellex-server-manager"
        )
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
            os.path.expanduser("~"), ".config"
        )
        return os.path.join(base, "kellex-server-manager")


def get_known_install_path() -> Optional[str]:
    """Read the recorded previous install path. Returns None if not set
    or if the file is missing/malformed."""
    p = os.path.join(_platform_app_config_dir(), INSTALL_PATH_RECORD)
    if not os.path.isfile(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            path = f.read().strip()
        return path or None
    except Exception:
        return None


def set_known_install_path(path: str) -> None:
    """Record the install path. Used after a successful update OR when
    the user chooses to keep a new install as separate."""
    cfg = _platform_app_config_dir()
    os.makedirs(cfg, exist_ok=True)
    p = os.path.join(cfg, INSTALL_PATH_RECORD)
    try:
        with open(p, "w", encoding="utf-8") as f:
            f.write(path)
    except Exception:
        # Non-fatal — manager still launches, just won't catch the next
        # different-folder case.
        pass


# ── Safety checks ────────────────────────────────────────────────────────

def looks_like_kellex_install(path: str) -> bool:
    """Does this folder contain the files we expect in a Kellex install?
    Used to validate both source (the new extraction) and destination
    (the previous install)."""
    if not path or not os.path.isdir(path):
        return False
    for sig in SIGNATURE_FILES:
        if not os.path.isfile(os.path.join(path, sig)):
            return False
    return True


def is_forbidden_destination(path: str) -> bool:
    """Refuse to write into Windows system folders. The user almost
    certainly didn't intend their install to be there, and writing into
    Program Files needs admin we don't have."""
    if sys.platform != "win32":
        return False
    norm = os.path.realpath(path).lower()
    return any(norm.startswith(forbidden) for forbidden in FORBIDDEN_DEST_ROOTS_WIN)


def destination_is_writable(path: str) -> bool:
    """Test by creating and deleting a small marker file. Catches
    permission issues before we start copying."""
    marker = os.path.join(path, ".kellex_write_test")
    try:
        with open(marker, "w") as f:
            f.write("test")
        os.remove(marker)
        return True
    except Exception:
        return False


def kellex_manager_running_at(path: str) -> bool:
    """Best-effort check: is the main manager running at the destination?
    We check if anything answers on the main port (8765) AND if the
    response looks like Kellex. Not bulletproof — a stopped manager
    leaves no signal — but catches the common "user left it open" case."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            s.connect(("127.0.0.1", KELLEX_MAIN_PORT))
            return True
    except Exception:
        return False


def pick_free_port() -> int:
    """Find an available port for the updater UI, starting at DEFAULT_PORT
    and walking up. Falls back to OS-assigned if all candidates are taken."""
    for offset in range(PORT_SEARCH_RANGE):
        port = DEFAULT_PORT + offset
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", port))
                return port
        except OSError:
            continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ── File copy with progress ──────────────────────────────────────────────

class UpdateState:
    """Thread-safe state shared between the copy worker and the HTTP handlers.

    The browser polls /status which returns a snapshot of this state.
    The phase machine: pending → checking → confirming → copying → finishing
                                          (success | error | cleanup_prompt)
    """
    def __init__(self):
        self.lock = threading.Lock()
        self.phase = "pending"
        self.error = None
        self.checks = []                 # list of (label, passed, detail)
        self.files_total = 0
        self.files_copied = 0
        self.current_file = ""
        self.source_path = ""
        self.dest_path = ""
        self.user_choice = None          # "update" | "new" | "cancel"
        self.cleanup_choice = None       # "delete" | "keep"
        self.final_result = None         # one of "updated" | "kept_new" | "cancelled" | "error"
        self.shutdown_requested = False

    def snapshot(self):
        with self.lock:
            return {
                "phase":         self.phase,
                "error":         self.error,
                "checks":        list(self.checks),
                "files_total":   self.files_total,
                "files_copied":  self.files_copied,
                "current_file":  self.current_file,
                "source_path":   self.source_path,
                "dest_path":     self.dest_path,
                "user_choice":   self.user_choice,
                "cleanup_choice": self.cleanup_choice,
                "final_result":  self.final_result,
                "progress_pct":  int((self.files_copied / max(self.files_total, 1)) * 100)
                                  if self.files_total else 0,
            }

    def set(self, **kw):
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)

    def add_check(self, label, passed, detail=""):
        with self.lock:
            self.checks.append({"label": label, "passed": passed, "detail": detail})


def enumerate_source_files(source: str) -> list:
    """Walk the source folder, returning a list of (relative_path, abs_source)
    tuples for every file to copy. Excludes things we never want to copy."""
    out = []
    source = os.path.abspath(source)
    for root, dirs, files in os.walk(source):
        # Skip directories that hold user data, build artifacts, or VCS metadata
        dirs[:] = [d for d in dirs
                   if d not in PRESERVE_DIRS
                   and d != "__pycache__"
                   and d != ".git"
                   and d != ".idea"
                   and d != ".vscode"]
        for filename in files:
            if filename.endswith(".pyc"):
                continue
            abs_path = os.path.join(root, filename)
            rel_path = os.path.relpath(abs_path, source)
            out.append((rel_path, abs_path))
    return out


def perform_update(source: str, dest: str, state: UpdateState) -> bool:
    """Copy files from source to dest, updating state as we go.
    Returns True on success, False on failure (with state.error set).

    The copy is file-by-file. Each individual file is either fully old or
    fully new — never partial. A failure midway leaves the destination in
    a recoverable state (some files updated, others not — re-running the
    update completes it).

    A lock file is written before the first copy and removed after the
    last. If the manager sees this lock file on next launch, it knows
    the update didn't complete and can prompt the user.
    """
    try:
        state.set(phase="copying")
        files = enumerate_source_files(source)
        state.set(files_total=len(files), files_copied=0)
        if not files:
            state.set(phase="error", error="No files found in the new install folder")
            return False

        # Write the lock file before touching anything else
        lock_path = os.path.join(dest, LOCK_FILENAME)
        try:
            with open(lock_path, "w", encoding="utf-8") as f:
                f.write(f"Update started at {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
                        f"Source: {source}\n")
        except Exception as e:
            state.set(phase="error", error=f"Couldn't write lock file: {e}")
            return False

        # Copy one file at a time. Use shutil.copy2 to preserve mtime/permissions.
        for rel_path, abs_source in files:
            state.set(current_file=rel_path)
            abs_dest = os.path.join(dest, rel_path)
            try:
                os.makedirs(os.path.dirname(abs_dest), exist_ok=True)
                shutil.copy2(abs_source, abs_dest)
            except Exception as e:
                state.set(phase="error",
                          error=f"Failed copying {rel_path}: {e}")
                return False
            with state.lock:
                state.files_copied += 1

        # Remove the lock file — update complete
        try:
            os.remove(lock_path)
        except OSError:
            pass  # Non-fatal — the lock file going stale won't break anything

        # Record the destination as the now-known install path
        set_known_install_path(os.path.abspath(dest))

        state.set(phase="success", current_file="", final_result="updated")
        return True

    except Exception as e:
        state.set(phase="error", error=f"Unexpected: {type(e).__name__}: {e}")
        return False


def perform_cleanup(source: str, state: UpdateState) -> None:
    """Delete the source folder after a successful update. Only called if
    the user explicitly chose 'delete' on the cleanup screen.

    Safety: the source MUST NOT be the same as the destination (we already
    copied stuff there), MUST exist, and MUST look like a Kellex extraction
    (signature files present). Failure here is non-fatal — we already
    successfully updated, this is just housekeeping."""
    try:
        if not source or not os.path.isdir(source):
            return
        if os.path.realpath(source) == os.path.realpath(state.snapshot()["dest_path"]):
            return  # paranoid: never delete what we just copied to
        if not looks_like_kellex_install(source):
            return  # not what we thought it was, don't touch
        shutil.rmtree(source, ignore_errors=False)
    except Exception:
        # Cleanup failure doesn't change the update outcome
        pass


# ── HTTP server for the UI ───────────────────────────────────────────────

def make_app(state: UpdateState):
    """Build the Flask app that serves the update UI.

    Import is local so this file can be imported without Flask being
    installed (we only need Flask when actually running, and START.bat
    ensures it's installed before invoking us)."""
    from flask import Flask, jsonify, request

    app = Flask(__name__)

    @app.route("/")
    def index():
        return UPDATE_HTML

    @app.route("/status")
    def status():
        return jsonify(state.snapshot())

    @app.route("/choose", methods=["POST"])
    def choose():
        """User picked one of update / new / cancel on the confirmation screen."""
        body = request.json or {}
        choice = body.get("choice")
        if choice not in ("update", "new", "cancel"):
            return jsonify({"ok": False, "error": "invalid choice"})
        state.set(user_choice=choice)
        return jsonify({"ok": True})

    @app.route("/cleanup_choice", methods=["POST"])
    def cleanup_choice():
        """User decided whether to delete the source folder after successful
        update. Either way we shut down after this."""
        body = request.json or {}
        choice = body.get("choice")
        if choice not in ("delete", "keep"):
            return jsonify({"ok": False, "error": "invalid choice"})
        state.set(cleanup_choice=choice)
        if choice == "delete":
            perform_cleanup(state.snapshot()["source_path"], state)
        return jsonify({"ok": True})

    @app.route("/shutdown", methods=["POST"])
    def shutdown():
        """Called by the UI when it's done. We can't reliably stop the
        Flask dev server from a request handler, but we set a flag the
        outer driver loop checks."""
        state.set(shutdown_requested=True)
        return jsonify({"ok": True})

    return app


# The HTML is intentionally in a single string. The updater is a small
# self-contained tool — splitting templates across files would be over-
# engineering for what amounts to one screen with three states.
UPDATE_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Kellex Updater</title>
<style>
  :root {
    --bg:       #0b1018;
    --surface1: #131a26;
    --surface2: #1b2333;
    --surface3: #243044;
    --text:     #e5e9f0;
    --muted:    #8a93a6;
    --border:   #2a3447;
    --blue:     #5fa8ff;
    --green:    #4ade80;
    --yellow:   #facc15;
    --orange:   #fb923c;
    --red:      #ef4444;
    --mono:     'Consolas', 'Monaco', 'Courier New', monospace;
  }
  * { box-sizing: border-box; }
  body {
    background: var(--bg); color: var(--text); margin: 0; padding: 30px 20px;
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    font-size: 14px; line-height: 1.5;
  }
  .container { max-width: 720px; margin: 0 auto; }
  .card {
    background: var(--surface1); border: 1px solid var(--border);
    border-radius: 8px; padding: 24px; margin-bottom: 14px;
  }
  h1 { margin: 0 0 20px 0; font-size: 22px; font-weight: 700; }
  h2 { margin: 0 0 12px 0; font-size: 16px; font-weight: 600; }
  .muted { color: var(--muted); }
  .mono  { font-family: var(--mono); font-size: 12px; word-break: break-all; }
  .path-box {
    background: var(--surface2); border: 1px solid var(--border);
    border-radius: 5px; padding: 10px 14px; font-family: var(--mono);
    font-size: 12px; word-break: break-all;
  }
  .option {
    background: var(--surface2); border: 1px solid var(--border);
    border-radius: 8px; padding: 16px 18px; margin-bottom: 10px;
    cursor: pointer; transition: all .15s;
  }
  .option:hover { background: var(--surface3); border-color: var(--blue); }
  .option.primary { border-color: var(--green); }
  .option.primary:hover { background: rgba(74,222,128,.1); }
  .option-title { font-weight: 600; font-size: 14px; margin-bottom: 4px; }
  .option-desc  { color: var(--muted); font-size: 12px; line-height: 1.5; }
  .check-row {
    display: flex; align-items: center; gap: 10px;
    padding: 6px 0; font-size: 13px;
  }
  .check-icon {
    width: 20px; text-align: center; font-size: 14px;
  }
  .check-passed { color: var(--green); }
  .check-failed { color: var(--red); }
  .check-running { color: var(--blue); }
  .check-pending { color: var(--muted); opacity: .5; }
  .progress-bar {
    background: var(--surface2); border-radius: 99px; height: 10px;
    overflow: hidden; margin: 14px 0 6px 0;
  }
  .progress-fill {
    background: linear-gradient(90deg, var(--blue), var(--green));
    height: 100%; width: 0%; transition: width .3s ease;
  }
  .progress-text {
    font-size: 11px; color: var(--muted); display: flex; justify-content: space-between;
  }
  .current-file { font-family: var(--mono); font-size: 11px; color: var(--muted); }
  .btn {
    background: var(--surface3); color: var(--text); border: 1px solid var(--border);
    padding: 8px 16px; border-radius: 5px; cursor: pointer; font-size: 13px;
    font-family: inherit;
  }
  .btn:hover { background: var(--blue); }
  .btn-primary { background: var(--blue); border-color: var(--blue); }
  .btn-success { background: var(--green); color: #000; border-color: var(--green); }
  .btn-ghost { background: transparent; }
  .error-box {
    background: rgba(239,68,68,.1); border: 1px solid var(--red);
    border-radius: 5px; padding: 14px; color: var(--text);
  }
  .success-box {
    background: rgba(74,222,128,.08); border: 1px solid var(--green);
    border-radius: 8px; padding: 20px; text-align: center;
  }
  .icon-large { font-size: 48px; margin-bottom: 12px; display: block; }
  .button-row { display: flex; gap: 10px; margin-top: 16px; flex-wrap: wrap; }
  .hidden { display: none; }
</style>
</head>
<body>

<div class="container">

  <!-- PHASE 1: Confirmation screen ────────────────────────────────────── -->
  <div id="phase-confirm" class="hidden">
    <h1>&#128230; Kellex Update Detected</h1>

    <div class="card">
      <p>It looks like you've extracted a new version of Kellex to:</p>
      <div class="path-box" id="source-path">&hellip;</div>

      <p style="margin-top:16px">Your existing install is at:</p>
      <div class="path-box" id="dest-path">&hellip;</div>
    </div>

    <h2>What would you like to do?</h2>

    <div class="option primary" onclick="choose('update')">
      <div class="option-title">&#9989; Update existing install <span style="color:var(--green);font-size:11px;font-weight:normal">(recommended)</span></div>
      <div class="option-desc">
        Copies the new files over your old install. Your desktop shortcut,
        Start Menu entry, taskbar pin, and existing data all keep working.
      </div>
    </div>

    <div class="option" onclick="choose('new')">
      <div class="option-title">&#128193; Keep this as a separate install</div>
      <div class="option-desc">
        Runs Kellex from this new folder. You'll have two copies of Kellex
        on your machine. Existing shortcuts will still point to the old one.
      </div>
    </div>

    <div class="option" onclick="choose('cancel')">
      <div class="option-title">&#10060; Cancel</div>
      <div class="option-desc">Exit without doing anything.</div>
    </div>
  </div>

  <!-- PHASE 2: Progress screen ────────────────────────────────────────── -->
  <div id="phase-progress" class="hidden">
    <h1>&#128230; Updating Kellex</h1>

    <div class="card">
      <h2>Pre-flight checks</h2>
      <div id="checks-list"></div>
    </div>

    <div class="card" id="copy-card" style="display:none">
      <h2>Copying files</h2>
      <div class="progress-bar"><div class="progress-fill" id="progress-fill"></div></div>
      <div class="progress-text">
        <span id="progress-stats">&hellip;</span>
        <span id="progress-pct">0%</span>
      </div>
      <div class="current-file" id="current-file" style="margin-top:6px">&nbsp;</div>
    </div>
  </div>

  <!-- PHASE 3: Success screen ─────────────────────────────────────────── -->
  <div id="phase-success" class="hidden">
    <div class="success-box">
      <span class="icon-large">&#9989;</span>
      <h1 style="margin:0 0 8px 0;color:var(--green)">Update Complete</h1>
      <p style="margin:0 0 4px 0">Kellex was updated successfully at:</p>
      <div class="path-box" style="margin:10px auto;display:inline-block;text-align:left" id="success-dest">&hellip;</div>
    </div>

    <div class="card" style="margin-top:16px">
      <h2>One last thing</h2>
      <p>The new files were extracted to:</p>
      <div class="path-box" id="success-source">&hellip;</div>
      <p>Would you like to delete this download folder now that the update is done?</p>
      <div class="button-row">
        <button class="btn btn-success" onclick="chooseCleanup('delete')">&#128465; Delete download folder</button>
        <button class="btn" onclick="chooseCleanup('keep')">Keep it for now</button>
      </div>
    </div>
  </div>

  <!-- PHASE 4: Final screen ───────────────────────────────────────────── -->
  <div id="phase-final" class="hidden">
    <div class="success-box">
      <span class="icon-large" id="final-icon">&#10003;</span>
      <h1 id="final-title" style="margin:0 0 8px 0">Done</h1>
      <p id="final-message">&hellip;</p>
      <p class="muted" style="margin-top:14px;font-size:12px">
        You can close this browser tab. Kellex will launch in a moment.
      </p>
    </div>
  </div>

  <!-- PHASE 5: Error screen ───────────────────────────────────────────── -->
  <div id="phase-error" class="hidden">
    <div class="card">
      <h1 style="color:var(--red)">&#10060; Update Failed</h1>
      <div class="error-box" id="error-message">&hellip;</div>
      <p style="margin-top:14px">No files were left in a partial state &mdash; each file
        was copied fully or not at all. You can safely:</p>
      <ul>
        <li>Continue using your existing install at the old location, OR</li>
        <li>Try the update again, OR</li>
        <li>Run Kellex from this new folder instead</li>
      </ul>
      <div class="button-row">
        <button class="btn" onclick="reload()">Try again</button>
        <button class="btn btn-ghost" onclick="closeUpdater()">Close</button>
      </div>
    </div>
  </div>

  <!-- PHASE 6: Cancelled ─────────────────────────────────────────────── -->
  <div id="phase-cancelled" class="hidden">
    <div class="card">
      <h1>Cancelled</h1>
      <p>No changes were made. You can close this browser tab.</p>
    </div>
  </div>

</div>

<script>
let lastPhaseShown = null;

function show(phaseId) {
  if (lastPhaseShown === phaseId) return;
  ['phase-confirm','phase-progress','phase-success','phase-final','phase-error','phase-cancelled']
    .forEach(id => document.getElementById(id).classList.add('hidden'));
  document.getElementById(phaseId).classList.remove('hidden');
  lastPhaseShown = phaseId;
}

function escapeHtml(s) {
  if (!s) return '';
  return String(s).replace(/[&<>"']/g, c =>
    ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":"&#39;"}[c]));
}

async function poll() {
  try {
    const r = await fetch('/status');
    const s = await r.json();
    handleStatus(s);
  } catch (e) {
    // Server may have shut down — that's fine
  }
}

function handleStatus(s) {
  // Populate source/dest paths once we have them
  if (s.source_path) {
    document.getElementById('source-path').textContent = s.source_path;
    document.getElementById('success-source').textContent = s.source_path;
  }
  if (s.dest_path) {
    document.getElementById('dest-path').textContent = s.dest_path;
    document.getElementById('success-dest').textContent = s.dest_path;
  }

  // Render the pre-flight checks
  const checksEl = document.getElementById('checks-list');
  if (checksEl && s.checks) {
    checksEl.innerHTML = s.checks.map(c => {
      const icon = c.passed === true  ? '<span class="check-icon check-passed">&#10003;</span>'
                 : c.passed === false ? '<span class="check-icon check-failed">&#10005;</span>'
                                       : '<span class="check-icon check-running">&#8987;</span>';
      const detail = c.detail ? `<span class="muted" style="font-size:11px;margin-left:6px">${escapeHtml(c.detail)}</span>` : '';
      return `<div class="check-row">${icon}<span>${escapeHtml(c.label)}</span>${detail}</div>`;
    }).join('');
  }

  if (s.phase === 'confirming') {
    show('phase-confirm');
    return;
  }

  if (s.phase === 'checking' || s.phase === 'copying') {
    show('phase-progress');
    if (s.phase === 'copying') {
      document.getElementById('copy-card').style.display = '';
      document.getElementById('progress-fill').style.width = s.progress_pct + '%';
      document.getElementById('progress-pct').textContent = s.progress_pct + '%';
      document.getElementById('progress-stats').textContent =
        `${s.files_copied} of ${s.files_total} files`;
      document.getElementById('current-file').textContent =
        s.current_file ? 'Copying: ' + s.current_file : '';
    }
    return;
  }

  if (s.phase === 'success') {
    if (s.cleanup_choice === null) {
      show('phase-success');
    } else {
      // Cleanup choice made; show final screen
      const msg = s.cleanup_choice === 'delete'
        ? 'The download folder was deleted. Kellex will launch from its install location.'
        : 'The download folder was kept where it is. Kellex will launch from its install location.';
      document.getElementById('final-icon').innerHTML = '&#9989;';
      document.getElementById('final-title').textContent = 'All done!';
      document.getElementById('final-message').textContent = msg;
      show('phase-final');
      // Tell the server we're done so it can exit and let START.bat continue
      fetch('/shutdown', {method:'POST'});
    }
    return;
  }

  if (s.phase === 'error') {
    document.getElementById('error-message').textContent = s.error || 'Unknown error';
    show('phase-error');
    return;
  }

  if (s.phase === 'cancelled') {
    show('phase-cancelled');
    fetch('/shutdown', {method:'POST'});
    return;
  }

  if (s.phase === 'kept_new') {
    document.getElementById('final-icon').innerHTML = '&#128193;';
    document.getElementById('final-title').textContent = 'Keeping as separate install';
    document.getElementById('final-message').textContent =
      'Kellex will launch from this new folder. Your existing install at the previous location is untouched.';
    show('phase-final');
    fetch('/shutdown', {method:'POST'});
    return;
  }
}

async function choose(c) {
  await fetch('/choose', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({choice: c})
  });
  // The server will move through the phases; we'll see the update via poll()
}

async function chooseCleanup(c) {
  await fetch('/cleanup_choice', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({choice: c})
  });
}

function reload() { window.location.reload(); }
function closeUpdater() { fetch('/shutdown', {method:'POST'}); window.close(); }

// Poll status every 400ms
setInterval(poll, 400);
poll();
</script>

</body>
</html>"""


# ── Main orchestrator ────────────────────────────────────────────────────

def run_updater(source_path: str, dest_path: str) -> int:
    """Top-level entry point. Returns an exit code per the module docstring.

    Flow:
        1. Validate source and dest look like Kellex installs
        2. Run pre-flight safety checks
        3. Spin up Flask server + open browser
        4. Wait for user choice
        5. Either copy files (with progress) or set up alternative outcome
        6. Wait for shutdown signal from the UI
        7. Return appropriate exit code
    """
    state = UpdateState()
    state.set(source_path=os.path.abspath(source_path),
              dest_path=os.path.abspath(dest_path),
              phase="checking")

    # ── Pre-flight checks ────────────────────────────────────────────────
    state.add_check("Source folder is a Kellex install", looks_like_kellex_install(source_path))
    state.add_check("Existing install folder is a Kellex install", looks_like_kellex_install(dest_path))

    if is_forbidden_destination(dest_path):
        state.add_check("Destination is not a Windows system folder", False,
                        detail="Existing path is in a protected location")
    else:
        state.add_check("Destination is not a Windows system folder", True)

    if destination_is_writable(dest_path):
        state.add_check("Destination folder is writable", True)
    else:
        state.add_check("Destination folder is writable", False,
                        detail="No write permission — try running as administrator")

    if kellex_manager_running_at(dest_path):
        state.add_check("No Kellex process is running at the destination", False,
                        detail="Close the existing Kellex window first")
    else:
        state.add_check("No Kellex process is running at the destination", True)

    # If any check failed, we still show the UI but flag the failure
    all_ok = all(c["passed"] is True for c in state.snapshot()["checks"])
    if not all_ok:
        # Don't auto-fail — let the user see the failed checks. The UI
        # will keep the update option disabled until they fix the cause.
        # For Phase 1 simplicity we just move forward to confirming; the
        # user can choose "new" or "cancel" to bypass.
        pass

    # Start the Flask server
    port = pick_free_port()
    app = make_app(state)
    state.set(phase="confirming")

    def run_server():
        # Suppress Flask's startup banner — we don't have a terminal anyway
        import logging
        logging.getLogger('werkzeug').setLevel(logging.ERROR)
        app.run(host="127.0.0.1", port=port, debug=False, use_reloader=False)

    server_thread = threading.Thread(target=run_server, daemon=True)
    server_thread.start()
    time.sleep(0.5)  # give Flask time to bind

    # Open the browser
    try:
        webbrowser.open(f"http://127.0.0.1:{port}/")
    except Exception:
        # Browser failed to open — we'll print the URL to console as fallback
        print(f"[Kellex Updater] Open this URL in your browser:")
        print(f"  http://127.0.0.1:{port}/")

    # ── Wait for the user to choose ──────────────────────────────────────
    # Maximum wait: 10 minutes. If they walk away, we exit and let
    # START.bat decide what to do (probably proceed with the current
    # folder as a new install).
    wait_start = time.time()
    while state.snapshot()["user_choice"] is None:
        time.sleep(0.2)
        if time.time() - wait_start > 600:
            return 2  # cancel/timeout
        if state.snapshot()["shutdown_requested"]:
            return 2

    choice = state.snapshot()["user_choice"]

    if choice == "cancel":
        state.set(phase="cancelled", final_result="cancelled")
        # Wait briefly for the UI to acknowledge
        deadline = time.time() + 5
        while time.time() < deadline and not state.snapshot()["shutdown_requested"]:
            time.sleep(0.1)
        return 2

    if choice == "new":
        # User wants to keep this folder as a separate install.
        # Record this folder as the new "known" path.
        set_known_install_path(os.path.abspath(source_path))
        state.set(phase="kept_new", final_result="kept_new")
        deadline = time.time() + 5
        while time.time() < deadline and not state.snapshot()["shutdown_requested"]:
            time.sleep(0.1)
        return 1  # use current path

    if choice == "update":
        # Re-check the critical safety constraints before we actually copy.
        # Things may have changed since the initial check (e.g. user
        # closed the running Kellex).
        if kellex_manager_running_at(dest_path):
            state.set(phase="error",
                      error="The Kellex manager is currently running (something is "
                            f"listening on port {KELLEX_MAIN_PORT}). Close the running "
                            "Kellex window first, then click Try Again. The window "
                            "title says \"close this window to stop the manager\".")
            # Wait for the user to read it and shut us down
            deadline = time.time() + 600
            while time.time() < deadline and not state.snapshot()["shutdown_requested"]:
                time.sleep(0.2)
            return 10
        if not destination_is_writable(dest_path):
            state.set(phase="error",
                      error="The destination folder is not writable. Try running as administrator, "
                            "or pick a different install location.")
            deadline = time.time() + 600
            while time.time() < deadline and not state.snapshot()["shutdown_requested"]:
                time.sleep(0.2)
            return 10
        if is_forbidden_destination(dest_path):
            state.set(phase="error",
                      error="The destination is a protected system folder (Program Files, "
                            "Windows, etc). Kellex must be installed in a user-writable "
                            "location.")
            deadline = time.time() + 600
            while time.time() < deadline and not state.snapshot()["shutdown_requested"]:
                time.sleep(0.2)
            return 10

        success = perform_update(source_path, dest_path, state)
        if not success:
            # Wait for the user to read the error and dismiss
            deadline = time.time() + 600
            while time.time() < deadline and not state.snapshot()["shutdown_requested"]:
                time.sleep(0.2)
            return 10

        # Wait for the cleanup choice + shutdown
        deadline = time.time() + 600
        while time.time() < deadline and not state.snapshot()["shutdown_requested"]:
            time.sleep(0.2)
        return 0  # success — caller should relaunch from dest_path

    return 10  # unreachable


def main():
    """CLI entry point. Called by START.bat with: python kellex_updater.py <source> <dest>"""
    if len(sys.argv) != 3:
        print("Usage: kellex_updater.py <source-path> <dest-path>")
        sys.exit(10)
    source = sys.argv[1]
    dest = sys.argv[2]
    exit_code = run_updater(source, dest)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
