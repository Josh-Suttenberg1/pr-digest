"""Ready to approve: what your approval of someone else's PR waits on
(watcher/approval.py needs), whether Claude's follow-ups cover it (status), the red
row and popup that lead with it (triage/priority.py followup, watcher/__main__.py
hold_for_drafts), the menu's Approve (swiftbar_plugin.py followup_block), and the
click (watcher/followup.py approve)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import swiftbar_plugin as menu
from triage import priority as P
from watcher import __main__ as W
from watcher import approval as A
from watcher import followup

ME, AUTHOR = "Josh-Suttenberg1", "dknight-avetta"
URL = "https://github.com/avetta/processservice/pull/870"
NICK = {AUTHOR: "DaVinci"}
CR_ID = 5866691736
BLOCKING = "**Blocking:** nothing tests the 410 Gone paths."
NIT = "nit: rename this."


def rv(rid, state, at, commit="c1", author=ME):
    return {"id": rid, "state": state, "submitted_at": at, "body": "", "url": f"r/{rid}",
            "commit": commit, "author": author, "is_bot": False}


def thread(tid, body, cid, resolved=False, path="app/Routes.scala", line=203, reply=True):
    comments = [{"id": cid, "author": ME, "is_bot": False, "body": body,
                 "created_at": "2026-11-11T23:25:00Z"}]
    if reply:
        comments.append({"id": cid + 1, "author": AUTHOR, "is_bot": False, "body": "Done",
                         "created_at": "2026-11-12T14:00:00Z"})
    return {"id": tid, "resolved": resolved, "outdated": False, "path": path, "line": line,
            "comments": comments}


def snap(reviews=(), threads=(), head="c2", state="OPEN"):
    return {"id": "PR870", "kind": "others", "repo": "processservice", "number": 870,
            "title": "[CONN-2293] Retire three v1 reads", "url": URL, "state": state,
            "author": AUTHOR, "head": head, "reviews": list(reviews), "threads": list(threads),
            "issue_comments": [], "review_requests": [], "approved_by": []}


MY_CR = rv(CR_ID, "CHANGES_REQUESTED", "2026-11-11T23:25:28Z")
T_BLOCK = thread("T1", BLOCKING, 100)
T_NIT = thread("T2", NIT, 200, path="app/Other.scala", line=7)

PR = {"id": "PR870", "repo": "processservice", "number": 870, "url": URL, "author": AUTHOR,
      "title": "[CONN-2293] Retire three v1 reads"}


def cr_job(verdict="addressed", head="c2", status="ready", jid="cr1", at="2026-11-12T15:00:00Z"):
    return {"id": jid, "trigger": "change_request", "status": status, "verdict": verdict,
            "review_id": CR_ID, "head": head, "pr": PR, "actor": AUTHOR, "created_at": at,
            "triggers": ["pushed"]}


def t_job(tid="T1", arm=100, verdict="addressed", head="c2", status="ready", jid="t1",
          blocking=True):
    return {"id": jid, "trigger": "reply", "status": status, "verdict": verdict,
            "thread_id": tid, "arm_id": arm, "head": head, "pr": PR, "actor": AUTHOR,
            "blocking": blocking, "created_at": "2026-11-12T14:50:00Z", "my_comment": BLOCKING}


class NeedsTest(unittest.TestCase):
    def test_a_change_request_and_a_blocking_thread(self):
        n = A.needs(snap([MY_CR], [T_BLOCK, T_NIT]), ME)
        self.assertEqual((n["verb"], n["change_request"], n["head"]), ("approve", CR_ID, "c2"))
        self.assertEqual([(t["id"], t["arm_id"], t["blocking"], t["where"]) for t in n["threads"]],
                         [("T1", 100, True, "Routes.scala:203"), ("T2", 200, False, "Other.scala:7")])

    def test_resolved_threads_and_threads_without_you_dont_count(self):
        theirs = {**thread("T3", "a question", 300), "comments": [
            {"id": 300, "author": "mthomas46", "is_bot": False, "body": "?"}]}
        n = A.needs(snap([MY_CR], [thread("T1", BLOCKING, 100, resolved=True), theirs]), ME)
        self.assertEqual(n["threads"], [])

    def test_an_older_approval_is_a_reapproval_where_the_repo_wants_the_latest_push(self):
        older = snap([rv(1, "APPROVED", "2026-11-11T10:00:00Z", commit="c1")], [T_NIT])
        n = A.needs({**older, "last_push_required": True}, ME)
        self.assertEqual((n["verb"], n["change_request"], n["strict"]), ("reapprove", None, True))

    def test_an_older_approval_that_still_counts_needs_nothing(self):
        # A repo that counts any approval: yours on c1 still counts at c2, so there is
        # nothing to re-approve until your review is requested again.
        older = snap([rv(1, "APPROVED", "2026-11-11T10:00:00Z", commit="c1")], [T_NIT])
        self.assertIsNone(A.needs(older, ME))
        again = {**older, "review_requests": [{"reviewer": ME, "at": "2026-11-12T09:00:00Z"}]}
        self.assertEqual(A.needs(again, ME)["verb"], "reapprove")

    def test_nothing_to_approve(self):
        self.assertIsNone(A.needs(snap([rv(1, "APPROVED", "2026-11-12T10:00:00Z", "c2")],
                                       [T_BLOCK]), ME))
        self.assertIsNone(A.needs(snap([MY_CR], state="MERGED"), ME))
        self.assertIsNone(A.needs(snap([]), ME))
        self.assertIsNone(A.needs({**snap([MY_CR]), "author": ME}, ME))

    def test_your_latest_decision_counts(self):
        later = rv(2, "APPROVED", "2026-11-12T00:00:00Z", commit="c1")
        n = A.needs({**snap([MY_CR, later], [T_BLOCK]), "last_push_required": True}, ME)
        self.assertEqual((n["verb"], n["change_request"]), ("reapprove", None))


class StatusTest(unittest.TestCase):
    def setUp(self):
        self.needs = A.needs(snap([MY_CR], [T_BLOCK, T_NIT]), ME)

    def test_ready_when_the_change_request_and_blocking_comment_are_addressed(self):
        st = A.status(self.needs, [cr_job(), t_job()])
        self.assertTrue(st["ready"])
        self.assertEqual((st["label"], st["what"], st["why"]),
                         ("Ready to approve", "your blocking comment and change request", ""))

    def test_a_nit_not_addressed_doesnt_hold_it_back(self):
        st = A.status(self.needs, [cr_job(), t_job(),
                                   t_job("T2", 200, "not_addressed", jid="t2", blocking=False)])
        self.assertTrue(st["ready"])

    def test_the_change_request_must_be_judged_on_the_current_head(self):
        st = A.status(self.needs, [cr_job(head="c1"), t_job()])
        self.assertFalse(st["ready"])
        self.assertEqual(st["why"], "the author pushed after Claude checked your change request")

    def test_a_partly_addressed_change_request(self):
        st = A.status(self.needs, [cr_job("partly"), t_job()])
        self.assertEqual(st["why"], "Claude found your change request partly addressed")

    def test_the_newest_change_request_job_decides(self):
        old = cr_job("partly", jid="cr0", at="2026-11-12T13:00:00Z")
        self.assertTrue(A.status(self.needs, [old, cr_job(), t_job()])["ready"])

    def test_an_unanswered_blocking_comment(self):
        st = A.status(self.needs, [cr_job()])
        self.assertFalse(st["ready"])
        self.assertEqual(st["why"], "your comment on Routes.scala:203 has no answer yet")

    def test_a_job_armed_on_an_older_comment_of_yours_doesnt_count(self):
        st = A.status(self.needs, [cr_job(), t_job(arm=99)])
        self.assertFalse(st["ready"])

    def test_not_while_claude_is_still_checking(self):
        st = A.status(self.needs, [cr_job(status="running", verdict=None), t_job()])
        self.assertFalse(st["ready"])
        self.assertIn("Claude is still checking", st["why"])

    def test_a_posted_reply_still_counts(self):
        self.assertTrue(A.status(self.needs, [cr_job(status="posted"), t_job(status="posted")])["ready"])

    def test_nothing_to_say_without_follow_ups(self):
        self.assertIsNone(A.status(self.needs, []))
        self.assertIsNone(A.status(None, [cr_job()]))
        other = {**cr_job(), "pr": {**PR, "id": "OTHER"}}
        self.assertIsNone(A.status(self.needs, [other]))

    def test_with_nothing_blocking_every_answered_comment_must_be_addressed(self):
        n = A.needs({**snap([rv(1, "APPROVED", "2026-11-11T10:00:00Z", "c1")], [T_NIT]),
                     "last_push_required": True}, ME)
        nit = t_job("T2", 200, jid="t2", blocking=False)
        st = A.status(n, [nit])
        self.assertTrue(st["ready"])
        self.assertEqual((st["label"], st["what"]), ("Ready to re-approve", "your comment"))
        self.assertFalse(A.status(n, [{**nit, "verdict": "partly"}])["ready"])

    def test_body(self):
        self.assertEqual(A.body("processservice", "cd143ba822", "approve"),
                         "Approving, my review comments are addressed as of "
                         "[cd143ba](https://github.com/avetta/processservice/commit/cd143ba822)."
                         "\n\nDrafted with Claude 🤖")
        self.assertTrue(A.body("r", "abc1234", "reapprove").startswith("Reapproving,"))


class RowTest(unittest.TestCase):
    def ready(self):
        return A.status(A.needs(snap([MY_CR], [T_BLOCK]), ME), [cr_job(), t_job()])

    def test_the_row_leads_with_ready_to_approve(self):
        f = P.followup([cr_job(), t_job()], NICK, author=AUTHOR, approvals=1, required=2,
                       rerequested_at="2026-11-12T14:44:23Z", approval=self.ready())
        self.assertEqual(f["color"], P.RED)
        self.assertEqual(f["reason"], "DaVinci addressed your blocking comment and change "
                                      "request · ready to approve · 1 of 2 approvals")
        self.assertEqual(f["why"], "Why it's red: Claude found your blocking comment and change "
                                   "request addressed; approve from its follow-up page")
        self.assertTrue(f["approval"]["ready"])

    def test_mentions_still_show(self):
        mention = {"id": "m1", "trigger": "mention", "status": "ready", "pr": PR,
                   "actor": "mthomas46", "created_at": "2026-11-12T15:10:00Z"}
        f = P.followup([cr_job(), t_job(), mention], {**NICK, "mthomas46": "Mykal"},
                       author=AUTHOR, approval=self.ready())
        self.assertIn("ready to approve", f["reason"])
        self.assertIn("Mykal mentioned you", f["reason"])

    def test_not_ready_keeps_the_usual_row(self):
        st = A.status(A.needs(snap([MY_CR], [T_BLOCK]), ME), [cr_job("partly"), t_job()])
        f = P.followup([cr_job("partly"), t_job()], NICK, author=AUTHOR, approval=st)
        self.assertNotIn("Ready to", f["reason"])

    def test_a_dismissed_row_stays_dismissed(self):
        f = P.followup([cr_job(), t_job()], NICK, author=AUTHOR, approval=self.ready(),
                       dismissed_at="2026-11-13T00:00:00Z")
        self.assertIsNone(f["color"])

    def test_classify_carries_it_by_url(self):
        st = {"pr_url": URL, "author": AUTHOR, "title": "t", "bucket": "needs_you",
              "mine": ["CHANGES_REQUESTED", "c1"], "approvals": []}
        from datetime import datetime, timezone
        [e] = P.classify([], {"needs_you": [st]}, [cr_job(), t_job()], nick=NICK,
                         now=datetime(2026, 11, 12, 18, tzinfo=timezone.utc),
                         approvals={URL: self.ready()})
        self.assertTrue(e["reason"].startswith("DaVinci addressed"))
        self.assertIn("ready to approve", e["reason"])

    def test_the_popup_after_drafts_says_it_too(self):
        pending = {"PR870": {"pr": {**PR, "kind": "others"}, "events": [],
                             "rerequested_at": "", "since": "2026-11-12T15:00:00Z"}}
        needs = A.needs(snap([MY_CR], [T_BLOCK]), ME)
        [(_, color, reason, _, _)] = W.hold_for_drafts(
            [], pending, [cr_job(), t_job()], "2026-11-12T15:02:00Z", NICK, ME,
            needs={"PR870": needs})
        self.assertEqual(color, P.RED)
        self.assertTrue(reason.startswith("DaVinci addressed"))


class DraftApproveTest(unittest.TestCase):
    """Approve on a review you owe (swiftbar_plugin.py draft_approval)."""

    def line(self, draft, plain="c2", **status):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "x.md"
            path.write_text("draft")
            st = {**status, **({"draft": {"path": str(path), **draft}} if draft else {})}
            with mock.patch.object(menu, "review_status", return_value=st), \
                    mock.patch("review.post_review.plain_head", return_value=plain):
                return menu.draft_approval("api#1", "c2")

    def test_only_a_current_draft_with_nothing_to_raise_is_clickable(self):
        clean = {"current": True, "severity": "clean"}
        _, action, _, _ = self.line(clean)
        self.assertEqual((action["param2"], action["param4"]), ("--approve-draft", "c2"))
        for draft, kw, why in ((None, {}, "not reviewed yet"),
                               (clean, {"running": {}}, "Claude is still reviewing"),
                               ({**clean, "current": False}, {}, "the draft is for an older commit"),
                               ({**clean, "severity": "nits-only"}, {}, "read the draft's comments first"),
                               (clean, {"plain": ""}, "read the draft first")):
            with self.subTest(why):
                _, action, said, _ = self.line(draft, **kw)
                self.assertEqual((action, said), (None, why))

    def test_the_click_posts_through_the_pages_own_checks(self):
        from review import view_draft
        with mock.patch.object(view_draft, "run_review_link", return_value=(0, None)) as run:
            self.assertEqual(view_draft.main(["--approve-draft", "/d/x.md", "a" * 40, "b" * 64]), 0)
        self.assertIn("://approve-draft?", run.call_args[0][0])


class MenuTest(unittest.TestCase):
    def render(self, approval, st=None, findings=0, **job):
        jobs = [{**cr_job(), "report": "/r/cr.md"}, {**t_job(), "report": "/r/t.md", **job}]
        e = {"url": URL, "title": "t", "reason": "r", "why": "w", "color": P.RED,
             "jobs": jobs, "st": st, "approval": approval}
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(menu, "_org", return_value="avetta"), \
                mock.patch.object(menu, "_draft_actions"), \
                mock.patch.object(menu, "_new_findings", return_value=findings):
            menu.followup_block(e, NICK)
        return out.getvalue().splitlines()

    def approve(self, lines):
        [line] = [l for l in lines if l.startswith(("--Approve", "--**Approve", "--Re-approve"))]
        return line

    def test_approve_is_the_last_line_above_dismiss_and_runs_the_pages_command(self):
        st = A.status(A.needs(snap([MY_CR], [T_BLOCK]), ME), [cr_job(), t_job()])
        lines = self.render(st)
        line = self.approve(lines)
        self.assertTrue(line.startswith("--**Approve** | bash="))
        self.assertIn("bin/watcher param1=approve param2=PR870 param3=c2 param4=--verb param5=approve", line)
        self.assertIn("Posts on the PR: Approving, my review comments", line)
        self.assertEqual(lines[lines.index(line) + 1:][:2][0], "-----")
        self.assertTrue(lines[lines.index(line) + 2].startswith("--Dismiss"))

    def test_approve_is_grey_until_what_is_attached_is_read(self):
        st = A.status(A.needs(snap([MY_CR], [T_BLOCK]), ME), [cr_job(), t_job()])
        for kw, why in (({"reply_file": "/r/x"}, "read the drafted reply first"),
                        ({"findings": 2}, "read the 2 new findings first")):
            with self.subTest(why):
                line = self.approve(self.render(st, **kw))
                self.assertTrue(line.startswith(f"--Approve · {why} | "))
                self.assertNotIn("bash=", line)
        line = self.approve(self.render(None, st={"mine": ["APPROVED", "c1"]}))
        self.assertIn("your approval still counts", line)

    def test_the_follow_up_page_carries_approve_too(self):
        st = A.status(A.needs(snap([MY_CR], [T_BLOCK]), ME), [cr_job(), t_job()])
        # the row's link names only the page; its handler adds Approve (view_draft.approve_for)
        from unittest import mock
        from review import view_draft
        saved = {"prs": {"P": {"repo": "processservice", "number": 870, "approval": {}}}}
        with mock.patch("watcher.state.load", return_value=saved), \
                mock.patch.object(A, "status", return_value=st):
            ok = view_draft.approve_for("https://github.com/avetta/processservice/pull/870")
        self.assertEqual((ok["pr_id"], ok["head"], ok["verb"]), ("PR870", "c2", "approve"))

    def test_not_ready_says_why_and_approve_does_nothing(self):
        st = A.status(A.needs(snap([MY_CR], [T_BLOCK]), ME), [cr_job("partly"), t_job()])
        lines = self.render(st)
        self.assertFalse(any("param1=approve" in l or "--approve" in l for l in lines))
        self.assertTrue(self.approve(lines).startswith(
            "--Approve · Claude found your change request partly addressed | "))
        # on hover over the row, not as a line in its submenu
        self.assertIn("Not ready to approve: Claude found your change request partly addressed",
                      lines[0])
        self.assertFalse(any(l.startswith("--Not ready") for l in lines))

    def test_build_sections_holds_saved_needs_against_live_jobs(self):
        st = {"pr_url": URL, "author": AUTHOR, "title": "t", "bucket": "needs_you",
              "mine": ["CHANGES_REQUESTED", "c1"], "approvals": []}
        needs = A.needs(snap([MY_CR], [T_BLOCK]), ME)
        s = menu.build_sections({"reviews": {"needs_you": [st]}}, [cr_job(), t_job()],
                                nick=NICK, approval_needs={URL: needs})
        [e] = s["followups"]
        self.assertTrue(e["approval"]["ready"])


class ApproveClickTest(unittest.TestCase):
    CFG = {"me": ME, "org": "avetta", "watcher": {"bots": []}}

    def click(self, current, jobs, head="c2"):
        posted, banners, cleared = [], [], []

        def run(args, **kw):
            posted.append(json.loads(Path(args[args.index("--input") + 1]).read_text()))
            return mock.Mock(returncode=0, stdout="https://github.com/r/870#pullrequestreview-9\n")

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(followup, "JOBS_DIR", Path(d)), \
                mock.patch("watcher.gh.token", return_value="t"), \
                mock.patch("watcher.gh.details", return_value={"PR870": current}), \
                mock.patch.object(followup, "all_jobs", return_value=jobs), \
                mock.patch.object(followup, "clear", lambda jid, why: cleared.append((jid, why))), \
                mock.patch.object(followup.subprocess, "run", run), \
                mock.patch.object(followup.notify, "banner",
                                  lambda *a, **k: banners.append(a)):
            rc = followup.approve("PR870", head, self.CFG)
        return rc, posted, banners, cleared

    def test_posts_the_approval_on_the_head_and_clears_the_follow_ups(self):
        rc, posted, banners, cleared = self.click(snap([MY_CR], [T_BLOCK]), [cr_job(), t_job()])
        self.assertEqual(rc, 0)
        self.assertEqual(posted, [{"commit_id": "c2", "event": "APPROVE",
                                   "body": A.body("processservice", "c2", "approve")}])
        self.assertEqual(sorted(cleared), [("cr1", "you approved the PR"),
                                           ("t1", "you approved the PR")])
        self.assertEqual(banners[0][0], "✅ Approved")

    def test_nothing_posts_when_the_author_pushed_since(self):
        rc, posted, banners, _ = self.click(snap([MY_CR], [T_BLOCK], head="c3"),
                                            [cr_job(), t_job()])
        self.assertEqual((rc, posted), (1, []))
        self.assertIn("pushed since", banners[0][2])

    def test_nothing_posts_when_it_is_no_longer_ready(self):
        rc, posted, banners, _ = self.click(snap([MY_CR], [T_BLOCK]), [cr_job("partly"), t_job()])
        self.assertEqual((rc, posted), (1, []))
        self.assertEqual(banners[0][2], "Claude found your change request partly addressed")


class StaleVerdictTest(unittest.TestCase):
    def test_a_follow_up_your_approval_already_answered_doesnt_make_a_new_one_due(self):
        needs = {"pr_id": "P", "repo": "r", "number": 1, "url": "u", "head": "h3",
                 "verb": "reapprove", "change_request": None,
                 "threads": [{"id": "T1", "arm_id": 5, "blocking": False, "where": "x.scala"}],
                 "decided_at": "2026-11-12T17:14:30Z"}
        old = {"pr": {"id": "P"}, "trigger": "reply", "thread_id": "T1", "arm_id": 5,
               "status": "reapproved", "verdict": "addressed", "head": "h2",
               "created_at": "2026-11-12T17:14:00+00:00"}
        self.assertIsNone(A.status(needs, [old]))
        new = {**old, "status": "ready", "created_at": "2026-11-20T10:00:00+00:00"}
        self.assertTrue(A.status(needs, [old, new])["ready"])


if __name__ == "__main__":
    unittest.main()
