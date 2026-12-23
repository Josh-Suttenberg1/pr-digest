"""claude_run.py: the one launcher for headless Claude, and how its answer is read."""

import json
import subprocess
import unittest
from unittest import mock

import claude_run as C


def runner(envelope=None, stdout=None, **kw):
    out = json.dumps(envelope) if stdout is None else stdout
    return mock.Mock(return_value=mock.Mock(stdout=out, stderr=kw.get("stderr", ""), returncode=1))


class RunTest(unittest.TestCase):
    ANSWER = 'Here it is:\n```json\n{"verdict": "addressed"}\n```'
    REMARK = "The background search finished; nothing to add {to the above}."

    def go(self, r, **kw):
        return C.run("Judge it.", model="m", timeout=600, runner=r, **kw)

    def test_the_answer_is_taken_over_a_later_remark(self):
        r = runner({"result": self.REMARK, "earlier_results": [self.ANSWER]})
        self.assertEqual(self.go(r, usable=C.has_keys("verdict"))["result"], self.ANSWER)

    def test_without_usable_only_the_last_message_counts(self):
        r = runner({"result": self.REMARK, "earlier_results": [self.ANSWER]})
        self.assertEqual(self.go(r)["result"], self.REMARK)

    def test_the_command(self):
        r = runner({"result": "x"})
        self.go(r, allowed=C.READ, denied=["Bash"], extra=["--effort", "low"], cwd="/w")
        argv, kw = r.call_args[0][0], r.call_args[1]
        self.assertEqual(argv, ["claude", "-p", "--model", "m", "--output-format", "json",
                                "--permission-mode", "dontAsk", "--strict-mcp-config",
                                "--effort", "low", "--allowedTools", "Read", "Grep", "Glob",
                                "--disallowedTools", "Bash"])
        self.assertEqual((kw["input"], kw["cwd"], kw["timeout"]), ("Judge it.", "/w", 600))
        self.assertIn("/opt/homebrew/bin", kw["env"]["PATH"])

    def test_failures(self):
        late = mock.Mock(side_effect=subprocess.TimeoutExpired("claude", 600))
        for r, said in ((late, "claude timed out after 10 min"),
                        (runner(stdout="oops"), "claude returned no JSON (exit 1)"),
                        (runner(stdout="[]"), "claude returned no JSON (exit 1)"),
                        (runner(stdout="", stderr="no auth"), "claude failed: no auth"),
                        (runner({"is_error": True, "result": "overloaded"}), "claude failed: overloaded")):
            with self.subTest(said), self.assertRaises(C.ClaudeError) as ctx:
                self.go(r)
            self.assertEqual(str(ctx.exception), said)
            self.assertEqual(ctx.exception.timed_out, r is late)

    def test_a_failed_run_still_reports_its_cost(self):
        with self.assertRaises(C.ClaudeError) as ctx:
            self.go(runner({"is_error": True, "result": "x", "total_cost_usd": 2}))
        self.assertEqual(ctx.exception.envelope["total_cost_usd"], 2)

    def test_json_object(self):
        self.assertEqual(C.json_object(self.ANSWER), {"verdict": "addressed"})
        for text in ("", None, "none here", "{not json}"):
            with self.subTest(text), self.assertRaises(ValueError):
                C.json_object(text)


class AutofixGateTest(unittest.TestCase):
    def test_a_pass_followed_by_another_word_is_not_a_pass(self):
        """The Elm gate runs commands in the background; only its last message counts."""
        from watcher import autofix
        envelope = {"result": "The specs just failed.", "total_cost_usd": 0.5,
                    "earlier_results": ['{"validation": "pass", "conventions": "pass"}']}
        run = autofix.Fix.__new__(autofix.Fix)
        run.cfg = {"autofix": {}, "models": {"followup": "m"}}
        run.job, run.cost, run.wt = {}, 0.0, "/w"
        run.tools = mock.Mock(run=runner(envelope))
        text = run.claude("validate", "p", ["Read"], ["Bash"], 60)
        self.assertEqual(text, "The specs just failed.")
        with self.assertRaises(ValueError):
            autofix.parse_elm_gate(text)
        self.assertEqual(run.job["cost_usd"], 0.5)


if __name__ == "__main__":
    unittest.main()
