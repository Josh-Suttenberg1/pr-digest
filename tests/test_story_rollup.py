import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import swiftbar_plugin as menu
from review import brief
from review import story_rollup as R

UI = "https://github.com/avetta/ui/pull/9"
GQL = "https://github.com/avetta/graphqlservice/pull/7"
LONE = "https://github.com/avetta/api/pull/3"
GROUPS = {"ABC-2": {"key": "ABC-1", "summary": "Migrate to REST", "type": "user story"},
          "ABC-3": {"key": "ABC-1", "summary": "Migrate to REST", "type": "user story"}}
STS = {UI: {"title": "[ABC-2] Fetch over REST", "author": "dk"},
       GQL: {"title": "ABC-3: Remove the queries", "author": "dk"},
       LONE: {"title": "ABC-9: something else", "author": "x"}}
HEADS = {UI: "a" * 40, GQL: "b" * 40, LONE: "c" * 40}

DRAFT = """Reviewer: pr-reviewer · coworker review

## {key} (thing) · avetta/{repo}#{n} · @dk · head {head}
🔗 https://github.com/avetta/{repo}/pull/{n}
**TL;DR:** 🟢 Ready — no changes required.

### Summary
It does the {repo} part.

### Issues
None.

### Decisions for you
1. **Approve.**
"""


def recs(ui_head=HEADS[UI], gql_head=HEADS[GQL], folder: Path | None = None):
    def rec(repo, n, head, key):
        draft = (folder or Path("/nonexistent")) / f"{key}-{repo}.md"
        if folder:
            draft.write_text(DRAFT.format(key=key, repo=repo, n=n, head=head))
        return {"head": head, "draft": str(draft), "notes": "", "severity": "clean"}
    return {"ui#9": rec("ui", 9, ui_head, "ABC-2"),
            "graphqlservice#7": rec("graphqlservice", 7, gql_head, "ABC-3")}


class FakeProc:
    pid = os.getpid()


class PlanTest(unittest.TestCase):
    def test_a_story_with_every_pr_drafted_is_ready(self):
        [g] = R.plan([UI, GQL, LONE], STS, GROUPS, {}, recs(), HEADS)
        self.assertEqual(g["key"], "ABC-1")
        self.assertTrue(g["ready"])
        self.assertEqual([m["pr"] for m in g["members"]], ["ui#9", "graphqlservice#7"])

    def test_a_pr_still_drafting_holds_the_check(self):
        [g] = R.plan([UI, GQL], STS, GROUPS, {}, recs(gql_head="old"), HEADS)
        self.assertFalse(g["ready"])
        self.assertEqual([m["pr"] for m in g["drafting"]], ["graphqlservice#7"])

    def test_a_failed_draft_is_left_out_rather_than_holding_the_check(self):
        sts = {**STS, LONE: {"title": "ABC-4 third", "author": "x"}}
        groups = {**GROUPS, "ABC-4": GROUPS["ABC-2"]}
        g, = R.plan([UI, GQL, LONE], sts, groups, {"api#3": {"status": "failed"}}, recs(), HEADS)
        self.assertTrue(g["ready"])
        self.assertEqual([m["pr"] for m in g["left_out"]], ["api#3"])
        self.assertIn("-api#3", g["signature"])

    def test_one_drafted_pr_and_one_failed_is_not_enough(self):
        [g] = R.plan([UI, GQL], STS, GROUPS, {"graphqlservice#7": {"status": "failed"}},
                     recs(gql_head="old"), HEADS)
        self.assertFalse(g["ready"])

    def test_prs_sharing_one_ticket_across_repos_form_a_group(self):
        sts = {UI: {"title": "ABC-5 web"}, GQL: {"title": "ABC-5 api"}}
        [g] = R.plan([UI, GQL], sts, {}, {}, recs(), HEADS)
        self.assertEqual(g["key"], "ABC-5")


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.started = []

    def popen(self, argv, **kw):
        self.started.append(argv[-1])
        return FakeProc()

    def run_schedule(self, rs, now=1000.0):
        return R.schedule([UI, GQL], STS, GROUPS, {}, rs, HEADS, {}, now, log=lambda m: None,
                          state_dir=self.dir, popen=self.popen)

    def test_starts_once_per_set_of_heads(self):
        self.assertEqual(self.run_schedule(recs()), ["ABC-1"])
        st = R.load("ABC-1", self.dir)
        st.update(status="done", pid=None)
        R.save(st, self.dir)
        self.assertEqual(self.run_schedule(recs()), [])
        heads = {**HEADS, GQL: "d" * 40}
        R.schedule([UI, GQL], STS, GROUPS, {}, recs(gql_head="d" * 40), heads, {}, 2000.0,
                   log=lambda m: None, state_dir=self.dir, popen=self.popen)
        self.assertEqual(self.started, ["ABC-1", "ABC-1"])

    def test_a_running_check_is_not_started_twice(self):
        self.run_schedule(recs())
        st = R.load("ABC-1", self.dir)
        st["run_signature"] = "something else"
        R.save(st, self.dir)
        self.assertEqual(self.run_schedule(recs()), [])

    def test_a_group_gone_for_a_day_is_forgotten(self):
        self.run_schedule(recs())
        st = R.load("ABC-1", self.dir)
        st.update(status="done", pid=None)
        R.save(st, self.dir)
        R.schedule([], STS, GROUPS, {}, {}, {}, {}, 5000.0, log=lambda m: None, state_dir=self.dir)
        self.assertIsNotNone(R.load("ABC-1", self.dir))
        R.schedule([], STS, GROUPS, {}, {}, {}, {}, 5000.0 + R.PRUNE_AFTER_S, log=lambda m: None,
                   state_dir=self.dir)
        self.assertIsNone(R.load("ABC-1", self.dir))


class ResultTest(unittest.TestCase):
    def test_reads_the_last_contract_line_and_drops_it(self):
        v, body = R.parse_result("They agree.\n\n### Land order\nui first.\n\nCONTRACT: agree\n")
        self.assertEqual(v, R.AGREE)
        self.assertNotIn("CONTRACT", body)
        self.assertTrue(body.endswith("ui first."))

    def test_a_missing_or_unknown_verdict_is_unclear(self):
        self.assertEqual(R.parse_result("nothing")[0], R.UNCLEAR)
        self.assertEqual(R.parse_result("CONTRACT: maybe")[0], R.UNCLEAR)

    def test_run_records_the_verdict_and_writes_the_page(self):
        folder = Path(tempfile.mkdtemp())
        state = folder / "state"
        rs = recs(folder=folder)
        [g] = R.plan([UI, GQL], STS, GROUPS, {}, rs, HEADS)
        R.save({"key": "ABC-1", "summary": "Migrate to REST", "status": "running",
                "members": g["members"], "left_out": [], "drafting": []}, state)
        cfg = {"review": {"drafts_dir": str(folder)}, "repos_root": ""}
        fake = lambda prompt: {"result": "They disagree on one field.\n\nCONTRACT: disagree",
                               "total_cost_usd": 0.4}
        with mock.patch("review.view_draft.render", side_effect=lambda p: p):
            self.assertEqual(R.run("ABC-1", cfg, claude=fake, state_dir=state), 0)
        st = R.load("ABC-1", state)
        self.assertEqual((st["status"], st["result"]["verdict"]), ("done", R.DISAGREE))
        self.assertEqual(R.status_line(st), "contract ❌")
        page = (folder / "ABC-1-rollup.md").read_text()
        self.assertIn("❌ The PRs disagree with each other", page)
        self.assertIn("## Contract", page)
        self.assertIn("They disagree on one field.", page)


class PageTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.state = self.folder / "state"
        self.cfg = {"review": {"drafts_dir": str(self.folder)}}
        [g] = R.plan([UI, GQL], STS, GROUPS, {}, recs(folder=self.folder), HEADS)
        self.members = g["members"]

    def page(self, **st):
        R.save({"key": "ABC-1", "summary": "Migrate to REST", "members": self.members,
                "left_out": [], "drafting": [], **st}, self.state)
        with mock.patch("review.view_draft.render", side_effect=lambda p: p):
            return R.assemble("ABC-1", self.cfg, state_dir=self.state).read_text()

    def result(self, heads=None):
        return {"verdict": R.AGREE, "body": "They agree.\n\n### Land order\nui first.",
                "heads": heads or {m["pr"]: m["head"] for m in self.members},
                "generated_at": "2026-12-21T21:00:00+00:00"}

    def test_verdict_first_then_one_section_per_pr_from_its_brief(self):
        page = self.page(status="done", result=self.result())
        self.assertTrue(page.startswith("# ABC-1 (Migrate to REST)"))
        self.assertLess(page.index("✅ The PRs agree"), page.index("## Contract"))
        ui, gql = page.index("## ABC-2 (thing) · avetta/ui#9"), page.index("## ABC-3 (thing)")
        self.assertLess(page.index("## Contract"), ui)
        self.assertLess(ui, gql)
        # the brief's own headings sit one level under the PR's
        self.assertIn("### Summary\n\nIt does the ui part.", page)
        self.assertIn("### What I propose", page)
        self.assertIn("Open this PR's own draft page", page)
        self.assertNotIn("older commits", page)

    def test_a_check_for_older_heads_says_so(self):
        heads = {m["pr"]: "0" * 40 for m in self.members}
        page = self.page(status="done", result=self.result(heads))
        self.assertIn("The check is for older commits", page)
        st = R.load("ABC-1", self.state)
        self.assertEqual(R.status_line(st), "contract ✅ (older commits)")

    def test_no_check_yet_still_shows_the_prs(self):
        page = self.page(status="idle")
        self.assertIn("No contract check yet", page)
        self.assertIn("### Summary", page)

    def test_the_rollup_page_is_not_briefed_as_a_review_draft(self):
        path = self.folder / "ABC-1-rollup.md"
        self.page(status="done", result=self.result())
        self.assertFalse(brief.is_review_draft(path, self.cfg))


class MenuTest(unittest.TestCase):
    def draw(self, st):
        e = {"key": "ABC-1", "summary": "Migrate to REST", "label": "user story · 2 sub-tasks",
             "children": []}
        out = io.StringIO()
        with mock.patch.object(menu, "_rollup_state", return_value=st), \
                mock.patch.object(menu, "_jira_url", return_value="https://jira/ABC-1"), \
                contextlib.redirect_stdout(out):
            menu.group_block(e, lambda kid: None)
        return out.getvalue().splitlines()

    def test_without_a_check_the_story_row_opens_jira(self):
        [row] = self.draw({})
        self.assertTrue(row.startswith("📘 ABC-1 Migrate to REST · user story · 2 sub-tasks |"))
        self.assertIn("href=https://jira/ABC-1", row)

    def test_with_a_check_the_story_row_shows_it_and_opens_the_rollup(self):
        st = {"key": "ABC-1", "status": "done", "members": [{"pr": "ui#9", "head": "a"},
                                                             {"pr": "g#7", "head": "b"}],
              "drafting": [], "result": {"verdict": R.AGREE, "heads": {"ui#9": "a", "g#7": "b"}}}
        lines = self.draw(st)
        self.assertTrue(lines[0].startswith("📘 ABC-1 Migrate to REST · user story · 2 sub-tasks · contract ✅ |"))
        self.assertIn("story_rollup.py", lines[0])
        self.assertIn("param2=--open", lines[0])
        self.assertTrue(any(x.startswith("--Open ABC-1 in Jira") for x in lines))
        self.assertTrue(any(x.startswith("--Re-run the contract check") for x in lines))


if __name__ == "__main__":
    unittest.main()
