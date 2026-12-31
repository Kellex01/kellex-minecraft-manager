"""rehearse: the copy must be cut off from the network and the real server left alone."""
import os
import socket
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools", "rehearse"))
import rehearse as rh

PROPS = ("server-ip=\nserver-port=25565\nonline-mode=true\nwhite-list=true\n"
         "enforce-secure-profile=true\nenable-rcon=true\nmotd=hi\n")
CONFIG = ("bedrock:\n  address: 0.0.0.0\n  port: 19132\n  clone-remote-port: false\n"
          "java:\n  auth-type: floodgate\nadvanced:\n  bedrock:\n    validate-bedrock-login: true\n")


class Rehearse(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = t.name
        self.geyser = os.path.join(self.dir, rh.GEYSER)
        os.makedirs(os.path.dirname(self.geyser))
        self.write(os.path.join(self.dir, "server.properties"), PROPS)
        self.write(self.geyser, CONFIG)

    def write(self, path, text):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def read(self, path):
        with open(path, encoding="utf-8") as f:
            return f.read()

    def test_the_copy_only_listens_on_this_pc_on_spare_ports(self):
        rh.isolate(self.dir)
        props, geyser = self.read(os.path.join(self.dir, "server.properties")), self.read(self.geyser)
        self.assertIn("server-ip=127.0.0.1\nserver-port=25665\nonline-mode=false\n", props)
        self.assertIn("enable-rcon=false\nmotd=hi", props)
        self.assertIn("  address: 127.0.0.1\n  port: 19232\n", geyser)

    def test_a_setting_that_cannot_be_found_stops_the_rehearsal(self):
        self.write(os.path.join(self.dir, "server.properties"), PROPS.replace("server-ip=\n", ""))
        with self.assertRaises(rh.CannotRun):
            rh.isolate(self.dir)

    def test_new_geyser_is_told_to_accept_the_old_connection_method(self):
        self.assertFalse(rh.allow_old_bedrock(self.dir))
        self.write(self.geyser, CONFIG + "  transport: nethernet\n  webrtc-port: 0\n    stun-discovery: true\n")
        self.assertTrue(rh.allow_old_bedrock(self.dir))
        self.assertIn("  transport: both\n  webrtc-port: 19233\n    stun-discovery: false", self.read(self.geyser))

    def test_a_changed_file_is_noticed(self):
        before = rh.tree(self.dir)
        self.assertEqual(before, rh.tree(self.dir))
        self.write(self.geyser, CONFIG + "#")
        self.assertNotEqual(before, rh.tree(self.dir))

    def test_a_port_in_use_is_noticed(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            self.assertFalse(rh.port_free(s.getsockname()[1], socket.SOCK_STREAM))


if __name__ == "__main__":
    unittest.main()
