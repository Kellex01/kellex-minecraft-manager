"""The weekly "is anything about to break?" check, for every server.

    python weekly.py --profile <main server's profile folder> --folder <where reports go>
                     [--extra <clients-only mods>] [--wait-hours 12] [--post OWNER/REPO] [--fix]

Tests the main server as it is, then with the newest mods, then on the newest
Minecraft, each on its own copy. Then starts a copy of each Bedrock server beside it
(bedrock.py). Writes report.md. --post hands it to that GitHub repository,
which keeps one issue up to date (.github/workflows/server-report.yml). Use a private
one: the report names your servers and mods.

Without --fix nothing real changes. With it, only what is already broken is touched,
and only with something that passed on a copy: Bedrock add-ons that do not start, and
Geyser and Floodgate when tablets are locked out. Everything else is only reported.
"""
import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

import bedrock
import rehearse as rh
from rehearse import client_pack

TABLETS = ("geyser-fabric", "floodgate")    # server only: changing these never affects a Prism computer
NEEDED = {"fabric-api", "geyser-fabric", "floodgate"}   # without these nobody joins, so do not bother


def ver(text):
    """26.71 from "1.26.71.1" or "26.71": Bedrock's own numbers carry a leading 1."""
    n = [int(x) for x in re.findall(r"\d+", text or "")]
    return tuple((n[1:] if n and n[0] == 1 else n)[:2])


def newest_versions():
    java = json.loads(rh.fetch("https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"))["latest"]["release"]
    links = json.loads(rh.fetch("https://net-secondary.web.minecraft-services.net/api/v1.0/download/links"))
    url = next(x["downloadUrl"] for x in links["result"]["links"] if x["downloadType"] == "serverBedrockWindows")
    return java, ".".join(map(str, ver(re.search(r"bedrock-server-([\d.]+)\.zip", url)[1])))


def ok(run):
    return bool(run) and "error" not in run and not any(v.startswith("FAIL") for v in run["results"].values())


def detail(run):
    if "error" in run:
        return ["could not finish: " + run["error"]]
    out = []
    for who, v in run["results"].items():
        word = {"PASS": "joined", "FAIL": "**was refused**"}.get(v.split()[0], "not tested")
        why = re.sub(r" \(\+[\d.]+s\)$", "", v.split(" ", 1)[-1])[:300]
        out.append(f"{who}: {word}" + ("" if word == "joined" else f" ({why})"))
    return out


def judge(f):
    """(headline, [body lines]) in plain words. The headline changes only when the news does."""
    heads, body, now, upd, new = [], [], f["now"], f.get("update"), f.get("new")
    limit = now.get("bedrock_limit") or f.get("last_limit")
    fixed = upd and ok(upd) and not f.get("clients_break") and ver(upd.get("bedrock_limit")) >= ver(f["bedrock"])

    if not limit:
        body.append(f"**Tablets:** newest is {f['bedrock']}; could not tell what the server accepts.")
    elif ver(f["bedrock"]) > ver(limit):
        heads.append(f"Tablets on {f['bedrock']} " + ("were locked out; that is fixed" if f.get("applied") else
                     "may be locked out" + (", and the tested update fixes it" if fixed else "")))
        body.append(f"**Tablets:** the newest version is {f['bedrock']}, but the server accepts up to {limit}. "
                    + (f"**Fixed:** put on the real server after passing on a copy: {f['applied']}." if f.get("applied") else
                       "The tested update below raises that." if fixed else
                       "No tested fix yet. Ask players not to update Minecraft on their tablets."))
    else:
        body.append(f"**Tablets:** fine. The newest version is {f['bedrock']} and the server accepts up to {limit}.")

    if "error" in now:
        heads.append("Not tested this time")
    elif not ok(now):
        heads.append("A test player could not join the server as it is now")
    body.append(f"**The server as it is (Minecraft {f['mc']}):** " + "; ".join(detail(now)) + ".")

    if not upd:
        body.append("**Mod updates:** none.")
    else:
        what = "; ".join(upd.get("notes") or ["Fabric Loader " + upd.get("loader", "")])
        if ok(upd) and not f.get("clients_break"):
            heads.append("A mod update passed the test")
            body.append(f"**Mod updates:** passed on a copy. {what}. " + "; ".join(detail(upd)) + ".")
        else:
            failed = lambda run: {k for k, v in run.get("results", {}).items() if v.startswith("FAIL")}  # noqa: E731
            same = "error" not in upd and not f.get("clients_break") and failed(upd) <= failed(now)
            heads.append("The newest mods do not fix it" if same else "Do not update the mods yet")
            body.append(f"**Mod updates:** {'these do not help' if same else 'do NOT take these yet'}. {what}. " + "; ".join(detail(upd)) + ".")
        if f.get("clients_break"):
            body.append("Prism computers would have trouble with: " + "; ".join(f["clients_break"]) + ".")

    if f["java"] == f["mc"]:
        body.append(f"**Minecraft:** {f['mc']} is the newest.")
    elif f.get("lost"):
        shown = sorted(f["lost"], key=lambda n: (not re.match("geyser|floodgate|fabric api", n, re.I), n.lower()))
        rest = f", and {len(shown) - 10} more" if len(shown) > 10 else ""
        body.append(f"**Minecraft {f['java']} is out: wait.** {len(shown)} mods have no version for it yet: "
                    + ", ".join(shown[:10]) + rest + "." + (" The rest: " + "; ".join(detail(new)) + "." if new else ""))
    elif new and ok(new):
        heads.append(f"Minecraft {f['java']} looks ready to plan")
        body.append(f"**Minecraft {f['java']} is out** and every mod has a version for it. " + "; ".join(detail(new)) + ".")
    else:
        body.append(f"**Minecraft {f['java']} is out: wait.** " + "; ".join(detail(new) if new else ["not tested"]) + ".")
    return "; ".join(heads) or "Nothing to do", body


def judge_bedrock(name, b, newest):
    """(headline or "", one line) for a Bedrock server."""
    if "error" in b:
        return f"{name}: not tested this time", f"**{name}:** not tested ({b['error']})."
    heads, text = [], f"**{name}** (Bedrock {b['version']}): "
    n = len(b["broken"])
    count = f"{n} add-on{'s do' if n != 1 else ' does'} not work"
    if b["behind"]:
        heads.append(f"tablets on {newest} cannot join until it is updated")
        text += f"**too old.** Tablets on {newest} cannot join until the server is updated. "
        if n:
            text += f"{count} on it now, and many may start working with that update."
        return f"{name}: " + ", ".join(heads), text.strip()
    if b["fixed"]:
        heads.append(f"fixed {', '.join(x.split(' (')[0] for x in b['fixed'])}")
        text += f"**fixed** {'; '.join(b['fixed'])}. The old ones and the world are kept in `{b['kept']}`. "
    if b["ready"]:
        heads.append("a tested add-on fix is ready")
        text += f"a newer version works on a copy: {'; '.join(b['ready'])}. "
    if n:
        heads.append(count)
        text += f"{count}: " + "; ".join(f"{k} ({v})" for k, v in b["broken"].items()) + "."
    elif not b["fixed"]:
        text += "every add-on starts."
    if b.get("note"):
        text += f" Note: {b['note']}."
    return f"{name}: " + ", ".join(heads) if heads else "", text.strip()


def siblings(profile):
    """The other servers: [(name, type, folder)]."""
    out, root = [], os.path.dirname(os.path.abspath(profile))
    for d in sorted(os.listdir(root)):
        path = os.path.join(root, d)
        try:
            with open(os.path.join(path, "profile.json"), encoding="utf-8") as fh:
                p = json.load(fh)
        except (OSError, ValueError):
            continue
        if not os.path.samefile(path, profile):
            out.append((p.get("name") or d, p.get("type", ""), path))
    return out


def others(profile, newest, work, fix, say):
    """[(headline or "", line)] for every other server. One that fails does not hide the rest.

    All of them use the same folder, one after the other: Windows Firewall shows an alert
    for every new path a server runs from, so this way there is one alert, once."""
    out = []
    for name, kind, path in siblings(profile):
        say(f"{name}...")
        if kind != "bedrock":
            out.append(("", f"**{name}:** not checked. Only the main Java server is."))
            continue
        try:
            shutil.rmtree(work, ignore_errors=True)
            got = bedrock.check(path, work, newest, fix, say)
        except (bedrock.CannotRun, OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
            got = {"error": str(e)[:300]}
        out.append(judge_bedrock(name, got, newest))
    return out


def fix_tablets(profile, tested, today=None):
    """Swap in the Geyser and Floodgate that passed. The old ones are kept beside the server."""
    if rh.running(profile):
        raise rh.CannotRun("the server was turned on meanwhile")
    live = os.path.join(profile, "server", "mods")
    old = {k: m for k, m in client_pack.scan(live).items() if k in TABLETS}
    new = {k: m for k, m in client_pack.scan(tested).items() if k in TABLETS and k in old and m["sha1"] != old[k]["sha1"]}
    keep = os.path.join(profile, f"mods.replaced-{today or datetime.datetime.now():%Y-%m-%d_%H-%M-%S}")
    os.makedirs(keep)
    done, added = [], []
    try:
        for m in new.values():      # copied under a name Fabric ignores, so a crash cannot leave two versions
            shutil.copy2(m["path"], os.path.join(live, m["file"] + ".new"))
        for k, m in new.items():
            shutil.move(old[k]["path"], os.path.join(keep, old[k]["file"]))
            done.append(old[k])
            os.replace(os.path.join(live, m["file"] + ".new"), os.path.join(live, m["file"]))
            added.append(m["file"])
    except BaseException:
        for n in added:
            os.remove(os.path.join(live, n))
        for m in done:
            shutil.move(os.path.join(keep, m["file"]), m["path"])
        for m in new.values():
            if os.path.exists(os.path.join(live, m["file"] + ".new")):
                os.remove(os.path.join(live, m["file"] + ".new"))
        raise
    return keep


def client_trouble(mods_dir, extra, mc, loader):
    """What a Prism computer could not start, for this mods folder."""
    mods = client_pack.scan(mods_dir)
    if extra and os.path.isdir(extra):
        mods = client_pack.add_extras(mods, extra)
    _, skip = client_pack.resolve(mods, mc, loader)
    bad = {**client_pack.unmet(mods, skip, mc, loader), **client_pack.unusable(mods, skip, mc, loader)}
    return {k: f"{k} (needs {', '.join(v)})" for k, v in bad.items()}


def check(profile, folder, extra, work, say, fix=False):
    with open(os.path.join(profile, "profile.json"), encoding="utf-8") as fh:
        rt = json.load(fh)["runtime"]
    mc, loader = rt["mc_version"], rt["fabric_loader_version"]
    java, bedrock_newest = newest_versions()
    f = {"mc": mc, "java": java, "bedrock": bedrock_newest}
    live = os.path.join(profile, "server", "mods")
    mods = client_pack.scan(live)
    geyser = next((m["sha1"] for m in mods.values() if m["id"] == "geyser-fabric"), "")
    state_path = os.path.join(folder, "state.json")
    state = {}
    if os.path.exists(state_path):
        with open(state_path) as fh:
            state = json.load(fh)
    if state.get("geyser") == geyser:
        f["last_limit"] = state.get("limit")

    def run(name, **kw):
        say(f"{name}...")
        try:
            got = rh.rehearse(profile, os.path.join(work, name), say=say, **kw)
        except (rh.CannotRun, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as e:
            got = {"error": str(e)[:300]}
            log = os.path.join(work, name, "console.log")
            if os.path.exists(log):
                shutil.copy2(log, os.path.join(folder, f"failed-{name}.log"))
        say(json.dumps(got.get("results", got)))
        return got

    f["now"] = run("now")
    if f["now"].get("bedrock_limit"):
        with open(state_path, "w") as fh:
            json.dump({"geyser": geyser, "limit": f["now"]["bedrock_limit"]}, fh)

    if rh.newer(mods, *rh.lookup(mods, mc)) or rh.newest_loader(mc) != loader:
        f["update"] = run("update", update=True)
        if "error" not in f["update"]:
            before = client_trouble(live, extra, mc, loader)
            after = client_trouble(f["update"]["mods"], extra, mc, f["update"]["loader"])
            f["clients_break"] = [after[k] for k in after if k not in before]
        limit = f["now"].get("bedrock_limit")
        if fix and limit and ver(bedrock_newest) > ver(limit):
            t = run("tablets", update=True, only=TABLETS)
            if ok(t) and t["results"].get("Bedrock newest", "").startswith("PASS") and ver(t.get("bedrock_limit")) >= ver(bedrock_newest):
                try:
                    kept = fix_tablets(profile, t["mods"])
                    f["applied"] = "; ".join(t["notes"]) + f" (the old ones are in `{os.path.basename(kept)}`)"
                except (rh.CannotRun, OSError) as e:
                    say(f"tested tablet fix not applied: {e}")
    if java != mc:
        everything = {**mods, **(client_pack.scan(extra) if extra and os.path.isdir(extra) else {})}
        known, release, newest = rh.lookup(everything, java)
        have = {m["id"] for m in everything.values() if m["sha1"] in release or m["sha1"] in newest}
        if NEEDED - have:
            f["lost"] = sorted(m["name"] for k, m in everything.items() if k not in have)
        else:
            f["new"] = run("new", to=java)
            f["lost"] = [n.split(":")[0] for n in f["new"].get("notes", []) if n.endswith("left out")]
            f["lost"] += [m["name"] for k, m in everything.items() if k not in mods and k not in have]
    return f


def post(repo, headline, report):
    gh = shutil.which("gh")
    if not gh:
        raise OSError("the GitHub command line tool (gh) was not found")
    r = subprocess.run([gh, "workflow", "run", "server-report.yml", "-R", repo, "--json"], text=True,
                       input=json.dumps({"headline": headline, "report": report}), capture_output=True,
                       encoding="utf-8", errors="replace", creationflags=rh.NO_WINDOW, timeout=60)
    if r.returncode:
        raise OSError("GitHub did not take the report: " + r.stderr.strip()[:300])


def main(argv=None):
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--profile", required=True)
    a.add_argument("--folder", required=True)
    a.add_argument("--extra")
    a.add_argument("--wait-hours", type=float, default=0, help="how long to wait for the real server to be off")
    a.add_argument("--post", metavar="OWNER/REPO", help="send the report to this repository, best a private one")
    a.add_argument("--fix", action="store_true", help="repair what is broken, if the repair passed on a copy")
    o = a.parse_args(argv)
    log = open(os.path.join(o.folder, "weekly.log"), "w", encoding="utf-8")

    def say(text):
        for out in (log, sys.stdout):
            if out:     # pythonw has no stdout
                print(f"{datetime.datetime.now():%H:%M:%S} {text}", file=out, flush=True)
    work = tempfile.mkdtemp(prefix="kellex_weekly_")
    copies = os.path.join(o.folder, "bedrock-copies")
    shutil.rmtree(copies, ignore_errors=True)
    code = 0
    try:
        end = time.time() + o.wait_hours * 3600
        while rh.running(o.profile) and time.time() < end:
            time.sleep(300)
        headline, body = judge(check(o.profile, o.folder, o.extra, work, say, o.fix))
    except Exception as e:      # whatever went wrong, silence would read as "all fine"
        headline, body, code = "The weekly check failed", [f"{type(e).__name__}: {str(e)[:500]}"], 2
    finally:
        shutil.rmtree(work, ignore_errors=True)
    changed = "**Fixed:**" in "".join(body)
    try:        # after the main server, and whatever happened to it
        rest = others(o.profile, newest_versions()[1], copies, o.fix, say)
        heads = [h for h, _ in rest if h]
        headline = "; ".join(([] if heads and headline == "Nothing to do" else [headline]) + heads)
        body += ["## The other servers"] * bool(rest) + [line for _, line in rest]
        changed = changed or any("**fixed**" in line for _, line in rest)
    except Exception as e:
        headline, code = headline + "; the other servers were not checked", 2
        body.append(f"The other servers: {type(e).__name__}: {str(e)[:500]}")
    finally:
        shutil.rmtree(copies, ignore_errors=True)
    report = (f"Checked {datetime.date.today()} on copies. "
              + ("**Something broken was repaired on a real server, see below.**" if changed else "No real server was changed.")
              + "\n\n") + "\n\n".join(body) + (
        "\n\nNever tested here: signing in with a real account, the newest tablet connection, joining from "
        "outside, modded Prism clients actually starting, and whether an add-on that starts plays well.")
    with open(os.path.join(o.folder, "report.md"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(f"# {headline}\n\n{report}\n")
    say(f"{headline}\n{report}")
    if o.post:
        try:
            post(o.post, headline, report)
            say("sent to GitHub")
        except (OSError, subprocess.TimeoutExpired) as e:
            say(f"NOT sent: {e}")
            code = 2
    log.close()
    return code


if __name__ == "__main__":
    sys.exit(main())
