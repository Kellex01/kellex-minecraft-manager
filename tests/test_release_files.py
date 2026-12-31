"""A release zip must hold every module. It once left out two and could not start."""
import glob
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import build_release  # noqa: E402


class ReleaseFiles(unittest.TestCase):
    def test_every_module_ships(self):
        modules = {os.path.basename(p) for p in glob.glob(os.path.join(ROOT, "*.py"))}
        self.assertEqual(set(), modules - set(build_release.SHIP))


if __name__ == "__main__":
    unittest.main()
