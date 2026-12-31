"""Runs in GitHub Actions: keep one issue showing the newest weekly report.

Comments (which notifies) only when the headline changes, or when no report has
arrived for 9 days. A quiet week edits the issue and notifies nobody.
"""
import datetime
import json
import os
import re
import subprocess

TITLE, LIMIT_DAYS = "Minecraft server: weekly check", 9
MARK = re.compile(r"<!-- checked=(\S+) late=(\d) headline=(.*?) -->")


def clean(text):
    """Mod names come from other people: no mentions, no hidden comments."""
    return text.replace("@", "(at)").replace("<!--", "").replace("-->", "").strip()


def plan(old_body, headline, report, today):
    """(new body or None, comment or None)."""
    m = MARK.search(old_body or "")
    if headline:
        headline = " ".join(clean(headline).split())
        body = f"## {headline}\n\n{clean(report)}\n\n<!-- checked={today} late=0 headline={headline} -->"
        return body, None if m and m[3] == headline and m[2] == "0" else f"**{headline}**\n\n{clean(report)}"
    if not m or m[2] == "1" or (today - datetime.date.fromisoformat(m[1])).days < LIMIT_DAYS:
        return None, None
    return (old_body.replace(m[0], m[0].replace("late=0", "late=1")),
            f"**No weekly report since {m[1]}.** The check on the PC may have stopped. Its log is "
            "`Documents\\Kellex Weekly Check\\weekly.log`.")


def gh(*args, **kw):
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True, encoding="utf-8", **kw).stdout


def main():
    found = [i for i in json.loads(gh("issue", "list", "--state", "all", "--author", "app/github-actions",
                                      "--limit", "50", "--json", "number,title,body,state")) if i["title"] == TITLE]
    issue = found[0] if found else None
    body, comment = plan(issue and issue["body"], os.environ.get("HEADLINE", ""), os.environ.get("REPORT", ""),
                         datetime.datetime.now(datetime.timezone.utc).date())
    if not body:
        print("nothing to change")
    elif not issue:
        print(gh("issue", "create", "--title", TITLE, "--assignee", os.environ["OWNER"], "--body-file", "-", input=body))
    else:
        n = str(issue["number"])
        if issue["state"] == "CLOSED":
            gh("issue", "reopen", n)
        gh("issue", "edit", n, "--body-file", "-", input=body)
        if comment:
            gh("issue", "comment", n, "--body-file", "-", input=comment)
        print("updated", n, "and commented" if comment else "quietly")


if __name__ == "__main__":
    main()
