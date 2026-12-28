import html
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from review import page_server, post_review, record
from review import story_approve as A
from review import story_rollup as R
from review import view_draft as v

HEADS = {"api": "a" * 40, "web": "b" * 40}
FOOT = "Drafted with Claude 🤖"

CLEAN = """## ABC-1 (t) · acme/{repo}#7 · @dev · head {head}

### Issues
None.

### Decisions for you
**Verdict: approve.** Nothing to fix. Proposed review body:

---
Reads well in {repo}.

""" + FOOT + """

---
"""

NIT = """## ABC-1 (t) · acme/{repo}#7 · @dev · head {head}

### Issues
1. 🟦 **Nit** · `docs/a.md:102` — **Docs** · Old wording.

### Decisions for you
**Verdict: approve.** One optional finding. Proposed review body:

---
One nit in {repo}.

""" + FOOT + """

---

1. **Post the nit?** Yes. Line 102 is outside the diff, so the comment goes on line 27:

---
**Comment 1 · Nit (docs):** Say <b>this</b> instead.

""" + FOOT + """

---
"""


class ProposedTest(unittest.TestCase):
    def test_the_drafts_own_text_label_and_anchor(self):
        self.assertEqual(A.proposed(NIT.format(repo="api", head=HEADS["api"])), {
            "summary": "One nit in api.",
            "comments": [{"n": 1, "severity": "nit", "path": "docs/a.md", "line": 27,
                          "body": "Nit (docs): Say <b>this</b> instead."}]})
        self.assertEqual(A.proposed(CLEAN.format(repo="web", head=HEADS["web"])),
                         {"summary": "Reads well in web.", "comments": []})

    def test_several_comments_are_matched_by_issue_number(self):
        text = ("### Issues\n1. 🟨 **Suggestion** · `a.py:1` — x\n2. 🟦 **Nit** · `b.py:2` — y\n\n"
                "### Decisions for you\n1. **Verdict: approve.** Body:\n\n---\nFine.\n---\n\n"
                "2. **Post issue 2?** Yes:\n\n---\nNit: y\n---\n\n"
                "3. **Post issue 1?** Yes:\n\n---\nSuggestion: x\n---\n")
        self.assertEqual([(c["n"], c["path"], c["body"]) for c in A.proposed(text)["comments"]],
                         [(1, "a.py", "Suggestion: x"), (2, "b.py", "Nit: y")])
        for bad in (text.replace("Post issue 1?", "Post the other?"),    # which finding?
                    text.replace("Post issue 1?", "Post issues 1 and 2?"),
                    text.replace("Nit: y", "Nit: same as comment 1")):   # posting renumbers
            with self.subTest(bad=bad):
                self.assertIsNone(A.proposed(bad))

    def test_only_an_approve_verdict_approves(self):
        for words, ok in (("**Verdict: approve.** Fine.", True),
                          ("**Verdict.** I recommend approving.", True),
                          ("**Verdict: request changes.** Then approve.", False),
                          ("**Verdict: comment.** Don't approve yet.", False),
                          ("**Verdict: comment.** Hold off on approving.", False)):
            with self.subTest(words=words):
                self.assertEqual(A.approves(f"### Decisions for you\n{words}\n"), ok)


class PageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.drafts, self.state = root / "drafts", root / "rollups"
        self.drafts.mkdir()
        self.cfg = {"org": "acme", "me": "josh", "review": {"drafts_dir": str(self.drafts)},
                    "watcher": {"reports_dir": str(root / "reports")}}
        self.plist = root / "helper.plist"
        self.plist.write_text("x")
        for p in (mock.patch.object(record, "INDEX_DIR", root / "index"),
                  mock.patch.object(v, "TOKEN_FILE", root / "token"),
                  mock.patch.object(v, "OUT_DIR", root / "html"),
                  mock.patch.object(R, "STATE", self.state),
                  mock.patch.object(page_server, "PLIST", self.plist),
                  mock.patch.object(v.settings, "load", return_value=self.cfg)):
            p.start()
            self.addCleanup(p.stop)
        self.members = [self.member("api", NIT), self.member("web", CLEAN)]
        self.page = self.drafts / "ABC-1-rollup.md"
        self.story()

    def member(self, repo, text):
        draft = self.drafts / f"ABC-1-{repo}.md"
        draft.write_text(text.format(repo=repo, head=HEADS[repo]))
        record.save({"repo": repo, "number": 7, "author": "dev", "head": HEADS[repo],
                     "findings": record.parse_findings(draft.read_text())})
        return {"pr": f"{repo}#7", "head": HEADS[repo], "draft": str(draft), "title": "t"}

    def story(self, verdict=R.AGREE, **st):
        R.save({"key": "ABC-1", "members": self.members, "left_out": [], "drafting": [],
                "result": {"verdict": verdict, "body": "", "heads": {
                    m["pr"]: m["head"] for m in self.members}}, **st})
        self.page.write_text("# x\n")

    def links(self, panel):
        return [html.unescape(x) for x in re.findall(r'data-link="([^"]+)"', panel)]

    def test_one_button_with_every_prs_exact_text_and_signed_link(self):
        button, panel = A.parts(self.page)
        self.assertIn("✅ Approve both PRs", button)
        for text in ("One nit in api.", "Reads well in web.", "Say &lt;b&gt;this&lt;/b&gt;",
                     "docs/a.md:27"):
            self.assertIn(text, panel)
        links = self.links(panel)
        self.assertEqual(len(links), 2)
        for link, m in zip(links, self.members):
            action, path, q = v.validated_review_link(link)
            self.assertEqual((action, str(path), q["event"]),
                             ("post-review", m["draft"], ["APPROVE"]))
        self.assertEqual(self.links(A.parts(self.page)[1]), links)   # reopening voids nothing

    def test_what_posts_is_what_the_page_showed(self):
        links, sent = self.links(A.parts(self.page)[1]), []

        def gh(args, lines=False):
            if args[:2] == ["pr", "view"]:
                repo = args[4].split("/")[1]
                return {"state": "OPEN", "headRefOid": HEADS[repo], "author": {"login": "dev"}}
            if args[2].endswith("/files"):
                return [{"filename": "docs/a.md", "patch": "@@ -26,1 +26,2 @@\n x\n+y"}]
            return []

        def run(cmd, **kw):
            sent.append(json.loads(Path(cmd[cmd.index("--input") + 1]).read_text()))
            return mock.Mock(returncode=0, stdout="https://g/r/1\n", stderr="")

        for link, pick in zip(links, ([1], [])):
            _, path, q = v.validated_review_link(link)
            with mock.patch("notify.banner"), \
                    mock.patch("watcher.followup.post_lock", return_value=mock.MagicMock()):
                self.assertEqual(post_review.post(path, pick, "APPROVE", q["sha"][0], self.cfg,
                                                  gh=gh, run=run), 0)
        self.assertEqual([s["event"] for s in sent], ["APPROVE", "APPROVE"])
        self.assertEqual(sent[0]["body"], f"One nit in api.\n\n{FOOT}")
        self.assertEqual(sent[0]["comments"], [{
            "path": "docs/a.md", "line": 27, "side": "RIGHT",
            "body": f"**Comment 1 · Nit (docs):** Say <b>this</b> instead.\n\n{FOOT}"}])
        self.assertEqual((sent[1]["body"], sent[1]["comments"]),
                         (f"Reads well in web.\n\n{FOOT}", []))
        button, panel = A.parts(self.page)
        self.assertIn("✓ Approved both PRs", button)
        self.assertEqual(self.links(panel), [])

    def test_a_pr_already_approved_leaves_only_the_rest(self):
        A.parts(self.page)
        path = post_review.comments_path(Path(self.members[1]["draft"]))
        path.write_text(json.dumps({**json.loads(path.read_text()), "posted_url": "https://g/r/2",
                                    "posted_event": "APPROVE"}))
        button, panel = A.parts(self.page)
        self.assertIn("Approve the 1 left", button)
        self.assertEqual(len(self.links(panel)), 1)

    def test_no_button_when_something_is_in_the_way(self):
        def blocked(why):
            button, panel = A.parts(self.page)
            self.assertEqual(button, "")
            self.assertIn(why, panel)
            self.assertNotIn("<script>", panel)
        self.story(R.DISAGREE)
        blocked("these PRs disagree")
        self.story(drafting=[{"pr": "x#1", "title": "t"}])
        blocked("still being drafted")
        self.story()
        self.plist.unlink()
        blocked("isn&#x27;t installed")
        self.plist.write_text("x")
        self.member("api", NIT.replace("🟦 **Nit**", "🟥 **Blocking**"))
        blocked("open blocking finding")
        self.member("api", NIT.replace("Verdict: approve", "Verdict: request changes"))
        blocked("propose approving")
        self.member("api", NIT)
        record.save({**record.load("api", 7), "head": "c" * 40})
        blocked("older commit")
        record.save({**record.load("api", 7), "author": "josh"})
        blocked("your own PR")

    def test_without_an_agreeing_check_the_panel_says_so(self):
        self.assertNotIn("No contract check", A.parts(self.page)[1])
        self.story(R.UNCLEAR)
        button, panel = A.parts(self.page)
        self.assertTrue(button)
        self.assertIn("No contract check has said these PRs agree", panel)

    def test_the_page_may_run_the_script_and_reach_only_the_helper(self):
        page = v.render(self.page).read_text()
        self.assertIn('id="approve-story"', page)
        self.assertIn(f"connect-src {page_server.URL};", page)

    def test_an_approval_refreshes_its_storys_page(self):
        out = v.OUT_DIR / "ABC-1-rollup.html"
        A.refresh(Path("/elsewhere.md"))
        self.assertFalse(out.exists())
        A.refresh(Path(self.members[0]["draft"]))
        self.assertTrue(out.exists())


if __name__ == "__main__":
    unittest.main()
