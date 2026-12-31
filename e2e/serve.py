"""Launch the manager for the browser tests, sealed off from real data.

    python e2e/serve.py <port>

Every place the manager keeps state hangs off APPDATA / the home folder
(profiles default to ~/Documents/Kellex), so those are pointed at a fresh
temp folder BEFORE anything is imported, and the start is REFUSED if any data
path still resolves outside it. The backup schedulers are deliberately not
started, and nothing here opens a browser.
"""
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
port = int(sys.argv[1]) if len(sys.argv) > 1 else 8766

sandbox = os.path.join(tempfile.gettempdir(), "ksm-e2e-sandbox")
shutil.rmtree(sandbox, ignore_errors=True)
os.makedirs(os.path.join(sandbox, "Documents"))
for k in ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME", "XDG_CONFIG_HOME"):
    os.environ[k] = sandbox

sys.path.insert(0, ROOT)
import core      # noqa: E402
import core_v10  # noqa: E402

real = os.path.realpath(sandbox)
for label, p in (("user data", core._platform_user_data_dir()),
                 ("app config", core_v10._platform_app_config_dir()),
                 ("profiles", core_v10.get_profiles_dir())):
    if p and not os.path.realpath(p).startswith(real):
        sys.exit(f"REFUSED: {label} resolves to {p}, outside the sandbox {sandbox}")
    print(f"sandboxed {label}: {p}")

import browser_gui  # noqa: E402
browser_gui.app.run(host="127.0.0.1", port=port, debug=False, use_reloader=False)
