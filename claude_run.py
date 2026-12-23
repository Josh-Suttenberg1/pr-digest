"""Headless Claude runs (`claude -p`): the environment, the launch, and reading the answer.

`run` is the one place a prompt goes to Claude and comes back as an envelope. Callers
pass their model and tool lists, and turn `ClaudeError` into their own error type. The
reviewer agents launch in review/review_pr.py `run_agent`, which streams stderr to a log,
and share the rest of this module.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

COURSIER_BIN = Path("~/Library/Application Support/Coursier/bin").expanduser()
SDKMAN_JAVA = Path("~/.sdkman/candidates/java/current").expanduser()

READ = ["Read", "Grep", "Glob"]
# What a run that only reads may never do. The first list leaves `gh` out altogether; the
# second is for runs allowed to read a PR with it.
DENY_WRITES = ["Write", "Edit", "NotebookEdit", "Bash(gh:*)", "Bash(curl:*)",
               "Bash(git push:*)", "WebFetch", "WebSearch", "Agent"]
DENY_WRITES_GH_READS = [
    "Write", "Edit", "NotebookEdit", "Bash(gh api:*)", "Bash(gh pr comment:*)",
    "Bash(gh pr review:*)", "Bash(gh pr merge:*)", "Bash(gh pr edit:*)", "Bash(curl:*)",
    "Bash(git push:*)", "WebFetch", "WebSearch", "Agent"]


class ClaudeError(RuntimeError):
    """A run gave no answer. `envelope` holds what it did return (its cost, its denied
    tool calls), {} when nothing could be read."""

    def __init__(self, message: str, envelope: dict | None = None, timed_out: bool = False):
        super().__init__(message)
        self.envelope = envelope or {}
        self.timed_out = timed_out


def env() -> dict:
    """The environment for every command run in the background (claude, gh, git, a fix's
    validate command). launchd and SwiftBar start with a bare PATH, so this adds the
    tool dirs a login shell would have: Homebrew, ~/.local/bin, and Coursier's bin,
    where sbt lives. With no JAVA_HOME set it uses sdkman's current Java, the one a
    login shell runs sbt with, rather than whatever /usr/bin/java resolves to."""
    out = dict(os.environ)
    extra = [str(Path("~/.local/bin").expanduser()), "/opt/homebrew/bin", "/usr/local/bin",
             str(COURSIER_BIN)]
    if not out.get("JAVA_HOME") and (SDKMAN_JAVA / "bin" / "java").exists():
        out["JAVA_HOME"] = str(SDKMAN_JAVA)
    if out.get("JAVA_HOME"):
        extra.insert(0, str(Path(out["JAVA_HOME"]) / "bin"))
    out["PATH"] = ":".join(extra + [out.get("PATH", "/usr/bin:/bin")])
    return out


def logged_in() -> bool | None:
    """Whether the claude CLI is logged in; None when it can't be told."""
    try:
        out = subprocess.run(["claude", "auth", "status", "--json"], capture_output=True,
                             text=True, timeout=30, env=env()).stdout
        value = json.loads(out).get("loggedIn")
        return value if isinstance(value, bool) else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def json_object(text: str, where: str = "in the result") -> dict:
    """The JSON object in an answer, past any prose or code fence around it. Raises
    ValueError when there isn't one."""
    start, end = (text or "").find("{"), (text or "").rfind("}")
    if start < 0 or end <= start:
        raise ValueError(f"no JSON object {where}")
    data = json.loads(text[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError(f"no JSON object {where}")
    return data


def has_keys(*keys: str):
    """A `usable` for `run`: the text holds a JSON object with at least one of `keys`."""
    def usable(text: str) -> bool:
        try:
            return bool(set(keys) & json_object(text).keys())
        except ValueError:
            return False
    return usable


def final_answer(envelope: dict, usable) -> dict:
    """`envelope` with `result` set to the run's last message that `usable` accepts.

    A headless run that ends with background commands still going is woken again when they
    stop, and `result` is then its remark about them; the messages `result` displaced are in
    `earlier_results`, read here as oldest first. When none is usable the envelope is returned as it
    came, so the caller reports what the run actually said."""
    earlier = envelope.get("earlier_results")
    texts = [*(earlier if isinstance(earlier, list) else []), envelope.get("result")]
    for text in reversed(texts):
        if isinstance(text, str) and usable(text):
            return {**envelope, "result": text}
    return envelope


def run(prompt: str, *, model: str, timeout: int, cwd=None, allowed=(), denied=(), extra=(),
        usable=None, what: str = "claude", runner=None) -> dict:
    """One `claude -p` run with the prompt on stdin; its envelope, with the answer in
    `result`. Raises ClaudeError on a timeout, unreadable output or a failed run.

    Tools outside `allowed` are refused rather than asked about, and no MCP server is
    loaded. `usable` says what counts as an answer (`final_answer`); without it only the
    run's last message does. `what` names the run in errors. `runner` stands in for
    subprocess.run."""
    argv = ["claude", "-p", "--model", model, "--output-format", "json",
            "--permission-mode", "dontAsk", "--strict-mcp-config", *extra]
    if allowed:
        argv += ["--allowedTools", *allowed]
    if denied:
        argv += ["--disallowedTools", *denied]
    try:
        proc = (runner or subprocess.run)(argv, input=prompt, capture_output=True, text=True,
                                          cwd=str(cwd) if cwd else None, env=env(),
                                          timeout=timeout)
    except subprocess.TimeoutExpired:
        took = f"{timeout // 60} min" if timeout >= 60 else f"{timeout}s"
        raise ClaudeError(f"{what} timed out after {took}", timed_out=True)
    try:
        envelope = json.loads(proc.stdout or "{}")
    except ValueError:
        envelope = None
    if not isinstance(envelope, dict):
        raise ClaudeError(f"{what} returned no JSON (exit {proc.returncode})")
    if usable:
        envelope = final_answer(envelope, usable)
    if envelope.get("is_error") or not envelope.get("result"):
        said = envelope.get("result") or proc.stderr or proc.stdout or f"exit {proc.returncode}"
        raise ClaudeError(f"{what} failed: {str(said)[:300]}", envelope)
    return envelope
