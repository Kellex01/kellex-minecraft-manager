"""Unit tests for mod_compat's version-range parser and profile checking.

Run:  python tests/test_mod_compat.py
No Minecraft server or network needed — mod jars are synthesised as tiny zips
containing a fake fabric.mod.json, the same pattern mod_inspector's own tests
use.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mod_compat  # noqa: E402
from mod_compat import parse_version, parse_version_range, is_compatible  # noqa: E402


class TestVersionParsing(unittest.TestCase):
    def test_ordering(self):
        self.assertLess(parse_version("26.1.2"), parse_version("26.3"))
        self.assertLess(parse_version("26.1"), parse_version("26.1.1"))
        self.assertGreater(parse_version("27.0"), parse_version("26.9.9"))
        self.assertEqual(parse_version("26.1"), parse_version("26.1.0"))

    def test_prerelease_sorts_before_release(self):
        self.assertLess(parse_version("26.1.0-beta.1"), parse_version("26.1.0"))
        self.assertLess(parse_version("26.1.0-alpha"), parse_version("26.1.0-beta"))
        self.assertLess(parse_version("26.1.0-rc.1"), parse_version("26.1.0-rc.2"))

    def test_build_metadata_ignored(self):
        self.assertEqual(parse_version("2.1.2+mc26.1.2"), parse_version("2.1.2"))

    def test_non_semver_keeps_numeric_prefix(self):
        v = parse_version("2.5.5m")
        self.assertTrue(v.numeric)
        self.assertEqual(v.release, (2, 5, 5))

    def test_wholly_non_numeric(self):
        self.assertFalse(parse_version("banana").numeric)


class TestTildeRanges(unittest.TestCase):
    def test_tilde_with_patch(self):
        self.assertTrue(is_compatible("~26.1.2", "26.1.2"))
        self.assertTrue(is_compatible("~26.1.2", "26.1.9"))
        self.assertFalse(is_compatible("~26.1.2", "26.1.1"))
        self.assertFalse(is_compatible("~26.1.2", "26.2.0"))

    def test_tilde_minor_only(self):
        self.assertTrue(is_compatible("~26.1", "26.1.0"))
        self.assertTrue(is_compatible("~26.1", "26.1.7"))
        self.assertFalse(is_compatible("~26.1", "26.2"))
        self.assertFalse(is_compatible("~26.1", "26.3"))

    def test_tilde_major_only(self):
        self.assertTrue(is_compatible("~26", "26.4.1"))
        self.assertFalse(is_compatible("~26", "27.0"))

    def test_tilde_x_form(self):
        self.assertTrue(is_compatible("~26.1.x", "26.1.5"))
        self.assertFalse(is_compatible("~26.1.x", "26.2.0"))

    def test_trailing_dash_allows_prerelease(self):
        self.assertFalse(is_compatible("~26.1", "26.1.0-beta.2"))
        self.assertTrue(is_compatible("~26.1-", "26.1.0-beta.2"))

    def test_caret(self):
        self.assertTrue(is_compatible("^26.1.2", "26.9.0"))
        self.assertFalse(is_compatible("^26.1.2", "27.0.0"))
        self.assertFalse(is_compatible("^26.1.2", "26.1.1"))


class TestIntervalRanges(unittest.TestCase):
    def test_half_open(self):
        self.assertTrue(is_compatible("[26.1,26.3)", "26.1"))
        self.assertTrue(is_compatible("[26.1,26.3)", "26.2.9"))
        self.assertFalse(is_compatible("[26.1,26.3)", "26.3"))
        self.assertFalse(is_compatible("[26.1,26.3)", "26.0.9"))

    def test_three_part_bounds(self):
        self.assertTrue(is_compatible("[26.1.0,26.3.0)", "26.1.0"))
        self.assertFalse(is_compatible("[26.1.0,26.3.0)", "26.3.0"))

    def test_x_inside_bounds(self):
        self.assertTrue(is_compatible("[26.1.x,26.2.x)", "26.1.4"))
        self.assertFalse(is_compatible("[26.1.x,26.2.x)", "26.2.0"))

    def test_both_inclusive(self):
        self.assertTrue(is_compatible("[26.1,26.3]", "26.3"))

    def test_both_exclusive(self):
        self.assertFalse(is_compatible("(26.1,26.3)", "26.1"))
        self.assertTrue(is_compatible("(26.1,26.3)", "26.2"))

    def test_open_upper_bound(self):
        self.assertTrue(is_compatible("[26.1,)", "99.0"))
        self.assertFalse(is_compatible("[26.1,)", "26.0"))

    def test_pinned_single(self):
        self.assertTrue(is_compatible("[26.1.2]", "26.1.2"))
        self.assertFalse(is_compatible("[26.1.2]", "26.1.3"))

    def test_comma_inside_brackets_is_not_an_or_split(self):
        matcher = parse_version_range("[26.1,26.3)")
        self.assertTrue(matcher.understood)
        self.assertFalse(matcher("26.3"))


class TestComparatorRanges(unittest.TestCase):
    def test_single(self):
        self.assertTrue(is_compatible(">=26.1", "26.5"))
        self.assertFalse(is_compatible(">=26.1", "26.0"))
        self.assertTrue(is_compatible("<26.3", "26.2"))
        self.assertTrue(is_compatible("<=26.3", "26.3"))
        self.assertTrue(is_compatible(">26.1", "26.1.1"))

    def test_space_separated_is_and(self):
        self.assertTrue(is_compatible(">=26.1 <26.3", "26.2"))
        self.assertFalse(is_compatible(">=26.1 <26.3", "26.3"))
        self.assertFalse(is_compatible(">=26.1 <26.3", "26.0"))

    def test_exact(self):
        self.assertTrue(is_compatible("26.1.2", "26.1.2"))
        self.assertFalse(is_compatible("26.1.2", "26.1.3"))


class TestXRanges(unittest.TestCase):
    def test_minor_x(self):
        self.assertTrue(is_compatible("26.1.x", "26.1.0"))
        self.assertTrue(is_compatible("26.1.x", "26.1.99"))
        self.assertFalse(is_compatible("26.1.x", "26.2.0"))

    def test_major_x(self):
        self.assertTrue(is_compatible("26.x", "26.7.1"))
        self.assertFalse(is_compatible("26.x", "27.0"))

    def test_star_form(self):
        self.assertTrue(is_compatible("26.1.*", "26.1.3"))
        self.assertFalse(is_compatible("26.1.*", "26.2.3"))


class TestWildcardAndOr(unittest.TestCase):
    def test_star_matches_everything(self):
        for v in ("26.1.2", "1.20.4", "99.99.99"):
            self.assertTrue(is_compatible("*", v))
        self.assertTrue(parse_version_range("*").understood)

    def test_empty_matches_everything(self):
        self.assertTrue(is_compatible("", "26.1.2"))

    def test_top_level_comma_is_or(self):
        # Fabric list semantics: satisfied if ANY entry matches.
        self.assertTrue(is_compatible("~26.1,~26.3", "26.1.4"))
        self.assertTrue(is_compatible("~26.1,~26.3", "26.3.0"))
        self.assertFalse(is_compatible("~26.1,~26.3", "26.2.0"))


class TestUnparseableIsLenient(unittest.TestCase):
    """Exotic ranges must be flagged unknown, never reported as breaking."""

    EXOTIC = ["banana", ">=>=26", "[26.1", "26.1)", "~", ">=", "{26.1}", "[,]"]

    def test_marked_not_understood(self):
        for raw in self.EXOTIC:
            with self.subTest(raw=raw):
                self.assertFalse(parse_version_range(raw).understood)

    def test_still_answers_true(self):
        for raw in self.EXOTIC:
            with self.subTest(raw=raw):
                self.assertTrue(is_compatible(raw, "26.1.2"))

    def test_non_semver_target_does_not_crash(self):
        self.assertIsInstance(is_compatible("~26.1", "not-a-version"), bool)


class TestExtractDependency(unittest.TestCase):
    def test_finds_minecraft(self):
        deps = ["minecraft ~26.1", "fabricloader >=0.19.0", "fabric-api *"]
        self.assertEqual(mod_compat.extract_dependency(deps, "minecraft"), "~26.1")
        self.assertEqual(
            mod_compat.extract_dependency(deps, "fabricloader"), ">=0.19.0")

    def test_missing_returns_none(self):
        self.assertIsNone(mod_compat.extract_dependency(["fabric-api *"], "minecraft"))

    def test_bare_id_means_unconstrained(self):
        self.assertEqual(mod_compat.extract_dependency(["minecraft"], "minecraft"), "*")

    def test_does_not_prefix_match_other_mods(self):
        # "minecraft-extras" must not be mistaken for "minecraft".
        self.assertIsNone(
            mod_compat.extract_dependency(["minecraft-extras ~1.0"], "minecraft"))

    def test_empty_input(self):
        self.assertIsNone(mod_compat.extract_dependency([], "minecraft"))
        self.assertIsNone(mod_compat.extract_dependency(None, "minecraft"))


def _make_jar(directory, filename, mod_id, name, version, depends):
    """Write a minimal Fabric mod jar containing only fabric.mod.json."""
    path = os.path.join(directory, filename)
    manifest = {
        "schemaVersion": 1,
        "id": mod_id,
        "name": name,
        "version": version,
        "depends": depends,
    }
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("fabric.mod.json", json.dumps(manifest))
    return path


class TestCheckModsDir(unittest.TestCase):
    """End-to-end over synthetic jars — the incident scenario from the spec."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.mods = os.path.join(self.tmp, "mods")
        os.makedirs(self.mods)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_sorts_into_three_buckets(self):
        _make_jar(self.mods, "pinned.jar", "pinned", "Pinned Mod", "1.0",
                  {"minecraft": "~26.1", "fabricloader": ">=0.19.0"})
        _make_jar(self.mods, "wide.jar", "wide", "Wide Mod", "1.0",
                  {"minecraft": ">=26.1", "fabricloader": ">=0.19.0"})
        _make_jar(self.mods, "weird.jar", "weird", "Weird Mod", "1.0",
                  {"minecraft": "banana", "fabricloader": ">=0.19.0"})

        report = mod_compat.check_mods_dir(self.mods, "26.3")

        self.assertEqual([m["mod_id"] for m in report.incompatible], ["pinned"])
        self.assertEqual([m["mod_id"] for m in report.compatible], ["wide"])
        self.assertEqual([m["mod_id"] for m in report.unknown], ["weird"])
        self.assertEqual(report.would_break, 1)
        self.assertEqual(report.total, 3)
        self.assertTrue(report.to_dict()["has_warnings"])

    def test_the_incident(self):
        """30 mods pinned to 26.1.x, user takes the 26.3 update."""
        for i in range(30):
            _make_jar(self.mods, f"mod{i:02d}.jar", f"mod{i}", f"Mod {i}", "1.0",
                      {"minecraft": "~26.1"})

        breaking = mod_compat.check_mods_dir(self.mods, "26.3")
        self.assertEqual(breaking.would_break, 30)
        self.assertEqual(len(breaking.compatible), 0)

        staying = mod_compat.check_mods_dir(self.mods, "26.1.2")
        self.assertEqual(staying.would_break, 0)
        self.assertEqual(len(staying.compatible), 30)

    def test_loader_range_only_checked_when_target_given(self):
        _make_jar(self.mods, "needs-new-loader.jar", "nl", "Needs Loader", "1.0",
                  {"minecraft": "~26.1", "fabricloader": ">=0.20.0"})

        without = mod_compat.check_mods_dir(self.mods, "26.1.2")
        self.assertEqual(without.would_break, 0)

        with_loader = mod_compat.check_mods_dir(self.mods, "26.1.2", "0.19.5")
        self.assertEqual(with_loader.would_break, 1)
        self.assertIn("Fabric loader", with_loader.incompatible[0]["reason"])

    def test_mod_with_no_minecraft_dep_is_unknown(self):
        _make_jar(self.mods, "libonly.jar", "lib", "Library", "1.0",
                  {"fabricloader": ">=0.19.0"})
        report = mod_compat.check_mods_dir(self.mods, "26.3")
        self.assertEqual(len(report.unknown), 1)
        self.assertIn("no minecraft dependency", report.unknown[0]["reason"])

    def test_corrupt_jar_is_recorded_not_fatal(self):
        _make_jar(self.mods, "good.jar", "good", "Good", "1.0",
                  {"minecraft": "~26.1"})
        with open(os.path.join(self.mods, "broken.jar"), "wb") as f:
            f.write(b"this is not a zip file")

        report = mod_compat.check_mods_dir(self.mods, "26.1.2")
        self.assertEqual(len(report.compatible), 1)
        self.assertEqual(len(report.errors), 1)
        self.assertEqual(report.errors[0]["file"], "broken.jar")

    def test_non_jar_files_ignored(self):
        _make_jar(self.mods, "good.jar", "good", "Good", "1.0",
                  {"minecraft": "~26.1"})
        open(os.path.join(self.mods, "notes.txt"), "w").close()
        open(os.path.join(self.mods, "disabled.jar.disabled"), "w").close()

        report = mod_compat.check_mods_dir(self.mods, "26.1.2")
        self.assertEqual(report.total, 1)

    def test_missing_mods_dir_is_an_error_not_a_crash(self):
        report = mod_compat.check_mods_dir(
            os.path.join(self.tmp, "nope"), "26.1.2")
        self.assertEqual(report.total, 0)
        self.assertEqual(len(report.errors), 1)

    def test_report_shape_is_json_serialisable(self):
        _make_jar(self.mods, "a.jar", "a", "A", "1.0", {"minecraft": "~26.1"})
        payload = mod_compat.check_mods_dir(self.mods, "26.3").to_dict()
        json.dumps(payload)  # must not raise
        for key in ("success", "target_mc", "compatible", "incompatible",
                    "unknown", "errors", "counts", "would_break", "has_warnings"):
            self.assertIn(key, payload)


class TestCheckProfileCompat(unittest.TestCase):
    def test_no_target_mc_is_an_error(self):
        report = mod_compat.check_profile_compat(target_mc=None)
        self.assertEqual(len(report.errors), 1)
        self.assertIn("no target Minecraft version", report.errors[0]["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
