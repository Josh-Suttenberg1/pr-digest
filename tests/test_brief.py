from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from review import brief as B

DRAFT = """Reviewer: pr-reviewer · coworker review · 2026-12-17

## KEY-1 (svc: do the thing) · avetta/svc#7 · @dev · head 0123456789abcdef0123456789abcdef01234567
🔗 https://github.com/avetta/svc/pull/7
**TL;DR:** 🟢 Ready — one nit.

### Summary
It does the thing well.

### Issues
1. 🔵 `a/B.scala:3` — **Convention** · nit: long line.

### Decisions for you
1. **Approve.** Proposed review body:

---
Looks good.

Drafted with Claude 🤖
---

### Pre-merge gates
- Approvals: 0 of 2.

### Acceptance criteria
**What I read:**
- KEY-1
"""

UPDATED = """<!-- update:start -->
## Update since `aaaaaaa` · head `bbbbbbb` · 2026-12-18 09:52

Since aaaaaaa, 1 commit: 1 finding addressed; 1 new issue.

### Earlier findings
- 1. 🔵 `a/B.scala:3`: **Convention** · nit: long… · **addressed** in `bbbbbbb`.

### New issues
1. 🟡 `a/C.scala:9`: **Bug** · A late reply wipes the page. Say the user moves on first. *Fix:* check the id.

**What changed:** 1 file.

---
<!-- update:end -->

""" + DRAFT


class BuildTest(unittest.TestCase):
    def test_keeps_only_heading_tldr_summary_and_decisions(self):
        out = B.build(DRAFT)
        self.assertTrue(out.startswith("# KEY-1 (svc: do the thing) · avetta/svc#7 · @dev\n"
                                       "🔗 https://github.com/avetta/svc/pull/7\n"))
        self.assertIn("**TL;DR:** 🟢 Ready — one nit.", out)
        self.assertIn("## Summary\n\nIt does the thing well.", out)
        self.assertIn("## What I propose\n\n**Approve.**", out)
        self.assertLess(out.index("## What I propose"), out.index("## Summary"))
        for gone in ("Reviewer:", "head 0123", "### Issues", "Pre-merge", "What I read",
                     "Acceptance"):
            self.assertNotIn(gone, out)

    def test_what_the_ticket_asks_for_comes_right_under_the_heading(self):
        section = "### The ticket\nWorkers can't see their shifts. They should.\n\n### Summary"
        line = "\n\n**The ticket:** Workers can't see their shifts. They should.\n\n"
        fresh = B.build(DRAFT.replace("### Summary", section))
        self.assertIn("· @dev" + line + "🔗 https://github.com/avetta/svc/pull/7", fresh)
        self.assertEqual(fresh.count("Workers can't see"), 1)
        self.assertIn("· @dev" + line,
                      B.build(UPDATED.replace("### Summary", section)))
        self.assertNotIn("The ticket", B.build(DRAFT))

    def test_a_draft_with_nothing_to_brief_is_shown_whole_led_by_its_ticket(self):
        text = UPDATED.replace("### Summary\nIt does the thing well.",
                               "### The ticket\nWorkers can't see\ntheir shifts.").replace(
            "### Decisions for you", "### Actions required")
        out = B.ticket_first(text, "Workers can't see\ntheir shifts.")
        self.assertTrue(out.startswith("# KEY-1 (svc: do the thing) · avetta/svc#7 · @dev\n\n"
                                       "**The ticket:** Workers can't see their shifts.\n\n"
                                       "<!-- update:start -->"))
        self.assertNotIn("### The ticket", out)
        for kept in ("### New issues", "### Issues", "### Actions required", "### Pre-merge gates"):
            self.assertIn(kept, out)

    def test_links_the_ticket_the_heading_leads_with(self):
        cfg = {"jira": {"browse_url": "https://jira.test/browse/"}}
        out = B.build(DRAFT.replace("do the thing", "undo OLD-9"), cfg=cfg)
        self.assertIn("\n\n🔗 https://jira.test/browse/KEY-1\n", out)
        self.assertNotIn("browse/OLD-9", out)
        self.assertEqual(B.ticket_urls("Follow-up: KEY-1 · after OLD-9", cfg),
                         ["https://jira.test/browse/KEY-1"])
        self.assertEqual(B.ticket_urls("KEY-1 (x)", {"jira": {"browse_url": ""}}), [])

    def test_comment_footer_stays_text_before_a_rule(self):
        self.assertIn("Drafted with Claude 🤖\n\n---", B.build(DRAFT))

    def test_updated_draft_lists_what_is_still_open_instead_of_old_decisions(self):
        rec = {"findings": [{"id": "f1", "n": 1, "severity": "nit", "path": "a/B.scala",
                             "line": 3, "summary": "nit: long line.", "status": "addressed"}]}
        out = B.build(UPDATED, rec)
        self.assertIn("**Updated at bbbbbbb:** Since aaaaaaa, 1 commit", out)
        self.assertIn("_Written at the first review", out)
        self.assertIn("- 🟨 **Suggestion** · `a/C.scala:9`: **Bug** · A late reply wipes the page. Say the user "
                      "moves on first. *Fix:* check the id.", out)
        self.assertNotIn("long line", out)
        self.assertNotIn("**Approve.**", out)
        self.assertNotIn("What changed", out)
        self.assertIn("No action or comment text is drafted for this head yet", out)

    # Longer than the record keeps, with a continuation line.
    LONG = "**Bug** · " + "the filter's result is thrown away, " * 9 + "to the service."
    TWO = UPDATED.replace(
        "1. 🔵 `a/B.scala:3` — **Convention** · nit: long line.",
        f"1. 🟡 `a/B.scala:3`: {LONG}\n   - *Fix:* use the result.\n"
        "2. 🔵 `a/D.scala:5`: nit: dead call.").replace(
        "### Pre-merge gates",
        "2. **Post the filter comment** (issue 1). Inline:\n\n---\nSteps:\n1. use it\n"
        "2. test it\n---\n\n3. **The nit**, inline on `a/D.scala:5`:\n\n---\nNit: dead call.\n---\n\n"
        "### Pre-merge gates")
    QUIET = TWO.replace(TWO[TWO.index("1. 🟡 `a/C.scala:9`"):TWO.index("**What changed")],
                        "None in the changed lines.\n\n")

    def _rec(self, one="open", two="open"):
        return {"findings": [
            {"id": "f1", "n": 1, "severity": "suggestion", "path": "a/B.scala", "line": 3,
             "summary": self.LONG[:240], "status": one},
            {"id": "f2", "n": 2, "severity": "nit", "path": "a/D.scala", "line": 5,
             "summary": "nit: dead call.", "status": two}]}

    def test_open_finding_shows_its_whole_text(self):
        out = B.build(self.QUIET, self._rec())
        self.assertIn(f"`a/B.scala:3`: {self.LONG}\n   - *Fix:* use the result.", out)

    def test_a_cut_summary_says_so_when_the_draft_lacks_the_finding(self):
        rec = self._rec()
        rec["findings"][0]["line"] = 99
        self.assertIn(self.LONG[:239].rstrip()[:200], B.build(self.QUIET, rec))
        self.assertIn("…", B.build(self.QUIET, rec))

    def test_full_text_by_id_covers_the_first_review_and_each_update(self):
        full = B.full_by_id(self.TWO)
        self.assertEqual(set(full), {"f1", "f2", "ubbbbbbb-1"})
        self.assertEqual(full["f1"], f"{self.LONG}\n   - *Fix:* use the result.")
        self.assertTrue(full["ubbbbbbb-1"].endswith("*Fix:* check the id."))

    def test_every_decision_stands_when_nothing_changed(self):
        out = B.build(self.QUIET, self._rec(two="not"))
        for part in ("\n\n**Approve.**", "Looks good.", "\n1. **Post the filter comment**",
                     "1. use it\n2. test it", "\n2. **The nit**", "all of it stands"):
            self.assertIn(part, out)

    def test_a_resolved_finding_drops_its_comment_and_the_verdict(self):
        for status in ("addressed", "partly", "no_longer_relevant"):
            out = B.build(self.QUIET, self._rec(two=status))
            self.assertIn("\n1. **Post the filter comment**", out)
            self.assertNotIn("**The nit**", out)
            self.assertNotIn("**Approve.**", out)
            self.assertIn("needs new text for this head", out)

    def test_a_new_issue_drops_the_verdict_but_keeps_open_comments(self):
        out = B.build(self.TWO, self._rec())
        self.assertNotIn("**Approve.**", out)
        self.assertIn("\n1. **Post the filter comment**", out)
        self.assertIn("\n2. **The nit**", out)

    def test_a_draft_saved_with_an_unnumbered_verdict_reads_the_same(self):
        for text, rec in ((self.QUIET, self._rec()), (self.TWO, self._rec()),
                          (self.QUIET, self._rec(two="addressed")), (DRAFT, None)):
            self.assertEqual(B.build(B.review_record.unnumber_verdict(text), rec), B.build(text, rec))


class ForViewingTest(unittest.TestCase):
    def test_only_review_drafts_get_a_brief(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = {"review": {"drafts_dir": str(root)}}
            draft = root / "KEY-1-svc.md"
            draft.write_text(DRAFT)
            notes = root / "notes"
            notes.mkdir()
            (notes / "KEY-1-svc.md").write_text(DRAFT)
            other = root / "plain.md"
            other.write_text("# just a file\n")
            old = B.OUT_DIR
            B.OUT_DIR = root / "briefs"
            try:
                shown = B.for_viewing(draft, cfg)
                self.assertEqual(shown, root / "briefs" / "KEY-1-svc.md")
                self.assertIn("## What I propose", shown.read_text())
                self.assertEqual(B.for_viewing(notes / "KEY-1-svc.md", cfg), notes / "KEY-1-svc.md")
                self.assertEqual(B.for_viewing(other, cfg), other)
            finally:
                B.OUT_DIR = old


if __name__ == "__main__":
    unittest.main()
