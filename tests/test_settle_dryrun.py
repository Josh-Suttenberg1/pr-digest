from __future__ import annotations

import json
import unittest

from watcher import settle

ME = "Josh-Suttenberg1"


def c(cid, author, body, at="2026-11-25T20:00:00Z", bot=False):
    return {"id": cid, "author": author, "is_bot": bot, "created_at": at, "url": f"u/{cid}",
            "body": body, "commit": "aaa", "original_commit": "aaa", "review_id": None,
            "review_state": None}


def snap(reviews=(), threads=(), issue=(), head="h2", requests=()):
    return {"id": "PR1", "kind": "others", "repo": "adminservice", "number": 3527,
            "title": "CONN-3065: Return the site–supplier connection", "url": "https://g/pr/3527",
            "state": "OPEN", "author": "dknight-avetta", "head": head, "base_ref": "main",
            "reviews": list(reviews), "issue_comments": list(issue), "threads": list(threads),
            "approved_by": [], "changes_requested_by": [], "review_requests": list(requests)}


def review(author, state, commit, at="2026-11-25T20:23:00Z", body="", rid=1):
    return {"id": rid, "state": state, "submitted_at": at, "body": body, "url": f"r/{rid}",
            "commit": commit, "author": author, "is_bot": False}


def thread(tid, comments, resolved=False, path="GraphService.scala"):
    return {"id": tid, "resolved": resolved, "outdated": False, "resolved_by": None,
            "path": path, "line": 1173, "original_line": 1173, "comments": comments}


NIT = thread("T1", [c(11, ME, "Nit: the lead sentence (line 1169) is stale")])
ASK = c(21, ME, "@dknight-avetta not a blocker: primeConnectionsFilter ignores connectionStatus",
        at="2026-11-25T20:51:00Z")
REREQ = {"id": "rq", "at": "2026-11-30T16:28:00Z", "by": "dknight-avetta", "reviewer": ME}


def pr_3527(**kw):
    base = dict(reviews=[review(ME, "APPROVED", "h1", body="Approving, with one doc nit inline.")],
                threads=[NIT], issue=[ASK], requests=[REREQ])
    base.update(kw)
    return snap(**base)


def verdict(response="done", exactly=True, asks=True, note="", optional=None, broken=False,
            followup="none"):
    return {"asks": asks, "response": response, "exactly": exactly and response == "done",
            "evidence": "", "note": note, "optional": optional, "broken": broken,
            "followup": followup}


class AckTest(unittest.TestCase):
    def test_acknowledgements(self):
        for body in ("Thanks!", "sounds good, thanks @Josh-Suttenberg1", "👍", "LGTM",
                     "Makes sense.", "got it, thanks", "Thanks!\n\n*(Drafted with Claude)*"):
            with self.subTest(body=body):
                self.assertTrue(settle.is_ack(body))

    def test_not_acknowledgements(self):
        for body in ("Thanks, but could you also rename it?", "Done in abc123, plus a test",
                     "sounds good but the loop still double counts", "", "Why?"):
            with self.subTest(body=body):
                self.assertFalse(settle.is_ack(body))


class CandidateTest(unittest.TestCase):
    def test_approved_on_an_older_commit_and_rerequested(self):
        self.assertEqual(settle.approval_candidate(pr_3527(), ME)["commit"], "h1")

    def test_not_a_candidate(self):
        cases = {
            "approved the head": pr_3527(head="h1"),
            "latest is a change request": pr_3527(reviews=[
                review(ME, "APPROVED", "h1"), review(ME, "CHANGES_REQUESTED", "h1", rid=2)]),
            "never approved": pr_3527(reviews=[]),
            "not re-requested": pr_3527(requests=[]),
            "re-requested before your last comment": pr_3527(requests=[
                {**REREQ, "at": "2026-11-25T19:00:00Z"}]),
            "your own PR": {**pr_3527(), "kind": "mine"},
            "closed": {**pr_3527(), "state": "MERGED"},
        }
        for name, s in cases.items():
            with self.subTest(name):
                self.assertIsNone(settle.approval_candidate(s, ME))

    def test_a_repo_that_wants_the_latest_push_approved_needs_no_rerequest(self):
        self.assertIsNotNone(settle.approval_candidate(pr_3527(requests=[]), ME, True))

    def test_asks_are_open_threads_and_top_level_comments(self):
        s = pr_3527(threads=[NIT, thread("T9", [c(99, ME, "old")], resolved=True)])
        asks = settle.my_asks(s, ME)
        self.assertEqual([(a["id"], a["where"]) for a in asks],
                         [("I1", "inline"), ("T1", "top-level"), ("T2", "top-level")])
        self.assertEqual(asks[0]["arm_id"], 11)

    def test_a_reapproval_body_is_not_an_ask(self):
        s = pr_3527(reviews=[review(ME, "APPROVED", "h1", body="Reapproving, the author's commit x "
                                    "addresses my comment.\n\nDrafted with Claude 🤖")])
        self.assertEqual([a["where"] for a in settle.my_asks(s, ME)], ["inline", "top-level"])


class RouteApprovalTest(unittest.TestCase):
    def route(self, verdicts, beyond=(), s=None, rebased=False, no_new=False):
        s = s or pr_3527()
        asks = settle.my_asks(s, ME)
        result = {"asks": dict(zip([a["id"] for a in asks], verdicts)), "beyond": list(beyond),
                  "summary": ""}
        return settle.route_approval(s, ME, asks, result, rebased, no_new)

    def test_the_3527_shape_reapproves(self):
        # The doc nit fixed with no reply, the top-level ask fixed with an @mention, and
        # the approval body itself asking for nothing.
        decision, why = self.route([verdict(), verdict(asks=False, response="none"), verdict()])
        self.assertEqual((decision, why), ("approve", []))

    def test_each_response_that_isnt_done_holds(self):
        for response in ("agreed_pending", "pushback", "question", "partial", "different",
                         "none", "ack"):
            with self.subTest(response):
                decision, why = self.route([verdict(), verdict(asks=False, response="none"),
                                            verdict(response, exactly=False)])
                self.assertEqual(decision, "hold")
                self.assertIn("T2 (top-level)", why[0])

    def test_done_but_not_exactly_holds(self):
        # I1 is labeled Nit but says a doc is stale: Claude calls it more than a nit.
        decision, _ = self.route([verdict(exactly=False, optional=False), verdict(asks=False),
                                  verdict()])
        self.assertEqual(decision, "hold")

    def test_a_nit_left_undone_or_done_differently_doesnt_hold(self):
        for response in ("none", "partial", "different", "pushback", "agreed_pending"):
            with self.subTest(response):
                decision, why = self.route([verdict(response, exactly=False, optional=True),
                                            verdict(asks=False), verdict()])
                self.assertEqual((decision, why), ("approve", []))

    def test_a_nit_holds_on_a_question_or_a_wrong_change(self):
        asked = self.route([verdict("question", exactly=False, optional=True),
                            verdict(asks=False), verdict()])
        wrong = self.route([verdict(optional=True, broken=True), verdict(asks=False), verdict()])
        self.assertEqual((asked[0], wrong[0]), ("hold", "hold"))

    def test_without_a_verdict_the_nit_label_decides(self):
        decision, _ = self.route([verdict("none", exactly=False), verdict(asks=False), verdict()])
        self.assertEqual(decision, "approve")

    def test_deferred_counts_only_with_a_linked_ticket_on_a_non_blocking_ask(self):
        linked = verdict("deferred", followup="linked")
        self.assertEqual(self.route([verdict(), verdict(asks=False), linked])[0], "approve")
        # a key only in Claude's note isn't a link in a reply
        unlinked = verdict("deferred", note="moved to CONN-3101", followup="open")
        self.assertEqual(self.route([verdict(), verdict(asks=False), unlinked])[0], "hold")
        blocking = pr_3527(issue=[c(21, ME, "Blocking: the filter ignores status", at="2026-11-25T20:51:00Z")])
        self.assertEqual(self.route([verdict(), verdict(asks=False), linked], s=blocking)[0], "hold")

    def test_a_change_beyond_your_asks_holds(self):
        decision, why = self.route(
            [verdict(), verdict(asks=False), verdict()],
            beyond=[{"files": ["X.scala"], "what": "new retry loop", "why": "for Aric", "for": ""}])
        self.assertEqual(decision, "hold")
        self.assertIn("new retry loop", why[0])

    def test_a_listed_change_that_serves_an_ask_passes(self):
        decision, _ = self.route(
            [verdict(), verdict(asks=False), verdict()],
            beyond=[{"files": ["ApiController.scala"], "what": "Scaladoc for the fix",
                     "why": "doc for T2", "for": "T2"}])
        self.assertEqual(decision, "approve")

    def test_rebased_holds(self):
        self.assertEqual(self.route([], rebased=True)[0], "hold")

    def test_another_reviewers_standing_change_request_holds(self):
        s = pr_3527(reviews=[review(ME, "APPROVED", "h1"),
                             review("aricWL", "CHANGES_REQUESTED", "h1", rid=5)])
        decision, why = self.route([verdict(), verdict()], s=s)
        self.assertEqual(decision, "hold")
        self.assertTrue(any("change request" in w for w in why))

    def test_an_unsettled_thread_is_named_once(self):
        _, why = self.route([verdict("none", exactly=False, optional=False), verdict(asks=False),
                             verdict()])
        self.assertEqual(len([w for w in why if "I1" in w or "addressed yet" in w]), 1)

    def test_no_asks_and_no_new_commits_holds(self):
        s = pr_3527(threads=[], issue=[], reviews=[review(ME, "APPROVED", "h1")])
        self.assertEqual(settle.route_approval(s, ME, [], None, False, True)[0], "hold")


class ParseTest(unittest.TestCase):
    def test_every_ask_needs_a_verdict(self):
        text = json.dumps({"asks": [{"id": "I1", "asks": True, "response": "done", "exactly": True}],
                           "beyond": []})
        with self.assertRaises(ValueError):
            settle.parse_approve_result(text, ["I1", "T1"])
        r = settle.parse_approve_result(text, ["I1"])
        self.assertTrue(r["asks"]["I1"]["exactly"])

    def test_unknown_response_reads_as_none_and_exactly_needs_done(self):
        text = json.dumps({"asks": [{"id": "I1", "response": "maybe", "exactly": True}]})
        v = settle.parse_approve_result(text, ["I1"])["asks"]["I1"]
        self.assertEqual((v["response"], v["exactly"]), ("none", False))


class RouteCommentTest(unittest.TestCase):
    """Own-PR routing defers to auto-fix's own rules (watcher/autofix.py candidates,
    decide)."""
    AF = {"categories": ["nit", "suggestion", "comment"], "max_effort": 1}

    def ask(self, body="nit: rename `x`", where="inline", kind="nit"):
        return {"body": body, "where": where, "kind": kind}

    def a(self, **kw):
        return {"mechanical": True, "agrees": True, "confidence": 0.95, "plan": "rename x to y",
                "effort": 1, "category": "nit", "files": [], "reason": "", **kw}

    def test_acks_clear_and_top_level_comments_go_to_josh(self):
        self.assertEqual(settle.route_comment(self.ask("Thanks!"), None, self.AF)[0], "clear")
        self.assertEqual(settle.route_comment(self.ask(where="issue"), None, self.AF)[0], "josh")
        self.assertEqual(settle.route_comment(self.ask(), None, self.AF)[0], "josh")
        self.assertEqual(settle.route_comment(self.ask(), {"error": "no clone"}, self.AF)[0], "josh")

    def test_eligibility_is_auto_fixs(self):
        from unittest import mock
        from watcher import autofix
        with mock.patch.object(autofix, "candidates", return_value=[]):
            self.assertEqual(settle.route_comment(self.ask(), self.a(), self.AF),
                             ("josh", "auto-fix doesn't take this nit"))

    def test_the_verdict_is_auto_fixs(self):
        from unittest import mock
        from watcher import autofix
        with mock.patch.object(autofix, "decide", return_value=None) as decide:
            self.assertEqual(settle.route_comment(self.ask(), self.a(), self.AF),
                             ("autofix", "rename x to y"))
        decide.assert_called_once_with(self.a(), 1)
        with mock.patch.object(autofix, "decide", return_value="it isn't a mechanical change"):
            self.assertEqual(settle.route_comment(self.ask(), self.a(), self.AF),
                             ("josh", "it isn't a mechanical change"))


def pr_890(**kw):
    """Approved on h1 with a review body of nits; the author pushed h2 for another
    reviewer; your review wasn't re-requested."""
    base = dict(reviews=[review(ME, "APPROVED", "h1", body="Approving. Nit: update the PR "
                                "description's 'not open yet' line to link ui#9418.")])
    base.update(kw)
    return snap(**base)


class ResponseBaseTest(unittest.TestCase):
    """response_base: the PRs where the watcher checks the author's answer to your
    top-level comments with no re-approval in play."""

    def test_a_push_after_your_approval_is_checked_from_the_approved_commit(self):
        self.assertEqual(settle.response_base(pr_890(), ME), "h1")
        self.assertIsNone(settle.approval_candidate(pr_890(), ME))

    def test_an_answer_without_a_push_is_checked(self):
        reply = c(31, "dknight-avetta", "Updated the description.", at="2026-11-26T20:00:00Z")
        self.assertEqual(settle.response_base(pr_890(head="h1", issue=[reply]), ME), "h1")

    def test_not_checked(self):
        cases = {
            "nothing new since your review": pr_890(head="h1"),
            "an answer from before your review": pr_890(head="h1", issue=[
                c(31, "dknight-avetta", "Updated.", at="2026-11-20T20:00:00Z")]),
            "no top-level comment of yours": pr_890(reviews=[review(ME, "APPROVED", "h1")]),
            "your change request stands": pr_890(reviews=[
                review(ME, "CHANGES_REQUESTED", "h1", body="Please fix the loop.")]),
            "your own PR": {**pr_890(), "kind": "mine"},
            "closed": {**pr_890(), "state": "MERGED"},
        }
        for name, s in cases.items():
            with self.subTest(name):
                self.assertIsNone(settle.response_base(s, ME))


class DescriptionTest(unittest.TestCase):
    """The check sees the PR description, so an ask to edit it can be judged done."""

    def run_check(self, s):
        import tempfile
        from pathlib import Path
        from unittest import mock
        seen = {}

        def claude(prompt, *a, **k):
            seen["prompt"] = prompt
            return json.dumps({"asks": [{"id": "T1", "asks": True, "response": "done",
                                         "exactly": True, "evidence": "", "note": ""}],
                               "beyond": [], "summary": "all done"})

        with tempfile.TemporaryDirectory() as root:
            (Path(root) / s["repo"] / ".git").mkdir(parents=True)
            cfg = {"me": ME, "repos_root": root, "watcher": {"followup_timeout": 60}}
            with mock.patch.object(settle, "author_commits", return_value={
                    "rebased": False, "commits": "h2 dk: tidy tests", "diff": ""}), \
                    mock.patch.object(settle, "_claude", side_effect=claude), \
                    mock.patch.object(settle.settings, "workspace", return_value=Path(root)):
                r = settle.check(s, cfg, "h1", None)
        return r, seen["prompt"]

    def test_the_description_is_in_the_prompt_and_a_done_ask_needs_nothing(self):
        s = {**pr_890(), "description": "Companion: ui PR 9418 for CONN-2898."}
        r, prompt = self.run_check(s)
        self.assertIn("Companion: ui PR 9418 for CONN-2898.", prompt)
        self.assertIn("judged\n  against the description above", prompt)
        self.assertEqual((r["decision"], r["needs"]), ("none", []))

    def test_a_snapshot_without_a_description_says_so(self):
        _, prompt = self.run_check(pr_890())
        self.assertIn("---\n(empty)\n---", prompt)


class OptionalNeedsTest(unittest.TestCase):
    """needs_you: an optional ask (a nit) needs you only when the change for it is wrong
    or the author asked you something."""

    NIT_ASK = {"id": "T1", "where": "top-level", "url": "u", "body": "Nit: rename it"}
    REQUIRED = {"id": "T1", "where": "top-level", "url": "u",
                "body": "The loop double counts the last page."}

    def needs(self, ask, approving=False, **v):
        base = {"asks": True, "response": "none", "exactly": False, "broken": False,
                "optional": None, "evidence": "", "note": ""}
        return settle.needs_you([ask], {"asks": {"T1": {**base, **v}}}, approving)

    def test_a_nit_done_skipped_or_half_done_is_quiet(self):
        for r in ("none", "partial", "different", "pushback", "agreed_pending"):
            with self.subTest(r):
                self.assertEqual(self.needs(self.NIT_ASK, response=r), [])

    def test_a_nit_put_off_with_no_ticket_needs_you(self):
        [line] = self.needs(self.NIT_ASK, response="deferred")
        self.assertIn("no ticket linked", line)

    def test_a_nit_question_or_wrong_change_needs_you(self):
        self.assertEqual(len(self.needs(self.NIT_ASK, response="question")), 1)
        [line] = self.needs(self.NIT_ASK, response="done", exactly=True, broken=True,
                            note="it drops the null check")
        self.assertIn("the change made for it looks wrong (it drops the null check)", line)

    def test_claudes_verdict_beats_the_label(self):
        self.assertEqual(self.needs(self.REQUIRED, response="partial", optional=True), [])
        self.assertEqual(len(self.needs(self.REQUIRED, response="partial")), 1)
        self.assertEqual(len(self.needs(self.NIT_ASK, response="partial", optional=False)), 1)

    def test_a_skipped_nit_doesnt_need_you_when_youre_asked_to_reapprove(self):
        self.assertEqual(self.needs(self.NIT_ASK, approving=True, response="none"), [])

    def test_a_broken_change_never_settles_or_counts_as_exact(self):
        r = settle.parse_approve_result(json.dumps({"asks": [
            {"id": "T1", "asks": True, "response": "done", "exactly": True, "broken": True}]}),
            ["T1"])
        self.assertEqual((r["asks"]["T1"]["exactly"], r["asks"]["T1"]["broken"]), (False, True))
        self.assertFalse(settle.ask_settled(self.NIT_ASK, r["asks"]["T1"]))


class ResponseReportTest(unittest.TestCase):
    def entry(self, needs=(), why=()):
        return {"pr": pr_890(), "asks": [], "result": {"summary": "s", "asks": {}},
                "decision": "none", "why": list(why), "needs": list(needs)}

    def report(self, *entries):
        return settle.report({"approvals": [], "responses": list(entries), "mine": []}, "now")

    def test_nothing_needing_you_stays_quiet(self):
        text = self.report(self.entry())
        self.assertIn("## Would stay quiet: others' PRs that answered you (1)", text)
        self.assertIn("## Needs Josh: others' PRs that answered you (0)", text)

    def test_needs_and_unjudged_checks_go_to_josh(self):
        text = self.report(self.entry(needs=["T1 (top-level): partial"]),
                           self.entry(why=["not judged (--no-claude)"]))
        self.assertIn("## Would stay quiet: others' PRs that answered you (0)", text)
        self.assertIn("## Needs Josh: others' PRs that answered you (2)", text)
        self.assertIn("- Needs you: T1 (top-level): partial", text)
        self.assertIn("- Not judged: not judged (--no-claude)", text)


if __name__ == "__main__":
    unittest.main()
