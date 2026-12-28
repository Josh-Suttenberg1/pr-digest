"""A top-level comment left after your approval or change request answers whatever came
before it: the PR stays with its author until something newer happens."""

from __future__ import annotations

import unittest
from unittest import mock

from triage import reviews as R

ME, AUTHOR = "me", "dknight-avetta"
REVIEWED, PUSHED, REREQUESTED, COMMENTED, LATER = (
    "2026-12-22T16:24:00Z", "2026-12-23T18:02:00Z", "2026-12-23T18:03:00Z",
    "2026-12-23T18:39:00Z", "2026-12-24T09:00:00Z")


def comment(who, at):
    return {"user": {"login": who}, "created_at": at}


def request(at):
    return {"event": "review_requested", "created_at": at,
            "requested_reviewer": {"login": ME}}


class CommentAfterReviewTest(unittest.TestCase):
    def triage(self, decision="CHANGES_REQUESTED", comments=(comment(ME, COMMENTED),),
               requests=(REREQUESTED,), pushes=((PUSHED, "bbb2"),), head="bbb2", inline=(),
               head_ref="WS-5349", standing=()):
        st = {"owner_repo": "avetta/ui", "pr_number": 9617, "author": AUTHOR, "me": ME,
              "teams": [], "head_sha": head, "head_ref": head_ref, "approvals": [],
              "change_requests": {}, "standing": list(standing), "mine": (decision, "aaa1"),
              "commented": True, "my_review": (REVIEWED, "aaa1"), "author_reviews": [],
              "requested": True, "issue_comments": list(comments),
              "timeline": [request(at) for at in requests]}

        def gh(args):
            if any(a.endswith("/activity") for a in args):
                return [{"timestamp": at, "after": sha} for at, sha in pushes]
            if any(a.endswith("/pulls/9617/comments") for a in args):
                return list(inline)
            self.fail(f"unexpected call: {args}")

        # Any commit range that isn't empty counts as real work.
        with mock.patch.object(R, "_gh_json", gh), \
                mock.patch.object(R, "_new_work_since", lambda *a: True):
            return R._triage(st)[0]

    def test_a_comment_after_the_re_request_leaves_it_with_the_author(self):
        self.assertEqual(self.triage(), "author")
        self.assertEqual(self.triage("APPROVED"), "author")

    def test_without_the_comment_the_re_request_is_yours(self):
        self.assertEqual(self.triage(comments=()), "needs_you")
        self.assertEqual(self.triage("APPROVED", comments=()), "needs_you")

    def test_a_comment_made_before_the_re_request_does_not_answer_it(self):
        early = (comment(ME, "2026-12-23T18:02:30Z"),)
        self.assertEqual(self.triage(comments=early), "needs_you")

    def test_a_newer_re_request_brings_it_back(self):
        self.assertEqual(self.triage(requests=(REREQUESTED, LATER)), "needs_you")
        self.assertEqual(self.triage("APPROVED", requests=(REREQUESTED, LATER)), "needs_you")

    def test_a_push_after_the_comment_brings_it_back(self):
        pushes = ((PUSHED, "bbb2"), (LATER, "ccc3"))
        self.assertEqual(self.triage(pushes=pushes, head="ccc3"), "needs_you")

    def test_an_author_answer_after_the_comment_brings_it_back(self):
        self.assertEqual(
            self.triage(comments=(comment(ME, COMMENTED), comment(AUTHOR, LATER))), "needs_you")
        thread = ({"id": 1, "user": {"login": ME}, "created_at": REVIEWED},
                  {"id": 2, "in_reply_to_id": 1, "user": {"login": AUTHOR}, "created_at": LATER})
        self.assertEqual(self.triage(inline=thread), "needs_you")

    def test_an_unknown_head_at_the_comment_keeps_it_on_you(self):
        self.assertEqual(self.triage(pushes=()), "needs_you")
        self.assertEqual(self.triage(head_ref=""), "needs_you")


if __name__ == "__main__":
    unittest.main()
