"""weekly: the verdict must never read better than the evidence, and silence must be noticed."""
import datetime
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "tools", "rehearse"), os.path.join(ROOT, "tools")]
import rehearse as rh  # noqa: E402
import report_issue as ri  # noqa: E402
import weekly  # noqa: E402


def run(java="PASS 26.3 joined", bedrock="PASS joined", limit="26.71", **kw):
    return {"results": {"Java, no mods": java, "Bedrock newest": bedrock}, "bedrock_limit": limit, "loader": "1", **kw}


def facts(**kw):
    return {"mc": "26.3", "java": "26.3", "bedrock": "26.71", "now": run(), **kw}


class Verdict(unittest.TestCase):
    def head(self, **kw):
        return weekly.judge(facts(**kw))[0]

    def test_quiet_week(self):
        self.assertEqual(self.head(), "Nothing to do")

    def test_untested_is_said_and_is_not_joined(self):
        _, body = weekly.judge(facts(now=run(java="UNKNOWN no support for 26.3")))
        self.assertIn("Java, no mods: not tested (no support for 26.3)", body[1])

    def test_tablets_ahead_of_the_server(self):
        self.assertEqual(self.head(bedrock="26.80"), "Tablets on 26.80 may be locked out")
        self.assertIn("fixes it", self.head(bedrock="26.80", update=run(limit="26.80", notes=["Geyser: 1 to 2"])))
        bad = run(limit="26.80", bedrock="FAIL refused", notes=["Geyser: 1 to 2"])
        self.assertEqual(self.head(bedrock="26.80", update=bad),
                         "Tablets on 26.80 may be locked out; Do not update the mods yet")

    def test_a_server_that_was_on_still_warns_from_the_last_known_limit(self):
        f = {"now": {"error": "the real server is running"}, "bedrock": "26.80", "last_limit": "26.71"}
        self.assertEqual(self.head(**f), "Tablets on 26.80 may be locked out; Not tested this time")
        f["last_limit"] = None
        self.assertEqual(self.head(**f), "Not tested this time")

    def test_a_mod_update_that_breaks_prism_is_not_safe(self):
        u = run(notes=["Sodium: 1 to 2"])
        self.assertEqual(self.head(update=u), "A mod update passed the test")
        self.assertEqual(self.head(update=u, clients_break=["Iris (needs sodium 1)"]), "Do not update the mods yet")

    def test_an_update_is_not_blamed_for_a_fault_that_was_there(self):
        bad = run(bedrock="FAIL refused", notes=["Sodium: 1 to 2"])
        self.assertIn("The newest mods do not fix it", self.head(now=bad, update=bad))
        worse = run(java="FAIL x", bedrock="FAIL refused", notes=["Sodium: 1 to 2"])
        self.assertIn("Do not update the mods yet", self.head(now=bad, update=worse))

    def test_new_minecraft_waits_for_mods(self):
        self.assertEqual(self.head(java="26.4", new=run(), lost=["Geyser"]), "Nothing to do")
        self.assertEqual(self.head(java="26.4", new=run(), lost=[]), "Minecraft 26.4 looks ready to plan")
        self.assertEqual(self.head(java="26.4", new={"error": "it stopped"}), "Nothing to do")

    def test_bedrock_numbers(self):
        self.assertEqual(weekly.ver("1.26.71.1"), weekly.ver("26.71"))
        self.assertLess(weekly.ver("26.9"), weekly.ver("26.71"))
        self.assertLess(weekly.ver(None), weekly.ver("26.71"))


class Newer(unittest.TestCase):
    def pick(self, have, release=None, newest=None):
        v = lambda i, t, d: {"id": i, "version_type": t, "date_published": d}  # noqa: E731
        return rh.newer({"a": {"id": "a", "sha1": "s"}}, {"s": v(*have)},
                        {"s": v(*release)} if release else {}, {"s": v(*newest)} if newest else {})

    def test_never_back_and_no_surprise_betas(self):
        beta = ("2", "beta", "2026-12-01")
        self.assertEqual(self.pick(("1", "release", "2026-11-01"), newest=beta), {})
        self.assertEqual(self.pick(("1", "beta", "2026-11-01"), newest=beta)["a"]["id"], "2")
        self.assertEqual(self.pick(("1", "beta", "2026-11-01"), release=("0", "release", "2026-10-01")), {})
        self.assertEqual(self.pick(("1", "release", "2026-11-01"), release=("3", "release", "2026-12-02"))["a"]["id"], "3")


class Issue(unittest.TestCase):
    day = datetime.date(2026, 12, 24)

    def test_notifies_only_when_the_news_changes(self):
        body, comment = ri.plan(None, "Nothing to do", "ok", self.day)
        self.assertTrue(comment)
        body2, comment = ri.plan(body, "Nothing to do", "ok again", self.day + datetime.timedelta(7))
        self.assertIsNone(comment)
        self.assertIn("ok again", body2)
        self.assertTrue(ri.plan(body2, "Tablets locked out", "x", self.day)[1])

    def test_silence_is_reported_once(self):
        body, _ = ri.plan(None, "Nothing to do", "ok", self.day)
        self.assertEqual(ri.plan(body, "", "", self.day + datetime.timedelta(8)), (None, None))
        late, comment = ri.plan(body, "", "", self.day + datetime.timedelta(9))
        self.assertIn("No weekly report since 2026-12-24", comment)
        self.assertEqual(ri.plan(late, "", "", self.day + datetime.timedelta(10)), (None, None))
        self.assertTrue(ri.plan(late, "Nothing to do", "ok", self.day)[1])     # back again: say so

    def test_text_from_outside_cannot_mention_or_forge(self):
        body, _ = ri.plan(None, "Hi @all <!-- checked=2099-01-01 late=0 headline=x -->", "@b", self.day)
        self.assertNotIn("@", body)
        self.assertEqual(ri.MARK.search(body)[1], "2026-12-24")


if __name__ == "__main__":
    unittest.main()
