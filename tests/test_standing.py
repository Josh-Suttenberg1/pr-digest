"""One label for where someone else's PR stands (watcher/standing.py), and its way into
the settle check, the Approve gate, the menu and the watcher's re-checks."""

from __future__ import annotations

import contextlib
import io
import unittest

import swiftbar_plugin as menu
from tests.test_settle_dryrun import ME, c, pr_3527, review, snap, thread, verdict
from triage import priority as P
from watcher import approval, followup, settle, standing

DEV = "dknight-avetta"


def asks(n):
    return [{"id": f"I{i + 1}", "where": "inline", "url": f"u/{i + 1}",
             "body": f"Suggestion: thing {i + 1}"} for i in range(n)]


def build(verdicts, beyond=(), **kw):
    a = asks(len(verdicts))
    return standing.build(a, {"asks": {x["id"]: v for x, v in zip(a, verdicts)},
                              "beyond": list(beyond)}, settle.ask_clear, **kw)


NEW = {"files": ["X.elm"], "what": "closes the panel", "why": "for @kylerscharpen", "for": ""}


class LabelTest(unittest.TestCase):
    def test_everything_done_is_quick(self):
        st = build([verdict(), verdict()])
        self.assertEqual((st["label"], st["approvable"]), ("quick", True))
        self.assertEqual(st["line"],
                         "All 2 comments answered: 2 fixed · no pushback · nothing else changed")
        self.assertEqual(standing.action(st, "approve"), "Quick approve")
        self.assertEqual(standing.action(st, "reapprove"), "Quick re-approve")

    def test_the_follow_up_rule(self):
        for state, label, approvable in (("open", "call", False), ("linked", "quick", True),
                                         ("not_needed", "call", True)):
            for optional in (False, True):   # a nit's follow-up counts too
                with self.subTest(state=state, optional=optional):
                    st = build([verdict("deferred", followup=state, optional=optional)])
                    self.assertEqual((st["label"], st["approvable"]), (label, approvable))
        # agreed as "done" because the comment allowed a follow-up, still with no ticket
        self.assertEqual(build([verdict(followup="open")])["label"], "call")
        # the change itself is made, so no follow-up is left
        self.assertEqual(build([verdict(followup="none")])["label"], "quick")

    def test_what_needs_you_is_named_and_not_approvable(self):
        for response, words in (("pushback", "pushed back"), ("question", "asked you something"),
                                ("partial", "partly done"), ("different", "done another way")):
            with self.subTest(response):
                st = build([verdict(), verdict(response, optional=False)])
                self.assertEqual(standing.action(st, "approve"), f"Your call: {words}")
                self.assertFalse(st["approvable"])
        self.assertEqual(standing.action(build([verdict(broken=True)]), "approve"),
                         "Your call: fix looks wrong")

    def test_unanswered_waits(self):
        st = build([verdict(), verdict(), verdict("none", optional=False)])
        self.assertEqual((st["label"], standing.action(st, "approve"), st["approvable"]),
                         ("waiting", "1 of 3 unanswered", False))
        self.assertIn("2 of 3 comments answered", st["line"])

    def test_a_follow_up_nobody_answered_isnt_counted_as_answered(self):
        st = build([verdict(), verdict("none", followup="open")])
        self.assertIn("1 of 2 comments answered", st["line"])
        self.assertEqual(standing.action(st, "approve"), "Your call: follow-up not linked")

    def test_a_follow_up_needs_you_only_while_you_owe_an_approval(self):
        a = asks(1)
        for v in (verdict("none", followup="open"), verdict(followup="not_needed")):
            r = {"asks": {"I1": v}, "beyond": []}
            self.assertEqual(len(settle.needs_you(a, r, False, owed=True)), 1)
            self.assertEqual(settle.needs_you(a, r, False, owed=False), [])

    def test_new_code_is_your_call_and_still_approvable(self):
        st = build([verdict()], beyond=[NEW, NEW])
        self.assertEqual((standing.action(st, "reapprove"), st["approvable"]),
                         ("Your call: 2 new changes", True))

    def test_a_held_reapproval_is_never_quick(self):
        for why in ("aric's change request is still unanswered", "no fixing commit to cite"):
            with self.subTest(why):
                self.assertEqual(build([verdict()], decision="hold", why=[why])["label"], "call")

    def test_quick_and_auto_reapproval_agree(self):
        s = pr_3527()
        a = settle.my_asks(s, ME)
        ok = verdict(asks=False)
        for v in [verdict(r, optional=o, followup=f) for r in followup.RESPONSES
                  for o in (True, False) for f in standing.FOLLOWUPS]:
            result = {"asks": dict(zip([x["id"] for x in a], [v, ok, ok])), "beyond": []}
            decision, why = settle.route_approval(s, ME, a, result, False, False)
            st = standing.build(a, result, settle.ask_clear, decision=decision, why=why)
            with self.subTest(v):
                self.assertEqual(st["label"] == "quick", decision == "approve")


class KindTest(unittest.TestCase):
    def line(self, body, v, later=(), where="inline", **kw):
        a = [{"id": "I1", "where": where, "url": "u", "body": body, "later": list(later), **kw}]
        v = {**v, "title": "t"}
        return standing.item_text(standing.build(
            a, {"asks": {"I1": v}, "beyond": []}, settle.ask_clear, author=DEV)["items"][0])

    def test_the_square_is_your_comments_kind(self):
        for body, square in (("Blocking: x", "🟥"), ("Suggestion: x", "🟨"), ("**Comment 2 · Nit:** x", "🟦"),
                             ("x", "⬜"), ("x?", "⬜")):
            with self.subTest(body):
                self.assertTrue(self.line(body, verdict()).startswith(f"{square} ✅ t · fixed"))
        self.assertTrue(self.line("x", verdict(optional=True)).startswith("🟦"))
        self.assertTrue(self.line("Suggestion: x", verdict(optional=True)).startswith("🟨"))
        self.assertTrue(self.line("later words", verdict(), kind="blocking").startswith("🟥"))

    def test_a_silent_fix_says_so(self):
        said = [{"author": DEV, "body": "Done"}]
        self.assertEqual(self.line("Nit: x", verdict()), "🟦 ✅ t · fixed, no reply")
        self.assertEqual(self.line("Nit: x", verdict(), said), "🟦 ✅ t · fixed, replied")
        # someone else's words aren't the author's reply; a top-level ask has no thread
        self.assertIn("no reply", self.line("Nit: x", verdict(), [{"author": "mthomas46", "body": "+1"}]))
        self.assertEqual(self.line("Nit: x", verdict(), where="top-level"), "🟦 ✅ t · fixed")
        self.assertEqual(self.line("Nit: x", verdict("pushback", note="not needed"), said),
                         "🟦 ✋ t · pushed back: not needed")

    def test_a_thread_keeps_the_kind_of_your_first_comment(self):
        t = thread("T1", [c(1, ME, "Suggestion: x"), c(2, DEV, "why?"), c(3, ME, "Because y")])
        self.assertEqual(settle.my_asks(snap(threads=[t]), ME)[0]["kind"], "suggestion")

    def test_an_item_saved_without_a_kind_still_reads(self):
        self.assertEqual(standing.item_text({"state": "fixed", "title": "t"}), "✅ t · fixed")


class VerifyTest(unittest.TestCase):
    def test_a_link_must_be_in_a_reply_and_not_the_prs_own_ticket(self):
        v = {"response": "deferred", "followup": "linked", "ticket": "CONN-9"}
        own = "[CONN-1] title"
        self.assertEqual(standing.verify(v, ["Filed CONN-9"], own), "linked")
        self.assertEqual(standing.verify(v, ["see https://x.atlassian.net/browse/CONN-9"], own), "linked")
        self.assertEqual(standing.verify(v, ["will file one"], own), "open")
        self.assertEqual(standing.verify({**v, "ticket": "CONN-1"}, ["CONN-1"], own), "open")
        self.assertEqual(standing.verify({**v, "ticket": ""}, ["CONN-9"], own), "open")
        self.assertEqual(standing.verify({"response": "deferred"}, [], own), "open")


class ResolvedAskTest(unittest.TestCase):
    def ids(self, by, base="aaa"):
        t = {**thread("T1", [c(1, ME, "x"), c(2, DEV, "done")], resolved=True), "resolved_by": by}
        return [a["id"] for a in settle.my_asks(snap(threads=[t]), ME, base)]

    def test_a_thread_the_author_resolved_still_counts(self):
        self.assertEqual(self.ids(DEV), ["I1"])
        self.assertEqual(self.ids(ME), [])
        self.assertEqual(self.ids(DEV, base="other"), [])


PR = {"id": "PR1", "url": "https://github.com/a/web/pull/1", "repo": "web", "number": 1,
      "title": "CONN-1: t", "author": DEV}


def check(st, **kw):
    return {"id": "s", "trigger": "settle", "status": "ready", "pr": PR, "actor": DEV,
            "head": "h2", "base": "h1", "created_at": "2026-12-22T18:00:00Z", "standing": st,
            "needs_you": st["label"] == "call", "report": "/tmp/r.md", **kw}


NEEDS = {"pr_id": "PR1", "head": "h2", "verb": "approve", "repo": "web", "change_request": None,
         "threads": [], "decided_at": ""}


class GateAndMenuTest(unittest.TestCase):
    def test_the_approve_gate_follows_the_check(self):
        self.assertTrue(approval.status(NEEDS, [check(build([verdict()]))])["ready"])
        st = approval.status(NEEDS, [check(build([verdict("deferred", followup="open")]))])
        self.assertEqual((st["ready"], st["why"]), (False, "follow-up not linked"))
        # an older head's check decides nothing
        self.assertIsNone(approval.status(NEEDS, [check(build([verdict()]), head="h1")]))

    def render(self, st):
        jobs = [check(st)]
        ok = approval.status(NEEDS, jobs)
        f = P.followup(jobs, {DEV: "DaVinci", "kylerscharpen": "Kyler"}, author=DEV, approval=ok)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            menu.followup_block({**f, "url": PR["url"], "title": PR["title"]},
                                {"kylerscharpen": "Kyler"})
        return f, out.getvalue()

    def test_the_row_and_its_lines(self):
        f, out = self.render(build([verdict()]))
        self.assertEqual(f["action"], "Quick approve")
        self.assertIn("--Read and approve", out)
        f, out = self.render(build([verdict(), verdict("deferred", followup="open")]))
        self.assertEqual(f["action"], "Your call: follow-up not linked")
        self.assertNotIn("--Read and approve", out)
        self.assertIn("--🟨 ↪️ thing 2 · follow-up not linked", out)
        title = next(x for x in out.splitlines() if x.startswith("--**2 of") or x.startswith("--**All"))
        self.assertIn(menu.TITLE_COLOR, title)
        _, out = self.render(build([verdict()], beyond=[NEW]))
        self.assertIn("--🆕 closes the panel", out)
        self.assertIn("for Kyler", out)


class RecheckTest(unittest.TestCase):
    def job(self, **kw):
        return {"id": "r1", "trigger": "reply", "status": "ready", "pr": PR,
                "created_at": "2026-12-22T18:00:00Z", **kw}

    def key(self, *jobs):
        return followup.needs_recheck({**PR, "head": "h2"}, list(jobs))

    def test_when_a_check_is_due(self):
        at = approval._stamp("2026-12-22T18:00:00Z")
        st = build([verdict()])
        self.assertTrue(self.key(self.job()))                                       # none yet
        self.assertEqual(self.key(self.job(), check(st, read_at=at + 5)), "")        # covered
        self.assertTrue(self.key(self.job(), check(st, read_at=at - 5)))            # newer reply
        self.assertEqual(self.key(self.job(), check(st, status="queued")), "")
        self.assertEqual(self.key(self.job(), check(st, status="failed", read_at=at + 5)), "")
        self.assertTrue(self.key(self.job(), {**check(st), "standing": None, "finished_at": at + 5}))
        self.assertEqual(self.key(self.job(status="cleared")), "")


if __name__ == "__main__":
    unittest.main()
