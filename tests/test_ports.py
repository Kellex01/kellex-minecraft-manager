"""Ports, and the limit on running servers."""
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import connection  # noqa: E402
import core_v10  # noqa: E402


class Proc:
    def poll(self):
        return None


class Ports(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.started = []

        def start(pid, _keep):
            time.sleep(0.05)
            self.started.append(pid)
            core_v10._v10_processes[pid] = Proc()
            return {"success": True}

        for p in (mock.patch.object(core_v10, "APP_SETTINGS_FILE", os.path.join(d.name, "settings.json")),
                  mock.patch.object(core_v10, "_v10_processes", {}), mock.patch.object(core_v10, "_v10_starting", set()),
                  mock.patch.object(core_v10, "is_v10_server_running", lambda pid: pid in core_v10._v10_processes),
                  mock.patch.object(core_v10, "_start_v10_server", start)):
            p.start()
            self.addCleanup(p.stop)
        core_v10.save_app_settings({"workspace_path": d.name})

    def make(self, name, kind="bedrock", **props):
        p = core_v10.make_profile_dict(core_v10.generate_profile_id(name), name, kind)
        core_v10.create_profile_folder(p)
        core_v10.save_profile(p)
        core_v10.set_v10_server_properties(p["id"], {k.replace("_", "-"): v for k, v in props.items()} or {"x": "y"})
        return p

    def props(self, p):
        return core_v10.get_v10_server_properties(p["id"])["props"]

    def start(self, p):
        return core_v10.start_v10_server(p["id"])

    def test_two_with_the_same_port_cannot_run_together(self):
        a, b = self.make("Survival"), self.make("Creative")
        self.assertTrue(self.start(a)["success"])
        why = self.start(b)["reason"]
        self.assertIn("Survival is running, and both use the same port, 19132", why)
        self.assertIn("such as 19134", why)
        self.assertTrue(core_v10.set_v10_server_properties(b["id"], {"server-port": "19134"})["success"])
        self.assertTrue(self.start(b)["success"])

    def test_a_new_or_copied_server_gets_its_own_port(self):
        a = self.make("Survival", server_port="19132")
        core_v10.give_own_port(a)
        self.assertEqual(self.props(a)["server-port"], "19132")
        b = self.make("Creative", server_port="19132", server_udp_ports="203.0.113.9:41234:19500")
        core_v10.give_own_port(b)
        self.assertEqual((self.props(b)["server-port"], self.props(b)["server-udp-ports"]), ("19134", ""))
        java = self.make("Java", "java-fabric")
        core_v10.give_own_port(java)
        self.assertNotIn("server-port", self.props(java))
        other = self.make("Java 2", "java-fabric")
        core_v10.give_own_port(other)
        self.assertEqual(self.props(other)["server-port"], "25567")

    def test_every_port_is_found(self):
        for text, want in (("19500", {19132, 19500}), ("29489:19489", {19132, 19489}), ("", {19132}),
                           ("21200-21202:19400-19402", {19132, 19400, 19401, 19402}),
                           ("[2001:db8::1]:21200:19400", {19132, 19400})):
            with self.subTest(text):
                self.assertEqual(core_v10.server_ports(self.make("P" + str(len(text)), server_udp_ports=text)), want)

    def test_geyser_and_a_bedrock_server_clash(self):
        java, bed = self.make("Java", "java-fabric"), self.make("Bed")
        folder = os.path.join(core_v10.profile_folder(java["id"]), "server", "config", "Geyser-Fabric")
        os.makedirs(folder)
        with open(os.path.join(folder, "config.yml"), "w") as f:
            f.write("# Geyser\nbedrock:\n  # The address\n  address: 0.0.0.0\n\n  port: 19132\njava:\n  port: 25565\n")
        self.assertEqual(core_v10.server_ports(java), {25565, 19132})
        self.start(bed)
        self.assertIn("set for Geyser", self.start(java)["reason"])

    def test_a_clash_on_the_game_port_names_that_setting(self):
        a = self.make("A", server_udp_ports="41234:19132")
        b = self.make("B", server_port="19134", server_udp_ports="41235:19132")
        self.start(a)
        self.assertIn("set for its Game Port (UDP)", self.start(b)["reason"])

    def test_the_limit(self):
        a, b, c = (self.make(n, server_port=p) for n, p in (("A", "19132"), ("B", "19134"), ("C", "19136")))
        core_v10.set_max_running(2)
        self.assertTrue(self.start(a)["success"] and self.start(b)["success"])
        self.assertIn("2 is the most you allow", self.start(c)["reason"])
        self.assertIn("already running", self.start(a)["reason"])
        del core_v10._v10_processes[a["id"]]
        self.assertTrue(self.start(c)["success"])
        core_v10.set_max_running(0)
        self.assertTrue(self.start(a)["success"])
        for bad in (-1, 51, "x"):
            with self.assertRaises(ValueError):
                core_v10.set_max_running(bad)

    def test_the_old_one_at_a_time_switch_still_counts(self):
        core_v10.save_app_settings({**core_v10.load_app_settings(), "rotation": {"on": True, "address_of": ""}})
        self.assertEqual(core_v10.get_max_running(), 1)
        core_v10.set_max_running(2)
        self.assertEqual(core_v10.get_max_running(), 2)

    def test_different_addresses_can_share_a_port(self):
        a, b = self.make("A", server_ip="192.0.2.1"), self.make("B", server_ip="192.0.2.2")
        self.assertTrue(self.start(a)["success"] and self.start(b)["success"])

    def test_how_friends_join_is_worked_out(self):
        with mock.patch.object(connection.import_server, "_this_address", lambda: "192.0.2.5"), \
                mock.patch.object(connection.core, "get_tailscale_status", lambda: {"ip": tail}):
            tail = None
            way = lambda p: (lambda c: (c["via"], c["address"]))(connection.describe(core_v10.load_profile(p["id"])))
            new = self.make("New", server_udp_ports="41234:19132", server_public_ip="147.185.221.1")
            old = self.make("Old", server_udp_ports="203.0.113.9:41234:19132")
            home, java = self.make("Home", server_port="19140"), self.make("Java", "java-fabric")
            self.assertEqual([way(p) for p in (new, old, home, java)], [
                ("playit", ""), ("own", "203.0.113.9:19132"), ("home", "192.0.2.5:19140"), ("home", "192.0.2.5:25565")])
            tail = "100.64.0.7"
            self.assertEqual(way(home), ("tailscale", "100.64.0.7:19140"))
            connection.save(core_v10.load_profile(home["id"]), "playit", " mc.example.com ")
            self.assertEqual(way(home), ("playit", "mc.example.com"))
            for typed, shown in (("mc.example.com", "mc.example.com:443"), ("mc.example.com:19132", "mc.example.com:19132"), ("", "")):
                connection.save(core_v10.load_profile(home["id"]), "cloudflare", typed)
                self.assertEqual(way(home), ("cloudflare", shown))
            connection.save(core_v10.load_profile(java["id"]), "cloudflare", "mc.example.com")
            self.assertEqual(way(java), ("cloudflare", "mc.example.com"))
            for bad in (("x", ""), ("own", "a b"), ("own", "<b>")):
                with self.assertRaises(ValueError):
                    connection.save(core_v10.load_profile(home["id"]), *bad)

    def test_two_starts_at_once_cannot_both_take_the_last_place(self):
        made = [self.make(f"S{i}", server_port=str(20000 + i)) for i in range(5)]
        core_v10.set_max_running(1)
        threads = [threading.Thread(target=self.start, args=(p,)) for p in made]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(self.started), 1)

    def test_bad_ports_are_refused(self):
        a = self.make("A")
        for bad in ("80", "70000", "8765", "abc", "19132 19133"):
            self.assertFalse(core_v10.set_v10_server_properties(a["id"], {"server-port": bad})["success"], bad)


if __name__ == "__main__":
    unittest.main()
