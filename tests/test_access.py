"""Other websites must not reach the manager, and links must not run it."""

import json
import os
import re
import shutil
import socket
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import auth         # noqa: E402
import browser_gui  # noqa: E402
import core_v10     # noqa: E402

POST_ONLY = ("/api/server/start", "/api/server/stop", "/api/server/kill",
             "/api/backup", "/api/server/props/open")
HOME = "192.168.1.20:8765"


class Access(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ksm_access_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.settings = os.path.join(self.tmp, "app_settings.json")
        # Nothing here may reach a real server, whatever a check lets through.
        self.actions = {}
        for target, name, value in (
                (core_v10, "APP_SETTINGS_FILE", self.settings),
                (core_v10, "get_active_profile", lambda: {"id": "p", "name": "P"}),
                (socket, "gethostname", lambda: "Family-PC")):
            self.patch(target, name, value)
        for name in ("start_v10_server", "stop_v10_server", "create_v10_backup_async",
                     "open_server_properties_v10"):
            self.actions[name] = mock.Mock(return_value={"success": True, "started": True})
            self.patch(core_v10, name, self.actions[name])
        self.web = browser_gui.app.test_client()

    def patch(self, target, name, value):
        p = mock.patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)

    def ask(self, path="/api/console/history", method="GET", host=HOME, **headers):
        headers = {k.replace("_", "-"): v for k, v in headers.items()}
        return self.web.open(path, method=method, headers={"Host": host, **headers}).status_code

    def nothing_ran(self):
        for name, action in self.actions.items():
            self.assertFalse(action.called, name)

    def test_a_plain_link_runs_nothing(self):
        for path in POST_ONLY:
            for method in ("GET", "HEAD"):
                self.assertEqual(405, self.ask(path, method), (method, path))
        self.nothing_ran()

    def test_our_own_page_still_runs_them(self):
        for path in POST_ONLY:
            self.assertEqual(200, self.ask(path, "POST", Origin="http://" + HOME,
                                           Sec_Fetch_Site="same-origin"), path)
        for name, action in self.actions.items():
            self.assertTrue(action.called, name)

    def test_another_website_is_refused(self):
        for origin in ("https://evil.example", "http://192.168.1.20", "http://192.168.1.20:9000",
                       "http://" + HOME + ".evil.example", "ftp://" + HOME, HOME, "null", ""):
            for path in POST_ONLY:
                self.assertEqual(403, self.ask(path, "POST", Origin=origin), (origin, path))
            self.assertEqual(403, self.ask(Origin=origin), origin)
        self.nothing_ran()

    def test_a_request_marked_cross_site_is_refused(self):
        self.assertEqual(403, self.ask(Sec_Fetch_Site="cross-site"))
        self.assertEqual(403, self.ask("/api/server/start", "POST", Sec_Fetch_Site="cross-site"))
        self.nothing_ran()
        # Following a link to the page itself is fine, and so is typing an address.
        self.assertEqual(200, self.ask("/", Sec_Fetch_Site="cross-site"))
        self.assertEqual(200, self.ask(Sec_Fetch_Site="none"))

    def test_an_unknown_name_is_refused_even_when_origin_matches(self):
        for host in ("evil.example:8765", "family-pc.evil.example:8765", "localhost.evil.example",
                     "192.168.1.20.evil.example", "evil.example@localhost", "localhost:8765/x",
                     "2130706433", "[::1", "[evil.example]", ""):
            self.assertEqual(403, self.ask("/api/server/start", "POST", host=host,
                                           Origin="http://" + host), host)
            self.assertEqual(403, self.ask("/", host=host), host)
        self.nothing_ran()

    def test_this_pc_by_address_or_name_works(self):
        for host in ("localhost:8765", "LOCALHOST", "127.0.0.1:8765", "[::1]:8765", HOME,
                     "100.101.102.103:8765", "family-pc:8765", "Family-PC", "family-pc.local:8765",
                     "family-pc.local.:8765"):
            self.assertEqual(200, self.ask(host=host, Origin="http://" + host), host)
            self.assertEqual(200, self.ask("/", host=host), host)

    def test_a_name_listed_in_settings_works(self):
        name = "my-pc.my-tailnet.ts.net"
        self.assertEqual(403, self.ask(host=name))
        for listed in ([name], ["other", name.upper() + " "], name):
            with open(self.settings, "w", encoding="utf-8") as f:
                json.dump({"allowed_hosts": listed}, f)
            self.assertEqual(200, self.ask(host=name, Origin="https://" + name), listed)
            self.assertEqual(403, self.ask(host="evil.example"), listed)

    def test_the_newer_buttons_are_covered_too(self):
        paths = [(r.rule, m) for r in browser_gui.app.url_map.iter_rules()
                 for m in r.methods & {"POST", "PUT", "PATCH", "DELETE"} if r.endpoint != "static"]
        self.assertGreater(len(paths), 50)
        self.assertTrue({"/auth/users"} <= {p for p, _ in paths})
        self.assertTrue([p for p, _ in paths if p.startswith("/api/v1/")])
        for path, method in paths:
            path = re.sub("<[^>]+>", "x", path)
            self.assertEqual(403, self.ask(path, method, Origin="https://evil.example"), path)
            self.assertEqual(403, self.ask(path, method, host="evil.example"), path)
        self.nothing_ran()

    def test_with_sign_in_on_a_proxy_may_use_any_name(self):
        name = "minecraft-admin.example.com"
        with mock.patch.object(auth, "enabled", lambda: True), mock.patch.object(auth, "who", lambda: None):
            self.assertEqual(401, self.ask(host=name))          # reached the sign-in, which refuses
            self.assertEqual(200, self.ask("/login", host=name))
            # A proxy that rewrites Host says the real name beside it.
            self.assertEqual(401, self.ask("/api/server/start", "POST", X_Forwarded_Host=name,
                                           Origin="https://" + name))
            self.assertEqual(403, self.ask("/api/server/start", "POST", host=name, Origin="https://evil.example"))
        self.nothing_ran()

    def test_broken_settings_allow_no_extra_name(self):
        for text in ('{"allowed_hosts": 5}', '{"allowed_hosts": {"evil.example": 1}}', "{oops", "[]"):
            with open(self.settings, "w", encoding="utf-8") as f:
                f.write(text)
            self.assertEqual(403, self.ask(host="evil.example"), text)
            self.assertEqual(200, self.ask(), text)


if __name__ == "__main__":
    unittest.main()
