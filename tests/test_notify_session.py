from __future__ import annotations

import json
import subprocess
import unittest
from unittest.mock import patch

import notify
import session


class Recorder:
    def __init__(self, swiftbar_up: bool):
        self.calls: list[list[str]] = []
        self.swiftbar_up = swiftbar_up

    def __call__(self, argv, **_):
        self.calls.append(argv)
        code = 0 if (argv[0] != "pgrep" or self.swiftbar_up) else 1
        return subprocess.CompletedProcess(argv, code, "", "")


class NotifyTests(unittest.TestCase):
    def test_swiftbar_url_encodes_every_value(self):
        url = notify.swiftbar_notify_url("p.1h.sh", "A & B", "x/y", "50% done", "https://g.com/a?b=1")
        self.assertEqual(
            url,
            "swiftbar://notify?plugin=p.1h.sh&title=A%20%26%20B&subtitle=x%2Fy"
            "&body=50%25%20done&href=https%3A%2F%2Fg.com%2Fa%3Fb%3D1",
        )

    def test_alert_uses_swiftbar_when_running(self):
        rec = Recorder(swiftbar_up=True)
        notify.alert("t", "s", "b", href="https://x", run=rec)
        self.assertEqual(rec.calls[-1][:2], ["open", "-g"])
        self.assertTrue(rec.calls[-1][2].startswith("swiftbar://notify?"))

    def test_alert_falls_back_to_terminal_notifier(self):
        rec = Recorder(swiftbar_up=False)
        notify.alert("t", "s", "b", href="https://x", run=rec)
        self.assertEqual(rec.calls[-1][0], notify.TERMINAL_NOTIFIER)
        self.assertIn("-open", rec.calls[-1])

    def test_banner_execute_wins_over_href(self):
        argv = notify.terminal_notifier_argv("t", "s", "b", href="https://x", execute="cmd", group="g")
        self.assertIn("-execute", argv)
        self.assertNotIn("-open", argv)
        self.assertEqual(argv[-2:], ["-group", "g"])


class SessionTests(unittest.TestCase):
    def test_command_quotes_prompt(self):
        cmd = session.claude_command("Let's review ABC-1 \"now\"", "/Users/x/avetta")
        self.assertEqual(cmd, "cd /Users/x/avetta && claude 'Let'\"'\"'s review ABC-1 \"now\"'")

    def test_applescript_escapes_quotes(self):
        script = session.iterm_script('claude "hi"')
        self.assertIn('write text "claude \\"hi\\""', script)


class FakeHerdr:
    """Stands in for subprocess.run: answers `herdr-app ls` with `spaces` (None: Herdr
    isn't up until `up_after` more ls calls) and `herdr-app do` with `do_reply`."""
    APP = "/h/herdr-app"

    def __init__(self, spaces=None, do_reply='{"space": "spN", "tab": "tbN", "terminal": "t9"}',
                 do_code=0, up_after=0):
        self.calls: list[list[str]] = []
        self.spaces, self.do_reply, self.do_code, self.up_after = spaces, do_reply, do_code, up_after

    def __call__(self, argv, **_):
        self.calls.append(list(argv))
        if argv[0] == self.APP and argv[1] == "ls":
            if self.up_after > 0:
                self.up_after -= 1
                return subprocess.CompletedProcess(argv, 1, "", "not running")
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"spaces": self.spaces or [], "recent": []}), "")
        if argv[0] == self.APP and argv[1] == "do":
            return subprocess.CompletedProcess(argv, self.do_code, self.do_reply, "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def do(self) -> tuple[str, dict] | None:
        hit = [c for c in self.calls if c[:2] == [self.APP, "do"]]
        return (hit[-1][2], json.loads(hit[-1][3])) if hit else None


def herdr_cfg(**session_overrides) -> dict:
    return {"workspace": "/w", "session": {"terminal": "herdr", "review_space": "Code Review",
                                           "mine_space": "My PRs", "herdr_app": FakeHerdr.APP,
                                           **session_overrides}}


SPACES = [{"id": "spR", "name": "code review", "machine": None},
          {"id": "spRemote", "name": "My PRs", "machine": "vps"},
          {"id": "spA", "name": "avetta", "machine": None}]


class HerdrLaunchTests(unittest.TestCase):
    def launch(self, run, prompt="Look at https://github.com/avetta/ui/pull/9484.", **kw):
        with patch.object(session.settings, "workspace", return_value="/w"), \
                patch.object(session, "tab_for", side_effect=lambda url, title="": "ui#9484"):
            return session.launch(prompt, herdr_cfg(), run, **kw)

    def test_review_session_opens_a_tab_in_the_existing_space_ignoring_case(self):
        run = FakeHerdr(SPACES)
        self.assertEqual(self.launch(run), 0)
        command, args = run.do()
        self.assertEqual(command, "tab.new")
        self.assertEqual(args, {"folder": "/w", "argv": ["claude"], "space": "spR", "name": "ui#9484",
                                "task": "Look at https://github.com/avetta/ui/pull/9484."})
        self.assertEqual(run.calls[-1], ["/usr/bin/open", "-b", session.HERDR_BUNDLE])

    def test_mine_makes_the_space_when_only_another_machine_has_one_by_that_name(self):
        run = FakeHerdr(SPACES)
        self.launch(run, mine=True, tab="WS-5938 (ui)")
        command, args = run.do()
        self.assertEqual(command, "space.new")
        self.assertEqual((args["name"], args["tab"]), ("My PRs", "WS-5938 (ui)"))
        self.assertNotIn("space", args)

    def test_no_tab_name_leaves_herdrs_own(self):
        run = FakeHerdr(SPACES)
        self.launch(run, tab="")
        self.assertNotIn("name", run.do()[1])

    def test_starts_herdr_and_waits_when_it_isnt_up(self):
        run = FakeHerdr(SPACES, up_after=2)
        with patch.object(session.time, "sleep"):
            self.assertEqual(self.launch(run), 0)
        self.assertEqual(run.calls[1], ["/usr/bin/open", "-b", session.HERDR_BUNDLE])
        self.assertEqual(run.do()[0], "tab.new")

    def test_falls_back_to_iterm_when_herdr_never_answers(self):
        run = FakeHerdr(SPACES, up_after=10**6)
        with patch.object(session.time, "sleep"), patch.object(session.time, "monotonic",
                                                               side_effect=[0, 0, 99]):
            self.launch(run)
        self.assertIsNone(run.do())
        self.assertEqual(run.calls[-1][0], "osascript")

    def test_falls_back_to_iterm_when_herdr_refuses(self):
        run = FakeHerdr(SPACES, do_reply='{"error": "nope"}', do_code=1)
        self.launch(run)
        self.assertEqual(run.calls[-1][0], "osascript")

    def test_iterm_setting_never_touches_herdr(self):
        run = FakeHerdr(SPACES)
        with patch.object(session.settings, "workspace", return_value="/w"):
            session.launch("hi", herdr_cfg(terminal="iterm"), run)
        self.assertEqual([c[0] for c in run.calls], ["osascript"])


class TabNameTests(unittest.TestCase):
    URL = "https://github.com/avetta/ui/pull/9484"

    def test_ticket_from_the_title(self):
        self.assertEqual(session.tab_for(self.URL, "[WS-5938] Tell the user"), "WS-5938 (ui)")

    def test_ticket_from_the_review_record_when_the_title_has_none(self):
        with patch("review.record.load", return_value={"key": "CONN-3208"}):
            self.assertEqual(session.tab_for(self.URL), "CONN-3208 (ui)")

    def test_repo_and_number_without_a_ticket(self):
        with patch("review.record.load", return_value=None):
            self.assertEqual(session.tab_for(self.URL + "#discussion_r1", "no key"), "ui#9484")

    def test_not_a_pr(self):
        self.assertEqual(session.tab_for("https://example.com"), "")
        self.assertEqual(session.tab_in("no link here"), "")


if __name__ == "__main__":
    unittest.main()
