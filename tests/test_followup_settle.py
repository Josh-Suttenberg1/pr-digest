"""The settle check's live path (watcher/followup.py): auto_settle modes, settle jobs,
acting on a check's outcome, re-checks without a new Claude run, and ack records."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from watcher import followup

ME, AUTHOR, HEAD, BASE = "me", "dev", "h2" * 20, "h1" * 20
PR = {"id": "PR1", "repo": "adminservice", "number": 3527, "title": "CONN-3065: t",
      "url": "https://github.com/avetta/adminservice/pull/3527", "author": AUTHOR, "head": HEAD}


class Isolated(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.patches = [mock.patch.object(followup, "JOBS_DIR", root / "jobs"),
                        mock.patch.object(followup, "ACKS_PATH", root / "acks.json"),
                        mock.patch.object(followup.notify, "banner")]
        for p in self.patches:
            p.start()
        self.cfg = {"me": ME, "org": "avetta", "repos_root": str(root),
                    "watcher": {"reports_dir": str(root / "reports"), "auto_reapprove": True,
                                "auto_settle": "shadow"}}

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()


class ModeTest(unittest.TestCase):
    def test_shadow_is_the_default_and_on_must_be_spelled_out(self):
        for value, mode in ((None, "shadow"), ("shadow", "shadow"), ("ON", "on"), ("off", "off"),
                            ("yes", "shadow"), (True, "shadow"), ("", "shadow")):
            w = {} if value is None else {"auto_settle": value}
            with self.subTest(value):
                self.assertEqual(followup.settle_mode({"watcher": w}), mode)


class ResponseTest(unittest.TestCase):
    def test_the_response_field_and_its_fallback(self):
        r = followup.parse_result(json.dumps({"verdict": "addressed", "mechanical": True,
                                              "response": "done", "reply": ""}))
        self.assertEqual(r["response"], "done")
        r = followup.parse_result(json.dumps({"verdict": "partly", "mechanical": False,
                                              "reply": "still missing x"}))
        self.assertEqual(r["response"], "partial")
        r = followup.parse_result(json.dumps({"verdict": "addressed", "mechanical": False,
                                              "response": "bogus", "reply": "x"}))
        self.assertEqual(r["response"], "different")

    def test_which_responses_need_you(self):
        for r in ("pushback", "question", "partial", "different", "deferred"):
            self.assertTrue(followup.response_needs_you(r))
        for r in ("done", "ack", "agreed_pending", "none"):
            self.assertFalse(followup.response_needs_you(r))

    def test_an_optional_comment_needs_you_only_when_wrong_or_asked_something(self):
        for r in ("done", "ack", "agreed_pending", "none", "pushback", "partial",
                  "different", "deferred"):
            with self.subTest(r):
                self.assertFalse(followup.ask_needs_you(r, optional=True))
        self.assertTrue(followup.ask_needs_you("question", optional=True))
        self.assertTrue(followup.ask_needs_you("done", optional=True, broken=True))

    def test_a_required_comment_keeps_the_response_rule(self):
        for r in followup.RESPONSES:
            with self.subTest(r):
                self.assertEqual(followup.ask_needs_you(r, optional=False),
                                 followup.response_needs_you(r))
        self.assertTrue(followup.ask_needs_you("done", optional=False, broken=True))

    def test_which_comments_are_optional(self):
        self.assertTrue(followup.is_optional("**Nit:** rename it"))
        self.assertFalse(followup.is_optional("Suggestion: pull this out"))
        self.assertTrue(followup.is_optional("Clean change.\n\n- **Nit:** a\n- **Nit:** b",
                                             judged=True))
        self.assertFalse(followup.is_optional("Clean change.\n\n- **Nit:** a"))
        self.assertFalse(followup.is_optional("Nit: this ScalaDoc is wrong", judged=False))
        self.assertFalse(followup.is_optional("**Blocking:** fix the loop", judged=True))
        self.assertFalse(followup.is_optional("Nit: rename it", required=True))

    def test_the_result_carries_broken_and_optional(self):
        r = followup.parse_result(json.dumps({"verdict": "addressed", "mechanical": True,
                                              "response": "done", "broken": True,
                                              "optional": True, "reply": "it drops the null"}))
        self.assertEqual((r["broken"], r["optional"], r["mechanical"]), (True, True, False))
        r = followup.parse_result(json.dumps({"verdict": "addressed", "mechanical": True,
                                              "response": "done", "reply": ""}))
        self.assertEqual((r["broken"], r["optional"]), (False, None))


class EnqueueTest(Isolated):
    def test_one_check_per_head_for_a_rerequest_and_a_newer_one_replaces_the_old(self):
        first = followup.settle_job(PR, HEAD, "2026-11-30T16:30:00Z")
        self.assertEqual(followup.enqueue_settle(first, []), first["id"])
        again = followup.settle_job(PR, HEAD, "2026-11-30T16:32:00Z")
        self.assertIsNone(followup.enqueue_settle(again, [followup.load_job(first["id"])]))
        event = {"response_key": "ic:9", "triggers": ["mentioned"], "arm_commit": BASE,
                 "responses": [], "url": "u", "first_line": "good catch", "blocking": False}
        answer = followup.settle_job(PR, HEAD, "2026-11-30T16:33:00Z", event)
        self.assertEqual(followup.enqueue_settle(answer), answer["id"])
        self.assertEqual(followup.load_job(first["id"])["status"], "cleared")
        self.assertEqual(followup.load_job(answer["id"])["arm_commit"], BASE)


def check(decision="approve", needs=(), why=(), evidence="0a307ed ClientService.scala:589"):
    asks = [{"id": "T1", "where": "top-level", "url": "u/1", "body": "please filter"}]
    return {"asks": asks, "base": BASE, "rebased": False, "decision": decision,
            "why": list(why), "needs": list(needs),
            "result": {"asks": {"T1": {"asks": True, "response": "done", "exactly": True,
                                       "evidence": evidence, "note": "done"}},
                       "beyond": [], "summary": "Both asks are done."}}


class OutcomeTest(Isolated):
    def job(self):
        j = followup.settle_job(PR, HEAD, "2026-11-30T16:30:00Z")
        followup.save_job(j)
        return j

    def outcome(self, r, mode="shadow", auto=True, shas=("0a307ed" * 5 + "0" * 5,)):
        self.cfg["watcher"].update(auto_settle=mode, auto_reapprove=auto)
        j = self.job()
        with mock.patch.object(followup, "resolve_shas", return_value=list(shas)), \
                mock.patch.object(followup, "reapprove", return_value="https://g/review/1") as post:
            followup.settle_outcome(j, r, self.cfg)
        return followup.load_job(j["id"]), post

    def test_shadow_records_what_it_would_post_and_posts_nothing(self):
        j, post = self.outcome(check())
        post.assert_not_called()
        self.assertEqual((j["status"], j["would"], j["needs_you"]), ("ready", "re-approve", False))
        self.assertTrue(j["would_post"].startswith("Reapproving, the author's commit"))
        page = Path(j["report"]).read_text()
        self.assertIn("Would have re-approved", page)
        self.assertIn("nothing was posted", page)

    def test_on_posts_the_reapproval(self):
        j, post = self.outcome(check(), mode="on")
        post.assert_called_once()
        self.assertEqual((j["status"], j["posted_url"]), ("reapproved", "https://g/review/1"))
        self.assertNotIn("would", j)

    def test_on_still_needs_auto_reapprove(self):
        j, post = self.outcome(check(), mode="on", auto=False)
        post.assert_not_called()
        self.assertEqual(j["would"], "re-approve")

    def test_a_hold_says_why_and_whether_it_needs_you(self):
        j, _ = self.outcome(check("hold", needs=["T1 (top-level): pushback"],
                                  why=["T1 (top-level): pushback"]))
        self.assertEqual((j["decision"], j["needs_you"]), ("hold", True))
        self.assertEqual(j["reapproval"], "T1 (top-level): pushback")
        self.assertNotIn("would", j)
        j, _ = self.outcome(check("hold", why=["rev's change request is still unanswered"]))
        self.assertFalse(j["needs_you"])

    def test_nothing_to_cite_holds(self):
        j, post = self.outcome(check(), mode="on", shas=())
        post.assert_not_called()
        self.assertEqual((j["decision"], j["reapproval"]), ("hold", "no fixing commit to cite"))


def snap(reviews=(), requests=()):
    return {"id": "PR1", "kind": "others", "repo": "adminservice", "number": 3527, "title": "t",
            "url": PR["url"], "state": "OPEN", "author": AUTHOR, "head": HEAD, "base_ref": "main",
            "issue_comments": [{"id": 21, "author": ME, "is_bot": False, "body": "please filter",
                                "created_at": "2026-11-25T20:51:00Z", "url": "u/1"}],
            "threads": [], "review_requests": list(requests),
            "reviews": [{"id": 1, "author": ME, "state": "APPROVED", "commit": BASE, "body": "",
                         "submitted_at": "2026-11-25T20:23:00Z", "url": "r/1", "is_bot": False},
                        *reviews]}


class RecheckTest(Isolated):
    def held(self):
        r = check("hold", why=["rev's change request is still unanswered"])
        j = followup.settle_job(PR, HEAD, "2026-11-30T16:30:00Z")
        followup.save_job(j)
        with mock.patch.object(followup, "resolve_shas", return_value=["a" * 40]):
            followup.settle_outcome(j, r, self.cfg)
        return followup.load_job(j["id"])

    def test_held_by_another_reviewer_goes_through_once_they_answer(self):
        j = self.held()
        cr = {"id": 5, "author": "rev", "state": "CHANGES_REQUESTED", "commit": BASE, "body": "",
              "submitted_at": "2026-11-26T00:00:00Z", "url": "r/5", "is_bot": False}
        standing = snap([cr])
        self.assertEqual(followup.held_settles(standing, [j]), [j])
        self.assertEqual(followup.recheck_settles([standing], [j], self.cfg, dry_run=True), [])
        answered = snap([cr, {**cr, "id": 6, "state": "APPROVED",
                              "submitted_at": "2026-11-27T00:00:00Z"}])
        self.assertEqual(followup.recheck_settles([answered], [j], self.cfg, dry_run=True),
                         [(j["id"], "approve")])
        with mock.patch.object(followup, "resolve_shas", return_value=["a" * 40]):
            followup.recheck_settles([answered], [j], self.cfg)
        self.assertEqual(followup.load_job(j["id"])["would"], "re-approve")

    def test_a_hold_that_needs_a_new_run_is_not_rechecked(self):
        r = check("hold", why=["T1 (top-level): partial"], needs=["T1 (top-level): partial"])
        j = followup.settle_job(PR, HEAD, "now")
        followup.save_job(j)
        followup.settle_outcome(j, r, self.cfg)
        self.assertEqual(followup.held_settles(snap(), [followup.load_job(j["id"])]), [])

    def test_off_means_no_recheck(self):
        self.cfg["watcher"]["auto_settle"] = "off"
        self.assertEqual(followup.recheck_settles([snap()], [self.held()], self.cfg, True), [])


class ClearedTest(Isolated):
    def test_your_own_review_clears_a_check(self):
        j = followup.settle_job(PR, HEAD, "2026-11-30T16:30:00Z")
        j["status"] = "ready"
        s = snap([{"id": 7, "author": ME, "state": "APPROVED", "commit": HEAD, "body": "",
                   "submitted_at": "2026-11-30T18:57:00Z", "url": "r/7", "is_bot": False}])
        self.assertEqual(followup.cleared_jobs(s, [j], ME), [(j["id"], "you approved")])


class AckRecordTest(Isolated):
    def test_mark_dismiss_and_prune(self):
        ack = {"pr_url": PR["url"], "url": "u/r1", "author": "kyler", "body": "thanks!"}
        followup.mark_ack("u/r1", ack, resolved_at=10)
        followup.dismiss_ack("u/r1", when=20)
        followup.dismiss_ack("u/r2", when=30)
        data = followup.load_acks()
        self.assertEqual((data["u/r1"]["resolved_at"], data["u/r1"]["dismissed_at"]), (10, 20))
        followup.prune_acks({PR["url"]})
        self.assertEqual(list(followup.load_acks()), ["u/r1"])


if __name__ == "__main__":
    unittest.main()


class TickChecksTest(Isolated):
    """watcher/__main__.py settle_checks: which PRs get a check this tick."""

    def test_rerequested_or_strict_repos_only_and_once_per_head(self):
        from triage import mine
        from watcher import __main__ as W
        rq = {"id": "rq", "at": "2026-11-30T16:28:00Z", "by": AUTHOR, "reviewer": ME}
        st = {}
        calls = []

        def rules(org, repo, base):
            calls.append(repo)
            return False

        with mock.patch.object(mine, "last_push_required", rules):
            [job] = W.settle_checks({"PR1": snap(requests=[rq])}, st, self.cfg, "now")
            self.assertEqual((job["trigger"], job["head"], calls), ("settle", HEAD, []))
            self.assertEqual(W.settle_checks({"PR1": snap()}, st, self.cfg, "now"), [])
            self.assertEqual(calls, ["adminservice"])
            W.settle_checks({"PR1": snap()}, st, self.cfg, "now")
            self.assertEqual(calls, ["adminservice"])           # cached for a day
            followup.save_job(job)
            self.assertEqual(W.settle_checks({"PR1": snap(requests=[rq])}, st, self.cfg, "now"), [])

    def test_an_asks_event_becomes_its_settle_check_in_a_dry_run(self):
        from watcher import __main__ as W
        e = {"type": "asks", "pr": PR, "head": HEAD, "response_key": "ic:9", "triggers": ["pushed"],
             "arm_commit": BASE, "responses": [], "url": "u", "first_line": "", "blocking": False}
        [j] = W.event_jobs([e], [], "now")
        self.assertEqual((j["trigger"], j["id"]), ("settle", followup.settle_job_id("PR1", HEAD, "ic:9")))
        self.assertEqual(W.event_jobs([e], [j], "now"), [])


class MergedPrsTest(unittest.TestCase):
    def test_squash_merge_headlines_name_the_merged_prs(self):
        from watcher import settle
        log = ("fac4b90 Daniel Knight: [WS-5391] Migrate accountGraphs to REST (#9564)\n"
               " src/elm/Api.elm | 12 ++--\n"
               "1a2b3c4 Daniel Knight: Fix the users table\n"
               "5d6e7f8 Daniel Knight: Another squash (#12) \n"
               "9a9a9a9 Daniel Knight: [WS-1] again (#9564)\n")
        self.assertEqual(settle.merged_prs(log), [9564, 12])
        self.assertEqual(settle.merged_prs(""), [])

    def test_merged_prs_carry_their_merge_commit_and_whether_reviewers_approved(self):
        from watcher import followup
        def rv(login, state):
            return {"author": {"login": login}, "state": state}
        nodes = {64: {"number": 64, "title": "Users", "url": "u64", "state": "MERGED",
                      "author": {"login": "dk"}, "mergeCommit": {"oid": "m64"},
                      "reviews": {"nodes": [rv("prof", "CHANGES_REQUESTED"), rv("prof", "APPROVED"),
                                            rv("kyler", "APPROVED"), rv("dk", "COMMENTED"),
                                            rv("woods", "COMMENTED")]}},
                 65: {"number": 65, "title": "Open one", "url": "u65", "state": "OPEN",
                      "reviews": {"nodes": []}},
                 66: {"number": 66, "title": "One approval", "url": "u66", "state": "MERGED",
                      "author": {"login": "dk"}, "mergeCommit": {"oid": "m66"},
                      "reviews": {"nodes": [rv("prof", "APPROVED")]}},
                 67: {"number": 67, "title": "Blocked", "url": "u67", "state": "MERGED",
                      "author": {"login": "dk"}, "mergeCommit": {"oid": "m67"},
                      "reviews": {"nodes": [rv("prof", "APPROVED"), rv("kyler", "APPROVED"),
                                            rv("woods", "CHANGES_REQUESTED")]}}}
        got = followup.merged_pr_info(
            {"repo": "web", "number": 11, "url": "https://github.com/acme/web/pull/11"},
            [64, 65, 66, 67], {"org": "acme", "watcher": {"required_approvals": 2}},
            graphql=lambda n: {"repository": {"pullRequest": nodes.get(n)}})
        self.assertEqual([(m["number"], m["merge_commit"], m["approvers"], m["approved"]) for m in got],
                         [(64, "m64", ["prof", "kyler"], True), (66, "m66", ["prof"], False),
                          (67, "m67", ["prof", "kyler"], False)])

    def test_own_commits_are_everything_but_approved_prs_merge_commits(self):
        from watcher import settle
        merged = [{"merge_commit": "m64", "approved": True},
                  {"merge_commit": "m66", "approved": False}]
        self.assertEqual(settle.own_commits(["m64", "m66", "c1"], merged), ["m66", "c1"])
        self.assertEqual(settle.own_commits(["m64"], merged), [])

    def test_only_merges_on_a_rerequest_routes_to_approve(self):
        from watcher import settle
        snap = {"id": "P", "head": "h", "author": "dk", "reviews": [], "threads": [],
                "state": "OPEN", "review_requests": []}
        with mock.patch.object(followup, "reapproval_blockers", return_value=[]):
            self.assertEqual(settle.route_approval(snap, "me", [], None, False, True,
                                                   merges_only=True), ("approve", []))
            decision, why = settle.route_approval(snap, "me", [], None, False, True)
        self.assertEqual(decision, "hold")
        self.assertIn("no new commits of the author's since your approval", why)

    def test_merge_reapproval_names_the_reviewed_prs(self):
        merged = [{"number": 64, "approved": True}]
        self.assertTrue(followup.merge_reapproval_body(merged).startswith(
            "Reapproving: the only changes since my approval are the merge of #64, reviewed "
            "and approved there.\n"))
        body = followup.merge_reapproval_body(merged, base_merges=2)
        self.assertIn("the merge of #64, reviewed and approved there, and merges from the "
                      "base branch.", body)
        self.assertTrue(body.endswith(followup.FOOTER))
        self.assertIn("are merges from the base branch.", followup.merge_reapproval_body([], 1))
