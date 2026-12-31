"""Bring two servers over, let only one run, switch between them, and set the nightly backup."""
import os
import sys
import zipfile

import pytest
from playwright.sync_api import expect

from conftest import own_manager

SERVER = f"""#!{sys.executable}
import sys
print("Server started.", flush=True)
print("Player connected: Sam, xuid: 1", flush=True)
for line in sys.stdin:
    if line.strip() == "stop":
        break
"""


@pytest.mark.skipif(os.name == "nt", reason="the stand-in server is a Unix script")
def test_two_servers_take_turns(browser, tmp_path):
    with own_manager() as (url, post, _):
        page = browser.new_context(base_url=url, reduced_motion="reduce").new_page()
        errors, asked = [], []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("dialog", lambda d: (asked.append(d.message), d.accept()))
        # The page asks for a minute's warning. It is cut short here, after a look at what was asked.
        waits = []
        page.route("**/switch", lambda r: (waits.append(r.request.post_data_json), r.continue_(post_data='{"warning_minutes": 0}')))
        page.goto("/")
        page.get_by_role("navigation").get_by_text("Settings").first.click()
        bring = page.locator("#bring-card")
        for name in ("Survival", "Creative"):
            path = tmp_path / f"{name}.zip"
            with zipfile.ZipFile(path, "w") as z:
                z.writestr("bedrock_server", SERVER)
                z.writestr("worlds/W/level.dat", "x")
                z.writestr("server.properties", f"level-name=W\nserver-port={29142 + len(name)}\nserver-udp-ports={name}\n")
            bring.get_by_label("Name").fill(name)
            bring.get_by_label("Zip file").set_input_files(path)
            bring.get_by_role("button", name="Bring it over").click()
            expect(bring.get_by_role("status")).to_have_text(f"{name} is here.")
        rotation = page.locator("#rotation-card")
        rotation.get_by_label("Servers that can run at the same time").select_option("1")
        rotation.get_by_label("Bedrock players always join at the address of").select_option("Survival")
        rotation.get_by_role("button", name="Save").click()
        expect(page.locator("#toast")).to_have_text("Saved")

        cards = page.locator(".v10-profile-card")
        cards.filter(has_text="Survival").locator(".v10-card-start").click()
        expect(page.locator("#toast")).to_contain_text("Server starting")
        page.wait_for_timeout(800)
        cards.filter(has_text="Creative").locator(".v10-card-start").click()
        expect(page.locator("#toast")).to_have_text("Switched", timeout=20000)
        assert "Survival is running" in asked[-1] and "1 playing: Sam. They get a warning one minute before" in asked[-1], asked
        assert waits == [{"warning_minutes": 1}]
        servers = lambda: {s["name"]: s for s in page.request.get("/api/v1/servers").json()["servers"]}
        now = servers()
        assert (now["Survival"]["running"], now["Creative"]["running"], now["Creative"]["last_job"]["said"]) == (False, True, "Switched"), now
        assert now["Creative"]["port"] == now["Survival"]["port"]

        page.reload()
        page.get_by_role("navigation").get_by_text("Settings").first.click()
        expect(page.locator("#rotation-most")).to_have_value("1")
        expect(page.locator("#rotation-address")).to_have_value(now["Survival"]["id"])
        if os.environ.get("KSM_SHOTS"):
            page.locator("#rotation-card").scroll_into_view_if_needed()
            page.screenshot(path=os.path.join(os.environ["KSM_SHOTS"], "rotation.png"))

        page.evaluate("openTab('management')")
        page.get_by_label("Every night at").fill("03:30")
        page.locator("button[onclick='saveAutoBackup()']").click()
        expect(page.locator("#toast")).to_have_text("Auto-backup set: every night at 03:30, keep 7")
        page.reload()
        page.evaluate("openTab('management')")
        expect(page.get_by_label("Every night at")).to_have_value("03:30")
        if os.environ.get("KSM_SHOTS"):
            page.screenshot(path=os.path.join(os.environ["KSM_SHOTS"], "nightly.png"))
        assert not errors, errors
        page.context.close()
