from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from review import record as R

FIRST = """## K (t) · acme/api#1 · @dev · head abc
1. 🔴 `a/Codes.scala:51`: codes clash.
2. 🟡 `a/Ctl.scala:422`: hub passes.
"""
EDITED = """## K (t) · acme/api#1 · @dev · head abc
1. 🟡 `a/Ctl.scala:422`: hub passes.
2. 🔵 `a/Codes.scala:51`: nit. stale comment.
"""


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.idx = root / "reviews"
        self.draft = root / "K-api.md"
        self.draft.write_text(FIRST)
        findings = R.parse_findings(FIRST)
        findings[1].update(status="partly", status_note="half", status_head="h2")
        upd = {"id": "uabc1234-1", "n": 1, "severity": "suggestion", "path": "b.scala", "line": 3,
               "summary": "new", "status": "open", "status_note": "", "status_head": None}
        R.save({"repo": "api", "number": 1, "draft": str(self.draft), "head": "abc",
                "findings": findings + [upd]}, self.idx)

    def tearDown(self):
        self.tmp.cleanup()

    def test_an_unedited_draft_leaves_the_record_alone(self):
        rec = R.load("api", 1, self.idx)
        self.assertEqual([f["id"] for f in rec["findings"]], ["f1", "f2", "uabc1234-1"])
        self.assertNotIn("counts", rec)

    def test_an_edited_draft_renumbers_and_keeps_statuses_by_place(self):
        self.draft.write_text(EDITED)
        rec = R.load("api", 1, self.idx)
        f1, f2, upd = rec["findings"]
        self.assertEqual((f1["path"], f1["severity"], f1["status"]), ("a/Ctl.scala", "suggestion", "partly"))
        self.assertEqual((f2["path"], f2["severity"], f2["status"]), ("a/Codes.scala", "nit", "open"))
        self.assertEqual(upd["id"], "uabc1234-1")
        self.assertEqual(rec["counts"]["blocking"], 0)


    def test_two_findings_at_one_place_dont_swap_statuses(self):
        both = """## K (t) · acme/api#1 · @dev · head abc
1. 🔴 `a/X.scala`: first.
2. 🟡 `a/X.scala`: second.
"""
        self.draft.write_text(both)
        f = R.parse_findings(both)
        f[0]["status"] = "addressed"
        R.save({"repo": "api", "number": 1, "draft": str(self.draft), "head": "abc",
                "findings": f}, self.idx)
        self.draft.write_text(both.replace("1. 🔴", "1. 🟡").replace("2. 🟡 `a/X.scala`: second.",
                                                                     "2. 🔵 `a/X.scala`: second."))
        rec = R.load("api", 1, self.idx)
        self.assertEqual([x["status"] for x in rec["findings"]], ["open", "open"])


class RenamedTest(unittest.TestCase):
    def test_an_advisory_record_reads_as_suggestion(self):
        rec = R.renamed({"findings": [{"severity": "advisory"}, {"severity": "nit"}],
                         "counts": {"blocking": 0, "advisory": 2, "nit": 1, "decision": 0}})
        self.assertEqual([f["severity"] for f in rec["findings"]], ["suggestion", "nit"])
        self.assertEqual(rec["counts"], {"blocking": 0, "suggestion": 2, "nit": 1, "decision": 0})
        self.assertEqual(R.severity(rec["counts"]), "substantive")


class RestampTest(unittest.TestCase):
    def test_old_marks_and_bare_words_become_squares(self):
        text = ("**TL;DR:** 🔴 1 blocking, ⚠️ 1 decision.\n\n### Issues\n1. 🔴 `a.py:1` — x.\n"
                "2. **Suggestion** · `a.py:2` — y.\n3. 🔵 **Nit** · `a.py:3` — z.\n"
                "4. ⚠️ **Product question** — **Decision** · q?\n   - detail 🔵 stays\n")
        out = R.restamp(text)
        self.assertEqual(out, (
            "**TL;DR:** 🟥 1 blocking, ⬜ 1 decision.\n\n### Issues\n1. 🟥 **Blocking** · `a.py:1` — x.\n"
            "2. 🟨 **Suggestion** · `a.py:2` — y.\n3. 🟦 **Nit** · `a.py:3` — z.\n"
            "4. ⬜ **Product question** — **Decision** · q?\n   - detail 🔵 stays\n"))
        self.assertEqual(R.restamp(out), out)
        shape = lambda t: [(f["n"], f["severity"], f["path"], f["line"]) for f in R.parse_findings(t)]
        self.assertEqual(shape(out), shape(text))

    def test_a_circle_only_finding_with_no_path_is_stable(self):
        once = R.restamp("### Issues\n1. 🔵 PR body: x.\n2. ⚠️ — Ship it?\n")
        self.assertEqual(once, "### Issues\n1. 🟦 **Nit** · PR body: x.\n2. ⬜ **Question** — Ship it?\n")
        self.assertEqual(R.restamp(once), once)

    def test_a_bare_word_outside_the_issues_is_comment_text(self):
        text = "### Decisions for you\n---\n1. Nit: rename it.\n**Comment 1 · Nit:** x\n---\n"
        self.assertEqual(R.restamp(text), text)

    def test_the_verdict_has_no_number_and_the_comments_start_at_one(self):
        text = ("### Issues\n1. **Nit** · x.\n\n### Decisions for you\n"
                "1. **Verdict: approve**, with the comment in decision 2. Body:\n\n---\n1. one\n2. two\n---\n\n"
                "2. **Comment on `a.py:1` (issue 1)?** Yes:\n\n---\n2. stays, decision 2\n---\n\n"
                "3. **Post the nit?** Yes.\n\n### Notes\n2. untouched\n")
        out = R.unnumber_verdict(text)
        self.assertEqual(out, (
            "### Issues\n1. **Nit** · x.\n\n### Decisions for you\n"
            "**Verdict: approve**, with the comment in decision 1. Body:\n\n---\n1. one\n2. two\n---\n\n"
            "1. **Comment on `a.py:1` (issue 1)?** Yes:\n\n---\n2. stays, decision 2\n---\n\n"
            "2. **Post the nit?** Yes.\n\n### Notes\n2. untouched\n"))
        self.assertEqual(R.unnumber_verdict(out), out)

    def test_a_comment_right_under_the_verdict_still_starts_a_list(self):
        self.assertEqual(R.unnumber_verdict("### Decisions for you\n1. **Approve.**\n2. **Post it?**"),
                         "### Decisions for you\n**Approve.**\n\n1. **Post it?**")

    def test_decisions_without_a_verdict_keep_their_numbers(self):
        text = "### Decisions for you\n1. **Fix the type here (issue 1)?** Yes.\n2. **File a follow-up?** No.\n"
        self.assertEqual(R.unnumber_verdict(text), text)

    def test_the_tldr_gets_its_square(self):
        self.assertEqual(R.restamp("**TL;DR:** 2 blocking — x."), "**TL;DR:** 🟥 2 blocking — x.")
        self.assertEqual(R.marked("🔴 1 blocking"), R.marked("🟥 1 blocking"))

    def test_the_colors_are_comment_kinds(self):
        from triage import comment_kind
        self.assertEqual(R.SQUARES["nit"], comment_kind.SQUARES["nit"])


if __name__ == "__main__":
    unittest.main()


class SeverityLeadTest(unittest.TestCase):
    def test_mark_word_or_both_lead_a_finding(self):
        text = ("1. 🔴 **Blocking** · `a/Repo.scala:3470` — **Bug** · skips the filter.\n"
                "2. **Suggestion** · `a/Repo.scala:3471` — **Test gap** · no test.\n"
                "3. 🔵 `a/B.scala:1` — **Convention** · old draft.\n"
                "4. Nit · PR title — **Docs** · stale title.\n"
                "5. ⚠️ **Product question** — **Decision** · ship behind a flag?\n"
                "6. ⚠ — **Decision** · no variation selector.\n"
                "7. 🟡 blocking: — the word wins over a mismatched circle.\n"
                "8. **Verdict: request changes.** Proposed review body:\n"
                "9. Question about the rollout, not a finding.\n")
        found = R.parse_findings(text)
        self.assertEqual([(f["n"], f["severity"]) for f in found],
                         [(1, "blocking"), (2, "suggestion"), (3, "nit"), (4, "nit"),
                          (5, "decision"), (6, "decision"), (7, "blocking")])
        self.assertEqual((found[0]["path"], found[0]["line"]), ("a/Repo.scala", 3470))
        self.assertEqual(found[0]["summary"], "**Bug** · skips the filter.")
        self.assertIsNone(found[3]["path"])

    def test_writers_put_the_square_before_the_word(self):
        self.assertEqual(R.MARKS["nit"], "🟦 **Nit**")
        self.assertEqual(R.PLAIN["decision"], "⬜ Question")
