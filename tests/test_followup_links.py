from __future__ import annotations

import hashlib
import io
import unittest
from contextlib import redirect_stdout

import swiftbar_plugin as menu
from watcher import followup as F

PR = {"id": "P", "repo": "ui", "number": 9, "url": "https://github.com/avetta/ui/pull/9",
      "title": "CONN-1: t"}
SHA = "ac98b867a5a6ddb290cc196a230d3a31a15abbc9"


def job(**kw):
    return {"id": "j1", "status": "ready", "trigger": "reply", "actor": "dknight-avetta",
            "url": "https://github.com/avetta/ui/pull/9#discussion_r2",
            "my_comment_url": "https://github.com/avetta/ui/pull/9#discussion_r1",
            "my_comment": "Optional: add a URL test", "verdict": "addressed",
            "path": "src/Sub.elm", "line": 131, "pr": PR,
            "thread": [{"author": "Josh", "body": "Optional: add a URL test"},
                       {"author": "dknight-avetta", "body": "Done in ac98b86, with a test"}],
            "fixes": [{"sha": SHA, "file": "src/Sub.elm", "line": 131}], **kw}


class LinksTest(unittest.TestCase):
    def test_fix_url_points_at_the_line_in_the_commits_diff(self):
        url = F.fix_url(PR, {"sha": SHA, "file": "src/Sub.elm", "line": 131})
        h = hashlib.sha256(b"src/Sub.elm").hexdigest()
        self.assertEqual(url, f"https://github.com/avetta/ui/commit/{SHA}#diff-{h}R131")

    def test_a_reply_links_the_reply_the_fix_and_your_comment(self):
        kinds = [(k, u) for k, _, u in F.job_links(job())]
        self.assertEqual([k for k, _ in kinds], ["reply", "fix", "yours"])
        self.assertTrue(kinds[0][1].endswith("discussion_r2"))
        self.assertTrue(kinds[2][1].endswith("discussion_r1"))

    def test_a_push_has_no_reply_link(self):
        j = job(trigger="outdated", url="https://github.com/avetta/ui/pull/9#discussion_r1")
        self.assertEqual([k for k, _, _ in F.job_links(j)], ["fix", "yours"])

    def test_fixes_keep_one_per_commit_and_file_and_skip_bad_shas(self):
        ev = [{"sha": "ac98b86", "file": "a", "line": 3}, {"sha": "ac98b86", "file": "a", "line": 9},
              {"sha": "nope", "file": "b", "line": 1}, {"sha": "bb11cc2", "file": "c", "line": 0}]
        self.assertEqual(F.fixes_of(ev), [{"sha": "ac98b86", "file": "a", "line": 3},
                                          {"sha": "bb11cc2", "file": "c", "line": None}])


class RowTest(unittest.TestCase):
    def render(self, j):
        out = io.StringIO()
        with redirect_stdout(out):
            menu.response_row(j, {"dknight-avetta": "DaVinci"}, PR["url"])
        return out.getvalue().splitlines()

    def test_the_row_opens_the_reply_and_its_submenu_links_the_fix(self):
        row, *sub = self.render(job())
        self.assertIn("· fixed in ac98b86", row)
        self.assertIn("href=https://github.com/avetta/ui/pull/9#discussion_r2", row)
        self.assertTrue(sub[0].startswith("----💬 DaVinci's reply: “Done in ac98b86"))
        self.assertTrue(sub[1].startswith("----🔧 Fix: ac98b86 · Sub.elm:131"))
        self.assertIn("#diff-", sub[1])
        self.assertTrue(sub[2].startswith("----↩︎ Your comment"))

    def test_a_push_only_row_opens_the_fix(self):
        row, *_ = self.render(job(trigger="outdated"))
        self.assertIn(f"href=https://github.com/avetta/ui/commit/{SHA}#diff-", row)


if __name__ == "__main__":
    unittest.main()
