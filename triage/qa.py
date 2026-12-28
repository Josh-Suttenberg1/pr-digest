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
"""

from __future__ import annotations

import json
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


def stage(ticket: dict | None) -> str:
    if not (ticket or {}).get("status"):
        return UNKNOWN
    if (ticket.get("type") or "").lower() in _NO_QA_TYPES:
        return NO_STEP
    return _STAGES.get(ticket["status"].lower(), OTHER)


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
    """{"status", "type"} of a ticket as Jira has it now, or None when it can't be read."""
    try:
        r = subprocess.run([cli, "jira", "workitem", "view", key, "--fields",
                            "status,issuetype", "--json"],
                           capture_output=True, text=True, timeout=TIMEOUT)
        fields = json.loads(r.stdout)["fields"] if r.returncode == 0 else {}
        return {"status": fields["status"]["name"], "type": fields["issuetype"]["name"]}
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return None
