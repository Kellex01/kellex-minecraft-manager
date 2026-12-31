"""Build an installable Kellex Server Manager zip.

    python tools/build_release.py [--out DIR] [--name NAME]

Ships the same file set as build 11 plus any new modules listed in SHIP.
Development-only files (tests/, tools/, .git, __pycache__, CLAUDE.md) are
deliberately excluded — the zip is what gets extracted over an install.

Runs the invariant checks first and refuses to build if they fail, so a
modified core.py or a syntax error can never reach a release zip.
"""

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUT = os.path.join(os.path.expanduser("~"), "Downloads")

# Everything the running app needs. Keep in sync with what START.bat and
# browser_gui import.
SHIP = [
    "analyzer_v1.py",
    "api_v1.py",
    "auth.py",
    "bedrock_nbt.py",
    "browser_gui.py",
    "cf_api.py",
    "client_pack.py",
    "docs/HTTPS.md",
    "docs/PLAYIT.md",
    "connection.py",
    "core.py",
    "core_v10.py",
    "discord_v10.py",
    "features_v10.py",
    "import_server.py",
    "kellex_updater.py",
    "LICENSE.txt",
    "java_updates.py",
    "mod_compat.py",
    "mod_inspector.py",
    "mods_modrinth.py",
    "pack_host.py",
    "PIN_TO_TASKBAR.bat",
    "preflight_v10.py",
    "README.txt",
    "requirements.txt",
    "running_servers.py",
    "rotation.py",
    "scheduler_v10.py",
    "server_manager.py",
    "server_types.py",
    "START.bat",
    "usage.py",
    "_app.html",
    "_signin.html",
    "__READ_ME_FIRST.txt",
]

SHIP_DIRS = ["assets", "deploy"]

# Old FoS-era logo art. Superseded by assets/kellex_mc*.{png,svg} and
# kellex_minecraft.ico; nothing in the app references them.
SKIP_ASSETS = {
    "logo.svg", "logo_16.png", "logo_32.png", "logo_48.png", "logo_64.png",
    "logo_128.png", "logo_256.png", "logo_wide.png", "kellex_manager.ico",
}


def run_invariants():
    print("Running invariant checks first...\n")
    result = subprocess.run(
        [sys.executable, os.path.join(ROOT, "tools", "check_invariants.py")])
    return result.returncode == 0


def build(out_dir, name):
    staging = tempfile.mkdtemp(prefix="ksm_build_")
    payload = os.path.join(staging, name)
    os.makedirs(payload)

    missing = []
    try:
        for filename in SHIP:
            src = os.path.join(ROOT, filename)
            if not os.path.exists(src):
                missing.append(filename)
                continue
            os.makedirs(os.path.dirname(os.path.join(payload, filename)), exist_ok=True)
            shutil.copy2(src, os.path.join(payload, filename))

        for dirname in SHIP_DIRS:
            src = os.path.join(ROOT, dirname)
            if not os.path.isdir(src):
                missing.append(dirname + "/")
                continue
            shutil.copytree(
                src, os.path.join(payload, dirname),
                ignore=shutil.ignore_patterns(*SKIP_ASSETS))

        if missing:
            print("\nERROR: missing files: " + ", ".join(missing))
            return None

        os.makedirs(out_dir, exist_ok=True)
        zip_path = os.path.join(out_dir, name + ".zip")
        if os.path.exists(zip_path):
            os.remove(zip_path)

        count = 0
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for folder, _dirs, files in os.walk(payload):
                for filename in sorted(files):
                    full = os.path.join(folder, filename)
                    zf.write(full, os.path.relpath(full, payload))
                    count += 1

        with open(os.path.join(payload, "core.py"), "rb") as f:
            core_hash = hashlib.sha256(f.read()).hexdigest()

        size_kb = os.path.getsize(zip_path) / 1024
        print(f"\nBuilt {zip_path}")
        print(f"  {count} files, {size_kb:.1f} KB")
        print(f"  core.py {core_hash[:16]}")
        return zip_path
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=DEFAULT_OUT,
                        help="output directory (default: ~/Downloads)")
    parser.add_argument("--name", default="KellexServerManager_v1_0_0_12",
                        help="zip/folder name without .zip")
    parser.add_argument("--skip-checks", action="store_true",
                        help="build even if invariant checks fail")
    args = parser.parse_args()

    if not args.skip_checks and not run_invariants():
        print("\nRefusing to build: invariant checks failed.")
        return 1

    return 0 if build(args.out, args.name) else 1


if __name__ == "__main__":
    sys.exit(main())
