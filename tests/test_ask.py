from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import settings
from review import ask, page_server, view_draft


class AskTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        (root / "drafts").mkdir()
        (root / "reports").mkdir()
        self.draft = root / "drafts" / "ABC-1-api.md"
        self.draft.write_text("## ABC-1\n🔗 https://github.com/acme/api/pull/7\n")
        self.secret = root / "secret.md"
        self.secret.write_text("x")
        cfg = settings.load()
        cfg = {**cfg, "review": {**cfg["review"], "drafts_dir": str(root / "drafts")},
               "watcher": {**cfg["watcher"], "reports_dir": str(root / "reports")}}
        for target, name, value in ((settings, "load", lambda: cfg), (ask, "OUT_DIR", root / "q"),
                                    (view_draft, "OUT_DIR", root / "html"),
                                    (view_draft, "TOKEN_FILE", root / "token"),
                                    (page_server, "PLIST", self.draft)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.launch = mock.Mock(return_value=0)

    def body(self, path=None, sig=None, questions=None):
        path = str(path or self.draft)
        return json.dumps({"file": path, "sig": sig or view_draft.sign("ask", path),
                           "questions": questions if questions is not None else [
                               {"about": "2. Post the fold cleanup?", "quote": "Nit: a\nb", "question": "Why?"},
                               {"about": "", "quote": "", "question": "  "},
                               {"about": "", "quote": "approve", "question": "Sure?"}]})

    def test_all_questions_reach_one_session_through_a_file(self):
        self.assertTrue(ask.act(self.body(), launch=self.launch)["ok"])
        self.launch.assert_called_once()
        saved, = ask.OUT_DIR.glob("ABC-1-api-*.md")
        text = saved.read_text()
        self.assertIn("## Question 1\n\nAbout: 2. Post the fold cleanup?", text)
        self.assertIn("> Nit: a\n> b\n", text)
        self.assertIn("Josh asks:\n\nWhy?", text)
        self.assertIn("## Question 2\n", text)
        self.assertNotIn("Question 3", text)      # the empty one is left out
        prompt = self.launch.call_args.args[0]
        self.assertIn(str(saved), prompt)
        self.assertIn(str(self.draft), prompt)
        self.assertIn("2 questions", prompt)
        self.assertNotIn("Why?", prompt)
        self.assertEqual(self.launch.call_args.kwargs["view"], str(self.draft))

    def test_only_a_signed_page_on_a_draft_can_ask(self):
        for body in (self.body(sig="0" * 64), self.body(path=self.secret),
                     self.body(sig=view_draft.sign("prepare", str(self.draft))),
                     self.body(questions=[]), self.body(questions=["x"]),
                     '{"file": 1}', "{nope"):
            with self.subTest(body=body), mock.patch.object(ask.session, "launch", self.launch):
                self.assertFalse(page_server.act(body)["ok"])
        self.launch.assert_not_called()
        self.assertFalse(ask.OUT_DIR.exists())

    def test_a_failed_launch_says_where_the_questions_are(self):
        self.launch.return_value = 1
        out = ask.act(self.body(), launch=self.launch)
        self.assertFalse(out["ok"])
        self.assertIn(str(ask.OUT_DIR), out["error"])

    def test_the_page_carries_the_script_its_policy_allows(self):
        page = view_draft.render(self.draft).read_text()
        script, = re.findall(r"<script>.*?</script>", page, flags=re.S)
        self.assertEqual(script, ask.script(self.draft))
        policy = re.search(r'Content-Security-Policy" content="([^"]*)"', page)[1]
        self.assertEqual(policy, view_draft.csp(script))
        self.assertIn(f"connect-src {page_server.URL}", policy)

    def test_no_ask_buttons_without_the_local_helper(self):
        with mock.patch.object(page_server, "PLIST", self.draft.parent / "none"):
            self.assertNotIn("<script>", view_draft.render(self.draft).read_text())


if __name__ == "__main__":
    unittest.main()
