"""Where a PR of yours stands with QA once its code review is done, from its Jira ticket's
status, for the menu's "Code review done" section.

`stage(ticket)` reads a ticket record ({"key", "status", "type", "since"}, from
triage/jira.py `statuses`):

  handoff   still in its code review status: QA doesn't know it's ready, so moving it is
            on you
  returned  in a development status: testing sent it back, or it never reached review
  queued    waiting for someone to pick it up for testing
  testing   being tested
  passed    QA passed it
  no_step   its issue type has no QA status (a CONN sub-task, a spike)
  other     any other status (Blocked, Integration, ...)
  unknown   the ticket couldn't be read

`move(key, ...)` takes a ticket from its code review status to where QA picks it up. CONN
has a queue for that ("Ready for Team Testing"); WS doesn't, so it goes to "Team Testing In
Progress".

`has_test_steps(description)` says whether a ticket tells a tester what to do: a section of
its description labelled as testing, with something under it. Steps in a comment don't
count, since a tester reads the description.
"""

from __future__ import annotations

import json
import re
import subprocess
from typing import Callable

HANDOFF, RETURNED, QUEUED, TESTING = "handoff", "returned", "queued", "testing"
PASSED, NO_STEP, OTHER, UNKNOWN = "passed", "no_step", "other", "unknown"

_STAGES = {
    "code review": HANDOFF, "in review": HANDOFF,
    "open": RETURNED, "ready for development": RETURNED, "in development": RETURNED,
    "in progress": RETURNED,
    "ready for team testing": QUEUED,
    "team testing in progress": TESTING,
    "team tests passed": PASSED, "ready to merge": PASSED,
}
_NO_QA_TYPES = ("sub-task", "spike", "non-code task")
_QA_STATUS = {"CONN": "Ready for Team Testing", "WS": "Team Testing In Progress"}

TIMEOUT = 45

# How a testing section is labelled: "How to test", "Testing instructions for QA", "Test 1:
# no timeout", "QA Validation Guide", "Acceptance Criteria for QA".
_TEST_LABEL = re.compile(
    r"^\W*(?:\d+\.\s*)?(?:how to test\b|testing\b|(?:manual |qa )?test (?:plan|steps|instructions"
    r"|notes|cases?|[a-z\d]\b)|qa (?:testing|test|validation|instructions|steps|notes)\b"
    r"|.*\bfor qa\b)", re.I)
_CONTAINERS = ("panel", "expand", "layoutSection", "layoutColumn")
_BOLD_LABEL_LEVEL = 7   # below every real heading, so any heading ends its section
_LABEL_MAX = 90
MIN_STEPS = 40          # characters under the label; "TBD" or "see PR" isn't a section


def stage(ticket: dict | None) -> str:
    if not (ticket or {}).get("status"):
        return UNKNOWN
    if (ticket.get("type") or "").lower() in _NO_QA_TYPES:
        return NO_STEP
    return _STAGES.get(ticket["status"].lower(), OTHER)


def _text(node: dict) -> str:
    if node.get("type") == "text":
        return node.get("text") or ""
    if node.get("type") in ("inlineCard", "blockCard"):
        return (node.get("attrs") or {}).get("url") or ""
    return "".join(_text(c) for c in node.get("content") or [])


def _blocks(node: dict):
    for child in node.get("content") or []:
        if child.get("type") in _CONTAINERS:
            yield from _blocks(child)
        else:
            yield child


def _label_level(block: dict) -> int | None:
    """A heading's level, `_BOLD_LABEL_LEVEL` for a short all-bold paragraph, else None."""
    if block.get("type") == "heading":
        return (block.get("attrs") or {}).get("level") or 1
    words = [c for c in block.get("content") or [] if _text(c).strip()]
    if (block.get("type") == "paragraph" and words and len(_text(block)) <= _LABEL_MAX
            and all(any(m.get("type") == "strong" for m in c.get("marks") or []) for c in words)):
        return _BOLD_LABEL_LEVEL
    return None


def has_test_steps(description) -> bool | None:
    """Whether a ticket's description (Atlassian Document Format) has a testing section with
    at least `MIN_STEPS` characters in it. None for a format this can't read."""
    if not description:
        return False
    if not isinstance(description, dict):
        return None
    inside, size = None, 0
    for block in _blocks(description):
        level = _label_level(block)
        if inside is not None and level is not None and level <= inside and level < _BOLD_LABEL_LEVEL:
            inside, size = None, 0
        if inside is None:
            if level is not None and _TEST_LABEL.search(_text(block).strip()):
                inside = level
            continue
        size += len(_text(block).strip())
        if size >= MIN_STEPS:
            return True
    return False


def qa_status(key: str) -> str:
    """The status that hands `key` to QA, or '' for a project not listed."""
    return _QA_STATUS.get(key.split("-")[0], "")


def move(key: str, cli: str, view: Callable, run: Callable = subprocess.run) -> str:
    """Hand `key` to QA and return its new status. `view(cli, key)` reads its live status and
    type. Raises RuntimeError, having moved nothing, when the ticket isn't in code review
    any more, and when Jira doesn't end up in the new status."""
    target = qa_status(key)
    if not target:
        raise RuntimeError(f"no QA status is known for {key}")
    now = view(cli, key)
    if not now:
        raise RuntimeError(f"couldn't read {key} from Jira")
    if stage(now) != HANDOFF:
        raise RuntimeError(f"{key} is in {now['status']}, not code review")
    if now.get("test_steps") is False:
        raise RuntimeError(f"{key} has no testing section for QA to follow")
    said = run([cli, "jira", "workitem", "transition", "--key", key, "--status", target, "--yes"],
               capture_output=True, text=True, timeout=TIMEOUT)
    # acli exits 0 on some refusals, so the ticket itself says whether it moved.
    after = (view(cli, key) or {}).get("status") or ""
    if after != target:
        lines = (said.stderr or said.stdout or "").strip().splitlines()
        raise RuntimeError(f"{key} is still in {after or 'an unknown status'}"
                           + (f": {lines[0]}" if lines else ""))
    return after


def read_status(cli: str, key: str) -> dict | None:
    """{"status", "type", "test_steps" (`has_test_steps`)} of a ticket as Jira has it now, or
    None when it can't be read."""
    try:
        r = subprocess.run([cli, "jira", "workitem", "view", key, "--fields",
                            "status,issuetype,description", "--json"],
                           capture_output=True, text=True, timeout=TIMEOUT)
        fields = json.loads(r.stdout)["fields"] if r.returncode == 0 else {}
        return {"status": fields["status"]["name"], "type": fields["issuetype"]["name"],
                "test_steps": has_test_steps(fields.get("description"))}
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return None
