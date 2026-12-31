"""Use a freshly deployed manager the way a person would. See deploy.yml.

    python deploy_test.py first URL SETUP_CODE    make the admin and a Bedrock server, join it, set a rule
    python deploy_test.py again URL               after a restart or update: it all came back
"""
import http.cookiejar
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BEDROCK = "1.26.70.3"       # the newest the scripted player can speak
PORT = "19250"
ME = {"username": "admin", "password": "test-only-password"}
step, URL = sys.argv[1], sys.argv[2]
web = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def api(path, body=None):
    q = urllib.request.Request(URL + path, None if body is None else json.dumps(body).encode(), {"Content-Type": "application/json"})
    try:
        with web.open(q, timeout=120) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return {"success": False, "status": e.code, "body": e.read(300)}


def must(path, body):
    r = api(path, body)
    assert r.get("success"), f"{path}: {r}"
    return r


def wait(what, check, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        got = check()
        if got:
            return got
        time.sleep(1)
    raise AssertionError(f"timed out waiting for {what}")


def console(pid):
    return "\n".join(api(f"/api/v10/profiles/{pid}/console?max_lines=2000").get("lines", []))


def play(pid):
    wait("Bedrock to start", lambda: re.search(r"Accepting clients[\s\S]*Server started", console(pid)), 120)
    r = subprocess.run(["node", "--experimental-ffi", os.path.join(ROOT, "tools", "realserver", "player.js"),
                        urllib.parse.urlsplit(URL).hostname, PORT, "10"], capture_output=True, text=True, timeout=120)
    print(r.stdout.strip() or r.stderr[-2000:], flush=True)
    assert r.returncode == 0, console(pid)[-2000:]


def rule(pid, command, answer):
    must(f"/api/v10/profiles/{pid}/console_input", {"command": command})
    wait(command, lambda: re.search(answer, console(pid), re.I), 15)


if step == "first":
    assert api("/api/v10/profiles")["status"] == 401, "it works before anyone signed in"
    assert api("/auth/users", {**ME, "setup": "wrong"})["status"] == 401, "it takes a wrong setup code"
    must("/auth/users", {**ME, "setup": sys.argv[3]})
    print("PASS only the setup code makes the first admin", flush=True)
    must("/api/v10/workspace", {"path": "/data/Kellex"})
    r = must("/api/v10/wizard/finalize", {"name": "Deployed", "type": "bedrock", "mc_version": BEDROCK, "auto_restart": True})
    pid = r["profile"]["id"]
    p = wait("Bedrock to install", lambda: (lambda x: x if x.get("done") else None)(api("/api/setup/install_progress")), 300)
    assert not p["error"], p
    # The public address is set as docs/PLAYIT.md says. Players at home must still get in.
    must(f"/api/v10/profiles/{pid}/server_properties", {"updates": {
        "server-udp-ports": f"41234:{int(PORT) + 1}", "server-public-ip": "203.0.113.25",
        "server-port": PORT, "online-mode": "false", "allow-list": "false"}})
    must(f"/api/v10/profiles/{pid}/start", {})
    play(pid)
    rule(pid, "gamerule keepInventory true", r"keepInventory.*true")
    print("PASS a player joined a Bedrock server the wizard made", flush=True)
    now = wait("the CPU and memory graphs", lambda: api(f"/api/v10/profiles/{pid}/usage").get("points"), 60)[-1]
    assert 0 <= now[1] <= 100 and 50e6 < now[2] < 4e9, now
    print(f"PASS the graphs show {now[1]}% CPU and {now[2] // 2**20} MB", flush=True)
else:
    must("/auth/login", ME)
    pid = api("/api/v10/profiles")["profiles"][0]["id"]
    play(pid)
    rule(pid, "gamerule keepInventory", r"keepInventory.*true")
    print("PASS the account, the server and its world came back by themselves", flush=True)
