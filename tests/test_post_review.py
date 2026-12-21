from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from review import post_review as P
from review import record

HEAD = "a" * 40
DRAFT = f"""Reviewer: pr-reviewer · coworker review · 2026-11-30

## ABC-1 (t) · acme/api#7 · @dev · head {HEAD}
🔗 https://github.com/acme/api/pull/7

### Actions required
1. 🔴 `src/A.scala:10`: drops rows. *Fix:* keep them.
2. 🔵 `src/B.scala:99`: name. *Fix:* rename.
"""
CFG = {"me": "josh", "models": {"followup": "sonnet"}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.draft = root / "ABC-1-api.md"
        self.draft.write_text(DRAFT)
        self.patch = mock.patch.object(record, "INDEX_DIR", root / "reviews")
        self.patch.start()
        record.save({"repo": "api", "number": 7, "author": "dev", "head": HEAD,
                     "findings": record.parse_findings(DRAFT)})

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def prepared(self):
        answer = json.dumps({"summary": "Two things.", "comments": [
            {"n": 1, "body": "This drops rows; keep them."}, {"n": 2, "body": "Nit: rename."}]})
        return P.prepare(self.draft, CFG, claude=lambda prompt, cfg: answer)


class PrepareTest(Base):
    def test_prepare_writes_comments_tied_to_the_draft(self):
        data = self.prepared()
        self.assertEqual(data["head"], HEAD)
        self.assertEqual([c["n"] for c in data["comments"]], [1, 2])
        self.assertEqual(data["comments"][0]["path"], "src/A.scala")
        self.assertEqual(P.current(self.draft)["summary"], "Two things.")
        self.draft.write_text(DRAFT + "\n3. 🟡 `x:1`: new\n")
        self.assertIsNone(P.current(self.draft))         # the draft changed

    def test_a_self_review_is_never_prepared(self):
        record.save({**record.load("api", 7), "author": "josh"})
        with self.assertRaises(P.PostError):
            self.prepared()


class PayloadTest(unittest.TestCase):
    def test_anchorable_lines_come_from_the_hunks(self):
        patch = "@@ -1,2 +10,3 @@\n ctx\n-old\n+new\n+more\n@@ -50 +60 @@\n+x"
        self.assertEqual(P.anchorable({"f": patch})["f"], {10, 11, 12, 60})

    def test_comments_outside_the_diff_go_in_the_body(self):
        data = {"head": HEAD, "summary": "S.", "comments": [
            {"n": 1, "path": "a", "line": 10, "body": "in"},
            {"n": 2, "path": "b", "line": 5, "body": "out"},
            {"n": 3, "path": "a", "line": 11, "body": "not ticked"}]}
        body = P.payload(data, [1, 2], "REQUEST_CHANGES", {"a": {10, 11}})
        self.assertEqual(body["comments"], [{"path": "a", "line": 10, "side": "RIGHT",
                                             "body": f"**Comment 1:** in\n\n{P.FOOTER}"}])
        self.assertIn("**Comment 2:** (`b:5`) out", body["body"])
        self.assertTrue(body["body"].startswith("S."))
        self.assertTrue(body["body"].endswith(P.FOOTER))
        self.assertNotIn("not ticked", json.dumps(body))
        self.assertEqual(body["event"], "REQUEST_CHANGES")
        self.assertEqual(body["commit_id"], HEAD)

    def test_comments_are_numbered_from_start_and_lead_with_their_label(self):
        data = {"head": HEAD, "summary": "", "comments": [
            {"n": 2, "path": "a", "line": 10, "body": "Suggestion (pre-existing): use the helper."},
            {"n": 5, "path": "a", "line": 11, "body": "**Nit:** rename it."},
            {"n": 7, "path": "b", "line": 1, "body": "Blocking: out of the diff."}]}
        body = P.payload(data, [2, 5, 7], "COMMENT", {"a": {10, 11}}, start=4)
        self.assertEqual([c["body"].split("\n")[0] for c in body["comments"]],
                         ["**Comment 4 · Suggestion (pre-existing):** use the helper.",
                          "**Comment 5 · Nit:** rename it."])
        self.assertIn("**Comment 6 · Blocking:** (`b:1`) out of the diff.", body["body"])

    def test_references_resolve_to_posted_numbers_and_link_when_known(self):
        num = {3: 8, 4: 9}
        urls = {2: "https://x/r2", 9: "https://x/r9"}
        self.assertEqual(
            P.render("Same as {{comment:3}} and {{comment:4}}; see comment 2.", num, urls),
            "Same as comment 8 and [comment 9](https://x/r9); see [comment 2](https://x/r2).")
        self.assertEqual(P.render("Like {{comment:6}}.", num, urls), "Like a related point.")
        self.assertEqual(P.render("[comment 2](https://x/r2) stays.", num, urls),
                         "[comment 2](https://x/r2) stays.")

    def test_earlier_numbers_come_from_your_comments_and_review_bodies(self):
        mine = [{"body": "**Comment 1 · Nit:** a", "html_url": "u#discussion_r1"},
                {"body": "Unnumbered, from before.", "html_url": "u#discussion_r2"},
                {"body": "S.\n\n**Comment 2 · Blocking:** (`b:1`) c", "html_url": "u#pullrequestreview-3"},
                {"body": "Reply that mentions comment 7 later", "html_url": "u#discussion_r4"}]
        self.assertEqual(P.earlier(mine), {1: "u#discussion_r1", 2: "u#pullrequestreview-3"})

    def test_the_page_shows_placeholders_by_draft_number(self):
        self.assertEqual(P.shown("As in {{comment:2}}."), "As in comment [#2].")

    def test_a_bare_file_name_resolves_to_the_one_changed_file(self):
        lines = {"src/main/Foo.scala": {3}, "src/test/Bar.scala": {1}, "a/Dup.scala": {1},
                 "b/Dup.scala": {1}}
        self.assertEqual(P.resolve_path("Foo.scala", lines), "src/main/Foo.scala")
        self.assertEqual(P.resolve_path("Dup.scala", lines), "Dup.scala")     # ambiguous
        data = {"head": HEAD, "summary": "", "comments": [
            {"n": 1, "path": "Foo.scala", "line": 3, "body": "x"}]}
        self.assertEqual(P.payload(data, [1], "COMMENT", lines)["comments"][0]["path"],
                         "src/main/Foo.scala")

    def test_a_bare_approval_posts_the_summary_the_page_showed(self):
        body = P.payload({"head": HEAD, "summary": "S.", "comments": []}, [], "APPROVE", {})
        self.assertEqual(body["body"], f"S.\n\n{P.FOOTER}")
        self.assertEqual(body["comments"], [])


class PostBase(Base):
    def setUp(self):
        super().setUp()
        self.prepared()
        self.sha = P.text_sha(P.comments_path(self.draft).read_text())
        self.live = {"state": "OPEN", "headRefOid": HEAD, "author": {"login": "dev"}}

    mine: list = []
    posted: list = []

    def gh(self, args, lines=False):
        if args[0] == "pr":
            return self.live
        self.assertTrue(lines)       # --paginate prints one object per line
        path = args[2]
        if path.endswith("/files"):
            return [{"filename": "src/A.scala", "patch": "@@ -1 +10 @@\n+x"},
                    {"filename": "src/B.scala", "patch": "@@ -1 +99 @@\n+z"}]
        if "/reviews/" in path:
            return self.posted
        return [c for c in self.mine if path.endswith(c["kind"])]

    def post(self, picks=(1,), event="REQUEST_CHANGES", sha=None):
        runs = []

        def run(argv, **kw):
            runs.append(argv)
            return mock.Mock(returncode=0,
                             stdout="https://github.com/acme/api/pull/7#pullrequestreview-55\n")
        rc = P.post(self.draft, list(picks), event, sha or self.sha, CFG, gh=self.gh, run=run)
        posts = [a for a in runs if a[:4] == ["gh", "api", "-X", "POST"]]
        return rc, posts, runs


class PostTest(PostBase):
    def test_posts_exactly_the_ticked_comments_once(self):
        rc, posts, _ = self.post()
        self.assertEqual(rc, 0)
        [argv] = posts
        self.assertEqual(argv[4], "repos/acme/api/pulls/7/reviews")
        sent = json.loads(Path(argv[argv.index("--input") + 1]).read_text())
        self.assertEqual([c["line"] for c in sent["comments"]], [10])
        self.assertNotIn("rename", json.dumps(sent))
        saved = json.loads(P.comments_path(self.draft).read_text())
        self.assertEqual(saved["posted_picks"], [1])
        rc, posts, _ = self.post(sha=P.text_sha(P.comments_path(self.draft).read_text()))
        self.assertEqual((rc, posts), (1, []))           # already posted

    def test_numbers_follow_earlier_rounds_and_references_get_linked(self):
        data = json.loads(P.comments_path(self.draft).read_text())
        data["comments"][1]["body"] = "Nit: rename it, as in {{comment:1}}."
        P.comments_path(self.draft).write_text(json.dumps(data))
        sha = P.text_sha(P.comments_path(self.draft).read_text())
        self.mine = [{"kind": "comments", "body": "**Comment 2 · Nit:** old",
                      "html_url": "https://github.com/acme/api/pull/7#discussion_r2"}]
        self.posted = [
            {"id": 31, "body": "**Comment 3:** This drops rows; keep them.\n\n" + P.FOOTER,
             "html_url": "https://github.com/acme/api/pull/7#discussion_r31"},
            {"id": 32, "body": "**Comment 4 · Nit:** rename it, as in comment 3.\n\n" + P.FOOTER,
             "html_url": "https://github.com/acme/api/pull/7#discussion_r32"}]
        rc, posts, runs = self.post(picks=(1, 2), event="COMMENT", sha=sha)
        self.assertEqual(rc, 0)
        [argv] = posts
        sent = json.loads(Path(argv[argv.index("--input") + 1]).read_text())
        self.assertEqual([c["body"].split("\n")[0] for c in sent["comments"]],
                         ["**Comment 3:** This drops rows; keep them.",
                          "**Comment 4 · Nit:** rename it, as in comment 3."])
        [patch] = [a for a in runs if a[:4] == ["gh", "api", "-X", "PATCH"]]
        self.assertEqual(patch[4], "repos/acme/api/pulls/comments/32")
        self.assertIn("as in [comment 3](https://github.com/acme/api/pull/7#discussion_r31).",
                      patch[6])
        saved = json.loads(P.comments_path(self.draft).read_text())
        self.assertEqual(saved["posted_numbers"], {"1": 3, "2": 4})

    def test_nothing_posts_when_anything_changed(self):
        cases = {
            "edited comments": dict(sha="0" * 64),
            "nothing ticked": dict(picks=()),
            "unknown pick": dict(picks=(9,)),
            "bad verdict": dict(event="MERGE"),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                rc, posts, _ = self.post(**kw)
                self.assertEqual((rc, posts), (1, []))
        for live in ({**self.live, "headRefOid": "b" * 40}, {**self.live, "state": "MERGED"},
                     {**self.live, "author": {"login": "josh"}}, {**self.live, "author": None}):
            with self.subTest(live=live):
                self.live = live
                rc, posts, _ = self.post()
                self.assertEqual((rc, posts), (1, []))

    def test_a_self_review_never_posts(self):
        record.save({**record.load("api", 7), "author": "josh"})
        rc, posts, _ = self.post()
        self.assertEqual((rc, posts), (1, []))


class ApproveWithCommentsTest(PostBase):
    def test_one_click_writes_the_comments_and_approves_with_all_once(self):
        P.comments_path(self.draft).unlink()
        runs, written = [], []

        def run(argv, **kw):
            runs.append(argv)
            return mock.Mock(returncode=0, stdout="https://g/pull/7#pullrequestreview-9\n")

        def claude(prompt, cfg):
            written.append(1)
            return json.dumps({"summary": "S.", "comments": [{"n": 1, "body": "a"},
                                                             {"n": 2, "body": "b"}]})
        sha = P.text_sha(self.draft.read_text())

        def click(sha=sha):
            return P.approve_with_comments(self.draft, sha, CFG, claude, self.gh, run)
        self.assertEqual(click("0" * 64), 1)
        self.assertEqual(written, [])
        self.assertEqual(click(), 0)
        [argv] = [a for a in runs if a[:4] == ["gh", "api", "-X", "POST"]]
        sent = json.loads(Path(argv[argv.index("--input") + 1]).read_text())
        self.assertEqual((sent["event"], len(sent["comments"])), ("APPROVE", 2))
        self.assertEqual(click(), 1)                     # a second click posts nothing
        self.assertEqual(len([a for a in runs if a[:4] == ["gh", "api", "-X", "POST"]]), 1)
        self.assertEqual(len(written), 1)


class ApprovePlainTest(PostBase):
    CLEAN = (f"## ABC-1 (t) · acme/api#7 · @dev · head {HEAD}\n\n### Issues\nNone.\n\n"
             "### Decisions for you\n1. **Approve.** With this body:\n\n---\n- clean\n- tidy\n---\n")

    def setUp(self):
        super().setUp()
        P.comments_path(self.draft).unlink()
        self.draft.write_text(self.CLEAN)
        record.save({**record.load("api", 7), "findings": []})

    def approve(self, head=HEAD, sha=None):
        runs = []

        def run(argv, **kw):
            runs.append(argv)
            return mock.Mock(returncode=0, stdout="https://g/pull/7#pullrequestreview-9\n")
        rc = P.approve_plain(self.draft, head, sha or P.text_sha(self.draft.read_text()), CFG,
                             gh=self.gh, run=run)
        return rc, [a for a in runs if a[:4] == ["gh", "api", "-X", "POST"]]

    def test_posts_an_approval_with_no_body_once(self):
        rc, [argv] = self.approve()
        self.assertEqual(rc, 0)
        sent = json.loads(Path(argv[argv.index("--input") + 1]).read_text())
        self.assertEqual(sent, {"commit_id": HEAD, "event": "APPROVE", "body": "", "comments": []})
        self.assertEqual(self.approve(), (1, []))

    def test_refuses_and_leaves_no_file_when_something_moved(self):
        self.assertEqual(self.approve(sha="0" * 64), (1, []))
        self.assertEqual(self.approve(head="b" * 40), (1, []))
        self.live = {**self.live, "headRefOid": "b" * 40}
        self.assertEqual(self.approve(), (1, []))
        self.assertFalse(P.comments_path(self.draft).exists())

    def test_goes_on_the_head_an_update_review_covered(self):
        new = "b" * 40
        record.save({**record.load("api", 7), "head": new})
        self.live = {**self.live, "headRefOid": new}
        rc, [argv] = self.approve(head=new)
        self.assertEqual(rc, 0)
        self.assertEqual(P.load_comments(self.draft)["head"], new)

    def test_anything_open_or_proposed_is_not_plain(self):
        self.assertEqual(P.plain_head(self.draft, CFG), HEAD)
        self.draft.write_text(self.CLEAN + "\n2. **Post a question?**\n")
        self.assertEqual(P.plain_head(self.draft, CFG), "")
        self.draft.write_text(DRAFT)
        self.assertEqual(P.plain_head(self.draft, CFG), "")


if __name__ == "__main__":
    unittest.main()
