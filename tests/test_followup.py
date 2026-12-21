from __future__ import annotations

import unittest

from watcher import followup


class ParseResultTests(unittest.TestCase):
    def test_mechanical_must_be_literally_true(self):
        r = followup.parse_result('{"verdict": "addressed", "mechanical": "yes", "reply": "ok"}')
        self.assertFalse(r["mechanical"])
        r = followup.parse_result('```json\n{"verdict": "addressed", "mechanical": true, "reply": "ok"}\n```')
        self.assertTrue(r["mechanical"])

    def test_rejects_bad_verdict_and_empty_reply_when_something_is_missing(self):
        with self.assertRaises(ValueError):
            followup.parse_result('{"verdict": "maybe", "reply": "x"}')
        with self.assertRaises(ValueError):
            followup.parse_result('{"verdict": "partly", "reply": "  "}')
        with self.assertRaises(ValueError):
            followup.parse_result('{"verdict": "not_addressed", "reply": ""}')
        with self.assertRaises(ValueError):
            followup.parse_result("no json")

    def test_done_as_asked_drafts_no_reply(self):
        r = followup.parse_result(
            '{"verdict": "addressed", "mechanical": true, "reply": "Fixed in abc1234, thanks."}')
        self.assertEqual(r["reply"], "")
        r = followup.parse_result('{"verdict": "addressed", "mechanical": true, "reply": ""}')
        self.assertEqual(r["reply"], "")

    def test_addressed_another_way_keeps_a_reply_when_given(self):
        r = followup.parse_result(
            '{"verdict": "addressed", "mechanical": false, "reply": "@a the guard moved; fine by me."}')
        self.assertEqual(r["reply"], "@a the guard moved; fine by me.")
        r = followup.parse_result('{"verdict": "addressed", "mechanical": false, "reply": ""}')
        self.assertEqual(r["reply"], "")

    def test_report_without_a_reply_says_so(self):
        job = {"pr": {"url": "u", "title": "CONN-1: t", "repo": "r", "number": 1},
               "trigger": "pushed", "actor": "a", "arm_commit": "a" * 40, "head": "b" * 40}
        text = followup.report_markdown(job, {"verdict": "addressed", "evidence": [], "reply": ""})
        self.assertNotIn("## Drafted reply", text)
        self.assertIn("## No reply", text)
        self.assertNotIn(followup.FOOTER, text)

    def test_post_refuses_a_job_without_a_reply(self):
        from unittest import mock
        with mock.patch.object(followup, "load_job",
                               return_value={"id": "j", "status": "ready", "reply_file": None}), \
                mock.patch.object(followup.subprocess, "run") as run:
            self.assertEqual(followup.post("j"), 1)
        run.assert_not_called()


class ReapprovalBodyTests(unittest.TestCase):
    def test_one_commit(self):
        sha = "1ff4241ef1d618e8daaa6d973e5937eaa936a36c"
        self.assertEqual(
            followup.reapproval_body("feedservice", [sha]),
            "Reapproving, the author's commit "
            f"[1ff4241](https://github.com/avetta/feedservice/commit/{sha}) addresses my comment."
            "\n\nDrafted with Claude 🤖",
        )

    def test_several_commits(self):
        body = followup.reapproval_body("ui", ["a" * 40, "b" * 40, "c" * 40])
        self.assertIn("commits [aaaaaaa]", body)
        self.assertIn(", [bbbbbbb]", body)
        self.assertIn(" and [ccccccc]", body)
        self.assertIn("address my comment.", body)


class FooterTests(unittest.TestCase):
    def test_footer_added_once(self):
        once = followup.with_footer("Done.")
        self.assertEqual(followup.with_footer(once), once)


ME, AUTHOR, HEAD = "me", "dev", "h2"


def comment(cid, author, body="Rename this", review_state="COMMENTED", bot=False):
    return {"id": cid, "author": author, "body": body, "review_state": review_state,
            "is_bot": bot}


def thread(tid, *comments, resolved=False):
    return {"id": tid, "resolved": resolved, "comments": list(comments)}


def review(author, state, at, commit="h1"):
    return {"author": author, "state": state, "submitted_at": at, "commit": commit,
            "is_bot": False}


def snap(threads=(), reviews=(), requests=(), head=HEAD, state="OPEN"):
    return {"id": "PR1", "author": AUTHOR, "head": head, "state": state,
            "threads": list(threads),
            "reviews": [review(ME, "APPROVED", "2026-01-01T00:00:00Z"), *reviews],
            "review_requests": list(requests)}


def job(jid, tid, arm, status="ready", verdict="addressed", mechanical=True):
    return {"id": jid, "thread_id": tid, "arm_id": arm, "trigger": "reply", "head": HEAD,
            "status": status, "verdict": verdict, "mechanical": mechanical,
            "pr": {"id": "PR1"}}


class ReapprovalBlockersTests(unittest.TestCase):
    def blockers(self, s, jobs, current=None):
        current = current or jobs[0]
        return followup.reapproval_blockers(s, current, jobs, ME)

    def test_clean_when_every_comment_of_yours_is_addressed(self):
        s = snap([thread("T1", comment(1, ME), comment(2, AUTHOR)),
                  thread("T2", comment(3, ME))])
        self.assertEqual(self.blockers(s, [job("a", "T1", 1), job("b", "T2", 3)]), [])

    def test_one_fixed_comment_is_not_enough(self):
        s = snap([thread("T1", comment(1, ME), comment(2, AUTHOR)),
                  thread("T2", comment(3, ME))])
        self.assertEqual(self.blockers(s, [job("a", "T1", 1)]),
                         ["1 of your comments isn't addressed yet"])

    def test_a_comment_still_being_checked_or_not_done_as_asked_holds(self):
        s = snap([thread("T1", comment(1, ME)), thread("T2", comment(3, ME)),
                  thread("T3", comment(5, ME))])
        jobs = [job("a", "T1", 1), job("b", "T2", 3, status="running"),
                job("c", "T3", 5, mechanical=False)]
        self.assertEqual(self.blockers(s, jobs), ["2 of your comments aren't addressed yet"])

    def test_a_newer_comment_of_yours_needs_its_own_check(self):
        s = snap([thread("T1", comment(1, ME), comment(2, AUTHOR), comment(4, ME))])
        self.assertEqual(self.blockers(s, [job("a", "T1", 1)]),
                         ["1 of your comments isn't addressed yet"])

    def test_resolved_threads_of_yours_dont_count(self):
        s = snap([thread("T1", comment(1, ME)), thread("T2", comment(3, ME), resolved=True)])
        self.assertEqual(self.blockers(s, [job("a", "T1", 1)]), [])

    def test_another_reviewers_unanswered_change_request_holds(self):
        s = snap([thread("T1", comment(1, ME))],
                 reviews=[review("rev", "CHANGES_REQUESTED", "2026-01-02T00:00:00Z")])
        self.assertEqual(self.blockers(s, [job("a", "T1", 1)]),
                         ["rev's change request is still unanswered"])

    def test_a_change_request_rerequested_since_is_answered(self):
        s = snap([thread("T1", comment(1, ME))],
                 reviews=[review("rev", "CHANGES_REQUESTED", "2026-01-02T00:00:00Z")],
                 requests=[{"reviewer": "rev", "at": "2026-01-03T00:00:00Z"}])
        self.assertEqual(self.blockers(s, [job("a", "T1", 1)]), [])

    def test_a_change_request_later_replaced_by_an_approval_is_answered(self):
        s = snap([thread("T1", comment(1, ME))],
                 reviews=[review("rev", "CHANGES_REQUESTED", "2026-01-02T00:00:00Z"),
                          review("rev", "APPROVED", "2026-01-03T00:00:00Z")])
        self.assertEqual(self.blockers(s, [job("a", "T1", 1)]), [])

    def test_another_reviewers_unanswered_blocking_comment_holds(self):
        mine = thread("T1", comment(1, ME))
        tagged = thread("T2", comment(3, "rev", body="**Blocking:** this drops rows"))
        in_change_request = thread("T3", comment(5, "rev2", review_state="CHANGES_REQUESTED"))
        s = snap([mine, tagged, in_change_request])
        self.assertEqual(self.blockers(s, [job("a", "T1", 1)]),
                         ["rev and rev2's blocking comments are still unanswered"])

    def test_answered_or_non_blocking_comments_from_others_dont_hold(self):
        s = snap([thread("T1", comment(1, ME)),
                  thread("T2", comment(3, "rev", body="**Blocking:** x"), comment(4, AUTHOR)),
                  thread("T3", comment(5, "rev", body="Nit: spacing")),
                  thread("T4", comment(6, "rev", body="Nit: y", review_state="CHANGES_REQUESTED")),
                  thread("T5", comment(7, "bot", body="**Blocking:** z", bot=True))])
        self.assertEqual(self.blockers(s, [job("a", "T1", 1)]), [])

    def test_your_latest_decision_must_be_an_approval_on_an_older_commit(self):
        s = snap([thread("T1", comment(1, ME))],
                 reviews=[review(ME, "CHANGES_REQUESTED", "2026-01-02T00:00:00Z")])
        self.assertEqual(self.blockers(s, [job("a", "T1", 1)]),
                         ["your latest decision on the PR isn't an approval"])
        s = snap([thread("T1", comment(1, ME))],
                 reviews=[review(ME, "APPROVED", "2026-01-02T00:00:00Z", commit=HEAD)])
        self.assertEqual(self.blockers(s, [job("a", "T1", 1)]),
                         ["you already approved the current head"])

    def test_a_moved_head_holds(self):
        s = snap([thread("T1", comment(1, ME))], head="h3")
        self.assertEqual(self.blockers(s, [job("a", "T1", 1)]),
                         ["the PR moved or closed after the follow-up ran"])


class ClosedPrTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        self.tmp = tempfile.TemporaryDirectory()
        patch = mock.patch.object(followup, "JOBS_DIR", Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def job(self, jid, status, pr="PR1"):
        followup.save_job({"id": jid, "status": status, "pr": {"id": pr}})

    def test_a_merged_pr_clears_every_open_job_not_just_queued_ones(self):
        for jid, status in (("q", "queued"), ("r", "ready"), ("f", "failed"),
                            ("p", "posted"), ("run", "running")):
            self.job(jid, status)
        self.job("other", "ready", pr="PR2")
        self.assertEqual(sorted(followup.cancel_for_pr("PR1", "MERGED")), ["f", "q", "r"])
        jobs = {j["id"]: j for j in followup.all_jobs()}
        self.assertEqual((jobs["r"]["status"], jobs["r"]["cleared"]), ("cleared", "the PR merged"))
        self.assertEqual([jobs[k]["status"] for k in ("p", "run", "other")],
                         ["posted", "running", "ready"])

    def test_a_re_approval_payload_beside_the_jobs_is_not_a_job(self):
        self.job("abc", "ready")
        (followup.JOBS_DIR / "abc.reapprove.json").write_text('{"event": "APPROVE"}')
        self.assertEqual([j["id"] for j in followup.all_jobs()], ["abc"])
        self.assertEqual(followup.cancel_for_pr("PR1", "MERGED"), ["abc"])

    def test_open_jobs_on_prs_the_search_no_longer_returns_are_orphans(self):
        jobs = [{"id": "a", "status": "ready", "pr": {"id": "PR1"}},
                {"id": "b", "status": "posted", "pr": {"id": "PR2"}},
                {"id": "c", "status": "failed", "pr": {"id": "PR3"}},
                {"id": "d", "status": "running", "pr": {"id": "PR4"}}]
        self.assertEqual(followup.orphaned_prs(jobs, {"PR3": {}}), {"PR1"})


class NoReplyMenuTest(unittest.TestCase):
    def render(self, jobs):
        import io
        from contextlib import redirect_stdout
        from unittest import mock
        import swiftbar_plugin as menu
        e = {"url": "https://github.com/avetta/r/pull/1", "title": "t", "reason": "r",
             "why": "w", "color": "red", "jobs": jobs, "st": None, "approval": {}}
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(menu, "_org", return_value="avetta"), \
                mock.patch.object(menu, "_draft_actions"):
            menu.followup_block(e, {})
        return out.getvalue()

    def job(self, jid, reply_file):
        return {"id": jid, "status": "ready", "verdict": "addressed", "mechanical": True,
                "trigger": "pushed", "actor": "a", "path": "x.js", "line": 3,
                "url": "https://github.com/avetta/r/pull/1#discussion_r1", "my_comment": "nit",
                "report": f"/r/{jid}.md", "reply_file": reply_file, "pr": {"head": "h"}}

    def test_done_as_asked_offers_nothing_to_send(self):
        out = self.render([self.job("j1", None)])
        self.assertNotIn("Claude drafted", out)
        self.assertIn("--Read Claude's follow-up", out)

    def test_the_menu_never_posts_a_reply(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            reply = Path(tmp) / "j2.reply.md"
            reply.write_text("@a the check still misses zh_TW.\n\nDrafted with Claude 🤖\n")
            out = self.render([self.job("j1", None), {**self.job("j2", str(reply)), "verdict": "partly"}])
        self.assertIn("--Read Claude's follow-up and send its reply", out)
        for gone in ("param1=post", "Post", "Edit first", "Drafted reply"):
            self.assertNotIn(gone, out)
        self.assertIn("x.js:3 · code changed · partly | href=https://github.com/avetta/r/pull/1#discussion_r1", out)


class SendTests(unittest.TestCase):
    """The draft page's Send reply: followup.post with the hash of the text it showed."""

    def setUp(self):
        import tempfile
        from pathlib import Path
        self.tmp = tempfile.TemporaryDirectory()
        self.reply = Path(self.tmp.name) / "j.reply.md"
        self.reply.write_text("@a thanks, it's fixed in abc123.")
        self.job = {"id": "aaaaaaaaaaaa", "status": "ready", "trigger": "reply",
                    "reply_file": str(self.reply),
                    "pr": {"repo": "r", "number": 1, "title": "CONN-1: t", "url": "u"}}

    def tearDown(self):
        self.tmp.cleanup()

    def post(self, expect, job=None):
        from unittest import mock
        job = job or self.job
        ok = mock.Mock(returncode=0, stdout="OPEN")
        with mock.patch.object(followup, "load_job", return_value=job), \
                mock.patch.object(followup, "save_job"), \
                mock.patch.object(followup.notify, "banner") as banner, \
                mock.patch.object(followup.subprocess, "run", return_value=ok) as run:
            rc = followup.post(job["id"], expect)
        return rc, run, banner

    def test_the_shown_text_posts_with_its_footer(self):
        text = followup.postable_text(self.job)
        self.assertTrue(text.rstrip().endswith(followup.FOOTER))
        rc, run, _ = self.post(followup.text_sha(text))
        self.assertEqual(rc, 0)
        self.assertEqual(run.call_args_list[-1].args[0][:4], ["gh", "api", "-X", "POST"])
        self.assertEqual(self.reply.read_text(), text)

    def test_a_changed_reply_posts_nothing(self):
        sha = followup.text_sha(followup.postable_text(self.job))
        self.reply.write_text("@a something else")
        rc, run, banner = self.post(sha)
        self.assertEqual(rc, 1)
        run.assert_not_called()
        self.assertIn("changed after the page opened", banner.call_args.args[2])

    def test_an_agreeing_reply_on_your_own_pr_never_sends(self):
        job = {**self.job, "trigger": "answer", "verdict": "agree"}
        self.assertIn("the change isn't made yet", followup.unsendable(job))
        rc, run, banner = self.post(followup.text_sha(followup.postable_text(job)), job)
        self.assertEqual(rc, 1)
        run.assert_not_called()
        for verdict in ("answer", "push_back", "needs_you"):
            self.assertEqual(followup.unsendable({**job, "verdict": verdict}), "")

    def test_a_posted_reply_says_so(self):
        job = {**self.job, "status": "posted", "posted_url": "https://x"}
        self.assertEqual(followup.unsendable(job), "already posted")
        rc, run, banner = self.post("f" * 64, job)
        self.assertEqual(rc, 1)
        run.assert_not_called()
        self.assertEqual(banner.call_args.kwargs["href"], "https://x")


class OrgTest(unittest.TestCase):
    def test_the_owner_comes_from_the_pr_url_then_the_config(self):
        from unittest import mock
        self.assertEqual(followup.org_of({"url": "https://github.com/acme/api/pull/1"}), "acme")
        with mock.patch.object(followup.settings, "load", return_value={"org": "beta"}):
            self.assertEqual(followup.org_of({}), "beta")
            self.assertEqual(followup.reply_endpoint("api", 1, None), "repos/beta/api/issues/1/comments")
        self.assertIn("https://github.com/acme/api/commit/abc",
                      followup.reapproval_body("api", ["abc"], "acme"))



class ThreadPromptTests(unittest.TestCase):
    JOB = {"pr": {"repo": "processservice", "number": 915, "title": "t", "author": "kishor",
                  "url": "https://github.com/avetta/processservice/pull/915"},
           "trigger": "outdated", "actor": "kishor", "path": "a/B.scala", "line": 3,
           "my_comment": "Drop the case, and the line in the description.",
           "my_comment_url": "u", "thread": [{"author": "me", "body": "x"}],
           "arm_commit": "a" * 40, "head": "b" * 40}
    RNG = {"rebased": False, "commits": "c", "file_diff": "d", "stat": "s"}

    def test_the_prompt_carries_the_pr_description_and_the_accepted_outcome_rule(self):
        from pathlib import Path
        p = followup.build_prompt(self.JOB, self.RNG, Path("/clone"), "me",
                                  "No longer says the caller may not read it.")
        self.assertIn("No longer says the caller may not read it.", p)
        self.assertIn("judged against the description above", p)
        self.assertIn("names an outcome it would accept", p)
        without = followup.build_prompt(self.JOB, self.RNG, Path("/clone"), "me")
        self.assertIn("(empty or unavailable)", without)


if __name__ == "__main__":
    unittest.main()
