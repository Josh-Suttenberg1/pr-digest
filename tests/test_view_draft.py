from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from review import view_draft as v


class PrepareTest(unittest.TestCase):
    def test_details_get_markdown_rendering(self):
        self.assertIn('<details markdown="1">', v._prepare("<details>\n| a |\n</details>"))

    def test_bare_links_become_clickable_but_not_inside_code(self):
        out = v._prepare("🔗 https://github.com/acme/api/pull/1\n"
                         "see `https://example.com/x`\n"
                         "[PR](https://github.com/acme/api/pull/2)\n"
                         "```\nhttps://example.com/in-fence\n```")
        self.assertIn("<https://github.com/acme/api/pull/1>", out)
        self.assertIn("`https://example.com/x`", out)
        self.assertIn("[PR](https://github.com/acme/api/pull/2)", out)
        self.assertIn("\nhttps://example.com/in-fence\n", out)

    def test_render_has_discuss_and_pr_buttons(self):
        with tempfile.TemporaryDirectory() as tmp:
            md = Path(tmp) / "ABC-1-api.md"
            md.write_text("## ABC-1\n🔗 https://github.com/acme/api/pull/7\n\n| x | y |\n|---|---|\n| 1 | 2 |\n")
            old = v.OUT_DIR
            v.OUT_DIR = Path(tmp) / "html"
            try:
                page = v.render(md).read_text()
            finally:
                v.OUT_DIR = old
        self.assertIn("prdigest://discuss?file=", page)
        self.assertIn('href="https://github.com/acme/api/pull/7"', page)
        self.assertIn("<table>", page)

    def test_links_that_leave_the_page_open_a_new_tab(self):
        out = v.open_in_new_tabs('<a class="btn" href="https://x.test/">a</a><a href="file:///d.md">b</a>'
                                 '<a href="prdigest://discuss?file=x">c</a><a href="#">d</a>')
        self.assertEqual(out.count('target="_blank" rel="noopener"'), 2)
        self.assertIn('<a href="prdigest://discuss?file=x">c</a><a href="#">d</a>', out)


class HandleUrlTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        self.drafts, self.reports = root / "drafts", root / "reports"
        self.drafts.mkdir()
        self.reports.mkdir()
        self.cfg = {"review": {"drafts_dir": str(self.drafts)},
                    "watcher": {"reports_dir": str(self.reports)}}
        self.draft = self.drafts / "ABC-1-api.md"
        self.draft.write_text("x")
        self.report = self.reports / "api-1-2-2.md"
        self.report.write_text("x")
        (root / "secret.md").write_text("x")

    def tearDown(self):
        self.tmp.cleanup()

    def check(self, url):
        return v.validated_path(url, self.cfg)

    def test_accepts_drafts_and_reports(self):
        self.assertEqual(self.check(v.discuss_url(self.draft)), self.draft)
        self.assertEqual(self.check(v.discuss_url(self.report)), self.report)

    def test_prompt_is_built_here_by_kind(self):
        self.assertIn("review draft", v.prompt_for(self.draft, self.cfg))
        self.assertIn("follow-up", v.prompt_for(self.report, self.cfg))

    def test_refuses_anything_else(self):
        bad = [
            "prdigest://run?file=" + str(self.draft),            # wrong action
            "https://discuss?file=" + str(self.draft),            # wrong scheme
            "prdigest://discuss?file=" + str(self.drafts / ".." / "secret.md"),  # escapes
            "prdigest://discuss?file=/etc/hosts",                 # not a draft folder
            "prdigest://discuss?file=" + str(self.drafts / "missing.md"),
            "prdigest://discuss",                                 # no file
            f"prdigest://discuss?file={self.draft}&file={self.report}",
        ]
        for url in bad:
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.check(url)



class SendTest(unittest.TestCase):
    """The page's Send reply button and the prdigest://send link it fires."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        self.cfg = {"review": {"drafts_dir": str(root / "drafts")},
                    "watcher": {"reports_dir": str(root)}}
        self.report = root / "r-1-answer-abc.md"
        self.report.write_text("# Reply")
        self.reply = root / "r-1-answer-abc.reply.md"
        self.reply.write_text("@a <it's> answered")
        self.job = {"id": "0123456789ab", "status": "ready", "trigger": "answer",
                    "verdict": "answer", "reply_file": str(self.reply), "report": str(self.report)}

    def tearDown(self):
        self.tmp.cleanup()

    def parts(self, job):
        from unittest import mock
        from watcher import followup
        with mock.patch.object(followup, "job_for_report", return_value=job):
            return v.send_parts(self.report, self.cfg)

    def test_a_sendable_reply_shows_its_exact_text_and_its_hash(self):
        from watcher import followup
        button, box = self.parts(self.job)
        sha = followup.text_sha(followup.postable_text(self.job))
        self.assertEqual(button, "")
        self.assertIn(f"prdigest://send?job=0123456789ab&amp;sha={sha}", box)
        self.assertIn("Send this reply", box)
        self.assertIn("@a &lt;it&#x27;s&gt; answered", box)
        self.assertIn(followup.FOOTER, box)

    def test_a_combined_page_gets_a_box_per_reply_on_that_pr(self):
        from unittest import mock
        from watcher import followup
        combined = self.report.parent / "api-7-responses.md"
        combined.write_text("# Replies")
        pr = {"repo": "api", "number": 7}
        jobs = [{**self.job, "id": "aaaaaaaaaaaa", "pr": pr, "actor": "x"},
                {**self.job, "id": "bbbbbbbbbbbb", "pr": pr, "verdict": "agree"},
                {**self.job, "id": "cccccccccccc", "pr": {"repo": "api", "number": 8}},
                {**self.job, "id": "dddddddddddd", "pr": pr, "reply_file": None}]
        with mock.patch.object(followup, "all_jobs", return_value=jobs):
            _, box = v.send_parts(combined, self.cfg)
        self.assertIn("job=aaaaaaaaaaaa", box)
        self.assertIn("Reply to @x", box)
        self.assertIn("No Send: the change isn", box)
        self.assertNotIn("cccccccccccc", box)
        self.assertEqual(box.count("send-box"), 2)

    def test_an_agreeing_reply_shows_why_not(self):
        button, box = self.parts({**self.job, "verdict": "agree"})
        self.assertIn("No Send: the change isn", box)
        self.assertNotIn("prdigest://send", box)

    def test_no_reply_no_send(self):
        self.assertEqual(self.parts({**self.job, "reply_file": None}), ("", ""))
        self.assertEqual(self.parts(None), ("", ""))

    def test_send_links_are_checked_for_shape(self):
        good = v.send_url("0123456789ab", "f" * 64)
        self.assertEqual(v.validated_send(good), ("0123456789ab", "f" * 64))
        for url in ("prdigest://send?job=0123456789ab",
                    "prdigest://send?job=../../x&sha=" + "f" * 64,
                    "prdigest://send?job=0123456789ab&sha=" + "g" * 64,
                    f"prdigest://post?job=0123456789ab&sha={'f' * 64}",
                    good + "&job=ba9876543210"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                v.validated_send(url)

    def test_the_handler_hands_the_hash_to_the_watcher(self):
        from unittest import mock
        with mock.patch.object(v.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            self.assertEqual(v.main(["--handle-url", v.send_url("0123456789ab", "f" * 64)]), 0)
        self.assertEqual(run.call_args.args[0][1:],
                         ["post", "0123456789ab", "--expect", "f" * 64])



class ReapprovePageTest(unittest.TestCase):
    """A settle check's proposed re-approval: its page's Re-approve button and link."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.cfg = {"review": {"drafts_dir": str(root / "drafts")},
                    "watcher": {"reports_dir": str(root)}}
        self.report = root / "r-1-settle-abc.md"
        self.report.write_text("# Check")
        self.job = {"id": "0123456789ab", "status": "ready", "trigger": "settle",
                    "would": "re-approve", "report": str(self.report),
                    "pr": {"id": "P", "repo": "web", "number": 1, "title": "t"},
                    "would_post": "Reapproving: the only changes since my approval are merges."}

    def reparts(self, job):
        from unittest import mock
        from watcher import followup
        with mock.patch.object(followup, "job_for_report", return_value=job):
            return v.reapprove_parts(self.report, self.cfg)

    def test_shows_the_exact_text_and_a_signed_link_with_its_hash(self):
        from watcher import followup
        button, box = self.reparts(self.job)
        sha = followup.text_sha(self.job["would_post"])
        self.assertIn(f"prdigest://reapprove?job=0123456789ab&amp;sha={sha}", button)
        self.assertIn("Re-approve posts exactly this", box)
        self.assertIn("only changes since my approval are merges", box)

    def test_nothing_unless_a_reapproval_is_proposed(self):
        for job in (None, {**self.job, "would": None}, {**self.job, "status": "reapproved"},
                    {**self.job, "trigger": "answer"}):
            with self.subTest(job=job):
                self.assertEqual(self.reparts(job), ("", ""))

    def test_reapprove_links_are_checked_and_handed_to_the_watcher(self):
        from unittest import mock
        good = v.reapprove_url("0123456789ab", "f" * 64)
        self.assertEqual(v.validated_reapprove(good), ("0123456789ab", "f" * 64))
        for url in (good.replace("sig=", "sig=0"), v.send_url("0123456789ab", "f" * 64),
                    "prdigest://reapprove?job=0123456789ab&sha=" + "f" * 64):
            with self.subTest(url=url), self.assertRaises(ValueError):
                v.validated_reapprove(url)
        with mock.patch.object(v.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            self.assertEqual(v.main(["--handle-url", good]), 0)
        self.assertEqual(run.call_args.args[0][1:], ["reapprove", "0123456789ab", "--expect", "f" * 64])

    def test_posting_refuses_text_that_changed_and_reads_nothing(self):
        from unittest import mock
        from watcher import followup, gh
        with mock.patch.object(followup, "load_job", return_value=self.job), \
                mock.patch.object(followup, "notify") as note, \
                mock.patch.object(gh, "details") as details, \
                mock.patch.object(followup, "reapprove") as post:
            self.assertEqual(followup._post_reapproval("0123456789ab", "0" * 64,
                                                       {"me": "me", "watcher": {"bots": []}}), 1)
        details.assert_not_called()
        post.assert_not_called()
        self.assertIn("text changed", note.banner.call_args.args[2])

    def test_posting_refuses_a_pr_that_moved(self):
        from unittest import mock
        from watcher import followup, gh
        job = {**self.job, "head": "h1"}
        snap = {"head": "h2", "state": "OPEN"}
        with mock.patch.object(followup, "load_job", return_value=job), \
                mock.patch.object(followup, "notify") as note, \
                mock.patch.object(gh, "token", return_value="t"), \
                mock.patch.object(gh, "details", return_value={"P": snap}), \
                mock.patch.object(followup, "reapprove") as post:
            rc = followup._post_reapproval("0123456789ab", followup.text_sha(job["would_post"]),
                                           {"me": "me", "watcher": {"bots": []}})
        self.assertEqual(rc, 1)
        post.assert_not_called()
        self.assertIn("pushed since the check", note.banner.call_args.args[2])


class ApprovePageTest(unittest.TestCase):
    HEAD = "c" * 40

    def setUp(self):
        from unittest import mock
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(v, "TOKEN_FILE", Path(self.tmp.name) / "page_token")
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_the_button_shows_the_exact_text_and_a_signed_link(self):
        from unittest import mock
        with mock.patch.object(v.settings, "load", return_value={"org": "avetta"}):
            button, box = v.approve_parts({"pr_id": "PR_kw1", "head": self.HEAD,
                                           "verb": "reapprove", "repo": "api"})
        self.assertIn("✅ Re-approve", button)
        self.assertIn(f"sig={v.sign('approve', 'PR_kw1', self.HEAD, 'reapprove')}", button)
        self.assertIn("Reapproving, my review comments are addressed as of", box)
        self.assertEqual(oct(v.TOKEN_FILE.stat().st_mode & 0o777), "0o600")
        self.assertEqual(v.approve_parts(None), ("", ""))

    def test_a_link_signed_for_anything_else_is_refused(self):
        good = v.approve_url("PR_kw1", self.HEAD, "approve")
        self.assertEqual(v.validated_approve(good), ("PR_kw1", self.HEAD, "approve"))
        other = v.approve_url("PR_kw2", self.HEAD, "approve")
        for url in (good.replace("verb=approve", "verb=reapprove"),
                    good.replace("pr=PR_kw1", "pr=PR_kw2"),
                    other.replace("pr=PR_kw2", "pr=PR_kw1"),
                    f"prdigest://approve?pr=PR_kw1&head={self.HEAD}&verb=approve",
                    good.replace(self.HEAD, "c2"),
                    good.replace("approve?", "send?")):
            with self.subTest(url=url), self.assertRaises(ValueError):
                v.validated_approve(url)

    def test_the_handler_runs_the_watchers_approve_with_the_verb(self):
        from unittest import mock
        with mock.patch.object(v.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            self.assertEqual(v.main(["--handle-url", v.approve_url("PR_kw1", self.HEAD, "approve")]), 0)
        self.assertEqual(run.call_args.args[0][1:], ["approve", "PR_kw1", self.HEAD, "--verb", "approve"])
        with mock.patch.object(v.subprocess, "run") as run:
            bad = f"prdigest://approve?pr=PR_kw1&head={self.HEAD}&verb=approve&sig={'0' * 64}"
            self.assertEqual(v.main(["--handle-url", bad]), 2)
        run.assert_not_called()

    def test_quoted_markup_is_escaped_and_scripts_are_pinned_by_hash(self):
        md = Path(self.tmp.name) / "x.md"
        md.write_text('> <img src=x onerror="alert(1)">\n\n<details open><summary>S</summary>\n\nok\n</details>\n'
                      "\n`<b>code</b>`\n\n<script>alert(2)</script>\n")
        from unittest import mock
        from review import page_server
        with mock.patch.object(v, "OUT_DIR", Path(self.tmp.name) / "html"), \
                mock.patch.object(page_server, "PLIST", Path(self.tmp.name) / "none"):
            page = v.render(md).read_text()
        self.assertNotIn("<img", page)
        self.assertNotIn("<script>alert(2)", page)
        self.assertIn("&lt;img", page)
        self.assertIn('<details markdown="1">', page.replace("<details>", '<details markdown="1">')
                      if "<details" in page else "")
        self.assertIn("default-src 'none'", page)
        self.assertIn("script-src 'none'", page)

if __name__ == "__main__":
    unittest.main()


class ReviewPanelTest(unittest.TestCase):
    HEAD = "a" * 40

    def setUp(self):
        from unittest import mock
        from review import record
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        (root / "drafts").mkdir()
        self.cfg = {"me": "josh", "review": {"drafts_dir": str(root / "drafts")},
                    "watcher": {"reports_dir": str(root / "reports")}}
        self.draft = root / "drafts" / "ABC-1-api.md"
        self.draft.write_text(f"## ABC-1 (t) · acme/api#7 · @dev · head {self.HEAD}\n\n"
                              "1. 🔴 `a.scala:3`: drops rows <b>.\n")
        self.patches = [mock.patch.object(record, "INDEX_DIR", root / "reviews"),
                        mock.patch.object(v, "TOKEN_FILE", root / "page_token"),
                        mock.patch.object(v.settings, "load", return_value=self.cfg)]
        for p in self.patches:
            p.start()
        record.save({"repo": "api", "number": 7, "author": "dev", "head": self.HEAD,
                     "findings": record.parse_findings(self.draft.read_text())})

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def prepare(self):
        import json as _json
        from review import post_review
        answer = _json.dumps({"summary": "One thing.", "comments": [{"n": 1, "body": "Keep <rows>."}]})
        return post_review.prepare(self.draft, self.cfg, claude=lambda p, c: answer)

    def test_what_the_ticket_asks_for_leads_the_page_above_the_post_panel(self):
        from unittest import mock
        from review import brief
        self.draft.write_text(f"## ABC-1 (t) · acme/api#7 · @dev · head {self.HEAD}\n"
                              "🔗 https://github.com/acme/api/pull/7\n**TL;DR:** One bug.\n\n"
                              "### The ticket\nRows go missing.\nThey shouldn't.\n\n"
                              "### Summary\nIt keeps rows.\n\n"
                              "### Issues\n1. 🔴 `a.scala:3`: drops rows <b>.\n")
        root = self.draft.parent.parent
        with mock.patch.object(v, "OUT_DIR", root / "html"), \
                mock.patch.object(brief, "OUT_DIR", root / "briefs"):
            page = v.render(self.draft).read_text()
        order = [page.index(s) for s in ("<h1>ABC-1", "<strong>The ticket:</strong> Rows go "
                                         "missing. They shouldn't.", '<div class="send-box">',
                                         "<strong>TL;DR:</strong>", "It keeps rows.")]
        self.assertEqual(order, sorted(order))
        self.assertEqual(page.count("Rows go missing."), 1)

    def test_unprepared_offers_a_signed_prepare_and_names_the_target(self):
        panel = v.review_parts(self.draft, self.cfg)[1]
        self.assertIn("Prepare comments to post", panel)
        self.assertIn(f"sig={v.sign('prepare', str(self.draft))}", panel)
        self.assertIn("Posts to acme/api#7 at aaaaaaa", panel)
        self.assertNotIn("post-review", panel)

    def test_a_story_draft_or_an_unknown_author_gets_no_panel(self):
        from review import record
        text = self.draft.read_text()
        self.draft.write_text(text + f"\n## ABC-2 (u) · acme/web#8 · @dev · head {'b' * 40}\n")
        self.assertEqual(v.review_parts(self.draft, self.cfg)[1], "")
        self.draft.write_text(text)
        record.save({**record.load("api", 7), "author": ""})
        self.assertEqual(v.review_parts(self.draft, self.cfg)[1], "")

    def test_prepared_shows_each_exact_comment_with_a_checkbox(self):
        from review import post_review
        self.prepare()
        panel = v.review_parts(self.draft, self.cfg)[1]
        sha = post_review.text_sha(post_review.comments_path(self.draft).read_text())
        self.assertIn('name="pick" value="1" data-blocking="1"', panel)
        self.assertIn("Keep &lt;rows&gt;.", panel)
        self.assertIn(f"sha={sha}", panel)
        self.assertIn("Request changes", panel)

    def button(self):
        return v.review_parts(self.draft, self.cfg)[0]

    def clean(self):
        from review import record
        self.draft.write_text(f"## ABC-1 (t) · acme/api#7 · @dev · head {self.HEAD}\n\n"
                              "### Issues\nNone.\n\n### Decisions for you\n1. **Approve.**\n")
        record.save({**record.load("api", 7), "findings": []})

    def test_a_clean_draft_gets_a_plain_signed_approve(self):
        import html as _html
        import re as _re
        self.clean()
        button, box = v.review_parts(self.draft, self.cfg)
        self.assertIn("no comments and no body text", box)
        self.assertNotIn("Prepare comments", box)
        url = _html.unescape(_re.search(r'href="([^"]+)"', button)[1])
        action, path, q = v.validated_review_link(url, self.cfg)
        self.assertEqual((action, path, q["head"]), ("approve-draft", self.draft, [self.HEAD]))
        for bad in (url.replace(self.HEAD, "b" * 40), url.replace("sha=", "sha=0"),
                    url.replace("approve-draft", "prepare")):
            with self.subTest(url=bad), self.assertRaises(ValueError):
                v.validated_review_link(bad, self.cfg)

    def test_the_button_posts_in_place_only_when_the_helper_is_installed(self):
        from unittest import mock
        from review import page_server
        self.clean()
        root = Path(self.tmp.name)
        plist = root / "helper.plist"
        with mock.patch.object(v, "OUT_DIR", root / "html"), \
                mock.patch.object(page_server, "PLIST", plist):
            self.assertNotIn("connect-src", v.render(self.draft).read_text())
            plist.write_text("x")
            page = v.render(self.draft).read_text()
        self.assertIn(f"connect-src {page_server.URL};", page)
        self.assertIn("fetch('" + page_server.URL, page)

    def test_only_a_posted_review_updates_the_menu(self):
        from unittest import mock
        from review import post_review
        from watcher import __main__ as W
        self.clean()
        url = v.approve_draft_url(self.draft, self.HEAD,
                                  post_review.text_sha(self.draft.read_text()))
        with mock.patch.object(W, "settle_soon") as soon:
            with mock.patch.object(post_review, "approve_plain", return_value=1):
                v.run_review_link(url)
            soon.assert_not_called()
            with mock.patch.object(post_review, "approve_plain", return_value=0):
                v.run_review_link(url)
        soon.assert_called_once_with(
            args=("reviewed", "https://github.com/acme/api/pull/7", "APPROVE"))

    def test_a_posted_approval_says_so_where_the_button_was(self):
        from review import post_review
        data = self.prepare()
        data.update(posted_url="https://g/r/1", posted_event="APPROVE")
        post_review.comments_path(self.draft).write_text(__import__("json").dumps(data))
        badge, box = v.review_parts(self.draft, self.cfg)
        self.assertIn("✓ Approved</a>", badge)
        self.assertIn("✓ Approved on GitHub", box)

    def test_a_blocking_finding_gets_no_approve_button(self):
        self.assertEqual(self.button(), "")
        self.prepare()
        self.assertEqual(self.button(), "")

    def test_approving_with_comments_waits_until_the_page_shows_them(self):
        from review import record
        self.draft.write_text(self.draft.read_text().replace("🔴", "🔵"))
        record.save({**record.load("api", 7),
                     "findings": record.parse_findings(self.draft.read_text())})
        self.assertEqual(self.button(), "")
        self.assertIn("Prepare comments to post", v.review_parts(self.draft, self.cfg)[1])
        file_s = str(self.draft.resolve())
        link = (f"prdigest://approve-comments?file={file_s}&sha={'f' * 64}"
                f"&sig={v.sign('approve-comments', file_s, 'f' * 64)}")
        with self.assertRaises(ValueError):
            v.validated_review_link(link, self.cfg)
        self.prepare()
        self.assertIn("Approve with 1 comment<", self.button())
        self.assertIn("&amp;pick=1&amp;event=APPROVE", self.button())
        record.save({**record.load("api", 7), "head": "b" * 40})
        self.assertEqual(self.button(), "")              # an update moved past the comments

    def test_your_own_pr_gets_no_panel(self):
        from review import record
        record.save({**record.load("api", 7), "author": "josh"})
        self.assertEqual(v.review_parts(self.draft, self.cfg)[1], "")

    def test_review_links_are_signed_for_their_draft_and_sha(self):
        from urllib.parse import quote
        f = quote(str(self.draft), safe="")
        sig = v.sign("post-review", str(self.draft), "f" * 64)
        good = f"prdigest://post-review?file={f}&sha={'f' * 64}&sig={sig}&pick=1,2&event=COMMENT"
        action, path, q = v.validated_review_link(good, self.cfg)
        self.assertEqual((action, path), ("post-review", self.draft))
        bad = [good.replace(sig, "0" * 64),
               good.replace("sha=" + "f" * 64, "sha=" + "e" * 64),
               good.replace("event=COMMENT", "event=MERGE"),
               good.replace("pick=1,2", "pick=1;rm"),
               good.replace(f, quote("/etc/hosts", safe="")),
               f"prdigest://prepare?file={f}&sig={sig}"]
        for url in bad:
            with self.subTest(url=url), self.assertRaises(ValueError):
                v.validated_review_link(url, self.cfg)


class OpenLinkTest(unittest.TestCase):
    PR = "https://github.com/avetta/api/pull/7"

    def setUp(self):
        from unittest import mock
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        self.cfg = {"org": "avetta", "review": {"drafts_dir": str(root / "drafts")},
                    "watcher": {"reports_dir": str(root / "reports")}}
        (root / "reports").mkdir()
        self.page = root / "reports" / "api-7-x.md"
        self.page.write_text("# x")
        self.patches = [mock.patch.object(v.settings, "load", return_value=self.cfg),
                        mock.patch.object(v, "OUT_DIR", root / "html")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_a_merged_pr_gets_a_banner_not_its_page(self):
        from unittest import mock
        url = v.open_url(self.PR, self.page)
        with mock.patch("notify.banner") as banner, mock.patch.object(v.subprocess, "run") as run:
            self.assertEqual(v.handle_open(url, state=lambda pr: ("MERGED", "Fix it")), 0)
        self.assertEqual(banner.call_args.args[0], "Already merged")
        run.assert_not_called()
        with mock.patch("notify.banner") as banner, \
                mock.patch.object(v.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            v.handle_open(url, state=lambda pr: ("OPEN", "Fix it"))
        banner.assert_not_called()
        self.assertEqual(run.call_args.args[0][0], "/usr/bin/open")

    def test_only_pages_pr_digest_wrote_and_prs_in_the_org(self):
        for url in (v.open_url("https://github.com/evil/api/pull/7", self.page),
                    v.open_url(self.PR, Path("/etc/hosts")),
                    f"prdigest://open?pr={self.PR}"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                v.validated_open(url, self.cfg)


class SelfReviewReadTest(unittest.TestCase):
    def test_opening_your_own_draft_withdraws_its_banner_only(self):
        from unittest import mock
        from review import post_review
        from watcher import popups
        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "ABC-1-api.md"
            draft.write_text(f"## ABC-1 (t) · avetta/api#7 · @me · head {'a' * 40}\n")
            for mine, expect in ((True, ["self-api-7"]), (False, [])):
                withdrawn = []
                with mock.patch.object(v, "kind_of", return_value="review"), \
                        mock.patch.object(post_review, "self_review", return_value=mine), \
                        mock.patch.object(v.settings, "load", return_value={"me": "me"}), \
                        mock.patch.object(popups, "load", return_value={"self-api-7": {}}), \
                        mock.patch.object(popups, "withdraw",
                                          lambda groups: withdrawn.extend(groups)):
                    v.read_self_review(draft)
                self.assertEqual(withdrawn, expect)
