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
                                             "body": f"in\n\n{P.FOOTER}"}])
        self.assertIn("**`b:5`**: out", body["body"])
        self.assertTrue(body["body"].startswith("S."))
        self.assertTrue(body["body"].endswith(P.FOOTER))
        self.assertNotIn("not ticked", json.dumps(body))
        self.assertEqual(body["event"], "REQUEST_CHANGES")
        self.assertEqual(body["commit_id"], HEAD)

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


class PostTest(Base):
    def setUp(self):
        super().setUp()
        self.prepared()
        self.sha = P.text_sha(P.comments_path(self.draft).read_text())
        self.live = {"state": "OPEN", "headRefOid": HEAD, "author": {"login": "dev"}}

    def gh(self, args, lines=False):
        if args[0] == "pr":
            return self.live
        self.assertTrue(lines)       # --paginate prints one object per line
        return [{"filename": "src/A.scala", "patch": "@@ -1 +10 @@\n+x"}]

    def post(self, picks=(1,), event="REQUEST_CHANGES", sha=None):
        runs = []

        def run(argv, **kw):
            runs.append(argv)
            return mock.Mock(returncode=0, stdout="https://github.com/acme/api/pull/7#r1\n")
        rc = P.post(self.draft, list(picks), event, sha or self.sha, CFG, gh=self.gh, run=run)
        posts = [a for a in runs if a[:4] == ["gh", "api", "-X", "POST"]]
        return rc, posts, runs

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


if __name__ == "__main__":
    unittest.main()
