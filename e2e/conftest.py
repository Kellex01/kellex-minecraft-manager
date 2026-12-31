"""Starts the manager in a sealed sandbox (see serve.py) for the browser tests."""
import contextlib
import glob
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))

# Known defects, recorded so they do not hide NEW ones (the
# rule: write the faults you are not fixing into the baseline). Remove an entry
# the moment its fix lands - the test then guards the fix.
# Matched against the message text AND the URL the console blames, so a 404
# from any OTHER route still fails.
KNOWN_CONSOLE_ERRORS = (
    # _app.html calls /api/data/previous_installs; browser_gui.py has no such
    # route, so the "import a previous install" list never fills on a fresh setup.
    "data/previous_installs",
)


def _known(msg):
    where = (msg.location or {}).get("url", "")
    return any(k in msg.text or k in where for k in KNOWN_CONSOLE_ERRORS)


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def own_manager():
    """A manager apart from the shared one: (address, a function that posts to it, its folder)."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        port = _free_port()
        url = f"http://127.0.0.1:{port}"

        def post(path, body):
            q = urllib.request.Request(url + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
            with urllib.request.urlopen(q, timeout=20) as r:
                answer = json.load(r)
            assert answer["success"], answer
            return answer

        with open(os.path.join(tmp, "log"), "w") as log:
            proc = subprocess.Popen([sys.executable, os.path.join(HERE, "serve.py"), str(port)], stdout=log,
                                    stderr=subprocess.STDOUT, env={**os.environ, "TMPDIR": tmp, "TEMP": tmp, "TMP": tmp})
            try:
                for _ in range(100):
                    try:
                        urllib.request.urlopen(url + "/login", timeout=1).close()
                        break
                    except OSError:
                        time.sleep(0.3)
                post("/api/v10/workspace", {"path": os.path.join(tmp, "Kellex")})
                yield url, post, tmp
            finally:
                proc.terminate()
                proc.wait(20)


@pytest.fixture(scope="session")
def base_url():
    port = _free_port()
    # Output goes to a FILE, never an unread PIPE: Flask logs every request,
    # and a full pipe buffer blocks the server mid-request.
    log_path = os.path.join(HERE, "server.log")
    log = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-u", os.path.join(HERE, "serve.py"), str(port)],
                            stdout=log, stderr=subprocess.STDOUT)
    url = f"http://127.0.0.1:{port}"
    for _ in range(60):
        if proc.poll() is not None:
            log.flush()
            raise RuntimeError("manager exited early:\n" + open(log_path, encoding="utf-8").read())
        try:
            urllib.request.urlopen(url + "/api/status", timeout=1)
            break
        except Exception:
            time.sleep(0.5)
    else:
        proc.kill()
        raise RuntimeError("manager did not come up in 30 s")
    yield url
    proc.terminate()
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        proc.kill()
    log.close()


@pytest.fixture
def ui(page, base_url):
    """A page on the manager that FAILS the test on any uncaught error or any
    console error not in KNOWN_CONSOLE_ERRORS."""
    problems = []
    page.on("pageerror", lambda e: problems.append(f"uncaught: {e}"))
    page.on("console", lambda m: m.type == "error" and not _known(m)
            and problems.append(f"console: {m.text} [{(m.location or {}).get('url', '')}]"))
    page.goto(base_url + "/")
    page.wait_for_load_state("networkidle")
    yield page
    assert problems == [], "errors in the page:\n" + "\n".join(problems)


@pytest.fixture
def people(browser, base_url):
    """Separate browsers, and sign-in turned off again afterwards for the other tests."""
    contexts = []

    def new(**options):
        contexts.append(browser.new_context(base_url=base_url, **options))
        return contexts[-1].new_page()
    yield new
    for c in contexts:
        c.close()
    for f in glob.glob(os.path.join(tempfile.gettempdir(), "ksm-e2e-sandbox", "**", "accounts.json"), recursive=True):
        os.remove(f)
