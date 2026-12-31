"""Turning sign-in on, and what an admin, a viewer and a stranger then see."""
import os

from playwright.sync_api import expect

PW = "correct horse battery"
SHOTS = os.environ.get("KSM_SHOTS")      # a folder to save pictures of the pages in


def shot(page, name):
    if SHOTS:
        page.wait_for_timeout(300)
        page.screenshot(path=os.path.join(SHOTS, name + ".png"), full_page=True)


def unfold(page, title):
    page.locator("summary", has_text=title).click()


def sign_in(page, name):
    page.goto("/")
    expect(page).to_have_url("/login")
    page.get_by_label("Username").fill(name)
    page.get_by_label("Password").fill(PW)
    page.get_by_role("button", name="Sign in", exact=True).click()


def test_admin_turns_sign_in_on_and_a_viewer_can_only_look(people):
    admin = people()
    admin.goto("/")
    admin.get_by_role("navigation").get_by_text("Settings").first.click()
    admin.locator("#subtabs-settings").get_by_text("Sign-in").click()
    expect(admin.frame_locator("#signin-frame").get_by_label("Username")).to_be_visible()
    admin.goto("/accounts")         # the same page on its own
    shot(admin, "1-turn-on")
    admin.get_by_label("Username").fill("josh")
    admin.get_by_label("Password").fill(PW)
    admin.get_by_role("button", name="Turn on sign-in").click()

    expect(admin.get_by_text("josh (you)")).to_be_visible()
    unfold(admin, "Add an account")
    form = admin.locator("#add")
    form.get_by_label("Username").fill("grandma")
    form.get_by_label("Password").fill(PW)
    form.get_by_role("button", name="Add account").click()
    expect(admin.locator("#users").get_by_text("grandma")).to_be_visible()
    shot(admin, "2-accounts")

    # A key for a program shows once, and the list shows it by name.
    unfold(admin, "Keys for other programs")
    admin.get_by_label("What is it for?").fill("Home dashboard")
    admin.get_by_label("What it can do", exact=True).select_option("players")
    admin.get_by_role("button", name="Make a key").click()
    key = admin.locator("#key-text")
    expect(key).to_contain_text("ksm_")
    program = {"Authorization": "Bearer " + key.inner_text()}
    expect(admin.locator("#keys")).to_contain_text("Home dashboardPlayers, added")
    shot(admin, "2-key")
    outside = people().request
    assert outside.get("/api/v1/servers", headers=program).json()["success"]
    assert outside.get("/api/v10/profiles", headers=program).status == 403
    admin.reload()
    unfold(admin, "Keys for other programs")
    expect(admin.locator("#keys")).to_contain_text("Home dashboard")
    expect(key).to_be_hidden()
    admin.once("dialog", lambda d: d.accept())
    admin.get_by_role("button", name="Remove the key for Home dashboard").click()
    expect(admin.locator("#keys")).not_to_contain_text("Home dashboard")
    assert outside.get("/api/v1/servers", headers=program).status == 401

    viewer = people(viewport={"width": 390, "height": 844})
    viewer.goto("/")
    shot(viewer, "3-login")
    sign_in(viewer, "grandma")
    expect(viewer.get_by_text("You can look, but not change anything")).to_be_visible()
    expect(viewer.get_by_text("There are no servers yet")).to_be_visible()
    viewer.route("**/api/view", lambda r: r.fulfill(json={"servers": [
        {"name": "Kids World", "kind": "Bedrock 1.26.70", "running": True, "room": "10", "last_backup": "2026-12-24T04:00:00",
         "players": [{"name": "Sam", "since": "16:05"}, {"name": "Alex", "since": "16:20"}]},
        {"name": "Creative", "kind": "Paper 1.21.11", "running": False, "room": "20", "players": [], "last_backup": None}],
        "week": [{"name": "Sam", "minutes": 385}, {"name": "Alex", "minutes": 190}, {"name": "Casey", "minutes": 45}]}))
    viewer.reload()
    expect(viewer.get_by_text("2 of 10 playing")).to_be_visible()
    expect(viewer.get_by_text("10h 20m")).to_be_visible()
    assert viewer.evaluate("document.documentElement.scrollWidth <= innerWidth"), "the page scrolls sideways on a phone"
    shot(viewer, "4-viewer")
    viewer.set_viewport_size({"width": 1200, "height": 760})
    shot(viewer, "4-viewer-wide")
    assert viewer.request.get("/api/server/stop").status == 403
    viewer.unroute("**/api/view")
    viewer.goto("/account")
    unfold(viewer, "Authenticator app")
    viewer.locator("#code").get_by_label("Current password").fill(PW)
    viewer.get_by_role("button", name="Set up").click()
    expect(viewer.get_by_label("Code the app shows")).to_be_visible()
    shot(viewer, "5-account")

    # Removing the account ends the viewer's sign-in at once.
    admin.on("dialog", lambda d: d.accept())
    admin.locator(".row", has_text="grandma").get_by_role("button", name="Remove").click()
    expect(admin.locator("#users").get_by_text("grandma")).to_be_hidden()
    viewer.goto("/")
    expect(viewer).to_have_url("/login")

    admin.goto("/")
    admin.get_by_role("navigation").get_by_text("Settings").first.click()
    admin.get_by_role("button", name="Sign out").click()
    expect(admin).to_have_url("/login")
    admin.get_by_label("Username").fill("josh")
    admin.get_by_label("Password").fill("wrong password")
    admin.get_by_role("button", name="Sign in", exact=True).click()
    expect(admin.get_by_role("status")).to_contain_text("did not work")


def test_passkey(people, base_url):
    home = base_url.replace("127.0.0.1", "localhost")      # passkeys need a name, not a number
    page = people()
    chrome = page.context.new_cdp_session(page)
    chrome.send("WebAuthn.enable")
    chrome.send("WebAuthn.addVirtualAuthenticator", {"options": {
        "protocol": "ctap2", "transport": "internal", "hasResidentKey": True, "hasUserVerification": True,
        "isUserVerified": True, "automaticPresenceSimulation": True}})
    page.goto(home + "/accounts")
    page.get_by_label("Username").fill("josh")
    page.get_by_label("Password").fill(PW)
    page.get_by_role("button", name="Turn on sign-in").click()
    expect(page.get_by_text("josh (you)")).to_be_visible()

    page.goto(home + "/")           # inside Settings, where most people add one
    page.get_by_role("navigation").get_by_text("Settings").first.click()
    page.locator("#subtabs-settings").get_by_text("Sign-in").click()
    frame = page.frame_locator("#signin-frame")
    frame.get_by_role("link", name="My account", exact=True).first.click()
    card = frame.locator("#passkeys")
    unfold(frame, "Passkeys")
    card.get_by_label("Current password").fill(PW)
    card.get_by_label("Name for the new passkey").fill("My phone")
    card.get_by_role("button", name="Add a passkey").click()
    expect(card.get_by_role("status")).to_have_text("Passkey added")
    expect(card.get_by_text("My phone")).to_be_visible()
    shot(page, "6-passkeys")

    # At a number address they cannot work, and the page says so.
    page.goto(base_url + "/login")
    page.get_by_label("Username").fill("josh")
    page.get_by_label("Password").fill(PW)
    page.get_by_role("button", name="Sign in", exact=True).click()
    expect(page).to_have_url(base_url + "/")
    page.goto(base_url + "/account")
    card = page.locator("#passkeys")
    unfold(page, "Passkeys")
    expect(card).to_contain_text("open the manager at an https:// name")

    page.context.clear_cookies()
    page.goto(home + "/login")
    shot(page, "7-login-passkey")
    page.get_by_role("button", name="Sign in with a passkey").click()
    expect(page).to_have_url(home + "/")
    assert page.request.get(home + "/auth/me").json()["me"]["name"] == "josh"

    page.goto(home + "/account")
    unfold(page, "Passkeys")
    card.get_by_label("Current password").fill(PW)
    card.get_by_role("button", name="Remove My phone").click()
    expect(card.get_by_role("status")).to_contain_text("Removed")
    page.context.clear_cookies()
    page.goto(home + "/login")
    expect(page.get_by_role("button", name="Sign in with a passkey")).to_have_count(0)
