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
                self.assertEqual(standing.action(st, "approve"), f"Your call: thing 2 ({words})")
                self.assertFalse(st["approvable"])
        self.assertEqual(standing.action(build([verdict(broken=True)]), "approve"),
                         "Your call: thing 1 (fix looks wrong)")

    def test_your_call_names_the_comment_and_counts_the_rest(self):
        st = build([verdict("partial", optional=False), verdict("pushback", optional=False, note="Not needed"),
                    verdict()], beyond=[NEW])
        self.assertEqual(standing.action(st, "approve"),
                         "Your call: thing 2 (pushed back) + 1 more comment + 1 new change")
        # the note sits with the choice, not on the comment's own line too
        self.assertNotIn("Not needed", standing.item_text(st["items"][1]))
        self.assertEqual(standing.details(st["items"][1]),
                         ["Not needed", f"Your call: {standing.DECIDE['pushback']}"])
        self.assertEqual(standing.details(st["items"][2]), [])

    def test_every_state_that_is_your_call_has_a_choice(self):
        self.assertEqual(set(standing.DECIDE), {s for s, v in standing.STATES.items() if v[2]})
        self.assertEqual(set(standing.DECIDE), set(standing._CALL_ORDER))

    def test_unanswered_waits(self):
        st = build([verdict(), verdict(), verdict("none", optional=False)])
        self.assertEqual((st["label"], standing.action(st, "approve"), st["approvable"]),
                         ("waiting", "1 of 3 unanswered", False))
        self.assertIn("2 of 3 comments answered", st["line"])

    def test_a_follow_up_nobody_answered_isnt_counted_as_answered(self):
        st = build([verdict(), verdict("none", followup="open")])
        self.assertIn("1 of 2 comments answered", st["line"])
        self.assertEqual(standing.action(st, "approve"), "Your call: thing 2 (follow-up not linked)")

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

    def test_a_change_another_reviewer_asked_for_is_not_your_call(self):
        asked = {**NEW, "by": [{"login": "kyler", "url": "u"}]}
        st = build([verdict()], beyond=[asked])
        self.assertEqual(standing.action(st, "approve"), "Quick approve")
        self.assertIn("1 change other reviewers asked for", st["line"])
        self.assertEqual(st["new"][0]["why"], "Asked for by @kyler")
        st = build([verdict()], beyond=[asked, NEW])
        self.assertEqual(standing.action(st, "approve"), "Your call: 1 new change")
        for beyond, n in (([asked], 0), ([asked, NEW], 1)):
            self.assertEqual(len(settle.needs_you(asks(1), {"asks": {"I1": verdict()}, "beyond": beyond}, True)), n)

    def test_credit_needs_every_commit_cited_in_a_reviewers_thread(self):
        replies = [{"to": "kyler", "text": "Done in 3ca01d1.", "url": "u"}]
        self.assertEqual(standing.askers({"what": "x (3ca01d1104)"}, replies), [{"login": "kyler", "url": "u"}])
        self.assertEqual(standing.askers({"what": "x", "commits": ["3ca01d1", "abc1234"]}, replies), [])
        self.assertEqual(standing.askers({"what": "x", "why": "@kyler asked, 3ca01d1"}, replies), [])

    def test_only_the_authors_replies_to_other_people_credit_a_change(self):
        for opener, bot, replier, credited in (("kyler", False, DEV, True), (ME, False, DEV, False),
                                               ("copilot", True, DEV, False), ("kyler", False, "kyler", False)):
            with self.subTest(opener=opener, replier=replier):
                pr = {"author": DEV, "threads": [{"comments": [
                    {"author": opener, "is_bot": bot, "body": "Do x", "url": "u"},
                    {"author": replier, "is_bot": False, "body": "Done in 3ca01d1", "url": "v"}]}]}
                result = {"beyond": [{"what": "x (3ca01d1)"}]}
                settle.credit_changes(result, pr, ME)
                self.assertEqual(bool(result["beyond"][0]["by"]), credited)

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
        self.assertEqual((st["ready"], st["why"]), (False, "thing 1 (follow-up not linked)"))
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
        self.assertIn("--Open PR |", out)
        f, out = self.render(build([verdict(), verdict("deferred", followup="open")]))
        self.assertEqual(f["action"], "Your call: thing 2 (follow-up not linked)")
        self.assertIn(f"↳ Your call: {standing.DECIDE['unlinked']}", out)
        self.assertIn("--🟨 ↪️ thing 2 · follow-up not linked", out)
        title = next(x for x in out.splitlines() if x.startswith("--**2 of") or x.startswith("--**All"))
        self.assertIn(menu.TITLE_COLOR, title)
        _, out = self.render(build([verdict()], beyond=[NEW]))
        self.assertIn("--🆕 closes the panel", out)
        self.assertIn("for Kyler", out)


def judged(response="different", **kw):
    return {**verdict(response, optional=False), "analysis": "The retry is back.", "recommend": "accept", **kw}


class AnalysisTest(unittest.TestCase):
    def test_an_answer_done_another_way_is_approvable_only_once_judged(self):
        for v, approvable in ((judged(), True), (judged("partial"), True), (judged(analysis=""), False),
                              (judged("pushback"), False), (judged(broken=True), False)):
            with self.subTest(v):
                st = build([verdict(), v])
                self.assertEqual((st["label"], st["approvable"], st["read_first"]),
                                 ("call", approvable, approvable))
        a = [{**asks(1)[0], "body": "Blocking: x"}]
        self.assertFalse(standing.build(a, {"asks": {"I1": judged()}, "beyond": []}, settle.ask_clear)["approvable"])
        # one unanswered comment still holds it
        self.assertFalse(build([judged(), verdict("none", optional=False)])["read_first"])
        self.assertFalse(build([verdict()])["read_first"])

    def test_a_judged_answer_never_reapproves_by_itself(self):
        s = pr_3527()
        a = settle.my_asks(s, ME)
        result = {"asks": dict(zip([x["id"] for x in a], [judged(), verdict(asks=False), verdict(asks=False)])),
                  "beyond": []}
        self.assertEqual(settle.route_approval(s, ME, a, result, False, False)[0], "hold")

    def test_the_menu_sends_you_to_the_analysis(self):
        jobs = [check(build([judged()]))]
        ok = approval.status(NEEDS, jobs)
        self.assertEqual((ok["ready"], ok["read_first"]), (True, "/tmp/r.md"))
        label, act, why, _ = menu.followup_approval({"url": PR["url"], "approval": ok, "check": jobs[0]}, jobs)
        self.assertIsNone(act)
        self.assertIn("analysis", why)
        self.assertIn("Claude would accept this. Its analysis is in the draft",
                      standing.details(jobs[0]["standing"]["items"][0]))

    def test_only_the_page_with_the_analysis_offers_approve_in_its_bar(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        from review import view_draft as v
        with tempfile.TemporaryDirectory() as tmp:
            page, other = Path(tmp) / "s.md", Path(tmp) / "thread.md"
            page.write_text(f"# t\n\n{PR['url']}\n"), other.write_text(f"# t\n\n{PR['url']}\n")
            jobs = [check(build([judged()]), report=str(page))]
            ok = {"pr_id": "PR1", "head": "h2", "verb": "approve", "repo": "web"}
            from watcher import for_you
            shown = for_you.section_html(for_you.build(jobs[0]["standing"], [], ME), {})
            with mock.patch.object(followup, "all_jobs", return_value=jobs), \
                    mock.patch.object(v, "OUT_DIR", Path(tmp) / "out"), \
                    mock.patch.object(v, "TOKEN_FILE", Path(tmp) / "tok"), \
                    mock.patch.object(v, "trail_parts", return_value=("", "")), \
                    mock.patch.object(v, "for_you_parts", return_value=(shown, "")) as section:
                text = v.render(page, ok).read_text()
                self.assertEqual(text.count("prdigest://approve?"), 1)
                self.assertLess(text.index("prdigest://approve?"), text.index("<main>"))
                self.assertEqual(text.count("The retry is back."), 1)
                self.assertLess(text.index("The retry is back."), text.index('class="mine"'))
                self.assertNotIn("prdigest://approve?", v.render(other, ok).read_text())
                section.return_value = ("", "")
                self.assertNotIn("prdigest://approve?", v.render(page, ok).read_text())

    def test_the_verdict_keeps_the_analysis(self):
        import json
        raw = {"id": "I1", "response": "different", "analysis": " Works. ", "recommend": "maybe"}
        got = settle.parse_approve_result(json.dumps({"asks": [raw], "beyond": []}), ["I1"])["asks"]["I1"]
        self.assertEqual((got["analysis"], got["recommend"]), ("Works.", ""))

    def test_a_check_from_before_the_analysis_is_redone_once(self):
        at = approval._stamp("2026-12-22T18:00:00Z")
        answer = {"id": "r1", "trigger": "reply", "status": "ready", "pr": PR, "created_at": "2026-12-22T18:00:00Z"}
        st = build([judged(analysis="")])
        redo = lambda s: followup.needs_recheck({**PR, "head": "h2"}, [answer, check(s, read_at=at + 5)])
        self.assertEqual(redo(st), "")
        old = {**st, "items": [{k: x for k, x in i.items() if k != "analysis"} for i in st["items"]]}
        self.assertEqual(redo(old), "analysis:s")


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
