import unittest

from watcher import for_you

URL = "https://github.com/acme/api/pull/7"


def event(id_, actor, kind, text="", at="2026-12-20T10:00:00Z", **kw):
    return {"id": id_, "at": at, "actor": actor, "kind": kind, "text": text, "url": f"{URL}#{id_}", **kw}


EVENTS = [
    event("opened", "dev", "opened"),
    event("t2", "sam", "comment", "Use one Maybe", thread=f"{URL}#t2"),
    event("a", "me", "comment", "Spinner never ends", thread=f"{URL}#a"),
    event("rv", "me", "changes_requested", "Two things"),
    event("a1", "dev", "reply", "Fixed, but as N/A", "2026-12-21T10:00:00Z", thread=f"{URL}#a", to="me"),
    event("t21", "dev", "reply", "Done in 3ca01d1.", "2026-12-21T10:00:00Z", thread=f"{URL}#t2", to="sam")]


def item(state="different", clear=False, **kw):
    return {"state": state, "clear": clear, "url": f"{URL}#a", "kind": "blocking", "replied": True,
            "title": "Spinner", "note": "Shows N/A.", "ticket": "", **kw}


def built(items, new=(), events=EVENTS, label="call", head=""):
    return for_you.build({"items": items, "new": list(new), "label": label, "reasons": [], "line": "x"},
                         events, "me", head)


class BuildTest(unittest.TestCase):
    def test_a_comment_done_another_way_is_the_thing_to_decide(self):
        b = built([item(), item("fixed", True)])
        self.assertEqual(b["todo"], "Decide 1 thing, then approve or reply")
        self.assertIn("Comment 1 (Spinner) was done another way", b["points"][0][0])
        self.assertIn(("The other 1 comment is settled.", ""), b["points"])
        self.assertIn(("Your change request blocks this PR until you approve.", f"{URL}#rv"), b["points"])

    def test_an_answer_is_the_authors_reply_in_your_thread_only(self):
        self.assertEqual([a["text"] for a in built([item()])["rows"][0]["answers"]], ["Fixed, but as N/A"])

    def test_a_change_belongs_to_the_reviewer_told_about_its_commit(self):
        b = built([], [{"what": "Merged two fields (3ca01d11047)", "why": "Unknown"},
                       {"what": "Renamed a file (fffff11111)", "why": "Unknown"}])
        self.assertEqual([c["by"] for c in b["changes"]], [[{"login": "sam", "url": f"{URL}#t2"}], []])
        self.assertEqual(b["todo"], "Look over 1 change nobody asked for, then approve")

    def test_waiting_and_done_say_so(self):
        self.assertIn("waiting on @dev", built([item("unanswered")], label="waiting")["todo"])
        self.assertTrue(built([item("fixed", True)], label="quick")["todo"].startswith("Approve:"))

    def test_nothing_to_do_once_you_approved_this_head(self):
        events = EVENTS + [event("ok", "me", "approved", at="2026-12-22T10:00:00Z", head="abc")]
        self.assertIn("Nothing to do", built([item()], events=events, head="abc")["todo"])
        self.assertIn("Decide", built([item()], events=events, head="def")["todo"])

    def test_the_section_links_both_sides_and_escapes_text(self):
        page = for_you.section_html(built([item(title="<b>x</b>")]), {"dev": "Dev"})
        self.assertIn(f'<a href="{URL}#a">Your comment ↗</a>', page)
        self.assertIn(f'<a href="{URL}#a1">Dev&#x27;s reply ↗</a>', page)
        self.assertNotIn("<b>x", page)


if __name__ == "__main__":
    unittest.main()
