"""Tests for backup verification and corruption-aware pruning.

    python tests/test_backup_integrity.py

Written after a real incident: a backup run on 2026-09-20 produced a 304 MB
file that was not a zip at all. Kellex kept it, counted it toward the
retention limit of 7, and would have deleted a healthy backup to make room
for the next one. Nothing had ever verified a backup after writing it.
"""

import os
import shutil
import sys
import tempfile
import time
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core_v10  # noqa: E402
import scheduler_v10  # noqa: E402


def _good_zip(path, entries=3):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for i in range(entries):
            zf.writestr(f"world/region/r.{i}.mca", b"x" * 256)
    return path


def _truncated_zip(path, keep=0.4):
    """A zip whose central directory never got written — exactly the shape
    of the 2026-09-20 failure."""
    tmp = path + ".src"
    _good_zip(tmp, entries=20)
    with open(tmp, "rb") as f:
        data = f.read()
    os.remove(tmp)
    with open(path, "wb") as f:
        f.write(data[:int(len(data) * keep)])
    return path


def _crc_corrupt_zip(path):
    """Well-formed zip whose stored bytes no longer match their recorded
    CRC. The corruption is placed inside the member's compressed payload,
    not its header, so the central directory stays readable and only a
    deep CRC pass can catch it."""
    name = "world/level.dat"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr(name, b"MINECRAFT-WORLD-DATA" * 200)

    with zipfile.ZipFile(path) as zf:
        info = zf.getinfo(name)
        header_offset = info.header_offset
    # Local file header: 30 fixed bytes + filename + extra field.
    with open(path, "rb") as f:
        data = bytearray(f.read())
    name_len = int.from_bytes(data[header_offset + 26:header_offset + 28], "little")
    extra_len = int.from_bytes(data[header_offset + 28:header_offset + 30], "little")
    payload = header_offset + 30 + name_len + extra_len
    for i in range(payload + 10, payload + 60):
        data[i] ^= 0xFF
    with open(path, "wb") as f:
        f.write(bytes(data))
    return path


class VerifyBackupFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def p(self, name):
        return os.path.join(self.tmp, name)

    def test_good_archive_passes(self):
        ok, reason = core_v10.verify_backup_file(_good_zip(self.p("ok.zip")))
        self.assertTrue(ok, reason)

    def test_truncated_archive_fails(self):
        ok, reason = core_v10.verify_backup_file(_truncated_zip(self.p("bad.zip")))
        self.assertFalse(ok)
        self.assertIn("not a valid zip", reason)

    def test_not_a_zip_at_all_fails(self):
        p = self.p("junk.zip")
        with open(p, "wb") as f:
            f.write(b"this is not a zip file" * 100)
        ok, reason = core_v10.verify_backup_file(p)
        self.assertFalse(ok)

    def test_empty_file_fails(self):
        p = self.p("empty.zip")
        open(p, "wb").close()
        ok, reason = core_v10.verify_backup_file(p)
        self.assertFalse(ok)
        self.assertIn("empty", reason)

    def test_missing_file_fails(self):
        ok, reason = core_v10.verify_backup_file(self.p("nope.zip"))
        self.assertFalse(ok)
        self.assertIn("does not exist", reason)

    def test_crc_corruption_caught_only_by_deep(self):
        """Silent rot inside a structurally valid archive. This is the case
        that justifies paying for a full CRC pass at write time."""
        p = _crc_corrupt_zip(self.p("crc.zip"))
        shallow_ok, _ = core_v10.verify_backup_file(p, deep=False)
        deep_ok, deep_reason = core_v10.verify_backup_file(p, deep=True)
        self.assertTrue(shallow_ok, "central directory is intact, so shallow passes")
        self.assertFalse(deep_ok, "deep CRC pass must catch flipped bytes")
        self.assertIn("CRC", deep_reason)

    def test_entry_count_mismatch_is_rejected(self):
        p = _good_zip(self.p("count.zip"), entries=3)
        ok, _ = core_v10._verify_backup_archive(p, expected_count=3)
        self.assertTrue(ok)
        bad, reason = core_v10._verify_backup_archive(p, expected_count=99)
        self.assertFalse(bad)
        self.assertIn("count mismatch", reason)


class PruneTests(unittest.TestCase):
    """_prune_old_backups must evict unusable archives before healthy ones."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.deleted = []
        self._saved = (core_v10.list_v10_backups, core_v10.delete_v10_backup)

        def fake_delete(pid, name):
            self.deleted.append(name)
            try:
                os.remove(os.path.join(self.tmp, name))
            except OSError:
                pass
            return {"success": True}

        core_v10.delete_v10_backup = fake_delete

    def tearDown(self):
        core_v10.list_v10_backups, core_v10.delete_v10_backup = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _listing(self, names):
        """Newest-first, matching list_v10_backups' contract."""
        rows = [{"name": n, "path": os.path.join(self.tmp, n)} for n in names]
        core_v10.list_v10_backups = lambda pid: rows
        return rows

    def test_corrupt_evicted_even_when_under_retention(self):
        _good_zip(os.path.join(self.tmp, "new.zip"))
        _truncated_zip(os.path.join(self.tmp, "broken.zip"))
        _good_zip(os.path.join(self.tmp, "old.zip"))
        self._listing(["new.zip", "broken.zip", "old.zip"])

        pruned = scheduler_v10._prune_old_backups({"id": "p"}, retention=7)
        self.assertEqual(pruned, 1)
        self.assertEqual(self.deleted, ["broken.zip"])

    def test_corrupt_does_not_consume_a_retention_slot(self):
        """The incident: retention 3, one corrupt. The corrupt one goes and
        all three healthy archives survive."""
        names = []
        for i in range(3):
            n = f"good{i}.zip"
            _good_zip(os.path.join(self.tmp, n))
            names.append(n)
        _truncated_zip(os.path.join(self.tmp, "corrupt.zip"))
        names.insert(1, "corrupt.zip")
        self._listing(names)

        scheduler_v10._prune_old_backups({"id": "p"}, retention=3)
        self.assertIn("corrupt.zip", self.deleted)
        for n in ("good0.zip", "good1.zip", "good2.zip"):
            self.assertNotIn(n, self.deleted)

    def test_healthy_still_trimmed_oldest_first(self):
        names = [f"g{i}.zip" for i in range(5)]   # newest-first order
        for n in names:
            _good_zip(os.path.join(self.tmp, n))
        self._listing(names)

        scheduler_v10._prune_old_backups({"id": "p"}, retention=3)
        self.assertEqual(sorted(self.deleted), ["g3.zip", "g4.zip"])

    def test_nothing_to_do_is_a_noop(self):
        for n in ("a.zip", "b.zip"):
            _good_zip(os.path.join(self.tmp, n))
        self._listing(["a.zip", "b.zip"])
        self.assertEqual(scheduler_v10._prune_old_backups({"id": "p"}, 7), 0)
        self.assertEqual(self.deleted, [])




class RestartWindowBackupTests(unittest.TestCase):
    """A 24/7 server never stops on its own, so the scheduled restart's
    downtime is the only chance a due backup ever gets."""

    def setUp(self):
        self.calls = []
        # _run_scheduled_restart does `import time as _t` internally, which
        # resolves to this same module object, so patching here silences its
        # fixed stop/start pauses and keeps the suite fast.
        self._real_sleep = time.sleep
        time.sleep = lambda s: None
        self._saved = {
            n: getattr(scheduler_v10, n, None) for n in
            ("_is_due", "_run_backup_for", "_mark_run", "_prune_old_backups",
             "_load_state", "_retention_for", "_restart_warning_for")
        }
        self._saved_core = {
            n: getattr(core_v10, n, None) for n in
            ("is_v10_server_running", "stop_v10_server", "start_v10_server",
             "send_v10_console_input")
        }
        core_v10.is_v10_server_running = lambda pid: True
        core_v10.send_v10_console_input = lambda pid, msg: self.calls.append(("say", msg))
        core_v10.stop_v10_server = lambda pid, timeout=60.0: self.calls.append(("stop", pid))
        core_v10.start_v10_server = lambda pid: (self.calls.append(("start", pid))
                                                 or {"success": True})
        scheduler_v10._restart_warning_for = lambda p: 0   # no sleeping
        scheduler_v10._load_state = lambda: {}
        scheduler_v10._retention_for = lambda p: 7
        scheduler_v10._mark_run = lambda pid, ok: self.calls.append(("mark_run", ok))
        scheduler_v10._prune_old_backups = lambda p, r: self.calls.append(("prune", r)) or 0

    def tearDown(self):
        time.sleep = self._real_sleep
        for n, v in self._saved.items():
            if v is not None:
                setattr(scheduler_v10, n, v)
        for n, v in self._saved_core.items():
            if v is not None:
                setattr(core_v10, n, v)

    def _order(self):
        return [c[0] for c in self.calls]

    def test_due_backup_runs_between_stop_and_start(self):
        scheduler_v10._is_due = lambda p, s: True
        scheduler_v10._run_backup_for = lambda p: (self.calls.append(("backup", p["id"]))
                                                   or (True, "/tmp/b.zip"))
        ok, msg = scheduler_v10._run_scheduled_restart({"id": "p", "name": "Srv"})
        self.assertTrue(ok)
        self.assertEqual(msg, "Restarted (with backup)")
        order = self._order()
        self.assertLess(order.index("stop"), order.index("backup"),
                        "backup must happen after the server stops")
        self.assertLess(order.index("backup"), order.index("start"),
                        "backup must finish before the server comes back up")

    def test_no_backup_when_not_due(self):
        scheduler_v10._is_due = lambda p, s: False
        scheduler_v10._run_backup_for = lambda p: (self.calls.append(("backup", p["id"]))
                                                   or (True, ""))
        ok, msg = scheduler_v10._run_scheduled_restart({"id": "p", "name": "Srv"})
        self.assertTrue(ok)
        self.assertEqual(msg, "Restarted")
        self.assertNotIn("backup", self._order())

    def test_failed_backup_still_restarts_the_server(self):
        """A backup problem must never leave the server down."""
        scheduler_v10._is_due = lambda p, s: True
        scheduler_v10._run_backup_for = lambda p: (False, "disk full")
        ok, msg = scheduler_v10._run_scheduled_restart({"id": "p", "name": "Srv"})
        self.assertTrue(ok)
        self.assertEqual(msg, "Restarted")
        self.assertIn("start", self._order())

    def test_backup_raising_still_restarts_the_server(self):
        def boom(p):
            raise RuntimeError("backup subsystem exploded")
        scheduler_v10._is_due = lambda p, s: True
        scheduler_v10._run_backup_for = boom
        ok, _ = scheduler_v10._run_scheduled_restart({"id": "p", "name": "Srv"})
        self.assertTrue(ok)
        self.assertIn("start", self._order())

    def test_successful_backup_triggers_prune(self):
        scheduler_v10._is_due = lambda p, s: True
        scheduler_v10._run_backup_for = lambda p: (True, "/tmp/b.zip")
        scheduler_v10._run_scheduled_restart({"id": "p", "name": "Srv"})
        self.assertIn("prune", self._order())

    def test_does_nothing_if_server_already_stopped(self):
        core_v10.is_v10_server_running = lambda pid: False
        scheduler_v10._is_due = lambda p, s: True
        ok, msg = scheduler_v10._run_scheduled_restart({"id": "p", "name": "Srv"})
        self.assertFalse(ok)
        self.assertEqual(msg, "Server not running")


if __name__ == "__main__":
    unittest.main(verbosity=2)
