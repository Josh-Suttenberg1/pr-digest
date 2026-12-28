"""Code review done: each PR's place in testing, the section, the QA message and the
ticket hand-off."""

from __future__ import annotations

import contextlib
import io
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import share_prs
import swiftbar_plugin as menu
from triage import jira, priority, qa

NOW = datetime(2026, 12, 28, 19, 0, tzinfo=timezone.utc)
URL = "https://github.com/avetta/ui/pull/"


def pr(n, status="Code Review", key=None, type_="Bug", since="2026-12-28T00:00:00Z", **over):
    key = key or f"WS-{n}"
    ticket = {"key": key, "status": status, "type": type_, "since": since} if status else {}
    return {"repo": "ui", "number": n, "title": f"[{key}] thing {n}", "isDraft": False,
            "url": f"{URL}{n}", "created_at": "2026-12-01T00:00:00Z", "updated_at": "",
            "approvals": [{"author": "a", "at": "2026-12-20T00:00:00Z", "on_head": True},
                          {"author": "b", "at": "2026-12-24T19:00:00Z", "on_head": True}],
            "threads_waiting": [], "unanswered_comments": [], "blockers": [],
            "answered_change_requests": [], "requested": [], "waiting": False,
            "last_push_required": False, "reviewers": [], "new_since": {}, "base_ref": "main",
            "head_ref": key, "head_oid": "h", "ticket": ticket, **over}


def entry(row):
    return priority.mine(row, {}, 2, now=NOW)


class StageTest(unittest.TestCase):
    def test_each_ticket_status(self):
        for status, type_, action, color in (
                ("Code Review", "Bug", "Ready for QA", "red"),
                ("In Progress", "Bug", "Approved, but ticket is In Progress", "yellow"),
                ("Ready for Team Testing", "Story", "Waiting for a tester", None),
                ("Team Testing In Progress", "Bug", "QA is testing", None),
                ("Ready to merge", "Bug", "QA passed", None),
                ("Blocked", "Bug", "Ticket is Blocked", None),
                ("In Review", "Sub-task", "Ready", None),
                ("", "", "Ready", None)):
            e = entry(pr(1, status, type_=type_))
            self.assertEqual((e["action"], e["color"]), (action, color), status)
            self.assertTrue(e["qa"])

    def test_ready_for_qa_ages_from_the_approval_that_finished_the_review(self):
        self.assertEqual(entry(pr(1))["age"], "4d")

    def test_a_long_wait_for_a_tester_turns_yellow(self):
        e = entry(pr(1, "Ready for Team Testing", since="2026-12-23T19:00:00Z"))
        self.assertEqual((e["action"], e["color"], e["age"]), ("Find a tester", "yellow", "5d"))

    def test_code_review_that_isnt_done_has_no_stage(self):
        one = pr(1)["approvals"][:1]
        stale = [{**a, "on_head": False} for a in pr(1)["approvals"]]
        cr = {"author": "a", "at": "2026-12-20T00:00:00Z", "rerequested_at": "2026-12-21T00:00:00Z"}
        for over in ({"approvals": one}, {"isDraft": True}, {"answered_change_requests": [cr]},
                     {"approvals": stale, "last_push_required": True},
                     {"waiting": True, "blockers": [{"author": "a", "at": "2026-12-20T00:00:00Z"}]}):
            self.assertIsNone(entry(pr(1, **over)).get("qa"), over)


class SectionTest(unittest.TestCase):
    def drawn(self, rows):
        s = menu.build_sections({"me": "me", "reviews": {}, "mine": rows, "legacy": []}, [], now=NOW)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                mock.patch.object(menu, "_jira_url", lambda k: f"https://jira/{k}"):
            menu.work_rows(s, {}, 2)
        return s, out.getvalue()

    def test_done_prs_leave_your_prs(self):
        s, out = self.drawn([pr(1), pr(2, approvals=[]), pr(3, "Team Testing In Progress")])
        self.assertEqual([e["row"]["number"] for e in s["yours"]], [2])
        self.assertEqual([e["row"]["number"] for e in s["review_done"]], [1, 3])
        self.assertLess(out.index("Your PRs (1)"), out.index("Code review done (2)"))
        self.assertEqual(out.count("--hand-to-qa"), 1)
        self.assertIn("--Move WS-1 to Team Testing In Progress", out)
        self.assertIn("--copy-for-qa", out)

    def test_no_copy_button_when_nothing_needs_a_tester(self):
        self.assertNotIn("--copy-for-qa", self.drawn([pr(3, "Ready to merge")])[1])


class MessageTest(unittest.TestCase):
    def test_the_message(self):
        text, html = share_prs.qa_message([pr(1)], "https://jira/", 2, NOW)
        self.assertEqual(text, "\n".join([
            "These are done with code review and ready to test, longest wait first:",
            "- WS-1: thing 1 (approved 4 days ago)", "  https://jira/WS-1",
            "  - Branch to test: WS-1 (ui)", f"  - PR: {URL}1"]))
        self.assertIn('<a href="https://jira/WS-1">WS-1</a>', html)

    def test_the_click_copies_only_what_needs_a_tester(self):
        cache = {"me": "me", "reviews": {}, "legacy": [], "mine": [
            pr(1), pr(2, "Team Testing In Progress"), pr(3, "Ready for Team Testing", key="CONN-3"),
            pr(4, approvals=[])]}
        with mock.patch.object(menu, "_fresh_cache", return_value=cache), \
                mock.patch.object(menu, "_followup_jobs", return_value=[]), \
                mock.patch.object(menu, "_autofix_jobs", return_value=[]), \
                mock.patch("share_prs.copy") as copied, mock.patch("notify.banner") as banner:
            menu.copy_for_qa()
        text = copied.call_args.args[0]
        self.assertEqual([k for k in ("WS-1:", "WS-2:", "CONN-3:", "WS-4:") if k in text],
                         ["WS-1:", "CONN-3:"])
        self.assertEqual(banner.call_args.args[0], "Copied 2 PRs")


class StatusesTest(unittest.TestCase):
    def test_since_is_kept_until_the_status_changes(self):
        path = Path(tempfile.mkdtemp()) / "s.json"
        live = {"WS-1": "Code Review"}

        def read(at):
            return jira.statuses(["WS-1", "WS-9", ""], {"jira": {"cli": "acli"}}, path=path, now=at,
                                 view=lambda cli, k: {"status": live[k], "type": "Bug"}
                                 if k in live else None)
        first = read(NOW)
        self.assertEqual(list(first), ["WS-1"])       # an unreadable ticket is left out
        self.assertEqual(read(NOW + timedelta(days=1)), first)
        live["WS-1"] = "Team Testing In Progress"
        later = read(NOW + timedelta(days=2))["WS-1"]
        self.assertEqual(later["since"], (NOW + timedelta(days=2)).isoformat())

    def test_no_cli_reads_nothing(self):
        self.assertEqual(jira.statuses(["WS-1"], {"jira": {"cli": ""}}, view=self.fail), {})


def doc(*blocks):
    """A description from ("h2", text), ("b", text) for an all-bold line, or plain text."""
    out = []
    for b in blocks:
        kind, text = b if isinstance(b, tuple) else ("p", b)
        node = {"type": "text", "text": text}
        if kind == "b":
            node["marks"] = [{"type": "strong"}]
        block = {"type": "heading" if kind[0] == "h" else "paragraph", "content": [node]}
        if kind[0] == "h":
            block["attrs"] = {"level": int(kind[1])}
        out.append(block)
    return {"type": "doc", "content": out}


STEPS = "Log in as a client, open the Projects list and check the total matches."


class HasTestStepsTest(unittest.TestCase):
    def test_the_labels_tickets_use(self):
        for label in ("How to test", "Testing instructions for QA", "Testing notes", "Testing:",
                      "Test 1: no timeout (search box empty)", "Test plan", "QA Validation Guide",
                      "Acceptance Criteria for QA", "Testing Instructions (APSO API)"):
            for kind in ("h2", "b"):
                self.assertTrue(qa.has_test_steps(doc((kind, label), STEPS)), label)

    def test_other_sections_dont_count(self):
        for label in ("Acceptance criteria", "Steps to reproduce", "Blocked on test data",
                      "Latest findings", "Verification"):
            self.assertFalse(qa.has_test_steps(doc(("h2", label), STEPS)), label)

    def test_steps_under_sub_headings_count(self):
        self.assertTrue(qa.has_test_steps(doc(("h2", "How to test"), ("h3", "Setup"), STEPS)))
        self.assertTrue(qa.has_test_steps(doc(("b", "Testing notes"), ("b", "Setup"), STEPS)))

    def test_an_empty_or_placeholder_section_doesnt(self):
        self.assertFalse(qa.has_test_steps(doc(("h2", "How to test"), "TBD", ("h2", "Notes"), STEPS)))
        self.assertFalse(qa.has_test_steps(None))

    def test_a_section_inside_a_panel_counts(self):
        panel = {"type": "panel", "content": doc(("h2", "How to test"), STEPS)["content"]}
        self.assertTrue(qa.has_test_steps({"type": "doc", "content": [panel]}))

    def test_an_unknown_format_is_not_called_missing(self):
        self.assertIsNone(qa.has_test_steps("h2. How to test"))


def without_steps(n, status="Code Review", **over):
    row = pr(n, status, **over)
    return {**row, "ticket": {**row["ticket"], "test_steps": False}}


class MissingStepsTest(unittest.TestCase):
    def test_it_is_on_you_from_review_until_testing_starts(self):
        for status, over, color in (("Code Review", {"approvals": []}, "yellow"),
                                    ("Code Review", {}, "red"),
                                    ("Ready for Team Testing", {}, "yellow")):
            e = entry(without_steps(1, status, **over))
            self.assertEqual((e["action"], e["color"], e["group"]),
                             ("Write testing steps", color, priority.NEEDS))
            self.assertIn("WS-1 has no testing section", e["why"])
        self.assertEqual(entry(without_steps(1, "Team Testing In Progress"))["action"], "QA is testing")

    def test_a_draft_only_mentions_it(self):
        e = entry(without_steps(1, "In Progress", approvals=[], isDraft=True))
        self.assertEqual((e["action"], e["color"]),
                         ("GitHub draft, ticket needs testing steps", None))

    def test_a_ticket_that_couldnt_be_read_isnt_flagged(self):
        self.assertNotIn("testing steps", entry(pr(1, "", approvals=[]))["action"])

    def test_the_row_offers_the_draft_and_not_the_move(self):
        _, out = SectionTest().drawn([without_steps(1)])
        self.assertIn("--Write testing steps for WS-1 with Claude", out)
        self.assertNotIn("--hand-to-qa", out)
        self.assertNotIn("--copy-for-qa", out)


class MoveTest(unittest.TestCase):
    def move(self, key, *statuses, type_="Bug"):
        views = iter([{"status": s, "type": type_} if s else None for s in statuses])
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "refused", ""))
        try:
            return qa.move(key, "acli", lambda cli, k: next(views), run), run
        except RuntimeError as exc:
            return str(exc), run

    def test_each_project_goes_to_its_own_status(self):
        for key, target in (("WS-1", "Team Testing In Progress"), ("CONN-1", "Ready for Team Testing")):
            got, run = self.move(key, "Code Review", target)
            self.assertEqual(got, target)
            self.assertEqual(run.call_args.args[0], ["acli", "jira", "workitem", "transition",
                                                     "--key", key, "--status", target, "--yes"])

    def test_a_ticket_out_of_code_review_isnt_moved(self):
        for key, status in (("WS-1", "Blocked"), ("WS-1", ""), ("ABC-1", "Code Review")):
            _, run = self.move(key, status)
            run.assert_not_called()

    def test_a_ticket_with_no_testing_section_isnt_moved(self):
        run = mock.Mock()
        with self.assertRaisesRegex(RuntimeError, "no testing section"):
            qa.move("WS-1", "acli", lambda cli, k: {"status": "Code Review", "type": "Bug",
                                                    "test_steps": False}, run)
        run.assert_not_called()

    def test_a_silent_refusal_is_reported(self):
        self.assertEqual(self.move("WS-1", "Code Review", "Code Review")[0],
                         "WS-1 is still in Code Review: refused")


class HandToQaTest(unittest.TestCase):
    def click(self, live):
        with mock.patch.object(menu, "load_cache", return_value={"me": "me", "mine": [pr(1)]}), \
                mock.patch.object(menu, "_followup_jobs", return_value=[]), \
                mock.patch.object(menu, "_autofix_jobs", return_value=[]), \
                mock.patch.object(menu, "set_marker"), \
                mock.patch.object(menu, "kick_background_fetch"), \
                mock.patch("triage.mine.row_for", return_value=live) as row_for, \
                mock.patch("triage.qa.move", return_value="Team Testing In Progress") as move, \
                mock.patch("notify.banner") as banner:
            menu.hand_to_qa(f"{URL}1")
        self.assertEqual(row_for.call_args.args[:3], ("avetta", "ui", 1))
        return move.called, banner.call_args.args[0]

    def test_moves_a_pr_still_done_with_review(self):
        self.assertEqual(self.click(pr(1)), (True, "WS-1 is in Team Testing In Progress"))

    def test_a_change_request_since_the_menu_was_drawn_stops_it(self):
        live = pr(1, waiting=True, blockers=[{"author": "a", "at": "2026-12-28T00:00:00Z"}])
        self.assertEqual(self.click(live), (False, "The ticket wasn't moved"))


if __name__ == "__main__":
    unittest.main()
