from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from review import review_pr

SINGLE = """Reviewer: pr-reviewer · coworker review · 2026-11-02

## ABC-1555 (delete step safeguard) · avetta/processservice#828 · @m0n01d · head 0123456789abcdef0123456789abcdef01234567
**TL;DR:** 🔴 1 blocking — guard the Count() lookup.

### Actions required
1. 🔴 `src/A.scala:10` — Guard misses Count() steps. Deleting one breaks a calculation. *Fix:* include Count().
2. 🔵 `src/A.scala:20` — nit: rename x. Reads poorly. *Fix:* call it stepIds.

SEVERITY: substantive
"""

STORY = """Reviewer: pr-reviewer · coworker review · 2026-11-02

Rollup: land process-domain#346 before processservice#835.

## ABC-1737 (creator auto-assign) · avetta/process-domain#346 · @aricWL · head `abcdef1`
**TL;DR:** 🔵 nits only.
1. 🔵 `a.scala:1` — nit: naming. Minor. *Fix:* rename.

## ABC-1737 (creator auto-assign) · avetta/processservice#835 · @aricWL · head 1234abc
**TL;DR:** 🟢 Ready — no changes required.

<details><summary>Verification</summary>
| 1 | x | CONFIRMED | y |
</details>

SEVERITY: nits-only
"""


class SeverityTests(unittest.TestCase):
    def test_reads_severity_line(self):
        self.assertEqual(review_pr.severity_of(SINGLE), "substantive")

    def test_derives_when_line_missing(self):
        self.assertEqual(review_pr.severity_of("1. 🔵 `a:1` — nit: x."), "nits-only")
        self.assertEqual(review_pr.severity_of("1. 🟡 `a:1` — x."), "substantive")
        self.assertEqual(review_pr.severity_of("**TL;DR:** 🟢 Ready"), "clean")

    def test_counts(self):
        counts = review_pr.count_findings(SINGLE)
        self.assertEqual(counts, {"blocking": 1, "suggestion": 0, "nit": 1, "decision": 0})
        self.assertEqual(review_pr.summary_line(counts), "1 blocking · 1 nit")


VERIFIED = SINGLE.replace("SEVERITY: substantive", "") + """
<details><summary>Verification</summary>

| # | Claim (short) | Verdict | Evidence |
|---|---|---|---|
| 1 | Guard misses Count() steps | CONFIRMED | traced |
| 2 | Deleting breaks a calculation via X | REFUTED — corrected to Y | X passes isActive=true |
| 3 | 11 rows affected | **UNVERIFIABLE** | no VPN |
</details>

SEVERITY: substantive
"""


class VerifierStatsTests(unittest.TestCase):
    def test_not_run(self):
        self.assertEqual(review_pr.verifier_stats(SINGLE, SINGLE, None), {"ran": False})

    def test_counts_verdicts_and_findings(self):
        after = VERIFIED.replace("2. 🔵 `src/A.scala:20` — nit: rename x. Reads poorly. *Fix:* call it stepIds.\n", "")
        stats = review_pr.verifier_stats(SINGLE, after, {"total_cost_usd": 1.234, "duration_ms": 61000})
        self.assertEqual((stats["confirmed"], stats["refuted"], stats["unverifiable"]), (1, 1, 1))
        self.assertEqual((stats["findings_before"]["nit"], stats["findings_after"]["nit"]), (1, 0))
        self.assertTrue(stats["changed_review"])
        self.assertEqual((stats["cost_usd"], stats["duration_s"]), (1.23, 61))

    def test_all_confirmed_and_unchanged_is_not_a_change(self):
        text = SINGLE + "\n| 1 | claim | CONFIRMED | e |\n"
        stats = review_pr.verifier_stats(SINGLE, text, {"total_cost_usd": 0.5})
        self.assertFalse(stats["changed_review"])


class PreambleTests(unittest.TestCase):
    def test_strips_text_before_reviewer_line(self):
        self.assertEqual(review_pr.strip_preamble("I checked it all.\n\n" + SINGLE), SINGLE)

    def test_leaves_text_without_reviewer_line(self):
        self.assertEqual(review_pr.strip_preamble("no stamp"), "no stamp")


class SplitTests(unittest.TestCase):
    def test_single_pr(self):
        [block] = review_pr.split_pr_blocks(SINGLE)
        self.assertEqual((block["key"], block["repo"], block["number"]), ("ABC-1555", "processservice", 828))
        self.assertEqual(block["head"], "0123456789abcdef0123456789abcdef01234567")
        self.assertNotIn("SEVERITY:", block["body"])
        self.assertEqual(block["author"], "m0n01d")

    def test_a_header_without_an_author_still_parses(self):
        [block] = review_pr.split_pr_blocks(
            "## ABC-1 (x) · avetta/ui#7 · head abcdef1\nbody\n")
        self.assertEqual((block["number"], block["author"], block["head"]), (7, "", "abcdef1"))

    def test_story_blocks_strip_verification(self):
        blocks = review_pr.split_pr_blocks(STORY)
        self.assertEqual([(b["repo"], b["number"]) for b in blocks],
                         [("process-domain", 346), ("processservice", 835)])
        self.assertEqual(blocks[0]["head"], "abcdef1")
        self.assertNotIn("Verification", blocks[1]["body"])

    def test_no_header_is_an_error(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(review_pr.ReviewError):
                review_pr.write_drafts("no header here", {"target_key": None}, Path(d))


class AnnounceTests(unittest.TestCase):
    CFG = {"me": "josh", "org": "avetta"}

    def rec(self, author, severity="substantive"):
        return {"key": "ABC-1", "repo": "ui", "number": 7, "head": "abc1234", "author": author,
                "severity": severity, "counts": {"blocking": 1}, "draft": "/tmp/d.md",
                "story": None}

    def announce(self, rec, prior=None):
        send = mock.Mock()
        with mock.patch.object(review_pr, "_page_uri", return_value="file:///d.html"), \
                mock.patch("watcher.popups.existing_review", return_value=prior):
            review_pr.announce([rec], self.CFG, send=send)
        return send.call_args

    def test_a_coworkers_review_replaces_the_review_owed_popup_as_a_banner(self):
        call = self.announce(self.rec("m0n01d"), {"since": "2026-11-10T09:00:00Z"})
        kind, pr, color, title = call.args[:4]
        self.assertEqual((kind, color, title), ("review", "yellow", "🔎 Review needs a look: ABC-1"))
        self.assertEqual(pr["url"], "https://github.com/avetta/ui/pull/7")
        self.assertEqual((call.kwargs["since"], call.kwargs["team"]), ("2026-11-10T09:00:00Z", False))

    def test_with_no_review_popup_on_record_it_counts_from_now_as_a_teammates(self):
        call = self.announce(self.rec("m0n01d", "clean"))
        self.assertEqual((call.args[0], call.args[2]), ("review", "green"))
        self.assertTrue(call.kwargs["team"])
        self.assertTrue(call.kwargs["since"])

    def test_a_self_review_is_its_own_kind_and_records_the_head(self):
        call = self.announce(self.rec("josh", "nits-only"))
        self.assertEqual((call.args[0], call.args[2], call.kwargs["head"]), ("self", "green", "abc1234"))
        self.assertEqual(call.args[3], "🔎 Review done: ABC-1 (only nits)")


class WriteDraftTests(unittest.TestCase):
    def test_single_pr_writes_draft_sidecar_and_index(self):
        with tempfile.TemporaryDirectory() as d:
            drafts, index = Path(d) / "drafts", Path(d) / "index"
            with mock.patch.object(review_pr, "REVIEW_INDEX_DIR", index):
                [rec] = review_pr.write_drafts(SINGLE, {"target_key": None}, drafts)
            self.assertEqual(rec["severity"], "substantive")
            draft = drafts / "ABC-1555-processservice.md"
            stamped = review_pr.review_record.restamp(SINGLE)
            self.assertEqual(draft.read_text(), stamped.replace("\n\nSEVERITY: substantive", ""))
            self.assertIn("1. 🟥 **Blocking** · `src/A.scala:10`", draft.read_text())
            self.assertEqual(review_pr.notes_path(draft).read_text(), stamped)
            self.assertEqual(rec["notes"], str(drafts / "notes" / "ABC-1555-processservice.md"))
            sidecar = json.loads((drafts / "ABC-1555-processservice.json").read_text())
            self.assertEqual(sidecar["head"], "0123456789abcdef0123456789abcdef01234567")
            self.assertTrue((index / "processservice#828.json").exists())

    def test_story_writes_story_file_and_per_pr_drafts(self):
        with tempfile.TemporaryDirectory() as d:
            drafts, index = Path(d) / "drafts", Path(d) / "index"
            with mock.patch.object(review_pr, "REVIEW_INDEX_DIR", index):
                recs = review_pr.write_drafts(STORY, {"target_key": "ABC-1737"}, drafts)
            self.assertTrue((drafts / "ABC-1737-story.md").exists())
            self.assertEqual([r["severity"] for r in recs], ["nits-only", "clean"])
            self.assertIn("Part of the story review", (drafts / "ABC-1737-processservice.md").read_text())


class SplitNotesTests(unittest.TestCase):
    REPORT = ("Reviewer: x\n\n## ABC-1 () · avetta/api#7 · @dev · head 1234567\n"
              "### Issues\n1. 🟡 `a/B.scala:3` — **Docs** · wrong. *Fix:* say so.\n\n"
              "<details><summary>Acceptance criteria</summary>\n\n| c | met |\n</details>\n"
              "<details><summary>Context</summary>\nGates: notificationservice#953 deploys first.\n"
              "Read: ABC-2 (sibling, Done).\n</details>\n\n"
              "<details><summary>Evidence</summary>\n\n- 1: `git show`\n</details>\n\n"
              "<details><summary>Verification</summary>\n| 1 | x | CONFIRMED | y |\n</details>\n\n"
              "SEVERITY: substantive\n")

    def test_the_draft_keeps_only_what_a_person_reads(self):
        human = review_pr.split_notes(self.REPORT)
        self.assertNotIn("<details>", human)
        self.assertNotIn("git show", human)
        self.assertNotIn("CONFIRMED", human)
        self.assertNotIn("SEVERITY", human)
        self.assertIn("### Acceptance criteria\n\n| c | met |", human)   # opened, not dropped
        self.assertIn("**Docs** · wrong", human)

    def test_context_goes_to_the_notes_not_the_draft(self):
        human = review_pr.split_notes(self.REPORT)
        self.assertNotIn("Context", human)
        self.assertNotIn("notificationservice#953", human)
        self.assertNotIn("ABC-2", human)

    def test_the_parsers_still_read_the_draft(self):
        human = review_pr.split_notes(self.REPORT)
        self.assertEqual(review_pr.split_pr_blocks(human)[0]["head"], "1234567")
        self.assertEqual(review_pr.count_findings(human)["suggestion"], 1)
        from review import record
        [f] = record.parse_findings(human)
        self.assertEqual((f["path"], f["line"]), ("a/B.scala", 3))


class InSessionReviewerTests(unittest.TestCase):
    """--reviewer-output: the session wrote the report, so only the verifier runs."""

    def _run(self, report: str, verifier_result: str | None = None, verifier: str = "pr-review-verifier"):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            report_path = d / "report.md"
            report_path.write_text("Some preamble.\n\n" + report)
            cfg = {
                "workspace": str(d),
                "review": {
                    "reviewer_agent": "pr-reviewer", "verifier_agent": verifier,
                    "timeout": 60, "drafts_dir": str(d / "drafts"),
                },
            }
            envelope = {"result": verifier_result, "total_cost_usd": 1.5, "duration_ms": 1000}
            with mock.patch.object(review_pr, "RUNS_DIR", d / "runs"), \
                    mock.patch.object(review_pr, "REVIEW_INDEX_DIR", d / "index"), \
                    mock.patch.object(review_pr.claude_run, "logged_in", return_value=True) as login, \
                    mock.patch.object(review_pr, "run_agent", return_value=envelope) as run_agent:
                [rec] = review_pr.review("ABC-1555", None, None, False, cfg, reviewer_output=report_path)
                draft = Path(rec["draft"]).read_text()
                rec = {**rec, "notes_text": Path(rec["notes"]).read_text()}
            return rec, draft, run_agent, login

    def test_substantive_report_runs_only_the_verifier(self):
        rec, draft, run_agent, _ = self._run(SINGLE, verifier_result=VERIFIED)
        [call] = run_agent.call_args_list
        self.assertEqual(call.args[0], "pr-review-verifier")
        self.assertEqual(rec["reviewer"], "in-session")
        self.assertIsNone(rec["reviewer_cost_usd"])
        self.assertTrue(rec["verified"])
        self.assertNotIn("Verification", draft)            # the verifier's table is Claude's
        self.assertIn("Verification", rec["notes_text"])

    def test_empty_verifier_skips_it(self):
        rec, _, run_agent, _ = self._run(SINGLE, verifier="")
        run_agent.assert_not_called()
        self.assertFalse(rec["verified"])

    def test_empty_reviewer_turns_reviews_off(self):
        cfg = {"workspace": "/tmp", "review": {"reviewer_agent": "", "verifier_agent": ""}}
        with self.assertRaises(review_pr.ReviewError) as e:
            review_pr.review("ABC-1", None, None, False, cfg)
        self.assertIn("reviews are off", str(e.exception))

    def test_nits_only_report_runs_no_agent(self):
        nits = SINGLE.replace("1. 🔴", "1. 🔵").replace("SEVERITY: substantive", "SEVERITY: nits-only")
        rec, draft, run_agent, login = self._run(nits)
        run_agent.assert_not_called()
        login.assert_not_called()
        self.assertFalse(rec["verified"])
        self.assertTrue(draft.startswith("Reviewer:"))

    def test_report_without_pr_header_is_rejected(self):
        with self.assertRaises(review_pr.ReviewError) as ctx:
            self._run("Reviewer: pr-reviewer\n\nno header here\n")
        self.assertEqual(ctx.exception.code, review_pr.EXIT_OUTPUT)


class FinalAnswerTests(unittest.TestCase):
    """A run woken by a background command ends on a remark, not on its report."""

    REMARK = "The background Jira read that was just stopped doesn't change the review above."

    def _run_agent(self, envelope: dict) -> dict:
        proc = mock.Mock(stdout=json.dumps(envelope), returncode=0)
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(review_pr.subprocess, "run", return_value=proc):
            return review_pr.run_agent("pr-reviewer", "Review x.", Path(d), 60,
                                       Path(d) / "reviewer.stderr")

    def test_the_report_is_taken_over_a_later_remark(self):
        out = self._run_agent({"result": self.REMARK, "earlier_results": [SINGLE], "total_cost_usd": 2})
        self.assertEqual(out["result"], SINGLE)
        self.assertEqual(out["total_cost_usd"], 2)

    def test_the_latest_report_wins(self):
        newer = SINGLE.replace("Guard misses", "The guard misses")
        self.assertEqual(self._run_agent({"result": newer, "earlier_results": [SINGLE]})["result"], newer)
        self.assertEqual(self._run_agent({"result": self.REMARK, "earlier_results": [SINGLE, newer]})["result"],
                         newer)

    def test_without_any_report_the_last_message_stands(self):
        for earlier in ({}, {"earlier_results": ["Reading the diff."]}, {"earlier_results": None}):
            self.assertEqual(self._run_agent({"result": self.REMARK, **earlier})["result"], self.REMARK)

    def test_a_failed_run_still_fails(self):
        with self.assertRaises(review_pr.ReviewError):
            self._run_agent({"result": "API Error", "is_error": True})


if __name__ == "__main__":
    unittest.main()
