"""Every screen in light and dark: readable, named for screen readers, usable from the keyboard."""
import json
import os

import axe_playwright_python
import pytest
from playwright.sync_api import expect

from conftest import own_manager

AXE = os.path.join(os.path.dirname(axe_playwright_python.__file__), "axe.min.js")
RULES = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]
TABS = ("dashboard", "console", "mods", "players", "world", "management", "settings")


@pytest.fixture(scope="module")
def filled():
    """A manager of its own, with a server of each kind, so the pages have something on them."""
    with own_manager() as (url, post, _):
        for name, kind in (("Bed", "bedrock"), ("Fab", "java-fabric")):
            post("/api/v10/wizard/finalize", {
                "name": name, "type": kind, "loader": "fabric", "install_jar": False, "mc_version": "1.21.11",
                "java_path": "java", "server_properties": {"motd": name}})
        yield url


MOD = {"name": "Sodium", "jar": "sodium.jar", "slug": "sodium", "installed_ver": "1.0", "latest_ver": "1.1", "side": "client",
       "file_date": "2026-01-02", "dl_url": "https://example.com/a.jar", "dl_filename": "a.jar", "modrinth_url": "https://example.com"}
FOUND = {"name": "Lithium", "slug": "lithium", "icon": "/none.png", "description": "Faster", "downloads": 9, "categories": ["fast"]}
ON = {"folder": "a", "uuid": "a-1", "manifest_name": "Animals", "alias": "Pets", "version": [1, 2, 0], "enabled": True, "order": 0,
      "description": "More animals", "capabilities": ["gametest"],
      "curseforge": {"name": "Animals", "mod_id": 1, "version_comparison": "newer", "installed_version": [1], "latest_version": [2]}}
PACKS = [ON, {**ON, "uuid": "a-2", "folder": "b", "enabled": False, "order": None, "curseforge": None, "alias": ""},
         {**ON, "uuid": "a-3", "folder": "c", "missing": True, "order": 1}]
# An empty list has nothing in it to be unreadable, so these screens get something to show.
SAMPLES = {
    "players/whitelist": [{"name": "Sam", "uuid": "1-2"}, {"name": ".Alex", "uuid": "3-4"}],
    "players/ops": [{"name": "Sam", "level": 4, "uuid": "1-2"}],
    "players/banned": [{"name": "Rude", "reason": "Griefing", "created": "2026-01-02"}],
    "players/banned-ips": [{"ip": "203.0.113.9", "reason": "Griefing", "created": "2026-01-02"}],
    "players/history": {"generated_at": "now", "players": [
        {"player": "Sam", "first_seen": "2026-01-01", "last_seen": "2026-01-02", "session_count": 2, "time_display": "1h",
         "recent_sessions": [{"date": "2026-01-02", "join": "10:00", "leave": "11:00", "minutes": 60}]}]},
    "bedrock_update": {"success": True, "has_update": True, "latest": "1.26.71.1", "current": "1.26.70.3"},
    "crashes": [{"filename": "crash-1.txt", "size_kb": 3, "date": "2026-01-02"}],
    "backups": [{"date": "2026-01-02", "path": "b1", "size_mb": 12, "mod_count": 3, "profile_name": "Fab", "profile_type": "java-fabric"},
                {"date": "2026-01-01", "path": "b0", "size_mb": 11, "is_legacy": True}],
    "mods/cached_scan": {"mc_version": "1.21.11", "loader": "fabric", "generated_at": "now", "compatible": [MOD],
                         "has_update": [MOD], "wrong_version": [{**MOD, "side": "server"}], "not_on_modrinth": ["odd.jar"]},
    "mods/search": [FOUND, {**FOUND, "slug": "sodium", "name": "Sodium"}],
    "mods/project": {"title": "Lithium", "author": "Someone", "downloads": 9, "followers": 2, "description": "Faster"},
    "mods/dependencies": [{"name": "Fabric API", "slug": "fabric-api"}],
    "packs/list": {"active_world": "Home", "resource": PACKS, "behavior": PACKS},
    "curseforge/status": {"configured": True},
    "worlds/list": {"success": True, "active": "Home", "worlds": [{"folder": "Home", "size_mb": 4}, {"folder": "Old", "size_mb": 2}]},
}


def pick(page, server):
    box = page.get_by_role("combobox", name="Server", exact=True)
    expect(box).to_be_enabled()
    box.select_option(f"{server}")
    page.wait_for_timeout(300)


def answer(route):
    name = route.request.url.split("/api/")[1].split("?")[0].split("/")
    name = name[-1] if name[0] == "v10" else "/".join(name)
    route.fulfill(json=SAMPLES[name]) if name in SAMPLES else route.continue_()


def problems(page, where, found):
    if not page.evaluate("!!window.axe"):
        page.add_script_tag(path=AXE)
    for v in page.evaluate("t => axe.run({runOnly: t}).then(r => r.violations)", RULES):
        for n in v["nodes"]:
            what = f"{v['id']}: {n['html'][:130]}"
            if v["id"] == "color-contrast":
                what += " " + n["any"][0]["message"][33:150]
            found.setdefault(what, where)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_every_screen(browser, filled, theme):
    found, shown = {}, []
    page = browser.new_context(base_url=filled, color_scheme=theme, reduced_motion="reduce").new_page()
    page.route("**/api/**", answer)
    page.goto("/")
    expect(page.locator("html")).to_have_attribute("data-theme", theme)
    for server in ("Bed", "Fab"):
        pick(page, server)
        page.wait_for_timeout(600)
        for tab in TABS:
            if tab == "world" and server == "Bed":
                continue        # only Java has this tab
            page.evaluate(f"openTab('{tab}')")
            for i in range(page.locator(f"#tab-{tab} .stab").count() or 1):
                sub = page.locator(f"#tab-{tab} .stab").nth(i)
                name = ""
                if page.locator(f"#tab-{tab} .stab").count():
                    if not sub.is_visible():
                        continue
                    name = sub.inner_text()
                    sub.click()
                page.wait_for_timeout(200)
                if tab == "mods" and server == "Bed":
                    page.evaluate("for (const e of document.querySelectorAll('#packs-resource-list, #packs-behavior-list')) e.style.display = 'block'")
                shown.append(page.locator(f"#tab-{tab}").inner_text())
                card = page.locator(".mod-card:visible").first
                if "Find Mods" in name:
                    card.focus()
                    page.keyboard.press("Enter")
                    expect(page.locator("#mod-detail")).to_contain_text("Fabric API")
                problems(page, f"{server} {tab} {name}", found)
    page.evaluate("v10WizardStart()")
    problems(page, "wizard", found)
    page.goto("/accounts")
    problems(page, "accounts", found)
    page.context.close()
    # The samples really were on the screen.
    for text in ("Sam", "Rude", "203.0.113.9", "crash-1.txt", "12 MB", "odd.jar", "Lithium", "Pets"):
        assert any(text in s for s in shown), text
    assert not found, f"{len(found)} problems:\n" + "\n".join(f"{where} | {what}" for what, where in found.items())


def test_works_from_the_keyboard(browser, filled):
    page = browser.new_context(base_url=filled, color_scheme="dark").new_page()
    page.goto("/")
    pick(page, "Fab")
    # Everything that reacts to a click can be reached with Tab.
    stuck = page.evaluate("""[...document.querySelectorAll('div[onclick], span[onclick], td[onclick], th[onclick], tr[onclick]')]
        .filter(e => e.offsetParent && e.tabIndex < 0 && !/^\\s*(event|if ?\\(event)/.test(e.getAttribute('onclick'))
                     && !e.querySelector('button, a[href], input, select')).map(e => e.outerHTML.slice(0, 120))""")
    assert not stuck, stuck
    # A popup inside the part that goes quiet would be dead.
    assert page.evaluate("[...document.querySelectorAll(POPUPS)].filter(e => e.closest('main')).map(e => e.id)") == []

    settings = page.get_by_role("navigation").get_by_role("button", name="Settings")
    settings.focus()
    page.keyboard.press("Enter")
    expect(settings).to_have_attribute("aria-current", "true")
    updates = page.locator("#subtabs-settings").get_by_role("button", name="Updates")
    updates.focus()
    page.keyboard.press("Space")
    expect(page.locator("#sup-updates")).to_be_visible()

    add = page.get_by_role("button", name="Add Profile")
    add.focus()
    page.keyboard.press("Enter")
    wizard = page.get_by_role("dialog", name="New Managed Profile")
    expect(wizard).to_be_visible()
    for _ in range(25):
        page.keyboard.press("Tab")
        assert page.evaluate("document.activeElement === document.body || !!document.activeElement.closest('[role=dialog]')")
    page.keyboard.press("Escape")
    expect(wizard).to_be_hidden()
    expect(add).to_be_focused()

    # The list of servers is refreshed every few seconds. That must not lose your place.
    servers = page.get_by_role("combobox", name="Server", exact=True)
    servers.focus()
    page.evaluate("loadProfileTabs()")
    page.wait_for_timeout(500)
    expect(servers).to_be_focused()
    page.context.close()


def test_the_colour_button_is_remembered(browser, filled):
    page = browser.new_context(base_url=filled, color_scheme="dark").new_page()
    page.goto("/")
    html, button = page.locator("html"), page.locator("#theme-btn")
    expect(html).to_have_attribute("data-theme", "dark")
    button.click()
    expect(html).to_have_attribute("data-theme", "light")
    page.goto("/accounts")
    expect(html).to_have_attribute("data-theme", "light")
    page.goto("/")
    button.click()
    expect(html).to_have_attribute("data-theme", "dark")
    button.click()
    page.emulate_media(color_scheme="light")
    expect(html).to_have_attribute("data-theme", "light")
    page.context.close()


def test_the_page_can_have_its_own_name(browser, filled):
    page = browser.new_context(base_url=filled).new_page()
    page.goto("/")
    page.evaluate("openTab('settings')")
    box = page.get_by_label("Name of this page")
    for typed, shown in (("Our Kids' Servers", "Our Kids' Servers"), ("", "Kellex Minecraft")):
        box.fill(typed)
        box.press("Enter")
        expect(page).to_have_title(shown)
        page.reload()
        expect(page).to_have_title(shown)
        expect(page.locator("#site-name")).to_have_text(shown)
        page.evaluate("openTab('settings')")
    page.context.close()


def test_each_server_has_its_own_settings_and_port(browser, filled):
    page = browser.new_context(base_url=filled).new_page()
    page.goto("/")
    pick(page, "Bed")
    page.evaluate("openTab('settings')")
    card = page.locator(".v10-profile-card", has_text="Fab")
    expect(card).to_contain_text("Port 25565")
    card.get_by_role("button", name="Settings").click()
    expect(page.get_by_role("heading", name="Server Properties: Fab")).to_be_visible()
    expect(page.get_by_role("combobox", name="Server", exact=True)).to_have_value("Fab")
    port = page.locator("#settings-prop-server-port")
    port.fill("80")
    page.evaluate("loadSettings()")     # a late load leaves what was typed
    expect(port).to_have_value("80")
    page.get_by_role("button", name="Save Properties").click()
    expect(page.locator("#toast")).to_contain_text("1024 to 65535")
    port.fill("25570")
    page.get_by_role("button", name="Save Properties").click()
    expect(page.locator("#toast")).to_contain_text("Properties saved")
    page.locator("#subtabs-settings").get_by_role("button", name="Profiles").click()
    expect(card).to_contain_text("Port 25570")
    most = page.get_by_label("Servers that can run at the same time")
    most.select_option("2")
    page.locator("#rotation-card").get_by_role("button", name="Save").click()
    expect(page.locator("#toast")).to_contain_text("Saved")
    page.reload()
    page.evaluate("openTab('settings')")
    expect(most).to_have_value("2")
    page.context.close()


# How long the page waits for an answer, by address and which time it asks.
SLOW = """rule => { const real = window.fetch, asked = {}; window.fetch = async (url, ...rest) => {
    const at = String(url).split('?')[0], r = await real(url, ...rest);
    asked[at] = (asked[at] || 0) + 1;
    await new Promise(go => setTimeout(go, new Function('at', 'nth', 'return ' + rule)(at, asked[at])));
    return r; }; }"""


@pytest.mark.parametrize("rule", [
    "400",                                                      # every answer is slow
    "at.endsWith('/server/props') && nth <= 2 ? 2500 : 0",     # the first server's answers come last
])
def test_the_properties_never_belong_to_another_server(browser, filled, rule):
    page = browser.new_context(base_url=filled).new_page()
    page.goto("/")
    pick(page, "Bed")
    page.wait_for_load_state("networkidle")
    page.evaluate(SLOW, rule)
    page.evaluate("openTab('settings')")
    page.locator(".v10-profile-card", has_text="Fab").get_by_role("button", name="Settings").click()
    expect(page.get_by_role("heading", name="Server Properties: Fab")).to_be_visible(timeout=15000)
    page.locator("#settings-prop-server-port").fill("80")
    page.wait_for_timeout(3000)
    expect(page.get_by_role("heading", name="Server Properties: Fab")).to_be_visible()
    expect(page.locator("#settings-prop-motd")).to_have_count(1)        # only Java servers have it
    expect(page.locator("#settings-prop-server-port")).to_have_value("80")
    page.context.close()


def test_the_packs_warning_only_shows_with_packs(browser, filled):
    for packs, shown in (([], False), (PACKS, True)):
        page = browser.new_context(base_url=filled).new_page()
        page.route("**/api/packs/list*", lambda route, _request, packs=packs: route.fulfill(json={"resource": packs, "behavior": []}))
        page.goto("/")
        pick(page, "Bed")
        page.evaluate("openTab('mods')")
        page.wait_for_timeout(500)
        assert page.locator("#packs-no-world-banner").is_visible() == shown
        page.context.close()


def test_a_new_name_shows_everywhere(browser, filled):
    page = browser.new_context(base_url=filled).new_page()
    page.goto("/")
    pick(page, "Bed")
    page.evaluate("openTab('settings')")
    page.once("dialog", lambda d: d.accept("Castle"))
    page.locator(".v10-profile-card", has_text="Bed").locator(".v10-card-rename").click()
    servers = page.get_by_role("combobox", name="Server", exact=True)
    expect(servers).to_have_value("Castle")
    expect(page.locator("#toast")).to_contain_text("Players see it too")
    page.locator(".v10-profile-card", has_text="Castle").get_by_role("button", name="Settings").click()
    expect(page.get_by_role("heading", name="Server Properties: Castle")).to_be_visible()
    name = page.locator("#settings-prop-server-name")
    expect(name).to_have_value("Castle")
    name.fill("Bed")
    page.get_by_role("button", name="Save Properties").click()
    expect(servers).to_have_value("Bed")
    expect(page.get_by_role("heading", name="Server Properties: Bed")).to_be_visible()
    page.context.close()


def test_a_bedrock_server_shows_only_what_bedrock_has(browser, filled):
    page = browser.new_context(base_url=filled).new_page()
    page.route("**/api/world/sizes", lambda route: route.fulfill(json={"Home": 3.1, "total_mb": 3.1, "total_gb": 0.0}))
    page.goto("/")
    pick(page, "Bed")
    expect(page.locator("#w-worldsize")).to_have_text("3.1 MB")
    tops = page.locator("#tab-dashboard .grid-3 > .card").evaluate_all("cards => cards.map(c => c.getBoundingClientRect().top)")
    assert len(set(tops)) == 1, tops
    page.evaluate("openTab('players')")
    expect(page.get_by_text("Add Bedrock Player").first).to_be_visible()
    for java in ("Add Java Player", "Banned IPs", "UUID from server console log"):
        expect(page.get_by_text(java).first).to_be_hidden()
    pick(page, "Fab")
    expect(page.get_by_text("Add Java Player").first).to_be_visible()
    page.context.close()


def test_the_connection_card(browser, filled):
    page = browser.new_context(base_url=filled).new_page()
    page.goto("/")
    pick(page, "Bed")
    card = page.locator("#conn-card")
    expect(card).to_contain_text("only at home")
    card.get_by_role("button", name="Change").click()
    page.get_by_label("Friends join", exact=True).select_option("playit")
    page.get_by_label("Address friends type").fill("not an address!")
    card.get_by_role("button", name="Save").first.click()
    expect(page.locator("#toast")).to_contain_text("Type only the address")
    page.get_by_label("Address friends type").fill("mc.example.com")
    card.get_by_role("button", name="Save").first.click()
    expect(card).to_contain_text("through PlayIT")
    expect(page.locator("#conn-address")).to_have_text("mc.example.com")
    expect(page.locator("#share-text-dash")).to_contain_text("Bedrock: mc.example.com")
    pick(page, "Fab")
    expect(card).to_contain_text("only at home")        # each server has its own
    expect(page.locator("#share-text-dash")).not_to_contain_text("mc.example.com")
    page.context.close()


LAYOUT = """() => {
  const of = q => [...document.querySelectorAll(q)].filter(e => e.checkVisibility() && e.getBoundingClientRect().width);
  const name = e => (e.getAttribute("aria-label") || e.innerText || e.id || "").trim();
  const problems = of('button.btn, .hdr-icon').filter(e => !/[a-z]/i.test(name(e))).map(e => 'only a symbol: ' + e.outerHTML.slice(0, 90));
  const rows = new Map();
  for (const e of of('.btn, .srv-btn, .hdr-icon, .toggle-pill, .filter-chip, .prof-tab-add, #server-select'))
    rows.set(e.parentElement, [...(rows.get(e.parentElement) || []), e]);
  for (const es of rows.values()) es.forEach((e, i) => {
    if (!i) return;
    const a = es[i - 1].getBoundingClientRect(), b = e.getBoundingClientRect();
    if (Math.abs(a.top - b.top) < 15 && (Math.abs(a.top - b.top) > 1 || Math.abs(a.height - b.height) > 1))
      problems.push(`uneven: ${name(es[i - 1])} ${a.height} / ${name(e)} ${b.height}`);
  });
  if (document.documentElement.scrollWidth > innerWidth) problems.push('wider than the screen');
  return problems;
}"""


@pytest.mark.parametrize("server", ["Bed", "Fab"])
@pytest.mark.parametrize("width", [1280, 390])
def test_buttons_are_even_and_say_what_they_do(browser, filled, server, width):
    page = browser.new_context(base_url=filled, viewport={"width": width, "height": 900}).new_page()
    for path, answer in SAMPLES.items():
        page.route(f"**/api/{path}*", lambda route, _, answer=answer: route.fulfill(json=answer))
    page.goto("/")
    pick(page, server)
    problems = []
    for tab in TABS:
        page.evaluate(f"openTab('{tab}')")
        subs = page.locator(f"#tab-{tab} .stab")
        for i in range(subs.count() or 1):
            if subs.count():
                if not subs.nth(i).is_visible() or "Sign" in subs.nth(i).inner_text():
                    continue
                subs.nth(i).click()
            page.wait_for_timeout(150)
            problems += [f"{tab} {i}: {p}" for p in page.evaluate(LAYOUT)]
    page.context.close()
    assert not problems, "\n".join(problems)


def test_the_mods_page_on_a_new_neoforge_server(browser):
    with own_manager() as (url, post, tmp):
        made = post("/api/v10/wizard/finalize", {
            "name": "Neo", "type": "java-fabric", "loader": "neoforge", "install_jar": False, "mc_version": "26.2", "java_path": "java"})
        mods = os.path.join(made["profile_folder"], "server", "mods")
        os.makedirs(mods, exist_ok=True)
        for name in ("a.jar", "b.jar.disabled"):
            open(os.path.join(mods, name), "w").close()
        page = browser.new_context(base_url=url).new_page()
        page.on("dialog", lambda d: d.accept())
        asked = []
        page.route("**/api/mods/search", lambda route: (asked.append(route.request.post_data_json), route.fulfill(json=[FOUND])))
        page.route("**/api/mods/project", lambda route: route.fulfill(json={"title": "Lithium"}))
        page.route("**/api/mods/dependencies", lambda route: route.fulfill(json=[]))
        page.route("**/api/mods/install", lambda route: route.fulfill(
            json={"installed": [], "failed": [{"slug": "lithium", "reason": "Not found for 26.2/neoforge"}]}))
        page.route("**/api/mods/scan", lambda route: route.fulfill(json={
            "compatible": [{**MOD, "jar": "a.jar"}], "disabled": ["b.jar.disabled"], "generated_at": "now", "loader": "neoforge"}))
        page.goto("/")
        pick(page, "Neo")
        page.evaluate("openTab('mods')")
        expect(page.locator("#mods-content")).to_contain_text("Click \"Scan All\"")

        page.locator("#tab-mods .stab", has_text="Find Mods").click()
        expect(page.locator("#search-version")).to_have_value("26.2")
        page.locator("#sup-find").get_by_role("button", name="Search").click()
        expect(page.locator(".mod-card")).to_have_count(1)
        assert (asked[-1]["loader"], asked[-1]["version"]) == ("neoforge", "26.2"), asked
        page.locator(".mod-card").click()
        page.get_by_role("button", name="Install + Dependencies").click()
        expect(page.locator("#toast")).to_contain_text("Not found for 26.2/neoforge")

        page.locator("#tab-mods .stab[onclick*=sup-installed]").click()
        page.get_by_role("button", name="Scan All").click()
        expect(page.locator("#mods-content")).to_contain_text("Turned off")
        expect(page.get_by_role("button", name="Update", exact=True)).to_have_count(0)      # nothing newer
        for switch, then in (("Sodium on", ["a.jar.disabled", "b.jar.disabled"]), ("Sodium on", ["a.jar", "b.jar.disabled"]),
                             ("b on", ["a.jar", "b.jar"])):
            page.get_by_label(switch, exact=True).locator("..").click()
            expect(page.locator("#toast")).to_contain_text("Mod turned " + ("off" if then[0].endswith("disabled") else "on"))
            for _ in range(50):         # the message can still be the one from the last click
                if sorted(os.listdir(mods)) == then:
                    break
                page.wait_for_timeout(100)
            assert sorted(os.listdir(mods)) == then
        page.get_by_label("Sodium on", exact=True).locator("..").click()
        expect(page.locator("#toast")).to_contain_text("Mod turned off")
        page.get_by_label("Remove a.jar.disabled").click()
        expect(page.locator("#toast")).to_contain_text("0 updates")      # it scans again after removing
        assert os.listdir(mods) == ["b.jar"]
        page.context.close()


def test_the_signed_in_pages(browser):
    with own_manager() as (url, post, _):
        page = browser.new_context(base_url=url, viewport={"width": 390, "height": 844}, reduced_motion="reduce").new_page()
        page.goto("/account")
        expect(page).to_have_url(url + "/accounts")       # there are no accounts yet
        page.get_by_label("Username").fill("sam")
        page.get_by_label("Password").fill("correct horse battery")
        page.get_by_role("button", name="Turn on sign-in").click()
        expect(page.get_by_text("sam (you)")).to_be_visible()
        found = {}
        for path, title in (("/accounts", "Sign-in settings"), ("/account", "My account")):
            page.goto("/")
            page.goto(path)
            menu = page.get_by_role("navigation", name="Pages")
            assert page.locator("header").bounding_box()["height"] < 130, "the menu is squashed"
            expect(menu.get_by_role("link", name=title)).to_have_attribute("aria-current", "page")
            page.wait_for_timeout(300)
            for opened in (False, True):
                if opened:
                    page.evaluate("document.querySelectorAll('details').forEach(d => d.open = true)")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), f"{path} scrolls sideways"
                for theme in ("light", "dark"):
                    page.evaluate("t => document.documentElement.dataset.theme = t", theme)
                    problems(page, f"{path} {theme}", found)
        assert not found, found
        page.get_by_role("button", name="Sign out").click()
        expect(page).to_have_url(url + "/login")
        page.context.close()


def test_sign_in_stays_inside_settings(browser):
    with own_manager() as (url, _, __):
        page = browser.new_context(base_url=url, viewport={"width": 390, "height": 844}).new_page()
        page.goto("/")
        page.evaluate("openTab('settings')")
        page.locator("#subtabs-settings").get_by_text("Sign-in").click()
        frame = page.frame_locator("#signin-frame")
        expect(frame.locator("header")).to_be_hidden()
        frame.get_by_label("Username").fill("sam")
        frame.get_by_label("Password").fill("correct horse battery")
        frame.get_by_role("button", name="Turn on sign-in").click()
        expect(frame.get_by_text("sam (you)")).to_be_visible()
        expect(page.locator("#sign-out")).to_be_visible()
        frame.get_by_role("navigation").get_by_role("link", name="My account").click()
        expect(frame.get_by_role("heading", name="My account")).to_be_visible()
        frame.locator("summary", has_text="Change my password").click()
        page.wait_for_timeout(300)
        assert page.frames[1].evaluate("document.documentElement.scrollHeight <= innerHeight"), "scrolls inside the page"
        page.evaluate("localStorage.setItem('theme', 'light')")
        expect(frame.locator("html")).to_have_attribute("data-theme", "light")
        expect(page).to_have_url(url + "/")
        # Signed out elsewhere: the whole page asks to sign in, not only the frame.
        page.context.clear_cookies()
        frame.get_by_role("link", name="Sign-in settings").click()
        expect(page).to_have_url(url + "/login")
        page.context.close()


def test_one_refused_answer_does_not_leave_the_page(browser, filled):
    """Turning sign-in on refuses what was asked just before the browser got its sign-in."""
    page = browser.new_context(base_url=filled).new_page()
    page.goto("/")
    page.wait_for_load_state("networkidle")
    names = page.evaluate("""async () => {
        window.stayed = true;
        const real = window.fetch;
        window.fetch = async () => { window.fetch = real; return new Response('{}', {status: 401}); };
        return (await api('profiles')).map(p => p.name); }""")
    assert "Fab" in names
    page.wait_for_timeout(500)
    assert page.evaluate("window.stayed"), "the page was left"
    page.context.close()


def test_choices_for_a_modpack_are_kept(browser):
    with own_manager() as (url, post, _):
        r = post("/api/v10/wizard/finalize", {
            "name": "Fab", "type": "java-fabric", "loader": "fabric", "install_jar": False,
            "mc_version": "1.21.11", "java_path": "java", "server_properties": {}})
        with open(os.path.join(r["profile_folder"], "last_scan_cache.json"), "w") as f:
            json.dump({"has_update": [], "wrong_version": [], "generated_at": "today", "compatible": [
                {"slug": s, "name": s.title(), "jar": s + ".jar", "client_side": side, "server_only": s == "backups"}
                for s, side in (("pets", "required"), ("spark", "unsupported"), ("backups", "unsupported"))]}, f)
        page = browser.new_context(base_url=url, viewport={"width": 390, "height": 844}).new_page()

        def builder():
            page.goto("/")
            pick(page, "Fab")
            page.evaluate("openTab('mods'); openSubTab('mods', 'sup-modpacks'); loadModpackConfig()")

        builder()
        expect(page.locator("#bucket-required")).to_contain_text("Pets")
        expect(page.locator("#bucket-required")).to_contain_text("Spark")
        expect(page.locator("#bucket-server")).to_contain_text("Backups")
        page.get_by_label("Group for Pets").select_option("Excluded")
        page.get_by_label("Group for Spark").select_option("Server only")
        page.get_by_role("button", name="Save Configuration").click()
        expect(page.locator("#mp-save-status")).to_contain_text("Saved")
        builder()
        expect(page.locator("#bucket-excluded")).to_contain_text("Pets")
        expect(page.locator("#bucket-server")).to_contain_text("Spark")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "scrolls sideways"
        page.context.close()


def test_a_mod_only_modrinth_calls_server_only_starts_in_required(browser):
    """Modrinth said so of two mods that players could not join without."""
    with own_manager() as (url, post, _):
        r = post("/api/v10/wizard/finalize", {
            "name": "Fab", "type": "java-fabric", "loader": "fabric", "install_jar": False,
            "mc_version": "1.21.11", "java_path": "java", "server_properties": {}})
        with open(os.path.join(r["profile_folder"], "last_scan_cache.json"), "w") as f:
            json.dump({"has_update": [], "wrong_version": [], "generated_at": "today", "compatible": [
                {"slug": s, "name": s.title(), "jar": s + ".jar", "client_side": "unsupported",
                 "server_only": s == "backups", "server_only_guess": s != "backups"}
                for s in ("nethermap", "playerxp", "backups")]}, f)
        page = browser.new_context(base_url=url).new_page()
        page.goto("/")
        pick(page, "Fab")
        page.evaluate("openTab('mods'); openSubTab('mods', 'sup-modpacks'); loadModpackConfig()")
        required, server = page.locator("#bucket-required"), page.locator("#bucket-server")
        expect(server).to_contain_text("Backups")       # the mod says so itself
        expect(server).not_to_contain_text("(check)")
        expect(required).to_contain_text("Nethermap (check)")
        expect(required).to_contain_text("Playerxp (check)")
        expect(page.locator("#mp-guess-names")).to_have_text("Nethermap, Playerxp")
        page.get_by_label("Group for Playerxp").select_option("Server only")
        expect(server).to_contain_text("Playerxp")
        expect(server).not_to_contain_text("(check)")
        expect(page.locator("#mp-guess-names")).to_have_text("Nethermap")
        page.get_by_role("button", name="Keep in Required, save").click()
        expect(page.locator("#mp-guess-banner")).to_be_hidden()
        expect(required).to_contain_text("Nethermap")
        expect(required).not_to_contain_text("(check)")
        page.context.close()
