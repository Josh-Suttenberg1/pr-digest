"""Rules several surfaces share: titles without ticket keys, the menu's settle mode, the
classify settings, and which end of a long review history gets read."""

import unittest
from unittest import mock

from triage import mine, priority
from watcher import render
import swiftbar_plugin as menu


class TitleTest(unittest.TestCase):
    def test_title_without_keys(self):
        for title, want in (
                ("CONN-1: Add UTF-8 export", "Add UTF-8 export"),
                ("[CONN-1] Fix y", "Fix y"),
                ("[WS-1, WS-2] Wait for x", "Wait for x"),
                ("[INTERNAL REVIEW] CONN-813: Store y", "[INTERNAL REVIEW] Store y"),
                ("Revert CONN-1 change", "Revert CONN-1 change"),
                ("CONN-1", ""), ("", ""), (None, "")):
            with self.subTest(title):
                self.assertEqual(priority.title_without_keys(title), want)

    def test_popup_subtitle_keeps_the_words_whole(self):
        pr = {"title": "[WS-1, WS-2] Wait for x", "repo": "ui", "number": 1}
        self.assertEqual(render.subtitle(pr), "WS-1 · Wait for x")


class SettingsTest(unittest.TestCase):
    CFG = {"me": "me", "watcher": {"auto_settle": "shadow", "required_approvals": 2},
           "priority": {"stale_after_days": 3, "max_engaged_for_stale": 1},
           "triage": {"pod": ["m0n01d"]}}

    def test_the_menu_reads_the_configured_settle_mode(self):
        with mock.patch.object(menu.settings, "load", return_value=self.CFG), \
                mock.patch("watcher.followup.load_acks", return_value={}):
            self.assertEqual(menu._settle(), {"mode": "shadow", "me": "me", "acks": {}})

    def test_classify_config(self):
        self.assertEqual(priority.classify_config(self.CFG),
                         {"required": 2, "stale_after_days": 3, "max_engaged": 1,
                          "pod": frozenset({"m0n01d"})})


class LongHistoryTest(unittest.TestCase):
    def test_your_prs_read_the_newest_reviews_and_comments(self):
        import inspect
        source = inspect.getsource(mine)
        self.assertIn("      reviews(last:100)", source)
        self.assertIn("\n      comments(last:100)", source)


if __name__ == "__main__":
    unittest.main()
