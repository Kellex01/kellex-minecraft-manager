"""Sign-in: who gets in, what each role can reach, and single sign-on."""

import base64
import datetime
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import auth  # noqa: E402
import browser_gui  # noqa: E402

PW = "correct horse battery"


class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.file = os.path.join(d.name, "accounts.json")
        for p in (mock.patch.object(auth, "AUTH_FILE", self.file),
                  mock.patch.object(auth.core_v10, "APP_SETTINGS_FILE", os.path.join(d.name, "settings.json"))):
            p.start()
            self.addCleanup(p.stop)
        auth._fails.clear()
        self.admin = self.browser()

    def browser(self):
        return browser_gui.app.test_client()

    def turn_on(self):
        r = self.admin.post("/auth/users", json={"username": "Josh", "password": PW})
        self.assertTrue(r.json["success"], r.json)

    def add(self, name, role):
        r = self.admin.post("/auth/users", json={"username": name, "password": PW, "role": role, "new": True})
        self.assertTrue(r.json["success"], r.json)
        web = self.browser()
        self.assertTrue(web.post("/auth/login", json={"username": name, "password": PW}).json["success"])
        return web


class Off(Base):
    def test_nothing_changes_until_an_account_exists(self):
        self.assertEqual(self.admin.get("/").status_code, 200)
        self.assertEqual(self.admin.get("/api/status").status_code, 200)
        self.assertEqual(self.admin.get("/auth/me").json, {"enabled": False, "me": None, "passkeys": bool(auth.webauthn)})

    def test_a_container_needs_the_setup_code_first(self):
        code_file = self.file + ".code"
        with mock.patch.object(auth, "REQUIRED", True), mock.patch.object(auth, "SETUP_FILE", code_file):
            self.assertEqual(self.admin.get("/").location, "/accounts")
            self.assertEqual(self.admin.get("/api/status").status_code, 401)
            self.assertEqual(self.admin.post("/api/v10/workspace", json={}).status_code, 401)
            self.assertIn("Setup code", self.admin.get("/accounts").text)
            self.assertTrue(os.path.exists(code_file))      # opening the page is enough, also after a reset
            me = {"username": "josh", "password": PW}
            for wrong in ({}, {"setup": ""}, {"setup": "0000-0000-0000-0000"}, {"setup": "\u00e9"}):
                self.assertEqual(self.admin.post("/auth/users", json={**me, **wrong}).status_code, 401)
            self.assertFalse(auth.enabled())
            r = self.admin.post("/auth/users", json={**me, "setup": " " + auth.setup_code().upper()})
            self.assertTrue(r.json["success"], r.json)
            self.assertFalse(os.path.exists(code_file))
            self.assertEqual(self.admin.get("/auth/users").status_code, 200)
            self.assertEqual(self.browser().get("/accounts").status_code, 302)

    def test_another_website_cannot_press_buttons(self):
        r = self.admin.post("/auth/users", json={"username": "x1", "password": PW}, headers={"Origin": "https://evil.example"})
        self.assertEqual(r.status_code, 403)
        self.assertFalse(auth.enabled())
        r = self.admin.post("/auth/users", json={"username": "x1", "password": PW}, headers={"Origin": "http://localhost"})
        self.assertEqual(r.status_code, 200)

    def test_a_damaged_file_does_not_open_the_door(self):
        self.turn_on()
        with open(self.file, "w") as f:
            f.write("{broken")
        browser_gui.app.config["PROPAGATE_EXCEPTIONS"] = False
        self.addCleanup(browser_gui.app.config.update, PROPAGATE_EXCEPTIONS=None)
        self.assertEqual(self.browser().get("/api/status").status_code, 500)


class Roles(Base):
    def setUp(self):
        super().setUp()
        self.turn_on()

    def test_every_address_is_closed_to_strangers_and_viewers(self):
        stranger, viewer = self.browser(), self.add("grandma", "viewer")
        checked = 0
        with mock.patch.dict(browser_gui.app.view_functions,
                             {k: (lambda **_: "REACHED") for k in browser_gui.app.view_functions}):
            for rule in browser_gui.app.url_map.iter_rules():
                path = "/".join("x" if part.startswith("<") else part for part in rule.rule.split("/"))
                for method in rule.methods - {"HEAD", "OPTIONS"}:
                    checked += 1
                    for person, allowed in ((stranger, auth.PUBLIC_PATHS), (viewer, auth.PUBLIC_PATHS + auth.VIEWER_PATHS)):
                        reached = b"REACHED" in person.open(path, method=method).data
                        self.assertEqual(reached, path in allowed, (method, path))
        self.assertGreater(checked, 190)

    def test_viewer_gets_the_simple_page_and_no_details(self):
        viewer = self.add("grandma", "viewer")
        page = viewer.get("/").text
        self.assertIn("You can look, but not change anything", page)
        self.assertNotIn("srv-stop", page)
        p = {"id": "p1", "name": "World", "type": "bedrock", "runtime": {"java_path": "/secret/path"}}
        day = lambda ago: (datetime.date.today() - datetime.timedelta(days=ago)).isoformat()
        history = {"Kid": {"sessions": [{"date": day(0), "minutes": 30}, {"date": day(6), "minutes": 5}, {"date": day(7), "minutes": 99}]},
                   "Gone": {"sessions": [{"date": day(30), "minutes": 60}]}}
        props = {"success": True, "props": {"max-players": "10", "server-port": "19132"}}
        with mock.patch.multiple(auth.core_v10, list_profiles_ordered=lambda: [p],
                                 get_v10_server_status=lambda _: {"state": "running"}, list_v10_backups=lambda _: [],
                                 get_v10_online_players=lambda _: ["Kid"], _v10_open_sessions={"p1": {"Kid": "16:05:09"}},
                                 _v10_load_player_history=lambda _: history, get_v10_server_properties=lambda _: props):
            self.assertEqual(viewer.get("/api/view").json, {
                "servers": [{"name": "World", "kind": "Bedrock", "running": True, "room": "10", "last_backup": None,
                             "players": [{"name": "Kid", "since": "16:05"}]}],
                "week": [{"name": "Kid", "minutes": 35}]})

    def test_strangers_are_sent_to_sign_in(self):
        r = self.browser().get("/")
        self.assertEqual((r.status_code, r.location), (302, "/login"))
        self.assertEqual(self.browser().get("/api/status").status_code, 401)

    def test_a_link_cannot_press_a_button(self):
        with mock.patch.object(browser_gui.core_v10, "stop_v10_server") as stop:
            r = self.admin.get("/api/server/stop", headers={"Accept": "text/html,*/*"})
        self.assertEqual(r.status_code, 403)
        stop.assert_not_called()

    def test_removed_demoted_and_changed_accounts_lose_access_at_once(self):
        bob = self.add("bob", "admin")
        self.assertEqual(bob.get("/auth/users").status_code, 200)
        self.admin.post("/auth/users", json={"username": "bob", "role": "viewer"})
        self.assertEqual(bob.get("/auth/users").status_code, 403)
        self.admin.post("/auth/users", json={"username": "bob", "role": "viewer", "password": PW + "2"})
        self.assertEqual(bob.get("/api/view").status_code, 401)
        self.assertEqual(bob.post("/auth/login", json={"username": "bob", "password": PW + "2"}).status_code, 200)
        self.admin.post("/auth/users/remove", json={"username": "bob"})
        self.assertEqual(bob.get("/api/view").status_code, 401)

    def test_the_last_admin_stays(self):
        for path, body in (("/auth/users/remove", {"username": "josh"}), ("/auth/users", {"username": "josh", "role": "viewer"})):
            self.assertIn("only admin", self.admin.post(path, json=body).json["reason"])

    def test_adding_a_taken_name_does_not_reset_it(self):
        r = self.admin.post("/auth/users", json={"username": "josh", "password": PW + "9", "role": "viewer", "new": True})
        self.assertIn("taken", r.json["reason"])


class SiteName(Base):
    def name(self, web, name):
        return web.post("/api/v10/site_name", json={"name": name}).json

    def test_it_shows_on_every_page_and_only_an_admin_changes_it(self):
        self.assertIn("<title>Kellex Minecraft</title>", self.admin.get("/").text)
        auth.core_v10.save_app_settings({"workspace_path": "/w"})
        self.turn_on()
        viewer = self.add("grandma", "viewer")
        self.assertFalse(self.name(viewer, "Mine")["success"])
        self.assertFalse(self.name(self.browser(), "Mine")["success"])
        self.assertEqual(self.name(self.admin, "  Sam &  <b>Alex</b> ")["name"], "Sam & <b>Alex</b>")
        for web, page in ((self.admin, "/"), (viewer, "/"), (self.browser(), "/login")):
            text = web.get(page).text
            self.assertIn("Sam &amp; &lt;b&gt;Alex&lt;/b&gt;", text)
            self.assertNotIn("<b>Alex", text)
        self.assertEqual(auth.core_v10.get_workspace(), "/w")

    def test_bad_names_are_refused_and_empty_goes_back(self):
        self.assertTrue(self.name(self.admin, "Ours")["success"])
        for bad in ("x" * 41, "a\u202eb"):
            self.assertFalse(self.name(self.admin, bad)["success"])
        self.assertIn("<title>Ours</title>", self.admin.get("/").text)
        self.assertEqual(self.name(self.admin, " ")["name"], "Kellex Minecraft")


class Passwords(Base):
    def setUp(self):
        super().setUp()
        self.turn_on()

    def test_wrong_tries_lock_the_name_and_unknown_names_say_the_same(self):
        web = self.browser()
        said = {web.post("/auth/login", json={"username": n, "password": "nope"}).json["reason"] for n in ("josh", "nobody")}
        self.assertEqual(len(said), 1)
        for _ in range(auth.PER_NAME):
            web.post("/auth/login", json={"username": "josh", "password": "nope"})
        self.assertEqual(web.post("/auth/login", json={"username": "josh", "password": PW}).status_code, 429)

    def test_short_passwords_are_refused_and_none_are_stored_readable(self):
        r = self.admin.post("/auth/users", json={"username": "kid", "password": "short", "role": "viewer"})
        self.assertIn("10 characters", r.json["reason"])
        with open(self.file) as f:
            self.assertNotIn(PW, f.read())
        if os.name != "nt":
            self.assertEqual(os.stat(self.file).st_mode & 0o777, 0o600)

    def test_a_made_up_cookie_does_nothing(self):
        web = self.browser()
        web.set_cookie(auth.COOKIE, "eyJ1Ijoiam9zaCJ9.x.y")
        self.assertEqual(web.get("/api/status").status_code, 401)

    def test_known_authenticator_codes(self):      # RFC 6238, appendix B
        secret = base64.b32encode(b"12345678901234567890").decode()
        for t, code in ((59, "287082"), (1111111109, "081804"), (20000000000, "353130")):
            self.assertEqual(auth._code_at(secret, t // 30), code)

    def test_authenticator_code_is_needed_and_works_once(self):
        secret = self.admin.post("/auth/code", json={"password": PW}).json["secret"]
        now = int(time.time() // 30)
        self.assertEqual(self.admin.post("/auth/code", json={"password": PW, "secret": secret, "code": "000000x"}).status_code, 401)
        r = self.admin.post("/auth/code", json={"password": PW, "secret": secret, "code": auth._code_at(secret, now - 1)})
        self.assertTrue(r.json["success"], r.json)
        web = self.browser()
        r = web.post("/auth/login", json={"username": "josh", "password": PW}).json
        self.assertTrue(r["code"] and not r["success"])
        good = {"username": "josh", "password": PW, "code": auth._code_at(secret, now)}
        self.assertEqual(web.post("/auth/login", json=good).status_code, 200)
        self.assertEqual(web.post("/auth/login", json=good).status_code, 401)

    def test_changing_a_password_signs_out_other_places(self):
        other = self.browser()
        other.post("/auth/login", json={"username": "josh", "password": PW})
        self.assertEqual(self.admin.post("/auth/password", json={"password": "wrong", "new": PW + "2"}).status_code, 401)
        self.assertEqual(self.admin.post("/auth/password", json={"password": PW, "new": PW + "2"}).status_code, 200)
        self.assertEqual(self.admin.get("/auth/users").status_code, 200)
        self.assertEqual(other.get("/auth/users").status_code, 401)

    def test_saving_works_while_pages_are_loading(self):
        stop, wrong = threading.Event(), []

        def poll():
            while not stop.is_set():
                try:
                    if not auth.enabled():
                        wrong.append("off")
                except Exception as e:
                    wrong.append(repr(e))
        readers = [threading.Thread(target=poll) for _ in range(4)]
        for t in readers:
            t.start()
        try:
            for _ in range(100):
                with auth._lock:
                    auth._save(auth._load())
        finally:
            stop.set()
            for t in readers:
                t.join()
        self.assertEqual(wrong, [])

    def test_reset_turns_sign_in_off_and_keeps_the_old_file(self):
        auth.reset()
        self.assertFalse(auth.enabled())
        self.assertTrue(os.path.exists(self.file + ".old"))


def b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class Device:
    """A passkey device in software, with real signatures."""

    def __init__(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        self.key, self.id, self.count, self.verified = ec.generate_private_key(ec.SECP256R1()), os.urandom(16), 0, True

    def _data(self, host, more=b"", flags=1):
        self.count += 1
        return (hashlib.sha256(host.encode()).digest() + bytes([flags | (4 if self.verified else 0)])
                + self.count.to_bytes(4, "big") + more)

    def _credential(self, kind, challenge, origin, **response):
        said = json.dumps({"type": kind, "challenge": challenge, "origin": origin}).encode()
        return said, {"id": b64(self.id), "rawId": b64(self.id), "type": "public-key",
                      "response": {"clientDataJSON": b64(said), **response}}

    def create(self, options, origin):
        import cbor2
        n = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})
        data = self._data(options["rp"]["id"], bytes(16) + len(self.id).to_bytes(2, "big") + self.id + cose, 0x41)
        return self._credential("webauthn.create", options["challenge"], origin, attestationObject=b64(
            cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": data})))[1]

    def get(self, options, origin):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        data = self._data(options["rpId"])
        said, c = self._credential("webauthn.get", options["challenge"], origin, authenticatorData=b64(data))
        c["response"]["signature"] = b64(self.key.sign(data + hashlib.sha256(said).digest(), ec.ECDSA(hashes.SHA256())))
        return c


@unittest.skipUnless(auth.webauthn, "webauthn is not installed")
class Passkeys(Base):
    HOME = "https://mc.example.com"

    def setUp(self):
        super().setUp()
        self.turn_on()
        self.device = Device()

    def post(self, web, path, body=None, home=HOME):
        return web.post(path, json=body or {}, base_url=home, headers={"Origin": home}).json

    def sign_in(self, web, home=HOME):
        r = self.post(web, "/auth/login", {"username": "josh", "password": PW}, home)
        self.assertTrue(r["success"], r)
        return web

    def add(self):
        web = self.sign_in(self.browser())
        o = self.post(web, "/auth/passkey/new", {"password": PW})["options"]
        r = self.post(web, "/auth/passkey/add", {"credential": self.device.create(o, self.HOME), "name": "Phone"})
        self.assertTrue(r["success"], r)
        return web

    def ask(self, web, home=HOME):
        return self.post(web, "/auth/passkey/ask", home=home)["options"]

    def test_a_passkey_signs_in_once_per_question(self):
        self.add()
        web = self.browser()
        credential = self.device.get(self.ask(web), self.HOME)
        self.assertTrue(self.post(web, "/auth/passkey/login", {"credential": credential})["success"])
        self.assertEqual(web.get("/auth/me", base_url=self.HOME).json["me"]["name"], "josh")
        self.assertFalse(self.post(self.browser(), "/auth/passkey/login", {"credential": credential})["success"])

    def test_bad_answers_are_refused(self):
        self.add()
        web = self.browser()

        def refused(credential, home=self.HOME):
            r = self.post(web, "/auth/passkey/login", {"credential": credential}, home)
            self.assertFalse(r["success"], r)
            self.assertEqual(web.get("/api/view", base_url=home).status_code, 401)
        thief = Device()
        thief.id = self.device.id
        refused(thief.get(self.ask(web), self.HOME))                                  # someone else's key
        refused(self.device.get(self.ask(web), "https://evil.example"))               # made on another website
        refused(self.device.get({**self.ask(web), "challenge": b64(os.urandom(32))}, self.HOME))   # never asked
        refused(self.device.get(self.ask(web, "https://evil.example"), "https://evil.example"), "https://evil.example")
        self.device.verified = False
        refused(self.device.get(self.ask(web), self.HOME))                            # no face, finger or PIN
        self.device.verified, self.device.count = True, 0
        refused(self.device.get(self.ask(web), self.HOME))                            # a copied key
        for junk in (None, "x", [], {}, {"id": 1, "response": {"clientDataJSON": "!"}}):
            refused(junk)
        options = self.ask(web)
        with mock.patch.object(auth.time, "time", return_value=time.time() + 301):
            refused(self.device.get(options, self.HOME))                              # too late

    def test_adding_needs_the_password_and_your_own_question(self):
        web = self.sign_in(self.browser())
        self.assertIn("password", self.post(web, "/auth/passkey/new", {"password": "wrong"})["reason"])
        o = {"rp": {"id": "mc.example.com"}, "challenge": self.ask(web)["challenge"]}      # a sign-in question
        self.assertFalse(self.post(web, "/auth/passkey/add", {"credential": self.device.create(o, self.HOME)})["success"])
        self.assertEqual(auth._load()["users"]["josh"]["passkeys"], [])

    def test_removing_one_signs_out_everywhere_else(self):
        web = self.add()
        lost = self.browser()
        self.post(lost, "/auth/passkey/login", {"credential": self.device.get(self.ask(lost), self.HOME)})
        self.assertEqual(lost.get("/auth/users", base_url=self.HOME).status_code, 200)
        shown = web.get("/auth/me", base_url=self.HOME).json["me"]["passkeys"]
        self.assertEqual([set(x) for x in shown], [{"id", "name", "origin", "added"}])
        self.assertTrue(self.post(web, "/auth/passkey/remove", {"id": shown[0]["id"], "password": PW})["success"])
        self.assertEqual(lost.get("/auth/users", base_url=self.HOME).status_code, 401)
        self.assertFalse(self.post(lost, "/auth/passkey/login", {"credential": self.device.get(self.ask(lost), self.HOME)})["success"])

    def test_a_new_password_from_an_admin_removes_passkeys(self):
        self.add()
        self.admin.post("/auth/users", json={"username": "josh", "role": "admin", "password": PW + "2"})
        self.assertEqual(auth._load()["users"]["josh"]["passkeys"], [])

    def test_only_offered_where_they_can_work(self):
        self.add()
        self.assertIn('id="passkey"', self.browser().get("/login", base_url=self.HOME).text)
        self.assertNotIn('id="passkey"', self.browser().get("/login", base_url="http://192.168.1.5:8765").text)
        for home in ("http://192.168.1.5:8765", "https://192.168.1.5", "http://mc.example.com"):
            self.assertIn("https:// name", self.post(self.browser(), "/auth/passkey/ask", home=home)["reason"])
        with mock.patch.object(auth, "webauthn", None):
            self.assertNotIn('id="passkey"', self.browser().get("/login", base_url=self.HOME).text)
            self.assertIn("pip install webauthn", self.post(self.browser(), "/auth/passkey/ask")["reason"])
            self.assertEqual(self.browser().get("/auth/me").status_code, 401)


class Service(BaseHTTPRequestHandler):
    """A stand-in sign-on service. `claims` changes what it says about the person."""
    claims, seen = {}, {}

    def log_message(self, *a):
        pass

    def answer(self, body):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        me = f"http://127.0.0.1:{self.server.server_port}"
        if self.path == "/.well-known/openid-configuration":
            self.answer({"issuer": me, "authorization_endpoint": me + "/ask", "token_endpoint": me + "/token",
                         "userinfo_endpoint": me + "/me", "scopes_supported": ["openid", "groups"]})
        else:
            self.answer({"sub": "1", "groups": ["kids"]})

    def do_POST(self):
        form = dict(urllib.parse.parse_qsl(self.rfile.read(int(self.headers["Content-Length"])).decode()))
        Service.seen = {**form, "auth": self.headers.get("Authorization")}
        claims = {"iss": f"http://127.0.0.1:{self.server.server_port}", "aud": "kellex", "sub": "1",
                  "exp": time.time() + 60, "preferred_username": "Casey", **Service.claims}
        middle = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
        self.answer({"id_token": f"x.{middle}.x", "access_token": "t"})


class Sso(Base):
    def setUp(self):
        super().setUp()
        self.turn_on()
        server = ThreadingHTTPServer(("127.0.0.1", 0), Service)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        Service.claims = {}
        self.settings = {"issuer": f"http://127.0.0.1:{server.server_port}", "client_id": "kellex", "client_secret": "s3cret",
                         "url": "https://mc.example.com/", "admins": "Parents, josh@example.com", "viewers": "kids"}
        r = self.admin.post("/auth/sso/settings", json=self.settings)
        self.assertTrue(r.json["success"], r.json)

    def sign_in(self, web=None, **claims):
        web = web or self.browser()
        ask = urllib.parse.urlsplit(web.get("/auth/sso").location)
        self.ask = dict(urllib.parse.parse_qsl(ask.query))
        Service.claims = {"nonce": self.ask["nonce"], **claims}
        return web, web.get("/auth/sso/callback?code=abc&state=" + self.ask["state"])

    def test_groups_and_verified_emails_give_the_role(self):
        for claims, role in (({"groups": ["parents"]}, "admin"), ({}, "viewer"),     # kids comes from the profile address
                             ({"email": "Josh@example.com", "email_verified": True}, "admin"),
                             ({"email": "josh@example.com", "email_verified": False}, "viewer"),
                             ({"email": "josh@example.com"}, "viewer"),
                             ({"preferred_username": "josh@example.com"}, "viewer")):
            web, r = self.sign_in(**claims)
            self.assertEqual(r.location, "/", claims)
            self.assertEqual(web.get("/auth/me").json["me"]["role"], role, claims)
        self.assertEqual(self.ask["redirect_uri"], "https://mc.example.com/auth/sso/callback")
        self.assertEqual(self.ask["scope"], "openid email profile groups")
        self.assertEqual(Service.seen["auth"], "Basic " + base64.b64encode(b"kellex:s3cret").decode())

    def test_people_not_on_the_list_stay_out(self):
        web, r = self.sign_in(groups=["strangers"])
        self.assertIn("not on the list", r.text)
        self.assertEqual(web.get("/api/view").status_code, 401)

    def test_answers_meant_for_someone_else_are_refused(self):
        for claims in ({"aud": "other"}, {"iss": "https://evil.example"}, {"exp": 1}, {"nonce": "old"}, {"azp": "other"}):
            web, r = self.sign_in(groups=["parents"], **claims)
            self.assertIn("not meant for this sign-in", r.text, claims)
            self.assertEqual(web.get("/api/view").status_code, 401)

    def test_a_sign_in_started_elsewhere_is_refused(self):
        web = self.browser()
        self.assertIn("took too long", web.get("/auth/sso/callback?code=abc&state=x").text)
        web.get("/auth/sso")
        self.assertIn("not started here", web.get("/auth/sso/callback?code=abc&state=x").text)

    def test_the_secret_never_comes_back_and_turning_off_signs_people_out(self):
        self.assertNotIn("s3cret", self.admin.get("/auth/users").text)
        web, _ = self.sign_in(groups=["parents"])
        self.assertEqual(web.get("/auth/users").status_code, 200)
        self.admin.post("/auth/sso/settings", json={**self.settings, "client_secret": ""})
        self.assertEqual(auth._load()["sso"]["client_secret"], "s3cret")
        self.assertEqual(web.get("/auth/users").status_code, 401)

    def test_unsafe_settings_are_refused(self):
        for change, says in (({"issuer": "http://auth.example.com"}, "https"), ({"admins": "*"}, "only for viewers"),
                             ({"admins": "", "viewers": ""}, "nobody can"), ({"url": "javascript:1"}, "own address")):
            self.assertIn(says, self.admin.post("/auth/sso/settings", json={**self.settings, **change}).json["reason"])

    def test_sso_sign_in_ends_after_hours_not_weeks(self):
        web, _ = self.sign_in(groups=["parents"])
        with mock.patch.object(auth.time, "time", return_value=time.time() + auth.SSO_HOURS * 3600 + 5):
            self.assertEqual(web.get("/auth/users").status_code, 401)


if __name__ == "__main__":
    unittest.main()
