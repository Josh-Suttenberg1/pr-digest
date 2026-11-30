from __future__ import annotations

import base64
import json
import unittest
from unittest import mock

from review import refcheck as R

HEAD = "a" * 40
FILES = ["app/Foo.scala", "app/Bar.scala", "test/Foo.scala"]


def fake_gh(lines_at_head, lines_at_base=None, pr_files=("app/Foo.scala",)):
    def gh(args):
        url = next(a for a in args[1:] if a.startswith("repos/"))
        if "/git/trees/" in url:
            return json.dumps({"truncated": False, "paths": FILES})
        if url.endswith("/files"):
            return "\n".join(json.dumps(f) for f in pr_files)
        if "/contents/" in url:
            path, ref = url.split("/contents/")[1].split("?ref=")
            n = (lines_at_head if ref == HEAD else (lines_at_base or {})).get(path)
            if n is None:
                raise RuntimeError("404")
            return base64.b64encode(("x\n" * n).encode()).decode() if n else ""
        if url.endswith("/pulls/7"):
            return "main\n"
        raise AssertionError(url)
    return gh


class ProblemsTest(unittest.TestCase):
    def check(self, body, head_lines, base_lines=None):
        with mock.patch.object(R, "_workspace_repos", return_value={"adminservice", "api"}):
            return R.problems(body, "acme", "api", HEAD, fake_gh(head_lines, base_lines), number=7)

    def test_catches_a_line_past_the_end_and_a_missing_path(self):
        body = "`app/Foo.scala:90` and `Foo.scala:10-95` and `app/Gone.scala:3` and `app/Bar.scala:5`"
        out = self.check(body, {"app/Foo.scala": 80, "app/Bar.scala": 10})
        self.assertEqual(len(out), 3)
        self.assertIn("`app/Foo.scala:90` is past the end of `app/Foo.scala`, which has 80 lines", out[0])
        self.assertIn("`Foo.scala:10-95`", out[1])
        self.assertIn("`app/Gone.scala:3` names no file", out[2])

    def test_leaves_other_repos_other_prs_and_the_base_branch_alone(self):
        body = ("adminservice `Foo.scala:999` · #882's `app/Foo.scala:999` · "
                "`macrocodecs/Codec.scala:5` · `Bar.scala:999` · on main (`app/Foo.scala:85`)")
        self.assertEqual(self.check(body, {"app/Foo.scala": 80}, {"app/Foo.scala": 90}), [])

    def test_unknown_sizes_and_truncated_trees_are_never_judged(self):
        self.assertEqual(self.check("`app/Foo.scala:90`", {"app/Foo.scala": 0}), [])
        gh = fake_gh({"app/Foo.scala": 80})
        truncated = lambda args: (json.dumps({"truncated": True, "paths": []})
                                  if "/git/trees/" in " ".join(args) else gh(args))
        with self.assertRaises(RuntimeError):
            R.problems("`app/Gone.scala:3`", "acme", "api", HEAD, truncated, number=7)

    def test_annotate_inserts_above_the_verifier_details_and_never_raises(self):
        text = (f"## ABC-1 (t) · avetta/api#7 · @d · head {HEAD}\n\n1. 🔴 `app/Foo.scala:90`: x\n\n"
                "<details><summary>Verification</summary>v</details>\n")
        with mock.patch.object(R, "_workspace_repos", return_value=set()):
            out = R.annotate(text, "acme", gh=fake_gh({"app/Foo.scala": 80}))
        self.assertLess(out.index("### Reference check"), out.index("<details><summary>Verification"))
        broken = lambda args: (_ for _ in ()).throw(RuntimeError("offline"))
        self.assertEqual(R.annotate(text, "acme", gh=broken), text)


if __name__ == "__main__":
    unittest.main()
