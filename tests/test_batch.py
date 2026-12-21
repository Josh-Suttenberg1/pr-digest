from __future__ import annotations

import unittest

from review import batch as B

PASTE = """- WS-1 (3 days open) — [WS-1, WS-2] Read x — https://github.com/avetta/qa-automation/pull/915
- WS-3 — https://github.com/avetta/ui/pull/9589 and again https://github.com/avetta/ui/pull/9589/files
- also graphqlservice#1166, but not a path/like#12
"""


def _f(sev, status="open", path="src/a/b/c/D.elm", line=10, summary="**Bug** · It breaks. More text."):
    return {"severity": sev, "status": status, "path": path, "line": line, "summary": summary}


def _rec(findings, head="abc123"):
    return {"key": "WS-9", "head": head, "findings": findings,
            "counts": {"blocking": 0, "suggestion": 0, "nit": 0, "decision": 0}}


def _pr(head="abc123", state="open", decision=None):
    return {"repo": "ui", "number": 1, "url": "https://github.com/avetta/ui/pull/1",
            "title": "[WS-9] Do the thing", "head": head, "state": state, "my_decision": decision}


class ParseTest(unittest.TestCase):
    def test_urls_and_short_refs_in_order_without_duplicates(self):
        self.assertEqual(B.parse_targets(PASTE), [
            ("avetta", "qa-automation", 915), ("avetta", "ui", 9589),
            ("avetta", "graphqlservice", 1166)])

    def test_nothing(self):
        self.assertEqual(B.parse_targets("no links here"), [])


class ClassifyTest(unittest.TestCase):
    def test_nits_only_and_clean(self):
        self.assertEqual(B.classify(_pr(), _rec([_f("nit")]), "me"), "nits")
        self.assertEqual(B.classify(_pr(), _rec([]), "me"), "clean")

    def test_open_suggestion_is_discuss_but_addressed_one_is_not(self):
        self.assertEqual(B.classify(_pr(), _rec([_f("suggestion")]), "me"), "discuss")
        self.assertEqual(B.classify(_pr(), _rec([_f("suggestion", "addressed")]), "me"), "clean")

    def test_decision_is_discuss_and_blocking_is_changes(self):
        self.assertEqual(B.classify(_pr(), _rec([_f("decision")]), "me"), "discuss")
        self.assertEqual(B.classify(_pr(), _rec([_f("suggestion"), _f("blocking", "partly")]), "me"),
                         "changes")

    def test_stale_or_missing_draft_is_reviewing(self):
        self.assertEqual(B.classify(_pr(head="fff999"), _rec([]), "me"), "reviewing")
        self.assertEqual(B.classify(_pr(), None, "me"), "reviewing")

    def test_approved_and_closed_outrank_the_draft(self):
        self.assertEqual(B.classify(_pr(decision="APPROVED"), _rec([_f("blocking")]), "me"), "approved")
        self.assertEqual(B.classify(_pr(state="merged", decision="APPROVED"), None, "me"), "closed")


class FormatTest(unittest.TestCase):
    def test_finding_line_keeps_reviewer_words(self):
        line = B.finding_line(_f("suggestion"))
        self.assertEqual(line, "  🟡 Suggestion b/c/D.elm:10 · Bug · It breaks.")

    def test_count_words(self):
        self.assertEqual(B.count_words({"blocking": 0, "suggestion": 1, "decision": 0, "nit": 2}),
                         "1 suggestion, 2 nits")
        self.assertEqual(B.count_words({"blocking": 0, "suggestion": 0, "decision": 0, "nit": 0}), "clean")

    def test_clean_title(self):
        self.assertEqual(B.clean_title("[WS-1, WS-2] Read x"), "Read x")
        self.assertEqual(B.clean_title("CONN-12: Fix y"), "Fix y")

    def test_report_groups_lists_every_open_finding_and_links(self):
        rec = _rec([_f("nit", summary="**Convention** · nit: long line."), _f("suggestion"),
                    _f("suggestion", "addressed", summary="**Bug** · Fixed one.")])
        rows = [{"group": "discuss", "pr": _pr(), "rec": rec, "page": "file:///d.html",
                 "note": "1 suggestion, 1 nit"},
                {"group": "reviewing", "pr": _pr(head="x"), "rec": None, "page": None,
                 "note": "no draft: review started"}]
        out = B.format_report(rows)
        self.assertIn("💬 Discuss (1)\n\nWS-9 · ui#1 · Do the thing · 1 suggestion, 1 nit\n"
                      "  🟡 Suggestion b/c/D.elm:10 · Bug · It breaks.\n"
                      "  🔵 Nit b/c/D.elm:10 · Convention · nit: long line.\n🔗\nfile:///d.html\n", out)
        self.assertNotIn("Fixed one", out)
        self.assertIn("⏳ Reviewing (1)", out)
        self.assertIn("🔗\nhttps://github.com/avetta/ui/pull/1\n", out)
        self.assertNotIn("Nits only", out)


if __name__ == "__main__":
    unittest.main()
