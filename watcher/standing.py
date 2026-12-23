"""Where someone else's PR stands against your review, as one label. Pure.

`build` turns a finished settle check (watcher/settle.py check) into:

  quick    every comment of yours is settled and nothing changed that nobody asked for: approving is a
           formality, and it is exactly what auto-settle would re-approve.
  call     something needs your judgment; `reasons` names it (pushback, a question, a
           fix that looks wrong, a follow-up with no linked ticket, code you haven't seen).
  waiting  the author still owes an answer or a change, and nothing needs you yet.

`approvable` says whether the page may offer Approve. It is separate from the label: new
code, or a follow-up the author says isn't needed, is your call and still approvable.

A comment the author partly did or did another way is approvable only once Claude has
judged the answer (`analysis`), and only from the page that shows it (`read_first`). A
blocking one never is.

A change another reviewer asked for is not your call: it is listed, and holds nothing.
`askers` decides that from the author's replies, never from Claude's account of why.

The follow-up rule: once anyone mentions a follow-up for a comment, that comment is open
until a reply links the ticket, the author says no follow-up is needed, or the change is
made in this PR. Claude classifies the mention (`FOLLOWUP_RULE`); `verify` checks a
claimed ticket against the replies themselves.
"""

from __future__ import annotations

import re

FOLLOWUP_RULE = (
    '"followup" is where a follow-up stands when the comment or any reply mentions leaving '
    'something for later, a follow-up or a separate ticket: "linked" (a reply gives the '
    'ticket; put its key in "ticket"), "not_needed" (the author says no follow-up is '
    'needed), "open" (mentioned, with no ticket given in a reply). Use "none" when nobody '
    "mentions one, or when this PR's commits already make the change. A comment that says "
    'something is fine as a follow-up mentions one. A promise to file a ticket is "open".')
FOLLOWUPS = ("none", "open", "linked", "not_needed")

_KEY = re.compile(r"\b(?:CONN|WS)-\d+\b|(?<=/browse/)[A-Z][A-Z0-9]+-\d+\b")


def ticket_keys(text: str) -> set[str]:
    """Jira keys in `text`: CONN and WS keys, and any project's key in a /browse/ link."""
    return set(_KEY.findall(text or ""))


def followup_of(verdict: dict) -> str:
    """A verdict's follow-up state; a deferral that doesn't say counts as open."""
    f = verdict.get("followup")
    if f in FOLLOWUPS and not (f == "none" and verdict.get("response") == "deferred"):
        return f
    return "open" if verdict.get("response") == "deferred" else "none"


def verify(verdict: dict, replies: list[str], own: str) -> str:
    """`followup_of`, with "linked" kept only when a reply really holds the ticket's key
    and it isn't the PR's own ticket (`own`: the PR's title)."""
    state = followup_of(verdict)
    if state != "linked":
        return state
    linked = ticket_keys("\n".join(replies)) - ticket_keys(own)
    claimed = ticket_keys(verdict.get("ticket") or "") or {str(verdict.get("ticket") or "").strip()}
    return "linked" if claimed & linked else "open"


_SHA = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b")


def askers(change: dict, replies: list[dict]) -> list[dict]:
    """[{login, url}]: the reviewers who asked for a change, or [] when nobody is known to
    have. `replies` are the author's, {to, text, url}, each in a thread `to` opened (`url`
    is the thread's). A change is credited only when every commit it cites is cited in one
    of them, so a commit no reviewer was told about stays yours to judge."""
    cited = change.get("commits") or []
    shas = {s[:7] for s in _SHA.findall(" ".join([change.get("what") or "", *map(str, cited)]))}
    out, found = {}, set()
    for r in replies:
        hit = shas & {s[:7] for s in _SHA.findall(r["text"])}
        if hit:
            found |= hit
            out.setdefault(r["to"], r["url"])
    return [{"login": a, "url": u} for a, u in out.items()] if shas and found == shas else []


def other_changes(result: dict | None, ask_ids) -> list[dict]:
    """The author's changes that serve none of your asks, each with `by` (`askers`)."""
    return [b for b in (result or {}).get("beyond") or []
            if str(b.get("for") or "").strip() not in ask_ids]


# state -> (icon, words in the counts, the reason it is your call or "" )
STATES = {
    "fixed": ("✅", "fixed", ""),
    "linked": ("↪️", "moved to a ticket", ""),
    "wrong": ("❌", "fix looks wrong", "fix looks wrong"),
    "pushback": ("✋", "pushed back", "pushed back"),
    "declined": ("✋", "follow-up declined", "follow-up declined"),
    "question": ("❓", "asked you something", "asked you something"),
    "unlinked": ("↪️", "follow-up not linked", "follow-up not linked"),
    "partial": ("🌓", "partly done", "partly done"),
    "different": ("🔀", "done another way", "done another way"),
    "blocking_deferred": ("↪️", "blocking comment deferred", "blocking comment deferred"),
    "pending": ("⏳", "agreed, not done yet", ""),
    "unanswered": ("⏳", "unanswered", ""),
}
_CALL_ORDER = ("wrong", "pushback", "question", "unlinked", "declined", "blocking_deferred",
               "partial", "different")
# state -> the choice a comment leaves you with, for every state in _CALL_ORDER.
DECIDE = {
    "wrong": "Ask for another fix, or accept this one",
    "pushback": "Accept their reason, or reply",
    "question": "Answer their question",
    "unlinked": "Ask for the ticket's link",
    "declined": "Approve without the follow-up, or ask for a ticket",
    "blocking_deferred": "Accept the ticket, or ask for the change in this PR",
    "partial": "Accept what's done, or ask for the rest",
    "different": "Accept their way, or ask for a change",
}
# States where the author's answer needs judging, so Claude writes an `analysis` of it.
JUDGED = ("wrong", "pushback", "partial", "different")
_READ_FIRST = ("partial", "different")
RECOMMEND = {"accept": "Claude would accept this", "ask": "Claude would ask for more"}
# States a commit alone can reach, so a line says whether words came with it.
_SAYS_REPLY = ("fixed", "partial", "different")
_APPROVABLE = ("fixed", "linked", "declined", "blocking_deferred")


def ask_state(verdict: dict, clear: bool) -> str:
    """One ask's key in STATES. `clear` is watcher/settle.py ask_clear."""
    if verdict.get("broken"):
        return "wrong"
    followup, response = followup_of(verdict), verdict.get("response") or "none"
    if followup == "open":
        return "unlinked"
    if followup == "not_needed":
        return "declined"
    if followup == "linked" and response in ("deferred", "done", "agreed_pending", "ack"):
        return "linked" if clear else "blocking_deferred"
    if response == "done":
        return "fixed" if verdict.get("exactly") else "different"
    return {"pushback": "pushback", "question": "question", "partial": "partial",
            "different": "different", "agreed_pending": "pending"}.get(response, "unanswered")


def ask_kind(ask: dict, verdict: dict) -> str:
    """What kind of comment the ask is (triage/comment_kind.py ORDER): its label, or for an
    unlabeled one, a nit when Claude judged it one."""
    from triage import comment_kind
    kind = ask.get("kind") or comment_kind.kind(ask.get("body") or "")
    return "nit" if kind in ("comment", "question") and verdict.get("optional") else kind


def author_replied(ask: dict, author: str) -> bool | None:
    """Whether the PR's author wrote in the ask's thread after your last comment there.
    None for a top-level ask, which has no thread to answer in."""
    if ask.get("where") != "inline" or not author:
        return None
    return any(c.get("author") == author for c in ask.get("later") or [])


def _acceptable(item: dict) -> bool:
    """Whether you can approve over a held comment after reading Claude's analysis of it."""
    return bool(item["state"] in _READ_FIRST and item.get("kind") != "blocking" and item.get("analysis"))


def unjudged(st: dict | None) -> bool:
    """Whether a saved standing has a comment that needs an analysis and was built by a
    check that didn't ask for one."""
    return any(not i.get("clear", True) and i["state"] in JUDGED and "analysis" not in i
               for i in (st or {}).get("items") or [])


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def build(asks: list[dict], result: dict | None, clear, *, decision: str = "none",
          why: list[str] = (), rebased: bool = False, merges_only: bool = False,
          author: str = "") -> dict | None:
    """{"label", "reasons", "approvable", "read_first", "line", "items": [{state, kind, replied,
    title, url, note, analysis, recommend, evidence, ticket, clear}], "new": [{what, why, by}]}, or None when there is nothing to
    say (no verdicts, and no re-approval in play). `clear(ask, verdict)` says an ask
    stands in the way of nothing. `author` is the PR's, for whether they replied."""
    from triage import comment_kind
    if rebased:
        return {"label": "call", "reasons": ["branch was rebased"], "approvable": False,
                "read_first": False, "line": "The branch was rebased, so new code can't be told from old",
                "items": [], "new": []}
    if result is None and decision == "none":
        return None
    verdicts = (result or {}).get("asks") or {}
    items = []
    for a in asks:
        v = verdicts.get(a["id"])
        if not v or not (v.get("asks") or followup_of(v) != "none"):
            continue
        ok = bool(clear(a, v))
        items.append({"state": ask_state(v, ok), "url": a.get("url") or "", "clear": ok,
                      "kind": ask_kind(a, v), "replied": author_replied(a, author),
                      "title": v.get("title") or comment_kind.summary(a.get("body") or "", 50),
                      "note": v.get("note") or "", "evidence": v.get("evidence") or "",
                      "analysis": v.get("analysis") or "", "recommend": v.get("recommend") or "",
                      "ticket": v.get("ticket") or "",
                      "silent": (v.get("response") or "none") == "none"})
    ids = {a["id"] for a in asks}
    new = [{"what": b.get("what") or "", "by": b.get("by") or [],
            "why": "Asked for by " + " and ".join(f"@{x['login']}" for x in b["by"])
            if b.get("by") else b.get("why") or ""} for b in other_changes(result, ids)]
    unasked = [n for n in new if not n["by"]]

    held = [i for i in items if not i["clear"]]
    reasons = [STATES[s][2] for s in _CALL_ORDER if any(i["state"] == s for i in held)]
    if unasked:
        reasons.append(_plural(len(unasked), "new change"))
    reasons += [w for w in why if w.endswith("still unanswered")]
    owed = [i for i in held if i["state"] in ("pending", "unanswered")]
    approvable = all(i["state"] in _APPROVABLE or _acceptable(i) for i in held)
    if reasons:
        label = "call"
    elif owed:
        label = "waiting"
        silent = sum(i["state"] == "unanswered" for i in owed)
        reasons = [f"{silent} of {len(items)} unanswered" if silent
                   else f"{len(owed)} of {len(items)} not done yet"]
    elif decision == "hold":
        # The re-approval is held for a reason no comment or change explains, so it
        # can't be called quick.
        label, reasons = "call", [(why[0] if why else "re-approval held")[:60]]
    else:
        label = "quick"
    return {"label": label, "reasons": reasons, "approvable": approvable,
            "read_first": approvable and any(_acceptable(i) for i in held),
            "line": _line(items, new, merges_only), "items": items, "new": new}


def _line(items: list[dict], new: list[dict], merges_only: bool) -> str:
    """'All 2 comments answered: 1 fixed, 1 moved to a ticket · no pushback · nothing
    else changed'."""
    parts = []
    if items:
        silent = sum(i["silent"] for i in items)
        n = len(items)
        counts = ", ".join(f"{c} {STATES[s][1]}" for s in STATES
                           for c in [sum(i["state"] == s for i in items)] if c)
        answered = ("Your comment was answered" if n == 1 else f"All {n} comments answered")
        parts.append(f"{answered}: {counts}" if not silent
                     else f"{n - silent} of {_plural(n, 'comment')} answered: {counts}")
        if not any(i["state"] in ("pushback", "declined") for i in items):
            parts.append("no pushback")
    else:
        parts.append("No open comments of yours")
    asked = sum(bool(n["by"]) for n in new)
    if merges_only or not new:
        parts.append("only merges since your review" if merges_only else "nothing else changed")
    if not merges_only and asked:
        parts.append(f"{_plural(asked, 'change')} other reviewers asked for")
    if not merges_only and len(new) > asked:
        parts.append(f"{_plural(len(new) - asked, 'change')} nobody asked for")
    return " · ".join(parts)


def to_decide(st: dict) -> list[dict]:
    """The comments that need your judgment, the most pressing first."""
    held = [i for i in st.get("items") or [] if not i["clear"] and i["state"] in DECIDE]
    return sorted(held, key=lambda i: _CALL_ORDER.index(i["state"]))


def why_call(st: dict) -> list[str]:
    """What needs your judgment, naming the first comment: ['Supplier Home lost its retry
    (done another way)', '1 more comment', '2 new changes']."""
    items = to_decide(st)
    if not items:
        return list(st["reasons"])
    words = {STATES[s][2] for s in _CALL_ORDER}
    out = [f"{items[0]['title']} ({STATES[items[0]['state']][2]})"]
    if len(items) > 1:
        out.append(_plural(len(items) - 1, "more comment"))
    return out + [r for r in st["reasons"] if r not in words]


def details(item: dict) -> list[str]:
    """For a comment that needs your judgment: what the author did or said, then the
    choice it leaves you, or where Claude stands when its analysis is in the draft. []
    for any other."""
    if item.get("clear", True) or item["state"] not in DECIDE:
        return []
    choice = f"Your call: {DECIDE[item['state']]}"
    if item.get("analysis"):
        lead = RECOMMEND.get(item.get("recommend") or "")
        choice = f"{lead + '. ' if lead else ''}Its analysis is in the draft"
    return [x for x in (item.get("note") or "", choice) if x]


def analysis_text(item: dict) -> str:
    """'Claude would accept this: <analysis>'; '' without one."""
    if not item.get("analysis"):
        return ""
    return f"{RECOMMEND.get(item.get('recommend') or '', 'Claude')}: {item['analysis']}"


def action(st: dict, verb: str) -> str:
    """The menu row's lead: 'Quick approve', 'Your call: Retry is gone (pushed back) + 2 new
    changes', '1 of 3 unanswered'. `verb` is "approve" or "reapprove"."""
    if st["label"] == "quick":
        return "Quick re-approve" if verb == "reapprove" else "Quick approve"
    if st["label"] == "waiting":
        return st["reasons"][0]
    why = why_call(st)
    more = len(why) - 3
    return "Your call: " + " + ".join(why[:3]) + (f" + {more} more" if more > 0 else "")


def item_text(item: dict) -> str:
    """'🟨 ✅ Archive-tab helper times out · fixed in f620d12, no reply': your comment's kind
    as a square, then what became of it. Whether the author wrote back is said only for
    the states that don't already mean they did. A comment that needs your judgment has
    its note in `details` instead."""
    from triage import comment_kind
    icon, words, _ = STATES[item["state"]]
    sha = re.search(r"\b[0-9a-f]{7,40}\b", item.get("evidence") or "")
    if item["state"] == "fixed" and sha:
        words = f"fixed in {sha.group(0)[:7]}"
    elif item["state"] == "linked" and item.get("ticket"):
        words = f"moved to {item['ticket']}"
    elif item["state"] in ("pushback", "declined", "question", "wrong") and item.get("note") and not details(item):
        words += f": {item['note']}"
    if item["state"] in _SAYS_REPLY and item.get("replied") is not None:
        words += ", replied" if item["replied"] else ", no reply"
    square = comment_kind.SQUARES.get(item.get("kind") or "")
    return f"{square + ' ' if square else ''}{icon} {item['title']} · {words}"


def latest(jobs: list[dict], head: str = "") -> dict | None:
    """The PR's newest settle check when it is finished and has a standing (on `head`,
    when given); None while a newer one is queued, running or failed."""
    checks = [j for j in jobs if j.get("trigger") == "settle"
              and j.get("status") not in ("cleared", "dismissed")]
    job = max(checks, key=lambda j: j.get("created_at") or "", default=None)
    if not job or job.get("status") not in ("ready", "reapproved") or not job.get("standing"):
        return None
    return job if not head or job.get("head") == head else None
