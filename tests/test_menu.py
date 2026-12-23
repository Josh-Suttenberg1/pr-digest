from __future__ import annotations

import contextlib
import io
import re
import unittest
import unittest.mock

import swiftbar_plugin as menu
from triage import mine
from triage import priority as P

ME = "me-login"


def st(num, **kw):
    base = {"pr_url": f"https://github.com/acme/api/pull/{num}", "title": f"ABC-{num}: thing",
            "author": "dev", "reason": "not reviewed yet", "tags": [], "tier": 1}
    return {**base, **kw}


def legacy(num, sources=("Review requested",), author="dev", draft=False, repo="api"):
    return {"url": f"https://github.com/acme/{repo}/pull/{num}", "title": f"PR {num}",
            "author": author, "sources": list(sources), "draft": draft}


def mine_row(num, waiting, draft=False):
    return {"url": f"https://github.com/acme/web/pull/{num}", "title": f"Mine {num}",
            "repo": "web", "number": num, "isDraft": draft, "waiting": waiting,
            "blockers": [], "threads_waiting": [], "unanswered_comments": [],
            "approvals": [], "requested": [], "answered_change_requests": []}


class BuildSectionsTest(unittest.TestCase):
    def data(self, **kw):
        base = {"me": ME, "reviews": {"needs_you": [], "author": [], "well_approved": [],
                                      "done": [], "unreadable": []},
                "mine": [], "legacy": []}
        base["reviews"].update(kw.pop("reviews", {}))
        return {**base, **kw}

    def test_parked_reviews_are_not_owed_and_not_counted(self):
        parked = st(2, tier=menu.PARKED_TIER, tags=["CI failing: build", "waiting 3d"],
                    bucket="needs_you")
        s = menu.build_sections(self.data(reviews={"needs_you": [st(1, bucket="needs_you"),
                                                                 parked]}), [])
        self.assertEqual([e["url"] for e in s["owed"]], [st(1)["pr_url"]])
        self.assertEqual(s["count"], 0)      # a new review request (green) isn't counted
        self.assertEqual(s["title"], "✓")
        self.assertEqual([(e["color"], e["reason"]) for e in s["other"]],
                         [("low", "Parked · CI failing (build)")])

    def test_followups_are_one_row_per_pr_and_only_open_jobs_count(self):
        def job(pr_id, status, at="2026-01-01T00:00:00Z"):
            return {"id": f"{pr_id}{status}{at}", "status": status, "created_at": at,
                    "trigger": "reply", "actor": "dev", "my_comment": "x",
                    "pr": {"id": pr_id, "url": f"https://github.com/acme/api/pull/{pr_id}",
                           "title": f"ABC-{pr_id}: thing", "author": "dev"}}
        jobs = [job(1, "ready"), job(1, "ready", "2026-01-03T00:00:00Z"),
                job(2, "running"), job(3, "failed"), job(4, "posted")]
        data = self.data(mine=[mine_row(5, True), mine_row(6, False)])
        s = menu.build_sections(data, jobs)
        urls = [e["url"] for e in s["followups"]]
        self.assertEqual(sorted(urls), [f"https://github.com/acme/api/pull/{n}" for n in (1, 2, 3)])
        one = next(e for e in s["followups"] if e["url"].endswith("/1"))
        self.assertEqual(len(one["jobs"]), 2)
        self.assertEqual(one["waiting_since"], "2026-01-01T00:00:00Z")   # the longest wait
        # every follow-up is red, blocking thread or not: someone is waiting on you
        self.assertEqual(s["count"], 3 + 1)      # three follow-ups, one PR of mine
        self.assertEqual(s["title"], "🔴4")

    def test_dismissed_pr_of_mine_loses_its_dot_until_new_activity(self):
        row = mine_row(5, True)
        row["blockers"] = [{"author": "dev", "at": "2026-01-02T00:00:00Z"}]
        data = self.data(mine=[row])
        hidden = menu.build_sections(data, [], {row["url"]: "2026-01-02T00:00:00Z"})
        [listed] = hidden["mine"]                  # still listed under Your PRs ...
        self.assertTrue(listed["dismissed"])
        self.assertIsNone(listed["color"])
        self.assertEqual(hidden["count"], 0)       # ... but no longer counted
        self.assertEqual(hidden["title"], "✓")
        row["threads_waiting"] = [{"last_author": "dev", "author": "dev", "kind": "nit",
                                   "last_at": "2026-01-05T00:00:00Z"}]
        back = menu.build_sections(data, [], {row["url"]: "2026-01-02T00:00:00Z"})
        self.assertEqual(back["mine"][0]["color"], "red")
        self.assertEqual(back["count"], 1)

    def test_every_search_hit_lands_somewhere_with_a_reason(self):
        data = self.data(
            reviews={"well_approved": [st(1, reason="2 approvals, no change requests",
                                          bucket="well_approved")],
                     "author": [st(2, reason="you commented; no new commits", bucket="author")]},
            mine=[mine_row(9, False, draft=True)],
            legacy=[legacy(1), legacy(2), legacy(3, draft=True),
                    legacy(4, sources=("Assigned to you",)),
                    legacy(9, author=ME, repo="web"), legacy(7)])
        s = menu.build_sections(data, [])
        by_url = {e["url"]: e["reason"] for e in s["other"]}
        self.assertEqual(by_url["https://github.com/acme/api/pull/1"],
                         "dev opened it · 0 approvals, no change requests")
        self.assertEqual(by_url["https://github.com/acme/api/pull/2"],
                         "Waiting on dev to answer you · 0 of 2 approvals")
        self.assertEqual(by_url["https://github.com/acme/api/pull/3"],
                         "dev's GitHub draft, not ready for review")
        self.assertEqual(by_url["https://github.com/acme/api/pull/4"], "Not on you")
        self.assertNotIn("https://github.com/acme/web/pull/9", by_url)   # under Your PRs
        self.assertEqual([e["url"] for e in s["mine_drafts"]],
                         ["https://github.com/acme/web/pull/9"])
        self.assertIn("check this", by_url["https://github.com/acme/api/pull/7"])
        self.assertEqual(len(s["other"]), 5)   # no PR listed twice
        # Waiting on its author has no dot; the well-approved PR is ⚪ under Already 2+
        # approvals; the rest is ⚪ under Nothing needed.
        self.assertEqual([e["url"] for e in s["others_waiting"]],
                         ["https://github.com/acme/api/pull/2"])
        self.assertIsNone(s["others_waiting"][0]["color"])
        self.assertEqual([(e["url"], e["color"]) for e in s["approved"]],
                         [("https://github.com/acme/api/pull/1", "low")])
        self.assertTrue(all(e["color"] == "low" for e in s["nothing"]))
        self.assertEqual(len(s["nothing"]), 3)
        self.assertEqual(s["count"], 0)
        self.assertEqual(s["title"], "✓")    # ⚪ rows never count
        self.assertEqual([e["reason"] for e in s["other"]][:2],
                         ["Waiting on dev to answer you · 0 of 2 approvals",
                          "dev opened it · 0 approvals, no change requests"])

    def test_a_review_whose_draft_is_being_written_is_a_notification_not_nothing_needed(self):
        owed_st = st(1, bucket="needs_you", waiting_since="2026-01-01T00:00:00Z")
        data = self.data(reviews={"needs_you": [owed_st]}, legacy=[legacy(1)])
        s = menu.build_sections(data, [], drafts={owed_st["pr_url"]: {"state": None}})
        self.assertEqual(s["nothing"], [])
        [e] = s["owed"]
        self.assertTrue(e["drafting"])
        self.assertTrue(e["reason"].startswith("Claude is drafting your review · "))
        self.assertIsNone(e["color"])
        self.assertTrue(e["action"].endswith("(Claude is drafting it)"))
        self.assertEqual(s["older_reviews"]["rest"], [e])   # still listed with the reviews
        self.assertEqual(s["count"], 0)

    def test_other_prs_needs_you_mixes_follow_ups_and_reviews_by_severity(self):
        def job(pr_id, blocking):
            return {"id": f"j{pr_id}", "status": "ready", "created_at": "2026-01-01T00:00:00Z",
                    "trigger": "reply", "actor": "dev", "my_comment": "x", "blocking": blocking,
                    "pr": {"id": pr_id, "url": f"https://github.com/acme/api/pull/{pr_id}",
                           "title": f"ABC-{pr_id}: thing", "author": "dev"}}
        stale = st(3, bucket="needs_you", waiting_since="2020-01-01T00:00:00Z", approvals=[],
                   engaged=[])
        fresh = st(4, bucket="needs_you", waiting_since="2999-01-01T00:00:00Z")
        s = menu.build_sections(self.data(reviews={"needs_you": [fresh, stale]}),
                                [job(1, True), job(2, False)])
        self.assertEqual([(e["url"].rsplit("/", 1)[1], e["color"]) for e in s["others_needs"]],
                         [("1", "red"), ("2", "red"), ("3", "yellow"), ("4", "green")])
        # the fresh review is new: counted as new, not by its green dot
        self.assertEqual(s["title"], "🔴2 🟡1 🆕1")
        self.assertEqual([e["url"] for e in s["replies"]],
                         [st(1)["pr_url"], st(2)["pr_url"]])
        self.assertEqual(s["new_reviews"]["rest"], [next(e for e in s["owed"]
                                                         if e["url"] == fresh["pr_url"])])
        self.assertEqual([e["url"] for e in s["older_reviews"]["rest"]], [stale["pr_url"]])

    def test_well_approved_prs_get_their_own_submenu_above_nothing_needed(self):
        import contextlib
        import io
        data = self.data(
            reviews={"well_approved": [st(3, reason="2 approvals", bucket="well_approved",
                                          approvals=["a", "b"], requested=True)]},
            legacy=[legacy(4, sources=("Assigned to you",))])
        s = menu.build_sections(data, [])
        self.assertEqual([e["url"] for e in s["approved"]], [st(3)["pr_url"]])
        self.assertEqual([e["url"] for e in s["nothing"]], ["https://github.com/acme/api/pull/4"])
        self.assertEqual(s["approved"][0]["reason"],
                         "dev opened it · 2 approvals, no change requests"
                         " · GitHub still requests you")
        self.assertEqual(s["count"], 0)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                unittest.mock.patch.object(menu, "_reviews_on", return_value=False):
            menu.note_rows(s, {}, required=3)
        top = [x.split(" | ")[0] for x in out.getvalue().splitlines() if not x.startswith("--")]
        self.assertEqual(top[-2:], ["**Already 3+ approvals (1)**", "**Nothing needed (1)**"])

    def test_others_prs_split_between_action_and_notifications(self):
        import contextlib
        import io
        data = self.data(
            reviews={"needs_you": [st(1, bucket="needs_you")],
                     "author": [st(2, reason="you commented; no new commits", bucket="author",
                                   my_review=["2026-01-01T00:00:00Z", "abc"])],
                     "well_approved": [st(3, reason="2 approvals", bucket="well_approved",
                                          approvals=["a", "b"])]})
        s = menu.build_sections(data, [])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                unittest.mock.patch.object(menu, "_reviews_on", return_value=False):
            menu.work_rows(s, {})
            menu.note_rows(s, {})
        top = [re.sub(r"\x1b\[[0-9;]*m", "", x.split(" | ")[0])
               for x in out.getvalue().splitlines()
               if not x.startswith("--") and "Dismiss" not in x]
        # the review you owe has no arrival time, so it isn't new: Older reviews
        self.assertEqual(top[0], "**Older reviews (1)**")
        self.assertEqual(top[1], "🟢 api · First review · 0/2 · ABC-1 thing · dev")
        self.assertEqual(top[2], "**Waiting on their authors (1)**")
        self.assertTrue(any(x.startswith("--" + menu.NO_DOT + "api · Waiting on dev")
                            for x in out.getvalue().splitlines()))
        self.assertEqual(top[-1], "**Already 2+ approvals (1)**")
        nested = [x for x in out.getvalue().splitlines() if x.startswith("--⚪ ") and "pull/3" in x]
        self.assertEqual(len(nested), 1)        # the ⚪ row sits inside the submenu
        self.assertIn("href=https://github.com/acme/api/pull/3", nested[0])  # the row opens it
        self.assertNotIn("Open on GitHub", out.getvalue())

    def test_a_parked_review_in_nothing_needed_can_still_start_a_review(self):
        import contextlib
        import io
        parked = st(5, tier=menu.PARKED_TIER, tags=["CI failing: build"], bucket="needs_you",
                    head_sha="abc1234")
        s = menu.build_sections(self.data(reviews={"needs_you": [parked]}), [])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                unittest.mock.patch.object(menu, "_reviews_on", return_value=True), \
                unittest.mock.patch.object(menu, "review_status", return_value={}):
            menu.note_rows(s, {})
        lines = out.getvalue().splitlines()
        review = [x for x in lines if "Review with Claude" in x]
        self.assertEqual(len(review), 1)
        self.assertTrue(review[0].startswith("----Review with Claude"))   # inside the row
        self.assertIn("param2=api#5", review[0])
        self.assertTrue(any(x.startswith("----Open in Claude") for x in lines))

    def test_a_well_approved_pr_offers_no_review_run(self):
        import contextlib
        import io
        done = st(7, bucket="needs_you", head_sha="abc1234", tier=0)
        out = io.StringIO()
        draft = {"draft": {"current": False, "severity": "", "counts": "", "path": __file__}}
        with contextlib.redirect_stdout(out), \
                unittest.mock.patch.object(menu, "_reviews_on", return_value=True), \
                unittest.mock.patch.object(menu, "review_status", return_value=draft):
            menu.other_block({"url": done["pr_url"], "title": "t", "reason": "well approved",
                              "st": done}, {}, depth=1)
        lines = out.getvalue()
        self.assertIn("href=prdigest://open?", lines.splitlines()[0])
        self.assertIn("Draft: older commit", lines.splitlines()[0])
        self.assertIn("----Open PR | href=https://github.com/", lines)
        self.assertIn("----Open in Claude", lines)
        self.assertNotIn("Re-run review", lines)
        self.assertNotIn("Review with Claude", lines)

    def test_a_pr_you_approved_offers_no_review_draft(self):
        import contextlib
        import io
        approved = st(6, bucket="done", reason="you approved", head_sha="abc1234")
        s = menu.build_sections(self.data(reviews={"done": [approved]}), [])
        draft = {"draft": {"path": __file__, "current": False, "severity": "", "counts": ""}}
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                unittest.mock.patch.object(menu, "_reviews_on", return_value=True), \
                unittest.mock.patch.object(menu, "review_status", return_value=draft):
            menu.note_rows(s, {})
        lines = out.getvalue().splitlines()
        self.assertFalse(any("prdigest://" in x or "Re-run review" in x or "--open-claude" in x
                             for x in lines))
        self.assertTrue(any(x.startswith("----Open in Claude") for x in lines))

    def test_every_row_with_a_dot_requires_action_and_no_other_row_does(self):
        def job(pr_id, blocking):
            return {"id": f"j{pr_id}", "status": "ready", "created_at": "2026-01-01T00:00:00Z",
                    "trigger": "reply", "actor": "dev", "my_comment": "x", "blocking": blocking,
                    "pr": {"id": pr_id, "url": f"https://github.com/acme/api/pull/{pr_id}",
                           "title": f"ABC-{pr_id}: thing", "author": "dev"}}
        data = self.data(
            mine=[mine_row(20, True), mine_row(21, False)],
            reviews={"needs_you": [st(3, bucket="needs_you")],
                     "author": [st(4, reason="you commented; no new commits", bucket="author",
                                   my_review=["2026-01-01T00:00:00Z", "abc"])],
                     "well_approved": [st(5, reason="2 approvals", bucket="well_approved",
                                          approvals=["a", "b"])],
                     "done": [st(6, bucket="done", reason="you approved")]})
        s = menu.build_sections(data, [job(1, True), job(2, False)])
        work = (s["replies"] + s["yours"] + s["new_reviews"]["pod"] + s["new_reviews"]["rest"]
                + s["older_reviews"]["pod"] + s["older_reviews"]["rest"])
        self.assertTrue(any(e["color"] in P.COLORS for e in work))
        rest = s["waiting_others"] + s["approved"] + s["nothing"]
        self.assertFalse(any(e["color"] in P.COLORS for e in rest))   # dots only on work
        shown = work + rest
        urls = [e["url"] for e in shown]
        self.assertEqual(len(urls), len(set(urls)))            # each PR in one place
        self.assertEqual(sorted(urls), sorted(e["url"] for e in s["mine"] + s["mine_drafts"]
                                              + s["others_needs"] + s["others_waiting"]
                                              + s["approved"] + s["nothing"]))
        self.assertEqual(s["count"], sum(1 for e in work if e["color"] in P.COUNTED))

    def test_my_waiting_pr_is_not_repeated_in_everything_else(self):
        data = self.data(mine=[mine_row(9, True)], legacy=[legacy(9, author=ME, repo="web")])
        s = menu.build_sections(data, [])
        self.assertEqual(s["other"], [])
        self.assertEqual(s["count"], 1)
        self.assertEqual(s["mine"][0]["color"], "red")


def gql_comment(login, at, typename="User", body="x"):
    return {"author": {"login": login, "__typename": typename}, "createdAt": at,
            "body": body, "path": "A.scala", "url": f"u/{login}/{at}"}


def gql_pr(threads=(), reviews=(), comments=(), decision=None):
    return {"isDraft": False, "reviewDecision": decision,
            "commits": {"nodes": []},
            "reviewThreads": {"nodes": [{"isResolved": False, "isOutdated": False,
                                         "comments": {"nodes": list(t)}} for t in threads]},
            "reviews": {"nodes": list(reviews)},
            "comments": {"nodes": list(comments)}}


def plain(text: str) -> str:
    """A row without its ANSI color codes."""
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


class RowTextTest(unittest.TestCase):
    def row(self, repo="processservice", title="ABC-5: thing", **kw):
        return menu.row_text({"url": f"https://github.com/avetta/{repo}/pull/5", "title": title,
                              "color": "green", "reason": "x", "action": "First review",
                              "who": "Deepak", "approvals_n": 1, "required": 2, "age": "9d",
                              **kw})

    def test_the_row_reads_service_action_approvals_title_who_age(self):
        self.assertEqual(plain(self.row()), "🟢 PS · First review · 1/2 · ABC-5 thing · Deepak · 9d")
        for repo, short in (("process-domain", "PD"), ("adminservice", "Admin"),
                            ("scoringservice", "Scoring"), ("ui", "UI"),
                            ("workerbridgeservice", "WB"), ("authservice", "Auth"),
                            ("graphqlservice", "GQL"), ("communicationservice", "CS"),
                            ("translationservice", "TS"), ("util3", "util3")):
            self.assertTrue(plain(self.row(repo)).startswith(f"🟢 {short} · First review · "))
        # several leading keys all go: the title starts at its words
        # the first of several leading keys leads the title, with a count of the rest
        self.assertIn("· WS-1 +1 Read users ·", plain(self.row(title="[WS-1, WS-2] Read users")))
        self.assertIn("· WS-1 +1 Read users ·", plain(self.row(title="[ WS-1, WS-2 ] Read users")))
        # a key after a tag still leads, and isn't repeated in the words
        self.assertIn("· CONN-813 [INTERNAL REVIEW] Duplicate it ·",
                      plain(self.row(title="[INTERNAL REVIEW] CONN-813: Duplicate it")))
        # a title with no key leads with the PR number
        self.assertIn("· #5 Tidy the build ·", plain(self.row(title="Tidy the build")))
        # a title that is only a key falls back to the key
        self.assertIn("· ABC-5 ·", plain(self.row(title="ABC-5")))

    def test_the_approval_count_is_colored_by_how_close_it_is(self):
        self.assertIn("\x1b[31m0/2\x1b[0m", self.row(approvals_n=0))
        self.assertIn("\x1b[33m1/2\x1b[0m", self.row(approvals_n=1))
        self.assertIn("\x1b[32m2/2\x1b[0m", self.row(approvals_n=2))
        self.assertIn("\x1b[32m4 approved\x1b[0m", self.row(approvals_n=4))
        self.assertNotIn("/2", plain(self.row(approvals_n=None)))

    def test_a_colored_row_switches_swiftbar_to_ansi(self):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            menu.emit(self.row(), href="x")
        self.assertIn("ansi=true", out.getvalue())

    def test_a_long_title_is_cut_never_the_other_parts(self):
        text = plain(self.row(title="ABC-5: " + "word " * 40))
        self.assertTrue(text.startswith("🟢 PS · First review · 1/2 · ABC-5 word word"))
        self.assertTrue(text.endswith("… · Deepak · 9d"))

    def test_a_dismissed_row_says_so(self):
        self.assertIn("First review (dismissed)", plain(self.row(color=None, dismissed=True)))

    def test_a_row_without_an_action_shows_its_reason_and_keeps_a_dots_width(self):
        url = "https://github.com/acme/api/pull/5"
        plain_row = menu.row_text({"url": url, "title": "ABC-5: thing", "color": None,
                                   "reason": "Ready · 2 of 2 approvals"})
        self.assertEqual(plain(plain_row), menu.NO_DOT + "api · Ready · 2 of 2 approvals · ABC-5 thing")
        self.assertIn("\x1b[38;5;74mABC-5\x1b[0m thing", plain_row)   # the key is blue
        self.assertTrue(menu.NO_DOT[0].strip())     # leads with a non-whitespace blank


class MarkReviewedTest(unittest.TestCase):
    def test_a_reviewed_pr_moves_at_once_and_the_cache_keeps_its_age(self):
        import json
        import tempfile
        from pathlib import Path
        from watcher import __main__ as W
        with tempfile.TemporaryDirectory() as tmp, \
                unittest.mock.patch.object(menu, "state_dir", return_value=Path(tmp)), \
                unittest.mock.patch.object(W, "_refresh_menu"), \
                unittest.mock.patch.object(W, "settle", return_value=0) as settle, \
                unittest.mock.patch.object(W, "_refetch_menu") as refetch:
            cache = Path(tmp) / "cache.json"
            before = {"fetched_at": "x", "reviews": {"needs_you": [st(1), st(2)], "done": []}}
            cache.write_text(json.dumps(before))
            self.assertFalse(menu.mark_reviewed(st(1)["pr_url"], "COMMENT"))
            # A fetch that read GitHub before the review writes the old rows back.
            menu.set_marker()

            def fetch_ends(_):
                cache.write_text(json.dumps(before))
                menu.clear_marker()
            self.assertEqual(W.reviewed(st(1)["pr_url"], "APPROVE", {}, sleep=fetch_ends), 0)
            after = json.loads(cache.read_text())
        self.assertEqual(after["reviews"], {"needs_you": [st(2)], "done": [st(1)]})
        self.assertEqual(after["fetched_at"], "x")
        refetch.assert_called_once()
        settle.assert_called_once()


class StateDirTest(unittest.TestCase):
    def test_the_menu_and_the_watcher_share_one_state_folder(self):
        with unittest.mock.patch.dict(menu.os.environ, {"SWIFTBAR_PLUGIN_DATA_PATH": "/tmp/elsewhere"}):
            self.assertEqual(menu.state_dir(), menu.REPO_DIR / "state")


class MineAnalyzeTest(unittest.TestCase):
    def test_bot_only_thread_is_not_waiting_on_me(self):
        pr = gql_pr(threads=[[gql_comment("copilot-pull-request-reviewer", "2026-01-01T00:00:00Z",
                                          typename="Bot")]])
        self.assertEqual(mine.analyze(pr, ME)["threads_waiting"], [])

    def test_named_bot_in_config_is_ignored(self):
        pr = gql_pr(comments=[gql_comment("avettabot", "2026-01-02T00:00:00Z")])
        self.assertEqual(mine.analyze(pr, ME, {"avettabot"})["unanswered_comments"], [])
        self.assertEqual(len(mine.analyze(pr, ME)["unanswered_comments"]), 1)

    def test_bot_reply_after_my_answer_does_not_reopen_a_thread(self):
        pr = gql_pr(threads=[[gql_comment("dev", "2026-01-01T00:00:00Z"),
                              gql_comment(ME, "2026-01-02T00:00:00Z"),
                              gql_comment("some-app[bot]", "2026-01-03T00:00:00Z")]])
        self.assertEqual(mine.analyze(pr, ME)["threads_waiting"], [])

    def test_human_thread_waits_on_me(self):
        pr = gql_pr(threads=[[gql_comment(ME, "2026-01-01T00:00:00Z"),
                              gql_comment("dev", "2026-01-02T00:00:00Z")]])
        waiting = mine.analyze(pr, ME)["threads_waiting"]
        self.assertEqual([t["last_author"] for t in waiting], ["dev"])

    def test_change_request_is_on_me_until_i_rerequest_the_reviewer(self):
        review = {"author": {"login": "rev", "__typename": "User"},
                  "state": "CHANGES_REQUESTED", "submittedAt": "2026-01-02T00:00:00Z",
                  "body": "", "url": "r/1"}
        pr = gql_pr(reviews=[review], decision="CHANGES_REQUESTED")
        pr["timelineItems"] = {"nodes": [
            {"createdAt": "2026-01-01T00:00:00Z", "requestedReviewer": {"login": "rev"}}]}
        before = mine.analyze(pr, ME)
        self.assertEqual([b["author"] for b in before["blockers"]], ["rev"])
        pr["timelineItems"]["nodes"].append(
            {"createdAt": "2026-01-03T00:00:00Z", "requestedReviewer": {"login": "rev"}})
        after = mine.analyze(pr, ME)
        self.assertEqual(after["blockers"], [])
        self.assertEqual(after["answered_change_requests"][0]["rerequested_at"],
                         "2026-01-03T00:00:00Z")

    def test_bot_change_request_is_not_a_blocker(self):
        review = {"author": {"login": "scanner", "__typename": "Bot"},
                  "state": "CHANGES_REQUESTED", "submittedAt": "2026-01-01T00:00:00Z",
                  "body": "", "url": "r/1"}
        pr = gql_pr(reviews=[review], decision="CHANGES_REQUESTED")
        self.assertEqual(mine.analyze(pr, ME)["blockers"], [])


class StatusReportTest(unittest.TestCase):
    def test_every_menu_pr_gets_a_file_and_stale_ones_go(self):
        import tempfile
        from pathlib import Path

        import status_report
        mine_clear = mine_row(9, False)
        mine_clear["answered_change_requests"] = [
            {"author": "rev", "at": "2026-01-02T00:00:00Z", "url": "r/1",
             "rerequested_at": "2026-01-03T00:00:00Z"}]
        data = {"me": ME, "reviews": {"needs_you": [st(1, bucket="needs_you")], "author": [],
                                      "unreadable": [],
                                      "well_approved": [st(2, reason="2 approvals",
                                                           bucket="well_approved")],
                                      "done": []},
                "mine": [mine_clear], "legacy": []}
        sections = menu.build_sections(data, [])
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "gone#1.md").write_text("stale")
            status_report.write(sections, data, directory=d)
            names = sorted(p.name for p in d.glob("*.md"))
            self.assertEqual(names, ["api#1.md", "api#2.md", "index.md", "web#9.md"])
            web = (d / "web#9.md").read_text()
            self.assertIn("re-requested them at", web)
            self.assertIn("waiting on their re-review", web)
            self.assertIn("**Menu section:** Reviews you owe", (d / "api#1.md").read_text())
            self.assertIn("**Priority:** 🟢 green (on you, not urgent)", (d / "api#1.md").read_text())
            self.assertIn("[api#2](api#2.md)", (d / "index.md").read_text())


class ReviewStatusTest(unittest.TestCase):
    def test_draft_is_current_only_for_the_live_head(self):
        import json
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            old_index, old_state = menu.REVIEW_INDEX, menu.REVIEW_STATE
            menu.REVIEW_INDEX = menu.REVIEW_STATE = Path(tmp)
            try:
                (Path(tmp) / "api#1.json").write_text(json.dumps(
                    {"head": "abc1234def", "severity": "clean", "counts": {"nit": 0}}))
                self.assertTrue(menu.review_status("api#1", "abc1234def")["draft"]["current"])
                self.assertTrue(menu.review_status("api#1", "abc1234")["draft"]["current"])
                self.assertFalse(menu.review_status("api#1", "fff0000")["draft"]["current"])
                self.assertFalse(menu.review_status("api#1", "")["draft"]["current"])
            finally:
                menu.REVIEW_INDEX, menu.REVIEW_STATE = old_index, old_state

    def test_an_automatic_draft_in_progress_shows_running_with_no_review_button(self):
        import tempfile
        from pathlib import Path
        from review import auto_draft
        job = {"key": "api#1", "status": "running", "pid": 1, "kind": "full",
               "started_at": 0}
        lines = []
        with tempfile.TemporaryDirectory() as tmp, \
                unittest.mock.patch.object(menu, "REVIEW_INDEX", Path(tmp)), \
                unittest.mock.patch.object(menu, "REVIEW_STATE", Path(tmp)), \
                unittest.mock.patch.object(auto_draft, "load_job", return_value=job), \
                unittest.mock.patch.object(auto_draft, "_alive", return_value=True), \
                unittest.mock.patch.object(menu, "_reviews_on", return_value=True), \
                unittest.mock.patch.object(menu, "emit",
                                           side_effect=lambda t, **kw: lines.append(t)):
            self.assertTrue(menu.review_status("api#1", "abc")["running"]["auto"])
            menu._draft_actions("api#1", "abc", "https://github.com/acme/api/pull/1")
        self.assertEqual(lines, [])   # nothing to click: no Cancel, no Review with Claude

    def test_re_run_review_shows_only_for_a_stale_or_failed_draft(self):
        def items(status):
            lines = []
            with unittest.mock.patch.object(menu, "review_status", return_value=status), \
                    unittest.mock.patch.object(menu, "_reviews_on", return_value=True), \
                    unittest.mock.patch.object(menu, "emit",
                                               side_effect=lambda t, **kw: lines.append(t)):
                menu._draft_actions("api#1", "abc", "https://github.com/acme/api/pull/1")
            return [x.split(" |")[0] for x in lines]
        draft = {"current": True, "severity": "", "counts": "", "path": "/d.md"}
        self.assertEqual(items({"draft": draft}), ["--Open in Claude"])
        self.assertIn("--Re-run review", items({"draft": {**draft, "current": False}}))
        self.assertIn("--Re-run review", items({"draft": draft, "failed": "timeout"}))
        self.assertEqual(items({})[0], "--Review with Claude")


if __name__ == "__main__":
    unittest.main()


class SettleMenuTest(unittest.TestCase):
    """auto_settle in the menu: would-have rows in Done for you, acks off your rows."""

    def render(self, fn, *args):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            fn(*args)
        return buf.getvalue()

    def test_a_proposed_reapproval_is_your_row_not_done_for_you(self):
        j = {"id": "s1", "trigger": "settle", "status": "ready", "would": "re-approve",
             "summary": "Only merges", "report": "/r/s1.md", "actor": "dev",
             "triggers": ["pushed"], "merges_only": True,
             "merged_prs": [{"number": 64, "approvers": ["a", "b"], "approved": True}],
             "would_post": "Reapproving: the only changes since my approval are merges.",
             "finished_at": 1, "pr": {"id": "P1", "url": "https://github.com/acme/api/pull/1",
                                      "title": "ABC-1: t", "author": "dev"}}
        from datetime import datetime, timezone
        self.assertEqual(P.done_for_you([], [j], {}, datetime.now(timezone.utc)), [])
        e = P.followup([j], {}, author="dev", rerequested_at="2026-11-04T17:00:00Z")
        self.assertEqual(e["action"], "Re-approve")
        self.assertIn("dev re-requested your review", e["reason"])
        self.assertIn("dev only merged #64, no code of their own · Claude: ready to re-approve "
                      "(#64 approved there by a and b)", e["reason"])
        out = self.render(menu.followup_block, {**e, "url": j["pr"]["url"], "title": "ABC-1: t",
                                                 "st": {}}, {})
        self.assertIn("--Open PR", out)

    def test_acks_leave_your_row_and_show_as_would_have_cleared(self):
        row = {**mine_row(7, True), "threads_waiting": [
            {"thread_id": "T1", "url": "https://github.com/acme/web/pull/7#r2", "path": "a/B.scala",
             "last_author": "dev", "last_at": "2026-11-30T10:00:00Z", "kind": "nit",
             "bodies": [{"author": "dev", "body": "nit"}, {"author": ME, "body": "done"},
                        {"author": "dev", "body": "thanks!"}]}]}
        data = {"mine": [row], "reviews": {}, "me": ME}
        on = menu.build_sections(data, [], {}, 2, {}, settle={"mode": "shadow", "me": ME, "acks": {}})
        [e] = on["done"]
        self.assertEqual(e["reason"], "Would have cleared: dev's acknowledgement")
        out = self.render(menu.done_block, e, {})
        self.assertIn("--Would have cleared: dev · B.scala — “thanks!” and resolved the thread", out)
        self.assertIn("param2=k:https://github.com/acme/web/pull/7#r2", out)
        self.assertFalse(on["mine"][0]["row"]["waiting"])
        off = menu.build_sections(data, [], {}, 2, {})
        self.assertEqual(off["done"], [])
        self.assertTrue(off["mine"][0]["row"]["waiting"])
        dismissed = menu.build_sections(data, [], {}, 2, {}, settle={
            "mode": "shadow", "me": ME,
            "acks": {"https://github.com/acme/web/pull/7#r2": {"dismissed_at": 5}}})
        self.assertEqual(dismissed["done"], [])

    def test_a_check_in_a_follow_up_reads_plainly(self):
        j = {"trigger": "settle", "status": "ready", "actor": "dev", "triggers": ["commented"],
             "needs": ["T1 (top-level): pushback (keeping the 404)"],
             "responses": [{"trigger": "commented",
                            "body": "> 🤖 Written by AI.\n\n**Rev 3, after review.** Kept the 404."}]}
        # what the author said, minus the quoted preamble, and how much is left for you
        self.assertEqual(menu._response_text(j, {}),
                         'dev commented: "Rev 3, after review. Kept the 404." · 1 of your comments still open')
        pushed = {**j, "triggers": ["pushed"], "responses": [], "needs": []}
        self.assertEqual(menu._response_text(pushed, {}),
                         "dev pushed commits, no reply · Claude found it all addressed")

    def test_a_push_says_no_reply_and_counts_new_code_apart_from_open_comments(self):
        j = {"trigger": "settle", "status": "ready", "actor": "dev", "triggers": ["pushed"],
             "responses": [{"trigger": "pushed", "body": ""}],
             "needs": ["new change you haven't seen: a", "new change you haven't seen: b",
                       "T2 (Api.elm:4): not addressed"]}
        self.assertEqual(menu._response_text(j, {}),
                         "dev pushed commits, no reply · 1 of your comments still open "
                         "and 2 new changes to review")

    def test_a_merged_sub_pr_is_named_with_who_approved_it(self):
        j = {"trigger": "settle", "status": "ready", "actor": "dk", "triggers": ["pushed"],
             "responses": [{"trigger": "pushed", "body": ""}], "base": "b" * 40, "head": "f" * 40,
             "pr": {"url": "https://github.com/acme/web/pull/11"},
             "needs": ["new change you haven't seen: a"] * 7,
             "merged_prs": [{"number": 64, "title": "Move users to REST",
                             "url": "https://github.com/acme/web/pull/64",
                             "approvers": ["prof", "kyler"]}]}
        nick = {"dk": "DaVinci", "prof": "Prof", "kyler": "Kyler"}
        self.assertEqual(menu._response_text(j, nick),
                         "DaVinci pushed commits, no reply · 7 new changes to review "
                         "(#64 approved there by Prof and Kyler)")
        own = {**j, "own_commits": 2}
        self.assertTrue(menu._response_text(own, nick).startswith(
            "DaVinci pushed 2 commits of their own, no reply · 7 new changes"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            menu.response_row(j, nick, "https://github.com/acme/web/pull/11")
        lines = out.getvalue().splitlines()
        new_code = f"https://github.com/acme/web/pull/11/files/{'b' * 40}..{'f' * 40}"
        self.assertIn(f"href={new_code}", lines[0])   # the push opens only its new commits
        self.assertTrue(any(x.startswith("----🔧 Only the new commits") for x in lines))
        self.assertTrue(any(x.startswith("----↪︎ #64 Move users to REST · approved by Prof and Kyler")
                            and "href=https://github.com/acme/web/pull/64" in x for x in lines))

    def test_a_follow_up_row_opens_the_newest_reply_not_the_pr(self):
        pr = "https://github.com/acme/api/pull/1"
        push = {"trigger": "outdated", "created_at": "2026-12-18T09:00:00Z",
                "url": pr + "#discussion_r5", "pr": {"url": pr}}
        said = {"trigger": "settle", "created_at": "2026-12-18T08:00:00Z",
                "triggers": ["commented", "pushed"], "url": pr + "#issuecomment-9"}
        # a reply in words wins over a newer push
        self.assertEqual(menu.latest_reply_link([push, said], pr), pr + "#issuecomment-9")
        self.assertEqual(menu.latest_reply_link([], pr), pr)


class GitHubErrorTest(unittest.TestCase):
    def response(self, status, message, headers=None):
        r = unittest.mock.Mock(status_code=status, headers=headers or {}, text=message)
        r.json.return_value = {"message": message}
        return r

    def test_a_secondary_rate_limit_says_so_rather_than_blaming_the_token(self):
        import gh_prs
        r = self.response(403, "You have exceeded a secondary rate limit. Please wait.",
                          {"X-RateLimit-Remaining": "4800"})
        with self.assertRaises(gh_prs.DigestError) as err:
            gh_prs._raise_for_api_errors(r)
        self.assertIn("secondary rate limit", str(err.exception))
        self.assertNotIn("scope", str(err.exception))

    def test_a_plain_403_still_points_at_the_token(self):
        import gh_prs
        with self.assertRaises(gh_prs.DigestError) as err:
            gh_prs._raise_for_api_errors(self.response(403, "Resource not accessible"))
        self.assertIn("scope", str(err.exception))


class SectionTitleTest(unittest.TestCase):
    def test_a_title_is_bold_blue_and_never_a_bare_disabled_line(self):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            menu.section_title("Do now (2)")
        self.assertEqual(out.getvalue().strip(),
                         f"**Do now (2)** | color={menu.TITLE_COLOR} md=true")
