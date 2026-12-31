"""End-user journeys through the Minecraft manager, in a real browser.

Nothing here starts a Minecraft server or completes the profile wizard -
those download server jars. Each journey is something a person does on the
screen, checked by what they would see.
"""
import json
import os
import time
import urllib.request

from playwright.sync_api import expect

TABS = ["Console", "Mods", "Players", "World", "Management", "Settings"]


def api(base_url, path):
    with urllib.request.urlopen(base_url + "/api/" + path, timeout=5) as r:
        return json.load(r)


def test_first_run_shows_an_offline_server_with_only_start_available(ui):
    expect(ui.get_by_text("Server Offline")).to_be_visible()
    expect(ui.get_by_role("button", name="▶ Start")).to_be_enabled()
    for name in ("■ Stop", "⚠ Safe Stop", "✕ Kill"):
        expect(ui.get_by_role("button", name=name)).to_be_disabled()


def test_every_tab_opens_and_leaves_the_dashboard(ui):
    quick = ui.get_by_text("⚡ Quick Actions")
    expect(quick).to_be_visible()
    for tab in TABS:
        ui.get_by_role("navigation").get_by_text(tab).first.click()
        expect(quick).to_be_hidden()
    ui.get_by_role("navigation").get_by_text("Dashboard").first.click()
    expect(quick).to_be_visible()


def test_new_profile_wizard_walks_forward_and_cancels_cleanly(ui, base_url):
    before = api(base_url, "profiles")
    ui.get_by_role("button", name="➕ Add Profile").click()
    expect(ui.get_by_role("heading", name="🧸 New Managed Profile")).to_be_visible()
    expect(ui.get_by_text("Step 1 of 12")).to_be_visible()
    ui.get_by_label("Profile name").fill("E2E Test World")
    ui.get_by_role("button", name="Next »").click()
    expect(ui.get_by_text("Step 2 of 12")).to_be_visible()
    # past step 1, Cancel asks before throwing work away - a person says OK
    prompts = []
    ui.once("dialog", lambda d: (prompts.append(d.message), d.accept()))
    ui.get_by_role("button", name="× Cancel").click()
    assert prompts, "cancelling mid-wizard should ask for confirmation"
    expect(ui.get_by_role("heading", name="🧸 New Managed Profile")).to_be_hidden()
    assert api(base_url, "profiles") == before, "cancelling the wizard must not create a profile"


def test_start_with_no_profile_is_refused_without_breaking_the_page(ui, base_url):
    ui.get_by_role("button", name="▶ Start").click()
    ui.wait_for_timeout(1500)
    assert api(base_url, "status")["running"] is False
    expect(ui.get_by_text("Server Offline")).to_be_visible()


def test_wizard_creates_a_paper_server_from_its_own_versions(ui, base_url):
    asked, sent = [], []
    ui.route("**/api/setup/mc_versions*", lambda r: (
        asked.append(r.request.url.split("loader=")[1]), r.fulfill(json={"versions": ["26.1.2", "1.21.11"]})))
    ui.route("**/api/setup/detect_java", lambda r: r.fulfill(json={"javas": [{"path": "/java", "version": "25"}]}))
    # Creating it for real would download a server.
    ui.route("**/api/v10/wizard/finalize", lambda r: (
        sent.append(r.request.post_data_json), r.fulfill(json={"success": True, "installing": False, "profile": {"id": "x"}})))
    ui.get_by_role("button", name="➕ Add Profile").click()
    ui.get_by_label("Profile name").fill("Paper World")
    ui.get_by_label("Server type").select_option(label="Vanilla")
    expect(ui.get_by_text("Step 1 of 10")).to_be_visible()     # no loader version, no Geyser
    ui.get_by_label("Server type").select_option(label="Paper")
    expect(ui.get_by_text("Step 1 of 11")).to_be_visible()
    expect(ui.get_by_text("Plugins, no mods.")).to_be_visible()
    seen = []
    for step in range(2, 11):
        ui.get_by_role("button", name="Next »").click()
        expect(ui.get_by_text(f"Step {step} of 11")).to_be_visible()
        expect(ui.locator("#v10-wiz-body h3")).to_be_visible()
        seen.append(ui.locator("#v10-wiz-body h3").inner_text())
    assert "Bedrock crossplay (Geyser)" in seen and "Fabric loader version" not in seen
    expect(ui.locator("#v10-wiz-body")).to_contain_text("Java (Paper)")
    ui.get_by_role("button", name="Create Profile").click()
    expect(ui.get_by_role("heading", name="🧸 New Managed Profile")).to_be_hidden()
    assert asked == ["paper"]
    assert (sent[0]["loader"], sent[0]["mc_version"], sent[0]["java_path"]) == ("paper", "26.1.2", "/java")


def test_bedrock_installs_from_the_wizard_and_updates_in_settings(ui, base_url):
    sent, updates = [], []
    done = {"running": False, "done": True, "error": None, "step": "done", "messages": [{"time": "1", "text": "Bedrock 1.26.80.2 installed"}]}
    ui.route("**/api/v10/wizard/finalize", lambda r: (
        sent.append(r.request.post_data_json), r.fulfill(json={"success": True, "installing": True, "profile": {"id": "bed"}})))
    ui.route("**/api/setup/install_progress", lambda r: r.fulfill(json=done))
    ui.get_by_role("button", name="➕ Add Profile").click()
    ui.get_by_label("Profile name").fill("Kids World")
    ui.get_by_text("Standalone Bedrock dedicated server").click()
    for step in range(2, 7):
        ui.get_by_role("button", name="Next »").click()
        expect(ui.get_by_text(f"Step {step} of ")).to_be_visible()
    body = ui.locator("#v10-wiz-body")
    expect(body).to_contain_text("download and install the Bedrock server")
    expect(body.get_by_role("link", name="Minecraft's licence agreement (EULA)")).to_be_visible()
    ui.get_by_role("button", name="Create Profile").click()
    expect(ui.get_by_role("heading", name="🧸 New Managed Profile")).to_be_hidden()
    assert (sent[0]["type"], sent[0]["install_jar"]) == ("bedrock", True)

    ui.route("**/api/profiles/active", lambda r: r.fulfill(json={"id": "bed", "name": "Kids World", "type": "bedrock"}))
    ui.route("**/api/v10/profiles/bed/bedrock_update", lambda r: (
        updates.append(r.request.method), r.fulfill(json={"success": True, "current": "1.26.70.3", "latest": "1.26.80.2", "has_update": True})))
    ui.get_by_role("navigation").get_by_text("Settings").first.click()
    ui.get_by_text("Updates", exact=False).locator("visible=true").last.click()
    card = ui.locator("#bedrock-update")
    expect(card).to_contain_text("Version 1.26.80.2 is out. You have 1.26.70.3.")
    card.get_by_role("button", name="Update").click()
    expect(card.get_by_role("status")).to_have_text("Bedrock 1.26.80.2 installed")
    assert updates == ["GET", "POST"]


def test_dashboard_graphs_cpu_and_memory(ui, base_url):
    now = int(time.time())
    # Half an hour, off for ten minutes in the middle.
    points = [[now - 1800 + i * 15, 5 + i % 7 + (30 if 90 < i < 100 else 0), 700_000_000 + i * 4_000_000]
              for i in range(121) if not 40 < i < 80]
    asked = []
    ui.route("**/api/profiles/active", lambda r: r.fulfill(json={"id": "bed", "name": "Kids World", "type": "bedrock"}))
    ui.route("**/api/v10/profiles/bed/usage*", lambda r: (asked.append(r.request.url[-2:]), r.fulfill(json={
        "success": True, "points": points, "every": 15, "ram_total": 4 * 2**30, "ram_used": 3 * 2**30})))
    ui.reload()
    card = ui.locator("#dash-usage")
    expect(card).to_contain_text("The computer has 3 GB of 4 GB in use")
    assert card.locator("#usage-cpu path[stroke='var(--blue)']").count() == 2      # the gap is not drawn over
    if os.environ.get("KSM_SHOTS"):
        card.scroll_into_view_if_needed()
        ui.screenshot(path=os.path.join(os.environ["KSM_SHOTS"], "graphs.png"))
    chart = card.locator("#usage-cpu svg")
    chart.hover(position={"x": 60, "y": 50})
    expect(card.locator("#usage-cpu-now")).to_contain_text(" at ")
    chart.focus()
    chart.press("ArrowLeft")
    expect(card.locator("#usage-cpu-now")).to_contain_text(" at ")
    card.get_by_text("Show as a table").click()
    assert card.locator("#usage-table tr").count() == len(points) + 1
    card.get_by_label("Time shown").select_option("Last 24 hours")
    ui.wait_for_timeout(300)
    assert asked[-1] == "24"
