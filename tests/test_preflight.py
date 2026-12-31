"""Unit tests for preflight_v10's diagnosis of a broken Fabric server.

Run:  python tests/test_preflight.py

No Minecraft server or network needed. Mod jars are synthesised as tiny zips
containing a fake fabric.mod.json (and, where a test needs them, pack.mcmeta
overlays and data files), following the pattern mod_inspector's and
mod_compat's own tests use. The server directory is likewise synthetic: a
server.jar whose only member is a version.json carrying the pack formats.

Several cases are modelled directly on the 2026-12-07 outage this module was
written for, because that failure exercised the parts that matter: a loader
downgraded behind the mods that needed it, and a mod whose version-gated data
was being substituted on the exact Minecraft version it claimed to support.
"""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import preflight_v10 as pf  # noqa: E402


# ── Builders ────────────────────────────────────────────────────────────────

def make_jar(path, mod_id, version="1.0.0", depends=None, environment="*",
             provides=None, breaks=None, nested=None, pack_meta=None,
             data_files=None, overlay_files=None):
    """Write a minimal Fabric mod jar."""
    meta = {"schemaVersion": 1, "id": mod_id, "version": version,
            "name": mod_id, "environment": environment}
    if depends:
        meta["depends"] = depends
    if provides:
        meta["provides"] = provides
    if breaks:
        meta["breaks"] = breaks
    if nested:
        meta["jars"] = [{"file": f"META-INF/jars/{n['id']}.jar"} for n in nested]

    os.makedirs(os.path.dirname(path), exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("fabric.mod.json", json.dumps(meta))
        if pack_meta is not None:
            zf.writestr("pack.mcmeta", json.dumps(pack_meta))
        for name, body in (data_files or {}).items():
            zf.writestr(name, json.dumps(body))
        for name, body in (overlay_files or {}).items():
            zf.writestr(name, json.dumps(body))
        for n in (nested or []):
            inner = io_bytes_jar(n["id"], n.get("version", "1.0.0"))
            zf.writestr(f"META-INF/jars/{n['id']}.jar", inner)
    return path


def io_bytes_jar(mod_id, version):
    import io
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("fabric.mod.json", json.dumps(
            {"schemaVersion": 1, "id": mod_id, "version": version}))
    return buf.getvalue()


def make_server(root, mc="26.1.2", data_format=(101, 1), loaders=("0.19.5",)):
    """Build a server directory with a version.json-bearing server.jar."""
    os.makedirs(root, exist_ok=True)
    os.makedirs(os.path.join(root, "mods"), exist_ok=True)
    vj = {
        "id": mc, "name": mc, "world_version": 4790,
        "pack_version": {"resource_major": 84, "resource_minor": 0,
                         "data_major": data_format[0],
                         "data_minor": data_format[1]},
    }
    with zipfile.ZipFile(os.path.join(root, "server.jar"), "w") as zf:
        zf.writestr("version.json", json.dumps(vj))
    for ver in loaders:
        d = os.path.join(root, "libraries", "net", "fabricmc",
                         "fabric-loader", ver)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, f"fabric-loader-{ver}.jar"), "wb") as fh:
            fh.write(b"")
    return root


def make_launch_jar(root, loader):
    """Fabric's generated launch jar: a manifest naming the exact classpath.

    Wrapped at 72 columns with a leading-space continuation, the way the
    real installer writes it — unfolding that is part of what is tested.
    """
    cp = ("libraries/net/fabricmc/sponge-mixin/0.17.5/sponge-mixin-0.17.5.jar "
          f"libraries/net/fabricmc/fabric-loader/{loader}/"
          f"fabric-loader-{loader}.jar")
    lines, cur = [], "Class-Path: "
    for part in cp.split(" "):
        while part:
            room = 70 - len(cur)
            cur += part[:room]
            part = part[room:]
            if len(cur) >= 70:
                lines.append(cur)
                cur = " "
        cur += " "
    lines.append(cur.rstrip())
    mf = ("Manifest-Version: 1.0\r\n"
          "Main-Class: net.fabricmc.loader.impl.launch.server.FabricServerLauncher\r\n"
          + "\r\n".join(lines) + "\r\n\r\n")
    path = os.path.join(root, "fabric-server-launch.jar")
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("META-INF/MANIFEST.MF", mf)
    return path


def make_version_jar(path, mc, data_format):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("version.json", json.dumps({
            "id": mc, "name": mc,
            "pack_version": {"data_major": data_format[0],
                             "data_minor": data_format[1]}}))


def make_downloaded_launcher(root, mc, loader):
    """Fabric's downloadable launcher: no Class-Path, just the two versions."""
    with zipfile.ZipFile(os.path.join(root, "fabric-server-launch.jar"), "w") as zf:
        zf.writestr("META-INF/MANIFEST.MF",
                    "Manifest-Version: 1.0\r\n"
                    "Main-Class: net.fabricmc.installer.ServerLauncher\r\n\r\n")
        zf.writestr("install.properties",
                    f"fabric-loader-version={loader}\ngame-version={mc}")


def make_loader_jar(root, version, mixinextras):
    """A loader jar carrying MixinExtras inside itself, as the real one does."""
    path = os.path.join(root, "libraries", "net", "fabricmc", "fabric-loader",
                        version, f"fabric-loader-{version}.jar")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    inner = f"META-INF/jars/mixinextras-fabric-{mixinextras}.jar"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("fabric.mod.json", json.dumps({
            "schemaVersion": 1, "id": "fabricloader", "version": version,
            "jars": [{"file": inner}]}))
        zf.writestr(inner, io_bytes_jar("mixinextras", mixinextras))


def write_log(logs_dir, name, body, mtime=None):
    os.makedirs(logs_dir, exist_ok=True)
    path = os.path.join(logs_dir, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    if mtime:
        os.utime(path, (mtime, mtime))
    return path


LOADER_FAIL_LOG = """Starting net.fabricmc.loader.impl.game.minecraft.BundlerClassPathCapture
[21:54:45] [main/INFO]: Loading Minecraft 26.1.2 with Fabric Loader 0.19.2
[21:54:45] [main/ERROR]: Incompatible mods found!
A potential solution has been determined, this may resolve your problem:
\t - Replace mod 'Fabric Loader' (fabricloader) 0.19.2 with version 0.19.5 or later.
More details:
\t - Mod 'Balm' (balm) 26.1.2.16 requires version 0.19.3 or later of mod 'Fabric Loader' (fabricloader), but only the wrong version is present: 0.19.2!
"""

REGISTRY_FAIL_LOG = """[21:29:29] [main/INFO]: Loading Minecraft 26.1.2 with Fabric Loader 0.19.5
[21:29:43] [Worker-Main-9/ERROR]: Registry loading errors:
> Errors in registry minecraft:cat_variant:
>> Errors in element stellarity:end:
java.lang.IllegalStateException: Failed to parse stellarity:end from pack stellarity
Caused by: java.lang.IllegalStateException: No key baby_asset_id in MapLike[{"asset_id":"stellarity:entity/cat/ender_cat"}]
[21:29:43] [main/WARN]: Failed to load datapacks, can't proceed with server load.
"""


SUCCESS_LOG = """[07:00:01] [main/INFO]: Loading Minecraft 26.1.2 with Fabric Loader 0.20.1
[07:00:09] [Server thread/INFO]: Preparing level "world"
[07:00:17] [Server thread/INFO]: Done (8.020s)! For help, type "help"
[07:00:20] [Server thread/INFO]: Stopping the server
"""

# Geyser prints a line of its own that reads almost the same and means
# something else entirely. Mistaking it for a completed start would settle
# every real failure on this server.
GEYSER_DONE_LOG = """[07:00:01] [main/INFO]: Loading Minecraft 26.1.2 with Fabric Loader 0.20.1
[07:00:09] [Server thread/INFO]: Done (2.037s)! Run /geyser help for help!
"""


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kellex-preflight-")
        self.server = make_server(os.path.join(self.tmp, "server"))
        self.mods = os.path.join(self.server, "mods")
        self.logs = os.path.join(self.tmp, "logs")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_pf(self):
        return pf.run_preflight(server_dir=self.server, mods_dir=self.mods,
                                logs_dir=self.logs)

    def codes(self, diag):
        return {f["code"] for f in diag["findings"]}

    def finding(self, diag, code):
        for f in diag["findings"]:
            if f["code"] == code:
                return f
        return None


# ── Pack format bounds ──────────────────────────────────────────────────────

class TestFormatBounds(unittest.TestCase):
    def test_bare_int_upper_bound_is_open_at_the_minor(self):
        # `max_format: 101` means "all of 101.x"; [101, 1] means "up to 101.1".
        # The difference decides whether an overlay claims a patch release.
        self.assertEqual(pf._fmt_hi(101), (101, pf._INF))
        self.assertEqual(pf._fmt_hi([101, 1]), (101, 1))
        self.assertEqual(pf._fmt_lo(94), (94, 0))
        self.assertEqual(pf._fmt_lo([94, 1]), (94, 1))

    def test_malformed_bounds_are_none_not_guesses(self):
        self.assertIsNone(pf._fmt_hi("101"))
        self.assertIsNone(pf._fmt_lo({}))
        self.assertIsNone(pf._fmt_hi(True))

    def test_bounds_from_formats_fallback(self):
        lo, hi = pf._overlay_bounds({"directory": "d", "formats": [63, 88]})
        self.assertEqual(lo, (63, 0))
        self.assertEqual(hi, (88, pf._INF))
        lo, hi = pf._overlay_bounds({"directory": "d", "formats": 94})
        self.assertEqual((lo, hi), ((94, 0), (94, pf._INF)))


class TestLoaderVersionSyntax(unittest.TestCase):
    def test_accepts_semver(self):
        for good in ("0.19.5", "1.14.4", "26.1.2", "2.1.2-beta.1", "1.0.0+build"):
            self.assertTrue(pf._loader_parseable(good), good)

    def test_rejects_what_loader_rejects(self):
        # Both of these appear in the real server's logs as loader warnings.
        for bad in ("2.5.5n", "fabric-2.1.2+mc26.1.2", "26.1.2.16", ""):
            self.assertFalse(pf._loader_parseable(bad), bad)

    def test_floor_extraction(self):
        self.assertEqual(pf._min_from_range(">=0.19.5"), "0.19.5")
        self.assertEqual(pf._min_from_range("[0.19.4,)"), "0.19.4")
        self.assertEqual(pf._min_from_range("^1.2.0"), "1.2.0")
        self.assertIsNone(pf._min_from_range("*"))


class TestMinecraftTokenHeuristic(unittest.TestCase):
    def test_finds_minecraft_versions_in_filenames(self):
        self.assertEqual(
            sorted(pf._MC_TOKEN.findall(
                "Ancient Artifacts 2 V2.5.5n for 1.21.6-26.2.jar")),
            ["1.21.6", "26.2"])
        self.assertEqual(
            pf._MC_TOKEN.findall("sodium-fabric-0.6.13+mc26.1.2.jar"),
            ["26.1.2"])

    def test_does_not_mistake_a_mod_version_for_minecraft(self):
        # A mod's own version must never trip the filename check.
        for name in ("lithium-fabric-0.17.0.jar",
                     "fabric-language-kotlin-1.14.4+kotlin.2.5.0.jar",
                     "geyser-fabric-2.9.1.jar",
                     "Stellarity-6.0.1.jar"):
            self.assertEqual(pf._MC_TOKEN.findall(name), [], name)


# ── The loader ratchet ──────────────────────────────────────────────────────

class TestLoaderRequirement(Base):
    def test_blocks_when_loader_is_behind_and_names_the_version_to_install(self):
        shutil.rmtree(os.path.join(self.server, "libraries"))
        make_server(self.server, loaders=("0.19.2",))
        make_jar(os.path.join(self.mods, "balm.jar"), "balm", "26.1.2.16",
                 depends={"fabricloader": ">=0.19.3"})
        make_jar(os.path.join(self.mods, "flk.jar"), "fabric-language-kotlin",
                 "1.14.4", depends={"fabricloader": ">=0.19.5"})
        make_jar(os.path.join(self.mods, "puz.jar"), "puzzleslib", "26.1.16",
                 depends={"fabricloader": ">=0.19.4"})

        diag = self.run_pf()
        self.assertEqual(diag["verdict"], "blocked")
        f = self.finding(diag, "loader_too_old")
        self.assertIsNotNone(f)
        self.assertIn("0.19.5", f["fix"]["action"])
        self.assertEqual(len(f["mods"]), 3)

    def test_satisfied_loader_produces_no_blocker(self):
        make_jar(os.path.join(self.mods, "balm.jar"), "balm",
                 depends={"fabricloader": ">=0.19.3"})
        diag = self.run_pf()
        self.assertNotIn("loader_too_old", self.codes(diag))

    def test_reports_the_ratchet_when_nothing_bounds_the_loader_above(self):
        make_jar(os.path.join(self.mods, "a.jar"), "a",
                 depends={"fabricloader": ">=0.18.0"})
        diag = self.run_pf()
        self.assertIn("loader_ratchet", self.codes(diag))
        self.assertNotIn("loader_upper_bound", self.codes(diag))

    def test_an_upper_bound_cancels_the_ratchet_claim(self):
        make_jar(os.path.join(self.mods, "a.jar"), "a",
                 depends={"fabricloader": ">=0.18.0"},
                 breaks={"fabricloader": ">=0.20.0"})
        diag = self.run_pf()
        self.assertIn("loader_upper_bound", self.codes(diag))
        self.assertNotIn("loader_ratchet", self.codes(diag))


# ── Dependency resolution ───────────────────────────────────────────────────

class TestDependencies(Base):
    def test_missing_hard_dependency_blocks(self):
        make_jar(os.path.join(self.mods, "a.jar"), "a",
                 depends={"waystones": ">=26"})
        diag = self.run_pf()
        self.assertIn("dependency_missing", self.codes(diag))

    def test_nested_jars_satisfy_dependencies(self):
        # fabric-api ships its modules as nested jars. Ignoring them reports
        # mods as missing that are sitting inside another jar.
        make_jar(os.path.join(self.mods, "api.jar"), "fabric-api", "0.135.0",
                 nested=[{"id": "fabric-resource-loader-v0",
                          "version": "1.0.0"}])
        make_jar(os.path.join(self.mods, "a.jar"), "a",
                 depends={"fabric-resource-loader-v0": "*"})
        diag = self.run_pf()
        self.assertNotIn("dependency_missing", self.codes(diag))

    def test_provides_satisfies_dependencies(self):
        make_jar(os.path.join(self.mods, "api.jar"), "fabric-api", "0.135.0",
                 provides=["fabric"])
        make_jar(os.path.join(self.mods, "a.jar"), "a",
                 depends={"fabric": "*"})
        diag = self.run_pf()
        self.assertNotIn("dependency_missing", self.codes(diag))

    def test_client_only_mods_dependencies_are_not_requirements(self):
        # The real false alarm: a client-only minimap add-on wanting mods the
        # server neither has nor needs, because Fabric disables it anyway.
        make_jar(os.path.join(self.mods, "xmxw.jar"), "xmxw", "2.12.1",
                 environment="client",
                 depends={"xaerominimap": ">=25", "waystones": ">=26"})
        diag = self.run_pf()
        self.assertNotIn("dependency_missing", self.codes(diag))
        self.assertIn("dependency_skipped_client", self.codes(diag))

    def test_duplicate_mod_id_blocks_and_recommends_keeping_the_newer(self):
        make_jar(os.path.join(self.mods, "old.jar"), "dupe", "1.0.0")
        make_jar(os.path.join(self.mods, "new.jar"), "dupe", "2.0.0")
        diag = self.run_pf()
        f = self.finding(diag, "duplicate_mod")
        self.assertIsNotNone(f)
        self.assertIn("new.jar", f["fix"]["detail"])


# ── The overlay audit ───────────────────────────────────────────────────────

STELLARITY_PACK = {
    "pack": {"pack_format": 88, "min_format": 84, "max_format": 999},
    "overlays": {"entries": [
        {"directory": "overlay_data_26_2",
         "min_format": [94, 1], "max_format": [107, 1]},
        {"directory": "overlay_data_26_1",
         "min_format": [94, 1], "max_format": [101, 1]},
    ]},
}

GOOD_CAT = {"asset_id": "stellarity:entity/cat/ender_cat",
            "baby_asset_id": "stellarity:entity/cat/ender_cat_baby"}
STALE_CAT = {"asset_id": "stellarity:entity/cat/ender_cat"}


class TestOverlayAudit(Base):
    def _stellarity(self):
        return make_jar(
            os.path.join(self.mods, "Stellarity-6.0.1.jar"), "stellarity",
            "6.0.1", pack_meta=STELLARITY_PACK,
            data_files={"data/stellarity/cat_variant/end.json": GOOD_CAT},
            overlay_files={
                "overlay_data_26_1/data/stellarity/cat_variant/end.json":
                    STALE_CAT,
                "overlay_data_26_2/data/stellarity/cat_variant/end.json":
                    GOOD_CAT,
            })

    def test_overlapping_gates_are_reported_and_the_last_declared_wins(self):
        self._stellarity()
        diag = self.run_pf()
        f = self.finding(diag, "overlay_overlap")
        self.assertIsNotNone(f)
        self.assertTrue(any("overlay_data_26_1" in e and "wins" in e
                            for e in f["evidence"]),
                        f["evidence"])

    def test_dropped_key_is_reported_against_the_winning_overlay(self):
        self._stellarity()
        diag = self.run_pf()
        f = self.finding(diag, "overlay_drops_keys")
        self.assertIsNotNone(f)
        self.assertIn("baby_asset_id", f["evidence"][0])

    def test_a_single_well_scoped_backport_is_only_a_note(self):
        # ancient_artifacts_mod does exactly this on the real server and works:
        # one overlay, deliberately scoped, legitimately missing newer keys.
        make_jar(
            os.path.join(self.mods, "aa.jar"), "ancient_artifacts_mod", "2.5",
            pack_meta={"pack": {"pack_format": 64},
                       "overlays": {"entries": [
                           {"directory": "backport_26.1.2",
                            "min_format": 0, "max_format": [101, 1]},
                           {"directory": "backport_1.21.11",
                            "min_format": 0, "max_format": 94},
                       ]}},
            data_files={"data/aa/thing/x.json": {"a": 1, "b": 2}},
            overlay_files={"backport_26.1.2/data/aa/thing/x.json": {"a": 1}})
        diag = self.run_pf()
        self.assertNotIn("overlay_overlap", self.codes(diag))
        f = self.finding(diag, "overlay_drops_keys")
        self.assertIsNotNone(f)
        self.assertEqual(f["severity"], pf.NOTE)

    def test_overlay_outside_the_servers_format_is_ignored(self):
        make_jar(
            os.path.join(self.mods, "m.jar"), "m",
            pack_meta={"pack": {"pack_format": 64},
                       "overlays": {"entries": [
                           {"directory": "overlay_old",
                            "min_format": 0, "max_format": 94}]}},
            data_files={"data/m/t/x.json": {"a": 1, "b": 2}},
            overlay_files={"overlay_old/data/m/t/x.json": {"a": 1}})
        diag = self.run_pf()
        self.assertNotIn("overlay_drops_keys", self.codes(diag))

    def test_a_crash_log_promotes_the_suspicion_to_a_blocker(self):
        self._stellarity()
        write_log(self.logs, "server-2026-12-07_21-29-28.log",
                  REGISTRY_FAIL_LOG)
        diag = self.run_pf()
        f = self.finding(diag, "overlay_confirmed")
        self.assertIsNotNone(f, self.codes(diag))
        self.assertEqual(f["severity"], pf.BLOCKER)
        self.assertIn("baby_asset_id", f["detail"])
        self.assertEqual(diag["verdict"], "blocked")

    def test_an_unrelated_key_in_the_log_does_not_promote_anything(self):
        self._stellarity()
        write_log(self.logs, "s.log", REGISTRY_FAIL_LOG.replace(
            "baby_asset_id", "something_else"))
        diag = self.run_pf()
        self.assertNotIn("overlay_confirmed", self.codes(diag))


# ── Logs ────────────────────────────────────────────────────────────────────

class TestLogs(Base):
    def test_reads_the_loader_fix_straight_out_of_the_log(self):
        # The log must describe a fault the disk still has, or the finding is
        # settled history and carries no fix — see TestSettledHistory.
        shutil.rmtree(os.path.join(self.server, "libraries"))
        make_server(self.server, loaders=("0.19.2",))
        make_jar(os.path.join(self.mods, "balm.jar"), "balm", "26.1.2.16",
                 depends={"fabricloader": ">=0.19.3"})
        write_log(self.logs, "a.log", LOADER_FAIL_LOG)
        diag = self.run_pf()
        f = self.finding(diag, "log_loader_too_old")
        self.assertIsNotNone(f)
        self.assertIn("0.19.5", f["fix"]["action"])

    def test_notices_a_restart_loop(self):
        now = time.time()
        for i in range(14):
            write_log(self.logs, f"s{i:02d}.log", LOADER_FAIL_LOG,
                      mtime=now - (14 - i) * 11)
        diag = self.run_pf()
        self.assertIn("restart_loop", self.codes(diag))

    def test_an_earlier_attempt_that_got_further_is_surfaced(self):
        # The case that makes this class of breakage feel unreconcilable: the
        # newest log fails at stage 2, and the stage 4 failure is hundreds of
        # identical loop logs back.
        now = time.time()
        write_log(self.logs, "old.log", REGISTRY_FAIL_LOG, mtime=now - 3600)
        for i in range(12):
            write_log(self.logs, f"new{i:02d}.log", LOADER_FAIL_LOG,
                      mtime=now - (12 - i) * 11)
        diag = self.run_pf()
        f = self.finding(diag, "failure_moved")
        self.assertIsNotNone(f, self.codes(diag))
        self.assertIn("data pack / registry loading", f["title"])
        self.assertIn(4, diag["stages_blocked"])

    def test_runtime_signatures(self):
        write_log(self.logs, "a.log",
                  "[00:00:00] [main/ERROR]: FAILED TO BIND TO PORT")
        self.assertIn("log_port_in_use", self.codes(self.run_pf()))


class TestWhichLoaderActuallyRuns(Base):
    """Which loader will run is written in the launch jar, not inferred.

    A rebuild layers a second loader into libraries/ without removing the
    first, so "newest jar on disk" is a guess; and the loader named in a log
    is history, which on 2026-12-11 reported a loader blocker against a
    server that had already been rebuilt past it.
    """

    def test_the_launch_jars_classpath_is_what_counts(self):
        shutil.rmtree(os.path.join(self.server, "libraries"))
        make_server(self.server, loaders=("0.19.2", "0.20.1"))
        make_launch_jar(self.server, "0.20.1")
        make_jar(os.path.join(self.mods, "balm.jar"), "balm", "26.1.2.16",
                 depends={"fabricloader": ">=0.19.3"})
        write_log(self.logs, "a.log", LOADER_FAIL_LOG)   # observed 0.19.2
        diag = self.run_pf()
        self.assertEqual("0.20.1", diag["installed"]["loader_launch"])
        self.assertNotIn("loader_too_old", self.codes(diag))

    def test_a_launch_jar_wired_to_an_old_loader_still_blocks(self):
        # The newer jar is present but nothing is wired to it, which is
        # exactly the state a half-finished rebuild leaves behind.
        shutil.rmtree(os.path.join(self.server, "libraries"))
        make_server(self.server, loaders=("0.19.2", "0.20.1"))
        make_launch_jar(self.server, "0.19.2")
        make_jar(os.path.join(self.mods, "balm.jar"), "balm", "26.1.2.16",
                 depends={"fabricloader": ">=0.19.3"})
        diag = self.run_pf()
        self.assertEqual("0.19.2", diag["installed"]["loader_launch"])
        self.assertIn("loader_too_old", self.codes(diag))
        self.assertEqual("blocked", diag["verdict"])


# ── History that has already been fixed ─────────────────────────────────────
#
# The flaw these cover is the one this module is most prone to: a log does
# not change when you fix what it describes, so without this the 2026-12-07
# crash logs went on condemning a server that had already been repaired and
# demonstrably started. A stale "will not start" is worse than no verdict —
# it sends you to redo work that is done.

class TestSettledHistory(Base):
    def test_a_loader_log_is_settled_once_the_disk_shows_a_new_enough_loader(self):
        # Base's server carries 0.19.5, which satisfies this mod, so the only
        # trace of the fault is the log from before the rebuild.
        make_jar(os.path.join(self.mods, "balm.jar"), "balm", "26.1.2.16",
                 depends={"fabricloader": ">=0.19.3"})
        write_log(self.logs, "a.log", LOADER_FAIL_LOG)
        diag = self.run_pf()
        f = self.finding(diag, "log_loader_too_old")
        self.assertIsNotNone(f)
        self.assertTrue(f["settled"])
        self.assertEqual(f["severity"], pf.NOTE)
        self.assertIsNone(f["fix"])
        self.assertNotEqual(diag["verdict"], "blocked")
        self.assertEqual([], [s for s in diag["fix_plan"]
                              if "loader" in s["action"].lower()])

    def test_a_loader_log_stays_a_blocker_while_the_disk_still_shows_it(self):
        shutil.rmtree(os.path.join(self.server, "libraries"))
        make_server(self.server, loaders=("0.19.2",))
        make_jar(os.path.join(self.mods, "balm.jar"), "balm", "26.1.2.16",
                 depends={"fabricloader": ">=0.19.3"})
        write_log(self.logs, "a.log", LOADER_FAIL_LOG)
        diag = self.run_pf()
        f = self.finding(diag, "log_loader_too_old")
        self.assertFalse(f["settled"])
        self.assertEqual(f["severity"], pf.BLOCKER)
        self.assertEqual(diag["verdict"], "blocked")

    def test_a_completed_start_settles_every_older_failure(self):
        # The registry failure has no static twin — no overlay audit can rule
        # out every cause of it — so only evidence settles it, and a start
        # that completed afterwards is that evidence.
        now = time.time()
        write_log(self.logs, "fail.log", REGISTRY_FAIL_LOG, mtime=now - 3600)
        write_log(self.logs, "ok.log", SUCCESS_LOG, mtime=now - 60)
        diag = self.run_pf()
        f = self.finding(diag, "log_registry_key")
        self.assertIsNotNone(f)
        self.assertTrue(f["settled"])
        self.assertNotEqual(diag["verdict"], "blocked")
        self.assertEqual("ok.log", diag["logs"]["last_success"])

    def test_a_failure_after_the_last_success_still_blocks(self):
        now = time.time()
        write_log(self.logs, "ok.log", SUCCESS_LOG, mtime=now - 3600)
        write_log(self.logs, "fail.log", REGISTRY_FAIL_LOG, mtime=now - 60)
        diag = self.run_pf()
        f = self.finding(diag, "log_registry_key")
        self.assertFalse(f["settled"])
        self.assertEqual(diag["verdict"], "blocked")

    def test_geysers_done_line_is_not_a_completed_start(self):
        now = time.time()
        write_log(self.logs, "fail.log", REGISTRY_FAIL_LOG, mtime=now - 3600)
        write_log(self.logs, "geyser.log", GEYSER_DONE_LOG, mtime=now - 60)
        diag = self.run_pf()
        self.assertIsNone(diag["logs"]["last_success"])
        self.assertFalse(self.finding(diag, "log_registry_key")["settled"])
        self.assertEqual(diag["verdict"], "blocked")

    def test_a_success_in_the_servers_own_log_folder_counts(self):
        # Minecraft writes logs/latest.log however it was launched; the
        # manager's folder only has the attempts the manager itself started.
        # A start that succeeded outside the manager is still a start.
        now = time.time()
        write_log(self.logs, "fail.log", REGISTRY_FAIL_LOG, mtime=now - 3600)
        write_log(os.path.join(self.server, "logs"), "latest.log",
                  SUCCESS_LOG, mtime=now - 60)
        diag = self.run_pf()
        self.assertEqual("latest.log", diag["logs"]["last_success"])
        self.assertTrue(self.finding(diag, "log_registry_key")["settled"])
        self.assertNotEqual(diag["verdict"], "blocked")

    def test_the_report_says_what_was_already_fixed(self):
        now = time.time()
        write_log(self.logs, "fail.log", REGISTRY_FAIL_LOG, mtime=now - 3600)
        write_log(self.logs, "ok.log", SUCCESS_LOG, mtime=now - 60)
        text = pf.render_report(self.run_pf())
        self.assertIn("Already fixed", text)
        self.assertNotIn("will not start", text)
        # and must not still be prescribing the fix for it
        self.assertNotIn("## Fix plan", text)


# ── Ground truth and drift ──────────────────────────────────────────────────

class TestGroundTruth(Base):
    def test_reads_minecraft_and_pack_format_from_the_server_jar(self):
        gt = pf.ground_truth(self.server)
        self.assertEqual(gt["mc_version"], "26.1.2")
        self.assertEqual(gt["data_format"], (101, 1))
        self.assertEqual(gt["loader_installed"], "0.19.5")

    def test_several_loader_jars_are_reported_and_the_newest_wins(self):
        make_server(self.server, loaders=("0.19.2", "0.19.5"))
        gt = pf.ground_truth(self.server)
        self.assertEqual(gt["loader_installed"], "0.19.5")
        diag = self.run_pf()
        self.assertIn("multiple_loaders", self.codes(diag))

    def test_profile_disagreeing_with_disk_is_a_warning(self):
        # The regression that caused the outage: a rebuild trusts profile.json,
        # so a stale value there quietly reinstalls an old loader.
        prof = {"id": "p", "name": "P",
                "runtime": {"mc_version": "26.1.2",
                            "fabric_loader_version": "0.19.2"}}
        with open(os.path.join(self.tmp, "profile.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(prof, fh)
        diag = self.run_pf()
        f = self.finding(diag, "drift_loader")
        self.assertIsNotNone(f, self.codes(diag))
        self.assertIn("0.19.2", f["title"])
        self.assertIn("0.19.5", f["title"])


class TestAfterAMinecraftUpgrade(Base):
    """The server as the 26.1.2 -> 26.3 upgrade of 2026-12-23 left it.

    The new launcher keeps its own Minecraft and never touches server.jar, so
    the old one stayed behind. The preflight read the version from it, and
    said a running server would not start.
    """

    def setUp(self):
        super().setUp()                               # server.jar is 26.1.2
        make_downloaded_launcher(self.server, "26.3", "0.20.1")
        make_loader_jar(self.server, "0.19.2", "0.5.4")
        make_loader_jar(self.server, "0.20.1", "0.5.5")

    def download_game(self):
        make_version_jar(os.path.join(self.server, ".fabric", "server",
                                      "26.3-server.jar"), "26.3", (121, 0))

    def test_the_launch_jar_outranks_a_leftover_server_jar(self):
        self.download_game()
        gt = pf.ground_truth(self.server)
        self.assertEqual(("26.3", (121, 0)), (gt["mc_version"], gt["data_format"]))
        self.assertEqual("0.20.1", gt["loader_launch"])

    def test_the_versions_folder_answers_too(self):
        for mc, fmt in (("26.1.2", (101, 1)), ("26.3", (121, 0))):
            make_version_jar(os.path.join(self.server, "versions", mc,
                                          f"server-{mc}.jar"), mc, fmt)
        self.assertEqual((121, 0), pf.ground_truth(self.server)["data_format"])

    def test_before_the_first_start_the_old_pack_format_is_not_borrowed(self):
        gt = pf.ground_truth(self.server)
        self.assertEqual("26.3", gt["mc_version"])
        self.assertIsNone(gt["data_format"])

    def test_an_old_log_does_not_condemn_mods_updated_for_the_new_version(self):
        self.download_game()
        make_jar(os.path.join(self.mods, "a.jar"), "a",
                 depends={"minecraft": ">=26.3"})
        write_log(self.logs, "a.log", SUCCESS_LOG)    # ran 26.1.2
        diag = self.run_pf()
        self.assertEqual("26.1.2", diag["installed"]["mc_observed"])
        self.assertNotIn("mc_mismatch", self.codes(diag))

    def test_a_mod_left_on_the_old_version_still_blocks(self):
        self.download_game()
        make_jar(os.path.join(self.mods, "a.jar"), "a",
                 depends={"minecraft": "26.1.2"})
        self.assertIn("mc_mismatch", self.codes(self.run_pf()))

    def test_what_the_loader_bundles_is_not_missing(self):
        make_jar(os.path.join(self.mods, "lithium.jar"), "lithium",
                 depends={"mixinextras": ">=0.5.5"})
        codes = self.codes(self.run_pf())
        self.assertNotIn("dependency_missing", codes)
        self.assertNotIn("dependency_version", codes)

    def test_a_loader_bundling_too_old_a_version_still_blocks(self):
        make_downloaded_launcher(self.server, "26.3", "0.19.2")
        make_jar(os.path.join(self.mods, "lithium.jar"), "lithium",
                 depends={"mixinextras": ">=0.5.5"})
        f = self.finding(self.run_pf(), "dependency_version")
        self.assertIsNotNone(f)
        self.assertIn("found 0.5.4", " ".join(f["mods"]))

    def test_the_newest_bundled_copy_is_the_one_that_counts(self):
        make_jar(os.path.join(self.mods, "a.jar"), "a",
                 nested=[{"id": "mixinextras", "version": "0.4.0"}])
        make_jar(os.path.join(self.mods, "lithium.jar"), "lithium",
                 depends={"mixinextras": ">=0.5.5"})
        self.assertNotIn("dependency_version", self.codes(self.run_pf()))

    def test_an_unreadable_loader_jar_does_not_make_mixinextras_missing(self):
        with open(os.path.join(self.server, "libraries", "net", "fabricmc",
                               "fabric-loader", "0.20.1",
                               "fabric-loader-0.20.1.jar"), "wb"):
            pass
        make_jar(os.path.join(self.mods, "lithium.jar"), "lithium",
                 depends={"mixinextras": ">=0.5.5"})
        self.assertNotIn("dependency_missing", self.codes(self.run_pf()))


# ── mods/ hygiene ───────────────────────────────────────────────────────────

class TestModsDirContents(Base):
    def test_an_unpacked_mod_folder_is_flagged_as_never_loaded(self):
        d = os.path.join(self.mods, "Ancient Artifacts 2 V2.5.5e for 1.21.6-26.1.2")
        os.makedirs(d)
        with open(os.path.join(d, "fabric.mod.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({"id": "ancient_artifacts_mod", "version": "2.5.5e"}, fh)
        diag = self.run_pf()
        self.assertIn("unpacked_mod_dir", self.codes(diag))

    def test_a_folder_shadowed_by_a_jar_of_the_same_mod_is_a_warning(self):
        d = os.path.join(self.mods, "AA 2.5.5e for 26.1.2")
        os.makedirs(d)
        with open(os.path.join(d, "fabric.mod.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({"id": "ancient_artifacts_mod", "version": "2.5.5e"}, fh)
        make_jar(os.path.join(self.mods, "AA 2.5.5n for 26.2.jar"),
                 "ancient_artifacts_mod", "2.5.5n")
        diag = self.run_pf()
        f = self.finding(diag, "unpacked_mod_dir")
        self.assertEqual(f["severity"], pf.WARNING)
        self.assertIn("IS loaded", f["mods"][0])

    def test_a_corrupt_jar_blocks(self):
        with open(os.path.join(self.mods, "bad.jar"), "wb") as fh:
            fh.write(b"not a zip")
        diag = self.run_pf()
        self.assertIn("jar_unreadable", self.codes(diag))

    def test_undeclared_minecraft_with_a_foreign_filename_version(self):
        make_jar(os.path.join(self.mods, "AA for 1.21.6-26.2.jar"),
                 "aa", "2.5.5n", depends={"fabric-resource-loader-v0": "*"})
        diag = self.run_pf()
        self.assertIn("filename_version_mismatch", self.codes(diag))

    def test_a_filename_naming_the_servers_version_family_is_not_flagged(self):
        # "Terralith_26.1_v2.6.2" on a 26.1.2 server names the family.
        make_jar(os.path.join(self.mods, "Terralith_26.1_v2.6.2_Fabric.jar"),
                 "terralith", "2.6.2")
        diag = self.run_pf()
        self.assertNotIn("filename_version_mismatch", self.codes(diag))


class TestVerdictAndReport(Base):
    def test_a_clean_server_is_clean(self):
        make_jar(os.path.join(self.mods, "a.jar"), "a",
                 depends={"fabricloader": ">=0.18.0", "minecraft": "~26.1"})
        diag = self.run_pf()
        self.assertTrue(diag["success"])
        self.assertIn(diag["verdict"], ("clean", "likely_starts"))
        self.assertEqual(diag["counts"]["blocker"], 0)

    def test_fix_plan_is_ordered_by_stage_and_deduplicated(self):
        shutil.rmtree(os.path.join(self.server, "libraries"))
        make_server(self.server, loaders=("0.19.2",))
        make_jar(os.path.join(self.mods, "flk.jar"), "fabric-language-kotlin",
                 "1.14.4", depends={"fabricloader": ">=0.19.5"})
        write_log(self.logs, "a.log", LOADER_FAIL_LOG)
        diag = self.run_pf()
        actions = [s["action"] for s in diag["fix_plan"]]
        self.assertEqual(len(actions), len(set(a.lower() for a in actions)))
        self.assertEqual(diag["stages_blocked"], [2])

    def test_report_renders_without_the_findings_it_describes_being_lost(self):
        shutil.rmtree(os.path.join(self.server, "libraries"))
        make_server(self.server, loaders=("0.19.2",))
        make_jar(os.path.join(self.mods, "flk.jar"), "fabric-language-kotlin",
                 "1.14.4", depends={"fabricloader": ">=0.19.5"})
        text = pf.render_report(self.run_pf())
        self.assertIn("will not start", text)
        self.assertIn("0.19.5", text)
        self.assertIn("Fix plan", text)

    def test_a_missing_server_directory_fails_cleanly(self):
        diag = pf.run_preflight(server_dir=os.path.join(self.tmp, "nope"),
                                mods_dir=os.path.join(self.tmp, "nope", "mods"))
        self.assertFalse(diag["success"])
        self.assertIn("reason", diag)


if __name__ == "__main__":
    unittest.main(verbosity=2)
