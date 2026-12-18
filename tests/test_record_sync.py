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


if __name__ == "__main__":
    unittest.main()
