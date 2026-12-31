"""Tests for the crash-loop backoff on auto-restart.

    python tests/test_autorestart_backoff.py

Nothing here launches a server. The restart policy is a pure-ish decision
function, and these call it directly with the state an exit would produce.

The case they exist for is the 2026-12-07 outage: a server that died at
Fabric Loader resolution roughly a second after launch was relaunched every
11 seconds overnight. 2,990 attempts, 35 MB of byte-identical logs, and the
one log that explained the real fault was 270 relaunches back. Auto-restart
is for a server that was up and fell over; applied to a server that cannot
start, it destroys the evidence needed to fix it.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core_v10  # noqa: E402


ON  = {"auto_restart": True, "restart_delay": 10}
OFF = {"auto_restart": False, "restart_delay": 10}


class Base(unittest.TestCase):
    def setUp(self):
        self.pid = "test-profile"
        core_v10.clear_v10_autorestart_backoff(self.pid)
        core_v10._v10_ready.pop(self.pid, None)

    tearDown = setUp

    def exit_fast(self, uptime=1.0):
        """One start that died before the server came up."""
        return core_v10._v10_restart_decision(self.pid, ON, uptime, False)


class TestStandDown(Base):
    def test_a_fast_failure_is_retried_at_first(self):
        ok, why = self.exit_fast()
        self.assertTrue(ok)
        self.assertIn("1 of 3", why)

    def test_three_fast_failures_in_a_row_stand_auto_restart_down(self):
        self.assertTrue(self.exit_fast()[0])
        self.assertTrue(self.exit_fast()[0])
        ok, why = self.exit_fast()
        self.assertFalse(ok)
        self.assertIn("cannot start", why)
        self.assertIn("preflight", why)

    def test_it_stays_stood_down_on_further_exits(self):
        for _ in range(3):
            self.exit_fast()
        for _ in range(5):
            self.assertFalse(self.exit_fast()[0])
        # and the loop that actually happened would have ended at 3
        self.assertEqual(8, core_v10._v10_fast_fails[self.pid])

    def test_the_eleven_second_loop_does_not_reach_a_fourth_attempt(self):
        # The real loop: exit about a second after launch, every time.
        attempts = 1
        while core_v10._v10_restart_decision(self.pid, ON, 1.2, False)[0]:
            attempts += 1
            if attempts > 50:
                break
        self.assertEqual(3, attempts, "auto-restart kept relaunching")


class TestWhatStillGetsRestarted(Base):
    def test_a_server_that_came_up_is_always_restarted(self):
        ok, why = core_v10._v10_restart_decision(self.pid, ON, 5.0, True)
        self.assertTrue(ok)
        self.assertIn("had come up", why)

    def test_a_long_run_counts_as_having_started_even_without_the_ready_line(self):
        ok, _ = core_v10._v10_restart_decision(
            self.pid, ON, core_v10._V10_FAST_FAIL_SECONDS + 1, False)
        self.assertTrue(ok)

    def test_a_crash_after_running_does_not_inherit_an_old_streak(self):
        self.exit_fast()
        self.exit_fast()
        core_v10._v10_restart_decision(self.pid, ON, 900.0, True)   # ran fine
        self.assertEqual(0, core_v10._v10_fast_fails[self.pid])
        # so the next bad patch gets the full budget again
        self.assertTrue(self.exit_fast()[0])
        self.assertTrue(self.exit_fast()[0])
        self.assertFalse(self.exit_fast()[0])

    def test_auto_restart_off_is_still_off(self):
        ok, why = core_v10._v10_restart_decision(self.pid, OFF, 1.0, False)
        self.assertFalse(ok)
        self.assertIn("off", why)
        # and a disabled profile accrues no streak to surprise it later
        self.assertEqual(0, core_v10._v10_fast_fails.get(self.pid, 0))

    def test_an_unknown_uptime_is_treated_as_a_fast_failure(self):
        # No launch time recorded: assume the worst, because the failure
        # mode being guarded against is the one that costs thousands of logs.
        ok, _ = core_v10._v10_restart_decision(self.pid, ON, None, False)
        self.assertTrue(ok)
        self.assertEqual(1, core_v10._v10_fast_fails[self.pid])


class TestReadyLine(Base):
    def test_the_done_line_clears_the_budget(self):
        self.exit_fast()
        self.exit_fast()
        core_v10._v10_note_ready_line(
            self.pid, '[07:00:17] [Server thread/INFO]: Done (8.020s)! '
                      'For help, type "help"')
        self.assertTrue(core_v10._v10_ready[self.pid])
        self.assertEqual(0, core_v10._v10_fast_fails[self.pid])

    def test_geysers_done_line_is_not_the_server_coming_up(self):
        core_v10._v10_note_ready_line(
            self.pid, "[07:00:09] [Server thread/INFO]: Done (2.037s)! "
                      "Run /geyser help for help!")
        self.assertFalse(core_v10._v10_ready.get(self.pid, False))

    def test_ordinary_output_does_not_clear_the_budget(self):
        self.exit_fast()
        core_v10._v10_note_ready_line(self.pid, "Preparing level \"world\"")
        self.assertEqual(1, core_v10._v10_fast_fails[self.pid])


class TestReportedState(Base):
    def test_state_is_readable_before_anything_has_happened(self):
        st = core_v10.get_v10_autorestart_state(self.pid)
        self.assertEqual(0, st["fast_fails"])
        self.assertFalse(st["stood_down"])
        self.assertIsNone(st["reason"])

    def test_a_manual_start_hands_the_budget_back(self):
        for _ in range(3):
            self.exit_fast()
        core_v10._v10_backoff_reason[self.pid] = "stood down"
        self.assertTrue(core_v10.get_v10_autorestart_state(self.pid)["stood_down"])
        core_v10.clear_v10_autorestart_backoff(self.pid)
        st = core_v10.get_v10_autorestart_state(self.pid)
        self.assertFalse(st["stood_down"])
        self.assertEqual(0, st["fast_fails"])
        self.assertTrue(self.exit_fast()[0])


class TestStatusPayload(Base):
    def test_status_carries_the_backoff_state_without_losing_its_own_keys(self):
        st = core_v10.get_v10_server_status(self.pid)
        # the three keys every existing caller reads
        self.assertEqual("stopped", st["state"])
        self.assertIsNone(st["pid"])
        self.assertIsNone(st["return_code"])
        # and the new, additive one
        self.assertIn("auto_restart", st)
        self.assertFalse(st["auto_restart"]["stood_down"])

    def test_status_reports_a_stand_down_so_the_ui_can_explain_it(self):
        for _ in range(3):
            self.exit_fast()
        core_v10._v10_backoff_reason[self.pid] = "three fast failures"
        st = core_v10.get_v10_server_status(self.pid)
        self.assertTrue(st["auto_restart"]["stood_down"])
        self.assertEqual(3, st["auto_restart"]["fast_fails"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
