from __future__ import annotations

import io
import json
import unittest
from pathlib import Path
from unittest import mock

from review import page_server as S
from review import post_review, view_draft


class AnswerTest(unittest.TestCase):
    def ask(self, raw: bytes, act=None):
        out = S.answer(io.BytesIO(raw), act or (lambda link: {"ok": True, "url": link, "error": ""}))
        head, body = out.split(b"\r\n\r\n", 1)
        return head.decode(), json.loads(body)

    def test_the_body_is_the_link_and_a_file_page_may_read_the_answer(self):
        head, body = self.ask(b"POST / HTTP/1.1\r\nContent-Length: 4\r\n\r\nlinkmore")
        self.assertIn("200 OK", head)
        self.assertIn("Access-Control-Allow-Origin: null", head)
        self.assertEqual(body["url"], "link")

    def test_other_requests_never_act(self):
        act = mock.Mock()
        for raw in (b"GET / HTTP/1.1\r\n\r\n", b"", b"POST / HTTP/1.1\r\n\r\nx",
                    b"POST / HTTP/1.1\r\nContent-Length: 99999\r\n\r\nx"):
            with self.subTest(raw=raw):
                self.assertFalse(self.ask(raw, act)[1]["ok"])
        act.assert_not_called()


class ActTest(unittest.TestCase):
    def test_an_unsigned_or_other_link_runs_nothing(self):
        with mock.patch.object(view_draft, "run_review_link") as run:
            self.assertFalse(S.act("prdigest://approve-draft?file=/etc/hosts")["ok"])
            with mock.patch.object(view_draft, "validated_review_link",
                                   return_value=("prepare", Path("x"), {})):
                self.assertFalse(S.act("prdigest://prepare")["ok"])
        run.assert_not_called()

    def test_the_result_reaches_the_page(self):
        def refuse(link):
            post_review.last_error = "the PR is merged"
            return 1, Path("x")
        with mock.patch.object(view_draft, "validated_review_link",
                               return_value=("approve-draft", Path("x"), {})), \
                mock.patch.object(view_draft, "render"), \
                mock.patch.object(post_review, "load_comments", return_value={"posted_url": "u"}), \
                mock.patch.object(view_draft, "run_review_link", side_effect=refuse) as run:
            self.assertEqual(S.act("l"), {"ok": False, "url": "", "error": "the PR is merged"})
            run.side_effect = None
            run.return_value = (0, Path("x"))
            self.assertEqual(S.act("l"), {"ok": True, "url": "u", "error": ""})


if __name__ == "__main__":
    unittest.main()
