import tempfile
import unittest
from pathlib import Path
from unittest import mock

import swiftbar_plugin as menu
from review import view_draft
from watcher import gh, history as h

URL = "https://github.com/acme/api/pull/7"


def comment(id_, author, at, body, **kw):
    return {"id": id_, "author": author, "is_bot": False, "created_at": at, "body": body,
            "url": f"{URL}#c{id_}", "review_state": "COMMENTED", **kw}


def snapshot(**kw):
    pr = {"repo": "api", "number": 7, "url": URL, "author": "dev",
          "created_at": "2026-12-10T10:00:00Z",
          "history": [
              {"type": "PullRequestCommit", "id": "a" * 40, "at": "2026-12-15T10:00:00Z", "by": "dev",
               "text": "Fix it", "merge": False},
              {"type": "PullRequestCommit", "id": "b" * 40, "at": "2026-12-15T11:00:00Z", "by": "dev",
               "text": "Test it", "merge": False},
              {"type": "PullRequestCommit", "id": "c" * 40, "at": "2026-12-15T12:00:00Z", "by": "dev",
               "text": "Merge main", "merge": True}],
          "reviews": [
              {"id": 1, "state": "APPROVED", "submitted_at": "2026-12-12T10:00:00Z", "body": "Looks good.",
               "url": f"{URL}#r1", "author": "me", "is_bot": False},
              {"id": 2, "state": "CHANGES_REQUESTED", "submitted_at": "2026-12-13T10:00:00Z",
               "body": "**Decision:** Request changes\n**Clears with:** a test", "url": f"{URL}#r2",
               "author": "tank", "is_bot": False},
              {"id": 3, "state": "COMMENTED", "submitted_at": "2026-12-16T10:00:00Z", "body": "",
               "url": f"{URL}#r3", "author": "dev", "is_bot": False}],
          "issue_comments": [comment(8, "dev", "2026-12-16T10:00:05Z", "@tank Thanks, fixed.")],
          "threads": [{"id": "T1", "resolved": False, "resolved_by": None, "comments": [
              comment(4, "me", "2026-12-12T09:58:00Z", "nit: no test here"),
              comment(5, "dev", "2026-12-16T10:00:00Z", "Good catch, added.")]}],
          "review_requests": [
              {"id": "q1", "at": "2026-12-16T10:01:00Z", "by": "dev", "reviewer": "me"},
              {"id": "q2", "at": "2026-12-16T10:01:00Z", "by": "dev", "reviewer": "tank"}]}
    return {**pr, **kw}


class SaveTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def tick(self, pr, jobs=(), cleared=None):
        return h.record_tick([pr], list(jobs), cleared or {}, "2026-12-17T00:00:00Z", self.dir,
                             record=lambda *_: None)

    def test_reading_a_pr_twice_saves_each_event_once(self):
        self.assertGreater(self.tick(snapshot()), 8)
        self.assertEqual(self.tick(snapshot()), 0)

    def test_a_thread_resolved_before_the_first_read_has_no_known_time(self):
        pr = snapshot()
        pr["threads"][0].update(resolved=True, resolved_by="dev")
        self.tick(pr)
        self.assertNotIn("resolved", [e["kind"] for e in h.load("api", 7, self.dir)])

    def test_a_thread_resolved_later_is_recorded(self):
        self.tick(snapshot())
        pr = snapshot()
        pr["threads"][0].update(resolved=True, resolved_by="dev")
        self.assertEqual(self.tick(pr), 1)

    def test_the_tools_own_work_is_saved(self):
        job = {"id": "j", "finished_at": 1797970316, "verdict": "addressed",
               "pr": {"repo": "api", "number": 7, "url": URL}}
        self.tick(snapshot(), [job], {URL: "2026-12-16T12:00:00Z"})
        kinds = [e["kind"] for e in h.load("api", 7, self.dir)]
        self.assertIn("checked", kinds)
        self.assertIn("dismissed", kinds)

    def test_a_message_saved_cut_short_is_replaced_by_the_whole_one(self):
        pr = snapshot(issue_comments=[comment(8, "dev", "2026-12-16T10:00:05Z", "The start…")])
        self.tick(pr)
        n = len(h.load("api", 7, self.dir))
        pr["issue_comments"][0]["body"] = "The start and the end."
        self.assertEqual(self.tick(pr), 1)
        self.assertEqual(self.tick(pr), 0)
        events = h.load("api", 7, self.dir)
        self.assertEqual(len(events), n)
        self.assertEqual([e["text"] for e in events if e["id"] == "ic:8"], ["The start and the end."])

    def test_a_half_written_line_is_skipped(self):
        self.tick(snapshot())
        n = len(h.load("api", 7, self.dir))
        with h.path_of("api", 7, self.dir).open("a") as f:
            f.write('{"id": "x", "a')
        self.assertEqual(len(h.load("api", 7, self.dir)), n)


class TrailTest(unittest.TestCase):
    def steps(self, pr=None):
        return h.trail(h.from_snapshot(pr or snapshot(), True, ""), "me", "dev", {"tank": "Tank"})

    def test_it_tells_the_story_in_a_few_steps(self):
        self.assertEqual([(s["who"], s["what"], [m["text"] for m in s["messages"]]) for s in self.steps()], [
            ("dev", "opened the PR", []),
            ("You", "approved, with 1 comment", ["nit: no test here", "Looks good."]),
            ("Tank", "requested changes", ["**Decision:** Request changes\n**Clears with:** a test"]),
            ("dev", "pushed 2 commits", []),
            ("dev", "replied to you and Tank", ["Good catch, added.", "@tank Thanks, fixed."]),
            ("dev", "asked for your review", [])])

    def test_each_message_links_to_its_comment_and_says_who_it_answers(self):
        page = h.trail_html(self.steps())
        self.assertIn(f'<a class="open" href="{URL}#c5"', page)
        self.assertIn("to you", page)

    def test_comment_text_is_escaped(self):
        pr = snapshot(issue_comments=[comment(9, "dev", "2026-12-18T10:00:00Z", "<script>x</script>")])
        self.assertNotIn("<script>", h.trail_html(self.steps(pr)))

    def test_a_long_message_is_shown_whole(self):
        body = "word " * 200 + "\n\nSecond paragraph.\n\n- last point\n\nDrafted with Claude 🤖"
        page = h.trail_html(self.steps(snapshot(
            issue_comments=[comment(9, "dev", "2026-12-18T10:00:00Z", body)])))
        self.assertIn(("word " * 200).strip(), page)
        self.assertIn("Second paragraph.", page)
        self.assertIn("<li>last point</li>", page)
        self.assertNotIn("Drafted with", page)

    def test_a_long_message_folds_to_its_headline_and_a_short_one_does_not(self):
        long = "**Decision:** Request changes\n@tank **Clears with:** a [test](https://x.y/z) of `f`\n\nWhy."
        page = h._said_html(long)
        self.assertIn('<span class="short">Clears with: a test of f</span>', page)
        self.assertIn("Request changes", page.split("</summary>")[1])
        self.assertIn("Why.", page.split("</summary>")[1])
        self.assertNotIn("<details", h._said_html("LGTM"))

    def test_a_footer_alone_is_no_message(self):
        self.assertEqual(h.message("_Drafted with Claude 🤖_"), "")
        self.assertEqual(h.message("```\nx\n```\n\n*(Drafted with Claude 🤖)*"), "```\nx\n```")

    def test_the_rows_styling_stays_off_lists_inside_a_message(self):
        self.assertNotIn(".trail li", h.CSS)

    def test_older_steps_fold(self):
        step = {"at": "2026-12-16T10:00:00Z", "who": "a", "what": "b", "messages": [], "url": "", "tone": "plain"}
        self.assertIn("2 earlier steps", h.trail_html([step] * (h.SHOWN + 2)))
        self.assertNotIn("earlier", h.trail_html([step] * h.SHOWN))


class SnapshotTest(unittest.TestCase):
    def test_commits_and_state_changes_are_read(self):
        node = {"history": {"nodes": [
            {"__typename": "PullRequestCommit", "commit": {
                "oid": "a", "committedDate": "t", "message": "m" * 90 + "\n\nWhy",
                "parents": {"totalCount": 2}, "author": {"name": "Dev", "user": None}}},
            {"__typename": "MergedEvent", "id": "e", "createdAt": "t2", "actor": {"login": "x"}}]}}
        self.assertEqual(gh._history(node), [
            {"type": "PullRequestCommit", "id": "a", "at": "t", "by": "Dev", "text": "m" * 90, "merge": True},
            {"type": "MergedEvent", "id": "e", "at": "t2", "by": "x"}])


class PageTest(unittest.TestCase):
    def test_a_pr_has_one_page_the_check_then_its_reports_then_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp) / "a.md", Path(tmp) / "b.md"
            a.write_text("a"), b.write_text("b")
            jobs = [{"status": "ready", "report": str(a)}, {"status": "running"}]
            cfg = {"watcher": {"reports_dir": tmp}}
            with mock.patch.object(menu.settings, "load", return_value=cfg):
                def link(js, check=None):
                    return menu._page_link(URL, "ABC-1: t", js, check)
                self.assertEqual(link(jobs, {"report": str(b)}), view_draft.open_url(URL, b))
                self.assertEqual(link(jobs), view_draft.open_url(URL, a))
                self.assertEqual(link(jobs[1:]), "")
                joined = Path(tmp) / "api-7-responses.md"
                self.assertEqual(link(jobs + [{"status": "ready", "report": str(b)}]),
                                 view_draft.open_url(URL, joined))
                self.assertIn("ABC-1", joined.read_text())
            # the notification opens the page the row opens
            from watcher import __main__ as W, followup
            pr = {"id": "P", "kind": "others", "url": URL, "repo": "api", "number": 7, "title": "t"}
            check = {"id": "s", "pr": {"id": "P"}, "trigger": "settle", "status": "ready",
                     "report": str(b), "standing": {"label": "quick"}}
            with mock.patch.object(followup, "all_jobs", return_value=[check]):
                self.assertEqual(W.notification_href(pr, jobs, cfg, False), view_draft.open_url(URL, b))

    def test_a_bare_rerequest_opens_the_review_draft(self):
        from watcher import __main__ as W
        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "ABC-1-api.md"
            draft.write_text("x")
            pr = {"id": "P", "kind": "others", "url": URL, "repo": "api", "number": 7}
            with mock.patch("review.record.load", return_value={"draft": str(draft)}):
                self.assertEqual(W.notification_href(pr, [], {}, False), view_draft.open_url(URL, draft))

    def test_the_checks_page_carries_the_prs_mentions_and_replies(self):
        with tempfile.TemporaryDirectory() as tmp:
            m = Path(tmp) / "m.md"
            m.write_text("Sam asks about paging")
            base = {"pr": {"id": "P"}, "head": "h", "status": "ready"}
            check = {**base, "id": "s", "trigger": "settle", "report": f"{tmp}/s.md"}
            jobs = [check, {**base, "id": "m", "trigger": "mention", "actor": "sam", "report": str(m)},
                    {**base, "id": "r", "trigger": "reply", "reply_file": "/r"},
                    {**base, "id": "quiet", "trigger": "reply"},
                    {**base, "id": "old", "trigger": "reply", "reply_file": "/r", "status": "posted", "head": "g"},
                    {**base, "id": "other", "trigger": "mention", "pr": {"id": "Q"}}]
            with mock.patch("watcher.followup.all_jobs", return_value=jobs), \
                    mock.patch("watcher.followup.job_for_report", return_value=check):
                self.assertEqual([j["id"] for j in view_draft.page_jobs(Path(f"{tmp}/s.md"))], ["s", "m", "r"])
                self.assertIn("Sam asks about paging", view_draft.more_reports(Path(f"{tmp}/s.md")))

    def test_an_opened_page_carries_approve_only_when_ready(self):
        saved = {"prs": {"P": {"repo": "api", "number": 7, "approval": {}}}}
        for ready in (True, False):
            with mock.patch("watcher.state.load", return_value=saved), \
                    mock.patch("watcher.followup.all_jobs", return_value=[]), \
                    mock.patch("watcher.approval.status", return_value={"ready": ready, "verb": "approve"}):
                self.assertEqual(bool(view_draft.approve_for(URL)), ready)


if __name__ == "__main__":
    unittest.main()
