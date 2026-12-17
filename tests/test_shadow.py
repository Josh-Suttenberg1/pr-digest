from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from watcher import shadow as S

ME = "josh"
PR = {"id": "PR_1", "repo": "api", "number": 7, "url": "https://github.com/avetta/api/pull/7",
      "title": "t"}
T0 = 1_800_000_000          # when the prediction was made
LATER = "2027-01-16T08:00:00Z"   # a day after T0


def snap(**kw):
    return {"id": "PR_1", "repo": "api", "state": "OPEN", "head": "h1", "reviews": [],
            "issue_comments": [], "threads": [], **kw}


def review(state, body=""):
    return {"author": ME, "state": state, "submitted_at": LATER, "body": body}


def thread(tid="T1", resolved=False, replies=()):
    return {"id": tid, "resolved": resolved,
            "comments": [{"author": "rev", "created_at": "2026-01-01T00:00:00Z", "body": "nit"},
                         *({"author": ME, "created_at": LATER, "body": b} for b in replies)]}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def predict(self, kind, **detail):
        return S.predict(kind, f"{kind}:x", PR, {"would": "w", **detail}, self.dir, now=T0)

    def outcome(self, s, commits=None, now=T0 + 60):
        done = S.reconcile({"PR_1": s}, ME, self.dir, now=now, commits=commits)
        return done[0][1:] if done else None


class PredictTest(Base):
    def test_a_prediction_is_logged_once_and_resolved_once(self):
        self.assertTrue(self.predict("reapprove", head="h1"))
        self.assertFalse(self.predict("reapprove", head="h1"))
        self.assertEqual(self.outcome(snap(reviews=[review("APPROVED")]))[0], S.MATCH)
        self.assertFalse(self.predict("reapprove", head="h1"))   # resolved keys stay done
        self.assertEqual([e["event"] for e in S.ledger(self.dir)], ["predicted", "resolved"])
        self.assertEqual(S.load_open(self.dir), {})


class ReapproveTest(Base):
    def setUp(self):
        super().setUp()
        self.predict("reapprove", head="h1")

    def test_waits_until_you_decide(self):
        self.assertIsNone(self.outcome(snap()))
        self.assertIsNone(self.outcome(snap(issue_comments=[{"author": ME, "created_at": LATER,
                                                             "body": "one more thing"}])))

    def test_approval_with_a_comment_is_partial(self):
        s = snap(reviews=[review("APPROVED")],
                 issue_comments=[{"author": ME, "created_at": LATER, "body": "also rename x"}])
        out, what = self.outcome(s)
        self.assertEqual(out, S.PARTIAL)
        self.assertIn("also rename x", what)

    def test_a_change_request_is_a_mismatch(self):
        self.assertEqual(self.outcome(snap(reviews=[review("CHANGES_REQUESTED", "no")]))[0],
                         S.MISMATCH)

    def test_a_new_push_or_a_merge_first_is_inconclusive(self):
        self.assertEqual(self.outcome(snap(head="h2"))[0], S.INCONCLUSIVE)

    def test_a_week_of_nothing_is_inconclusive(self):
        self.assertEqual(self.outcome(snap(), now=T0 + S.SHADOW_DAYS * 86400)[0], S.INCONCLUSIVE)


class HoldTest(Base):
    def test_approving_what_was_held_is_a_miss(self):
        self.predict("hold_reapprove", head="h1", reason="r")
        self.assertEqual(self.outcome(snap(reviews=[review("APPROVED")]))[0], S.MISSED)

    def test_leaving_a_held_fix_alone_agrees(self):
        self.predict("hold_autofix", thread_id="T1", path="a.scala", files=["a.scala"], base="b")
        self.assertEqual(self.outcome(snap(state="MERGED"))[0], S.AGREED)


class AutofixTest(Base):
    def setUp(self):
        super().setUp()
        self.predict("autofix", thread_id="T1", path="a.scala", files=["a.scala"], base="b")

    def test_waits_for_the_thread_to_be_answered(self):
        self.assertIsNone(self.outcome(snap(threads=[thread()]), commits=lambda p: {"a.scala"}))

    def test_the_same_files_and_an_answer_match(self):
        out, what = self.outcome(snap(threads=[thread(replies=["Done in abc"])]),
                                 commits=lambda p: {"a.scala"})
        self.assertEqual(out, S.MATCH)
        self.assertIn("Done in abc", what)

    def test_more_files_is_partial_and_no_change_is_a_mismatch(self):
        self.assertEqual(self.outcome(snap(threads=[thread(resolved=True)]),
                                      commits=lambda p: {"a.scala", "b.scala"})[0], S.PARTIAL)

    def test_pushing_back_without_code_is_a_mismatch(self):
        out, what = self.outcome(snap(threads=[thread(replies=["I'd rather keep it"])]),
                                 commits=lambda p: set())
        self.assertEqual(out, S.MISMATCH)
        self.assertIn("made no code change", what)


class AckTest(Base):
    def test_replying_to_an_ack_is_a_mismatch_and_leaving_it_matches(self):
        self.predict("ack", thread_id="T1", ack_at="2026-01-01T00:00:00Z")
        self.assertIsNone(self.outcome(snap(threads=[thread()])))
        self.assertEqual(self.outcome(snap(threads=[thread(replies=["thanks!"])]))[0], S.MISMATCH)

    def test_an_untouched_ack_matches_when_the_pr_closes(self):
        self.predict("ack", thread_id="T1", ack_at="2026-01-01T00:00:00Z")
        self.assertEqual(self.outcome(snap(state="MERGED", threads=[thread()]))[0], S.MATCH)


class ReportTest(Base):
    def test_the_report_counts_and_lists_the_differences(self):
        S.predict("reapprove", "k1", PR, {"would": "re-approve", "head": "h1"}, self.dir, now=T0)
        S.predict("reapprove", "k2", {**PR, "id": "PR_2"}, {"would": "re-approve", "head": "h"},
                  self.dir, now=T0)
        S.reconcile({"PR_1": snap(reviews=[review("CHANGES_REQUESTED", "nope")])}, ME, self.dir,
                    now=T0 + 60)
        text = S.report(self.dir)
        self.assertIn("| Re-approve someone's PR | 2 | 0 | 0 | 1 | 0 | 0 | 0 | 1 |", text)
        self.assertIn("MISMATCH · Re-approve someone's PR · api#7", text)
        self.assertIn("You:** you requested changes", text)

    def test_skips_are_logged_once_never_resolved_and_listed(self):
        detail = {"step": "preconditions", "reason": "the PR moved since the comment",
                  "link": "https://github.com/avetta/api/pull/7#discussion_r1"}
        self.assertTrue(S.skip("skip_autofix", "skip_autofix:j1", PR, detail, self.dir, now=T0))
        self.assertFalse(S.skip("skip_autofix", "skip_autofix:j1", PR, detail, self.dir, now=T0))
        self.assertEqual(S.load_open(self.dir), {})
        self.assertEqual(S.reconcile({"PR_1": snap(state="MERGED")}, ME, self.dir, now=T0 + 60), [])
        text = S.report(self.dir)
        self.assertIn("## Never judged: stopped before the assessment (1)", text)
        self.assertIn("api#7", text)
        self.assertIn("the PR moved since the comment", text)


if __name__ == "__main__":
    unittest.main()
