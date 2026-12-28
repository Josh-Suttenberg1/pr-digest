"""Your open PRs as a message to paste in a team chat, from the menu's "Copy my PRs to
share" under Your PRs.

One bullet per PR that needs someone else's review, longest wait first: a link, the title,
how long it has been up for review and what it still needs. Drafts, PRs with every approval
they need, and PRs whose change request is waiting on you are left out. Under each PR, a
thank-you naming everyone who has reviewed it, and whether anything pushed since then needs
reading or was only a merge of the base branch. The clipboard gets two versions: HTML, which chat apps paste as
nested bullets with links, and plain text with bare URLs for everything else.

How long a PR has waited counts from when it last left draft (`ready_at`), or from when
it was opened if it was never a draft.
"""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from html import escape
from typing import Callable

from triage import priority

INTRO = "These PRs of mine need a review, longest wait first:"

# `pbcopy` only writes plain text; AppKit's pasteboard takes both versions at once.
# argv: plain text, HTML, and a pasteboard name ("" is the clipboard).
_COPY_JS = """
ObjC.import('AppKit');
function run(argv) {
  const pb = argv[2] ? $.NSPasteboard.pasteboardWithName(argv[2]) : $.NSPasteboard.generalPasteboard;
  pb.clearContents;
  const ok = pb.setStringForType(argv[0], 'public.utf8-plain-text')
          && pb.setStringForType(argv[1], 'public.html');
  if (!ok) throw new Error('the clipboard refused the text');
}
"""


def shareable(rows: list[dict], required: int = 2) -> list[dict]:
    """The PRs that need someone else's review, longest wait first."""
    return sorted((r for r in rows if not r.get("isDraft") and needs(r, {}, required)),
                  key=lambda r: _since(r) or "~")


def _since(row: dict) -> str:
    return row.get("ready_at") or row.get("created_at") or ""


def waited(row: dict, now: datetime) -> str:
    """'up for review 5 days', in calendar days of your own time zone; '' with no date."""
    try:
        start = datetime.fromisoformat(_since(row).replace("Z", "+00:00"))
    except ValueError:
        return ""
    days = (now.astimezone().date() - start.astimezone().date()).days
    if days <= 0:
        return "up for review since today"
    return f"up for review {days} day{'' if days == 1 else 's'}"


def needs(row: dict, nick, required: int) -> str:
    """What review the PR still needs, in words; '' when it needs none, or when a change
    request is waiting on you."""
    def who(entries):
        return priority.names([e["author"] for e in entries], nick)

    approvals = row.get("approvals") or []
    if row.get("blockers"):
        return ""
    if row.get("answered_change_requests"):
        return f"needs a re-review from {who(row['answered_change_requests'])}"
    missing = required - len(approvals)
    if missing > 0:
        return f"needs {missing} {'more ' if approvals else ''}approval{'' if missing == 1 else 's'}"
    if row.get("last_push_required") and not any(a.get("on_head", True) for a in approvals):
        return "needs a fresh approval on the latest push"
    return ""


def thanks(row: dict, nick) -> str:
    """'Thank you Woods and Prof for already reviewing'; '' when nobody has."""
    people = priority.names(row.get("reviewers") or [], nick)
    return f"Thank you {people} for already reviewing" if people else ""


def _has_new_work(row: dict, base: str) -> bool:
    """Whether anything after `base` needs reading, from the diffs in the local clone
    (triage/reviews.py `_new_work_since`). True when that can't be told."""
    from triage import reviews
    return reviews._new_work_since(row["repo"], row["number"], base, row["head_oid"])


def pushed_since(row: dict, nick, has_new_work: Callable = _has_new_work) -> list[str]:
    """What was pushed after each reviewer's latest review, one line per distinct answer:
    'Since Kyler reviewed: only merged main, nothing new to review'."""
    said: dict[str, list[str]] = {}
    for login in row.get("reviewers") or []:
        new = row["new_since"][login]
        commits, base_ref = new["commits"], row["base_ref"]
        if not commits and not new["merges"]:
            what = "nothing new pushed"
        elif not has_new_work(row, new["base"]):
            what = (f"only merged {base_ref}, nothing new to review" if not commits
                    else "only whitespace changes, nothing new to review")
        elif commits:
            what = (f"{commits} new commit{'' if commits == 1 else 's'} with real changes, "
                    "needs a real review")
        else:
            what = f"merged {base_ref}, and the conflict fixes may need a look"
        said.setdefault(what, []).append(login)
    return [f"Since {priority.names(who, nick)} reviewed: {what}" for what, who in said.items()]


def message(rows: list[dict], nick, required: int = 2, now: datetime | None = None,
            has_new_work: Callable = _has_new_work) -> tuple[str, str]:
    """The message as (plain text, HTML); two empty strings with nothing to share."""
    now = now or datetime.now(timezone.utc)
    text, html = [], []
    for row in shareable(rows, required):
        name = f"{row['repo']}#{row['number']}"
        status = ", ".join(x for x in (waited(row, now), needs(row, nick, required)) if x)
        notes = [x for x in (thanks(row, nick), *pushed_since(row, nick, has_new_work)) if x]
        text.append(f"- {name}: {row['title']} ({status})\n  {row['url']}")
        text += [f"  - {note}" for note in notes]
        sub = f"<ul>{''.join(f'<li>{escape(x)}</li>' for x in notes)}</ul>" if notes else ""
        html.append(f'<li><a href="{escape(row["url"])}">{escape(name)}</a>: '
                    f"{escape(row['title'])} ({escape(status)}){sub}</li>")
    if not text:
        return "", ""
    return (INTRO + "\n" + "\n".join(text),
            f'<meta charset="utf-8"><p>{escape(INTRO)}</p><ul>{"".join(html)}</ul>')


def copy(text: str, html: str, run: Callable = subprocess.run, pasteboard: str = "") -> None:
    """Put both versions on the clipboard. Raises RuntimeError when macOS refuses."""
    proc = run(["osascript", "-l", "JavaScript", "-e", _COPY_JS, text, html, pasteboard],
               capture_output=True, text=True, timeout=15)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "osascript failed")
