"""Copy PRs that need review: the message, the fields it reads, the button and the click."""

from __future__ import annotations

import contextlib
import io
import subprocess
import unittest
from datetime import datetime, timezone
from unittest import mock

import share_prs
import swiftbar_plugin as menu
from triage import mine

NOW = datetime(2026, 12, 28, 19, 0, tzinfo=timezone.utc)
NOTHING = {"commits": 0, "merges": 0, "base": ""}
NICK = {"plaxdan": "Woods", "josh-mills": "Prof", "aricWL": "Aric"}


def pr(n, **over):
    return {"repo": "ui", "number": n, "title": f"[ABC-{n}] thing {n}", "isDraft": False,
            "url": f"https://github.com/avetta/ui/pull/{n}", "ready_at": "",
            "created_at": "2026-12-20T19:00:00Z", "approvals": [], "reviewers": [],
            "blockers": [], "answered_change_requests": [], "last_push_required": False,
            "base_ref": "main", "head_ref": "b", "head_oid": "h", "ticket": {},
            "new_since": {r: NOTHING for r in over.get("reviewers", [])}, **over}


def approval(login, on_head=True):
    return {"author": login, "at": "2026-12-21T00:00:00Z", "on_head": on_head}


class MessageTest(unittest.TestCase):
    def test_longest_wait_first_without_drafts_and_thanks_under_each(self):
        text, html = share_prs.message([
            pr(1, created_at="2026-12-27T19:00:00Z"),
            pr(2, approvals=[approval("plaxdan")], reviewers=["plaxdan", "josh-mills", "new-hire"]),
            pr(3, isDraft=True)], NICK, 2, NOW)
        self.assertEqual(text, "\n".join([
            "These PRs of mine need a review, longest wait first:",
            "- ui#2: [ABC-2] thing 2 (up for review 8 days, needs 1 more approval)",
            "  https://github.com/avetta/ui/pull/2",
            "  - Thank you Woods, Prof and new-hire for already reviewing",
            "  - Since Woods, Prof and new-hire reviewed: nothing new pushed",
            "- ui#1: [ABC-1] thing 1 (up for review 1 day, needs 2 approvals)",
            "  https://github.com/avetta/ui/pull/1"]))
        self.assertIn('<a href="https://github.com/avetta/ui/pull/2">ui#2</a>', html)
        self.assertIn("<ul><li>Thank you Woods, Prof and new-hire for already reviewing</li><li>Since", html)
        self.assertEqual(html.count("Thank you"), 1)

    def test_titles_are_escaped_in_html(self):
        _, html = share_prs.message([pr(1, title="Use Set<A> & drop B")], NICK, 2, NOW)
        self.assertIn("Use Set&lt;A&gt; &amp; drop B", html)

    def test_the_wait_starts_when_it_left_draft(self):
        self.assertEqual(share_prs.waited(pr(1, ready_at="2026-12-28T18:00:00Z"), NOW),
                         "up for review since today")
        self.assertEqual(share_prs.waited(pr(1, created_at=""), NOW), "")

    def test_what_each_pr_needs(self):
        two = [approval("plaxdan"), approval("aricWL")]
        stale = [approval("plaxdan", False), approval("aricWL", False)]
        for row, want in (
                (pr(1, approvals=two), ""),
                (pr(1, approvals=stale), ""),
                (pr(1, approvals=stale, last_push_required=True),
                 "needs a fresh approval on the latest push"),
                (pr(1, approvals=two, blockers=[{"author": "aricWL"}]),
                 ""),
                (pr(1, blockers=[{"author": "aricWL"}]), ""),
                (pr(1, answered_change_requests=[{"author": "aricWL"}]),
                 "needs a re-review from Aric")):
            self.assertEqual(share_prs.needs(row, NICK, 2), want)

    def test_a_pr_that_needs_no_review_is_left_out(self):
        text, _ = share_prs.message([
            pr(1, approvals=[approval("plaxdan"), approval("aricWL")]),
            pr(2, blockers=[{"author": "aricWL"}]), pr(3)], NICK, 2, NOW)
        self.assertEqual([n for n in (1, 2, 3) if f"ui#{n}" in text], [3])

    def test_what_was_pushed_since_each_review(self):
        def since(work, **new):
            row = pr(1, reviewers=list(new), new_since={
                k: {"commits": c, "merges": m, "base": "b"} for k, (c, m) in new.items()})
            return share_prs.pushed_since(row, NICK, lambda row, base: work)
        self.assertEqual(since(False, plaxdan=(0, 2)),
                         ["Since Woods reviewed: only merged main, nothing new to review"])
        self.assertEqual(since(True, plaxdan=(0, 1)),
                         ["Since Woods reviewed: merged main, and the conflict fixes may need a look"])
        self.assertEqual(since(False, plaxdan=(1, 1)),
                         ["Since Woods reviewed: only whitespace changes, nothing new to review"])
        self.assertEqual(since(True, plaxdan=(1, 3), aricWL=(2, 3), kyler=(0, 0)), [
            "Since Woods reviewed: 1 new commit with real changes, needs a real review",
            "Since Aric reviewed: 2 new commits with real changes, needs a real review",
            "Since kyler reviewed: nothing new pushed"])

    def test_nothing_to_share(self):
        self.assertEqual(share_prs.message([pr(1, isDraft=True)], NICK), ("", ""))


class FieldsTest(unittest.TestCase):
    def test_reviewers_and_ready_at(self):
        def review(login, state, kind="User"):
            return {"author": {"login": login, "__typename": kind}, "state": state,
                    "submittedAt": "2026-12-21T00:00:00Z", "body": ""}
        a = mine.analyze({
            "reviewDecision": None, "reviewThreads": {"nodes": []}, "comments": {"nodes": []},
            "commits": {"nodes": []},
            "reviews": {"nodes": [review("josh-mills", "COMMENTED"), review("me", "COMMENTED"),
                                  review("copilot", "COMMENTED", "Bot"), review("aricWL", "PENDING"),
                                  review("plaxdan", "APPROVED"), review("josh-mills", "APPROVED")]},
            "timelineItems": {"nodes": [
                {"__typename": "ReadyForReviewEvent", "createdAt": "2026-12-03T00:00:00Z"},
                {"__typename": "ReadyForReviewEvent", "createdAt": "2026-12-10T00:00:00Z"},
                {"__typename": "ReviewRequestedEvent", "createdAt": "2026-12-11T00:00:00Z",
                 "requestedReviewer": {"login": "plaxdan"}}]}}, "me")
        self.assertEqual(a["reviewers"], ["josh-mills", "plaxdan"])
        self.assertEqual(a["ready_at"], "2026-12-10T00:00:00Z")


    def test_new_since_a_review(self):
        def commit(oid, day, parents=1):
            return {"oid": oid, "committedDate": f"2026-12-{day}T00:00:00Z",
                    "parents": {"totalCount": parents}}
        history = [commit("a", 10), commit("b", 12), commit("c", 14, 2), commit("d", 11)]
        def since(oid, day):
            return mine._new_since({"commit": {"oid": oid},
                                    "submittedAt": f"2026-12-{day}T12:00:00Z"}, history)
        self.assertEqual(since("d", 20), {"commits": 0, "merges": 0, "base": ""})
        # d is dated before the review but was pushed after it
        self.assertEqual(since("b", 13), {"commits": 1, "merges": 1, "base": "b"})
        # GitHub moved the review's commit forward to d; c's date still shows the merge
        self.assertEqual(since("d", 13), {"commits": 0, "merges": 1, "base": "b"})
        # a rebase dropped the reviewed commit
        self.assertEqual(since("gone", 11)["commits"], 1)


class ClickTest(unittest.TestCase):
    def click(self, cache, age, live=None, copy=None):
        """What a click copies, the banner title it shows, and whether it read GitHub."""
        fetch = mock.Mock(side_effect=live) if isinstance(live, Exception) else mock.Mock(return_value=live)
        with mock.patch.object(menu, "load_cache", return_value=cache), \
                mock.patch.object(menu, "cache_age", return_value=age), \
                mock.patch.object(menu, "_people", return_value=NICK), \
                mock.patch.object(menu, "_required_approvals", return_value=2), \
                mock.patch.object(menu.settings, "load", return_value={"me": "me"}), \
                mock.patch("triage.mine.mine_triage", fetch), \
                mock.patch("share_prs.copy", copy or mock.Mock()) as copied, \
                mock.patch("notify.banner") as banner:
            menu.copy_my_prs()
        text = copied.call_args.args[0] if copied.called else ""
        return text, banner.call_args.args[0], fetch.called

    def test_a_fresh_cache_is_used_as_is(self):
        text, title, fetched = self.click({"mine": [pr(1)]}, 10)
        self.assertIn("ui#1", text)
        self.assertEqual((title, fetched), ("Copied 1 PR", False))

    def test_a_stale_or_older_shaped_cache_reads_github(self):
        old = pr(1)
        del old["ticket"]
        for cache, age in (({"mine": [pr(1)]}, 9999), ({"mine": [old]}, 10), (None, None)):
            text, title, fetched = self.click(cache, age, live=[pr(2)])
            self.assertTrue(fetched)
            self.assertIn("ui#2", text)
            self.assertNotIn("ui#1", text)

    def test_a_failed_read_copies_nothing_and_says_so(self):
        text, title, _ = self.click({"mine": [pr(1)]}, 9999, live=mine.GhError("offline"))
        self.assertEqual((text, title), ("", "Couldn't copy your PRs"))

    def test_only_drafts_copies_nothing(self):
        self.assertEqual(self.click({"mine": [pr(1, isDraft=True)]}, 10)[:2], ("", "No PRs to share"))

    def test_a_refused_clipboard_raises(self):
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 1, "", "no pasteboard"))
        with self.assertRaisesRegex(RuntimeError, "no pasteboard"):
            share_prs.copy("a", "b", run=run)


class ButtonTest(unittest.TestCase):
    def drawn(self, rows):
        s = menu.build_sections({"me": "me", "reviews": {}, "mine": rows, "legacy": []}, [], now=NOW)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            menu.work_rows(s, {}, 2)
        return out.getvalue()

    def test_shown_only_when_a_pr_needs_a_review(self):
        base = {"threads_waiting": [], "unanswered_comments": [], "requested": [], "waiting": False}
        self.assertIn("param1=--copy-my-prs", self.drawn([pr(1, **base)]))
        self.assertNotIn("--copy-my-prs", self.drawn([pr(1, isDraft=True, **base)]))
        self.assertNotIn("--copy-my-prs", self.drawn(
            [pr(1, approvals=[approval("plaxdan"), approval("aricWL")], **base)]))


if __name__ == "__main__":
    unittest.main()
