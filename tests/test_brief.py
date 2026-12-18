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
        self.assertIn("## What I propose\n\n1. **Approve.**", out)
        for gone in ("Reviewer:", "head 0123", "### Issues", "Pre-merge", "What I read",
                     "Acceptance"):
            self.assertNotIn(gone, out)

    def test_comment_footer_stays_text_before_a_rule(self):
        self.assertIn("Drafted with Claude 🤖\n\n---", B.build(DRAFT))

    def test_updated_draft_lists_what_is_still_open_instead_of_old_decisions(self):
        rec = {"findings": [{"id": "f1", "n": 1, "severity": "nit", "path": "a/B.scala",
                             "line": 3, "summary": "nit: long line.", "status": "addressed"}]}
        out = B.build(UPDATED, rec)
        self.assertIn("**Updated at bbbbbbb:** Since aaaaaaa, 1 commit", out)
        self.assertIn("_Written at the first review", out)
        self.assertIn("- 🟡 `a/C.scala:9`: **Bug** · A late reply wipes the page. Say the user "
                      "moves on first. *Fix:* check the id.", out)
        self.assertNotIn("long line", out)
        self.assertNotIn("**Approve.**", out)
        self.assertNotIn("What changed", out)
        self.assertIn("No action or comment text is drafted for this head yet", out)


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
