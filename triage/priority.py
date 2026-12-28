"""Each PR's place in the menu: its section, its priority color, and why. Pure.

No network, no files, no clock: the caller passes `now` (mine() falls back to the
current time when it isn't given). The menu, the watcher's notifications, the status
files and the personal readouts all classify through here, so they never disagree
about a PR's color.

Every PR lands in exactly one section, with at most one color:

  My PRs (`MINE`), every open PR you author, under one of three sub-headers (`group`):
    Needs you
      red      a change request whose reviewer you haven't re-requested since, or a
               comment to answer (an open thread whose last human comment isn't yours,
               or an unanswered top-level comment) that isn't a nit or a suggestion.
      yellow   only nits and suggestions are waiting.
      red      also when an auto-fix (watcher/autofix.py) couldn't fix a comment:
               "Couldn't auto-fix: <reason>" leads the row.
      no dot   every comment waiting on you is being auto-fixed ("Claude is
               fixing …"); a comment being fixed never counts (`autofix_overlay`).
    Waiting on others
      no dot   waiting on a re-review (a reviewer you re-requested after their change
               request or approval) or on a review, naming who and since when.
      yellow   the same, once the wait passes `stale_after_days`: a cue to nudge.
      no dot   a GitHub draft with nothing to answer, or no reviewer requested.
    Ready
      no dot   `required` approvals, nothing to answer, no change request standing. In
               a repo that requires an approval of the latest push, one with none on
               its head commit says to get one before merging.
  Every row ends with its approval tally (`tally`) and, while it waits, its age.

  Other PRs, everyone else's open PRs. Each entry keeps the kind it was classified as
  (`section`: FOLLOWUP, OWED or OTHER); the menu shows them under Needs you (follow-ups
  and reviews you owe, `group` NEEDS), Waiting on others (`group` WAITING), a collapsed
  Already N+ approvals (`group` APPROVED) and a collapsed Nothing needed (`group`
  NOTHING).

  Follow-ups and mentions (`FOLLOWUP`), others' PRs you reviewed or commented on where
  someone responded since your last comment, and any PR where someone @mentioned you:
    red      someone @mentioned you; the author re-requested your review (whatever
             your earlier decision); a response landed in one of your blocking
             threads: a reply, or the code under it changed (the watcher's reply /
             outdated / moved triggers); or, while your change request stands (it is
             your latest decision), the author answered it outside any thread: real
             commits since your last review or comment, a top-level comment, or a
             review with a body (the watcher's change_request jobs).
             Every follow-up is red, whether or not the thread was blocking: someone
             is waiting on you.
  Each clears when you answer it: a new review of yours clears them all, and a
  change request's response also clears when you comment on the PR or the change
  request is dismissed (watcher/followup.py cleared_jobs).
  A PR you engaged with that has none of these is Waiting on others: the author is
  still working. That covers commits that touch none of your threads, or a comment
  that doesn't mention you, on a PR you only commented on.

  Reviews you owe (`OWED`), others' PRs you haven't reviewed, or whose review of yours
  was dismissed. A teammate's PR (`[triage] team`, `team_pr`) is one of them whether or
  not GitHub requests you, from when it was ready for review:
    new      it landed on you (reviews._waiting_since) on one of the last
             NEW_WORK_DAYS work days (`is_new`): green, and counted as `new` in the
             menu-bar title.
    yellow   no longer new, fewer than `required` approvals, and at most
             `max_engaged` people other than the author and bots have approved or
             commented: nobody else is on it.
    green    everything else. Shown, but not counted in the menu-bar title.
    red      instead, from the start, when the author is in `[triage] pod`: a pod
             member's PR is yours to review first. It stays red once others approve it;
             only failing CI parks it.

  Everything else (`OTHER`): Waiting on others, with no dot, when you left comments or
  a change request and the author hasn't responded to them; Already N+ approvals, ⚪
  low, when the triage put it in its well_approved bucket (`required` approvals that
  still stand and no change request), whether or not GitHub requests you; otherwise
  Nothing needed, ⚪ low, with the reason in words (parked, you approved, drafts).
  Never counted and never notified.

  Done for you (`done_for_you`), ✅, what pr-digest did on its own today: auto-fixes it
  pushed and automatic re-approvals it posted. Never counted, kept until dismissed or
  the next day.

A comment of yours is blocking when comment_kind tags it blocking, or when it was part
of a CHANGES_REQUESTED review and isn't tagged nit or suggestion (`is_blocking`).

A dismissed row (⌥ Dismiss in the menu) keeps its section, loses its dot and sorts
last, until activity newer than the dismissal arrives.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

from triage import comment_kind, qa

RED, YELLOW, GREEN, LOW = "red", "yellow", "green", "low"
# Something pr-digest did for you (Done for you): shown, never counted, never a popup
# of its own color.
DONE = "done"
# The colors a row can carry besides LOW, which never counts and never notifies.
COLORS = (RED, YELLOW, GREEN)
# The colors the menu-bar title counts: things to act on. A green review request
# counts only while it's new, as `new` (`title`).
COUNTED = (RED, YELLOW)
DOTS = {RED: "🔴", YELLOW: "🟡", GREEN: "🟢", LOW: "⚪", DONE: "✅"}
LEGEND = ("🔴 high priority · 🟡 medium · 🟢 on you, not urgent · ⚪ no action needed · "
          "✅ done for you")
# The menu's sections (swiftbar_plugin.py work_rows, note_rows), in menu order. Each
# is a kind of work; a row's dot is its priority.
REPLIES_NAME = "Replies to you"
YOURS_NAME = "Your PRs"
REVIEW_DONE_NAME = "Code review done"
NEW_NAME = "New reviews"
OLDER_NAME = "Older reviews"
WAITING_ON_AUTHORS_NAME = "Waiting on their authors"
_RANK = {None: 0, LOW: 0, DONE: 0, GREEN: 1, YELLOW: 2, RED: 3}

MINE, FOLLOWUP, OWED, OTHER, DONE_SECTION = "mine", "followups", "owed", "other", "done"
SECTION_NAMES = {MINE: "My PRs", FOLLOWUP: "Follow-ups and mentions",
                 OWED: "Reviews you owe", OTHER: "Non action requiring updates",
                 DONE_SECTION: "Done for you"}

# Follow-up jobs that still stand for a response (watcher/followup.py statuses).
ACTIVE_JOBS = ("queued", "running", "ready", "failed")

PARKED_TIER = 2
TICKET_RE = re.compile(r"\b[A-Z][A-Z0-9]+-\d+\b")


def rank(color: str | None) -> int:
    """0 for no dot, then green < yellow < red."""
    return _RANK.get(color, 0)


def dot(color: str | None) -> str:
    return DOTS.get(color, "")


# --- words ------------------------------------------------------------------------


def who(login: str, nick: dict[str, str]) -> str:
    if login.startswith("team:"):
        return login[len("team:"):]
    return nick.get(login, login)


def names(logins, nick: dict[str, str]) -> str:
    """'Ada', 'Ada and Alan', 'Ada, Alan and Grace'."""
    out = [who(x, nick) for x in logins]
    if len(out) <= 1:
        return "".join(out)
    return ", ".join(out[:-1]) + " and " + out[-1]


def _unique(items) -> list:
    seen, out = set(), []
    for x in items:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _plural(n: int, word: str, many: str | None = None) -> str:
    return f"{n} {word if n == 1 else (many or word + 's')}"


def few_names(logins, nick: dict[str, str], word: str = "reviewer") -> str:
    """`names` for up to three people, else a count: 'Graham, DaVinci and Kyler',
    '5 reviewers'. For a menu row, where a long list would push the title out."""
    logins = list(logins)
    return names(logins, nick) if len(logins) <= 3 else _plural(len(logins), word)


# The service a menu row leads with ("🟢 PS · First review · …"): its initials, with
# "service" as S. A name whose initials would be one letter or would collide with
# another's keeps a word instead: Scoring (not S), Admin and Auth (both AS), Network
# (NS is notificationservice). A repo missing here shows under its own name.
REPO_SHORT = {"processservice": "PS", "process-domain": "PD", "ui": "UI",
              "workerbridgeservice": "WB", "communicationservice": "CS",
              "graphqlservice": "GQL", "notificationservice": "NS",
              "translationservice": "TS", "feedservice": "FS", "crmservice": "CRM",
              "generalconfigservice": "GCS", "varianceservice": "VS",
              "input-config-domain": "ICD", "avettagateway": "GW", "qa-automation": "QA",
              "scoringservice": "Scoring", "adminservice": "Admin", "authservice": "Auth",
              "networkservice": "Network"}


def repo_short(url: str) -> str:
    """The PR's repo, shortened by REPO_SHORT: 'PS' for avetta/processservice."""
    parts = (url or "").rstrip("/").split("/")
    repo = parts[-3] if len(parts) >= 3 else ""
    return REPO_SHORT.get(repo.lower(), repo)


def ticket(title: str, url: str) -> str:
    """The PR's ticket key, or repo#number when its title has none."""
    m = TICKET_RE.search(title or "")
    if m:
        return m.group(0)
    parts = (url or "").rstrip("/").split("/")
    return f"{parts[-3]}#{parts[-1]}" if len(parts) >= 3 else url


LEADING_KEYS = re.compile(
    r"^\[?\s*[A-Z][A-Z0-9]+-\d+(?:\s*[,/&]\s*[A-Z][A-Z0-9]+-\d+)*\s*\]?\s*:?\s*")


def title_without_keys(title: str) -> str:
    """The title's words without its ticket keys: the leading ones ("[WS-1, WS-2] Read
    x", "WS-1: Read x") and a "KEY:" left later in it ("[INTERNAL REVIEW] CONN-813: Store
    y"). Other words that look like a key ("UTF-8") stay."""
    rest = LEADING_KEYS.sub("", title or "", count=1)
    rest = re.sub(r"\b[A-Z][A-Z0-9]+-\d+\s*:\s*", "", rest)
    return rest.strip(" :·-")


def team_pr(author: str, title: str, team, tickets) -> bool:
    """A teammate's PR that counts as asking for your review whether or not GitHub
    requests you (`[triage] team`): its author is in `team` and, when `tickets` names
    any Jira project keys, its title carries one of them as a ticket key (the project
    key, a dash and a number)."""
    if not author or author not in set(team or ()):
        return False
    keys = [k for k in tickets or () if k]
    return not keys or any(re.search(rf"\b{re.escape(k)}-\d+\b", title or "") for k in keys)


def team_search(org: str, me: str, team) -> str:
    """The GitHub search for your teammates' open, non-draft PRs. Repeated `author:`
    qualifiers match any of them. '' when there's no team."""
    authors = " ".join(f"author:{a}" for a in sorted(set(team or ())) if a and a != me)
    return f"is:pr is:open org:{org} draft:false {authors}" if authors else ""


def _parse(stamp) -> datetime | None:
    if not stamp:
        return None
    try:
        dt = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def days_waiting(since, now: datetime) -> float:
    then = _parse(since)
    return max(0.0, (now - then).total_seconds() / 86400) if then else 0.0


def ago(since, now: datetime) -> str:
    """'today', 'yesterday' or '3 days ago', by local calendar date."""
    then = _parse(since)
    if not then:
        return "at an unknown time"
    days = (now.astimezone().date() - then.astimezone().date()).days
    if days <= 0:
        return "today"
    return "yesterday" if days == 1 else f"{days} days ago"


# A review you owe is new while it arrived on one of the last NEW_WORK_DAYS work days
# (Monday to Friday, local time), today included.
NEW_WORK_DAYS = 2


def new_since(now: datetime, work_days: int = NEW_WORK_DAYS) -> date:
    """The first local date that still counts as new: the earliest of the last
    `work_days` weekdays up to today. On a Friday with 2 work days that's Thursday; on a
    Monday, Friday; on a weekend, Thursday."""
    day = now.astimezone().date()
    days: list[date] = []
    while len(days) < work_days:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    return days[-1]


def is_new(since, now: datetime, work_days: int = NEW_WORK_DAYS) -> bool:
    """Whether `since` (when a review landed on you) falls on or after `new_since`. A
    weekend arrival is new until the second work day after it ends."""
    then = _parse(since)
    return bool(then) and then.astimezone().date() >= new_since(now, work_days)


# --- blocking ---------------------------------------------------------------------


def is_blocking(kind: str, review_state: str | None) -> bool:
    """Whether a review comment of yours blocks: tagged blocking, or part of a
    CHANGES_REQUESTED review without a nit or suggestion tag."""
    return kind == "blocking" or (review_state == "CHANGES_REQUESTED"
                                  and kind not in ("nit", "suggestion"))


def job_blocking(job: dict) -> bool:
    """A follow-up job's thread is blocking. A job without the `blocking` field falls
    back to the comment's own tag."""
    if "blocking" in job:
        return bool(job["blocking"])
    return comment_kind.kind(job.get("my_comment") or "") == "blocking"


def job_urgent(job: dict) -> bool:
    """A follow-up that is red whatever its comment's tag: the author asked you a
    question, or the change made for your comment is wrong (watcher/followup.py
    `broken`)."""
    return (job.get("status") == "ready"
            and (job.get("response") == "question" or bool(job.get("broken"))))


def followup_color(blocking: list[bool], rerequested: bool,
                   mentioned: bool = False, change_request: bool = False) -> str | None:
    """The follow-up rule on its own: red for a mention, a re-request, a response to
    your standing change request, or a response in any thread of yours, blocking or
    not, since someone is waiting on you either way. `blocking` has one flag per
    responded thread; None when there's nothing at all."""
    if mentioned or rerequested or change_request or blocking:
        return RED
    return None


# --- Your PRs ---------------------------------------------------------------------

# Sub-headers (an entry's `group`), in menu order. My PRs use the first three; Other
# PRs use Needs you and Waiting on others, and list APPROVED and NOTHING in collapsed
# submenus.
NEEDS, WAITING, READY, NOTHING = "needs_you", "waiting", "ready", "nothing"
APPROVED = "approved"
MINE_GROUPS = {NEEDS: "Needs you", WAITING: "Waiting on others", READY: "Ready"}
MINE_GROUP_ORDER = {NEEDS: 0, WAITING: 1, READY: 2}
OTHERS_NAME = "Other PRs"
NOTHING_NAME = "Nothing needed"


def approved_name(required: int = 2) -> str:
    """The collapsed submenu of others' PRs that already have `required` approvals."""
    return f"Already {required}+ approvals"

# The two parts the status files (status_report.py) sort a PR into. A row needs action
# exactly when it carries an action dot (`requires_action`).
ACTION_NAME, NOTES_NAME = "Requires action", "Notifications"
# Order inside Notifications, which has no sub-headers: a needs-you row without a dot
# (dismissed, or Claude still drafting the replies), then waits, then ready PRs; FYIs
# and Done for you follow them, then the collapsed submenus.
NOTE_ORDER = {NEEDS: 0, WAITING: 1, READY: 2}


def requires_action(entry: dict) -> bool:
    """Whether a menu entry (or a Jira group of them) has an action dot, so it sits in a
    priority section rather than among the waiting and ready rows."""
    return entry.get("color") in COLORS
# other_reason orders that mean the author hasn't responded to you yet: they pushed
# commits that miss your comments or commented elsewhere (0), or nothing since (1).
WAITING_ORDERS = (0, 1)
# Comments on your PR that only make it yellow; any other kind makes it red.
YELLOW_KINDS = frozenset({"nit", "suggestion"})


def _asks(row: dict) -> list[dict]:
    """Every comment waiting on you: {author, kind, at}."""
    out = [{"author": t.get("author") or t.get("last_author") or "?",
            "kind": t.get("kind") or "comment", "at": t.get("last_at") or ""}
           for t in row.get("threads_waiting") or []]
    out += [{"author": c.get("author") or "?", "kind": c.get("kind") or "comment",
             "at": c.get("at") or ""} for c in row.get("unanswered_comments") or []]
    return out


_ACK = re.compile(
    r"^(?:(?:thanks?(?: you)?|thx|ty|sounds good|makes sense|lgtm|looks good(?: to me)?|"
    r"got it|agreed|perfect|great|nice|cool|ok(?:ay)?|works for me|fair enough|"
    r"good call|all good|👍|🙏|✅|🎉|:\+1:)[\s,.!-]*)+$", re.I)


def is_ack(body: str) -> bool:
    """A reply that only thanks or agrees, asking nothing: short, no question mark, made
    of acknowledgement words alone (an @handle and the "Drafted with Claude" footer
    aside)."""
    text = re.sub(r"\*?\(?Drafted with Claude[^\n]*$", "", (body or "").strip()).strip()
    text = re.sub(r"@[\w-]+", "", text).strip(" ,.!\n")
    return bool(text) and "?" not in text and len(text) <= 80 and bool(_ACK.match(text))


def split_acks(row: dict, me: str) -> tuple[dict, list[dict]]:
    """A row of yours without the replies that only acknowledge you, and those replies.
    A thread counts when you've commented in it and everything after your last comment
    is an acknowledgement; a top-level comment counts when it is one. Each ack is
    {pr_url, title, thread_id, url, author, body, at, path}. The row's `waiting` is
    recomputed."""
    acks, threads = [], []
    for t in row.get("threads_waiting") or []:
        bodies = t.get("bodies") or []
        mine_at = max((i for i, b in enumerate(bodies) if b.get("author") == me), default=None)
        after = bodies[mine_at + 1:] if mine_at is not None else []
        if after and all(is_ack(b.get("body") or "") for b in after):
            acks.append({"pr_url": row["url"], "title": row.get("title") or "",
                         "thread_id": t.get("thread_id") or "", "url": t.get("url") or "",
                         "author": t.get("last_author") or "", "body": after[-1].get("body") or "",
                         "at": t.get("last_at") or "", "path": t.get("path") or ""})
        else:
            threads.append(t)
    comments = []
    for c in row.get("unanswered_comments") or []:
        if is_ack(c.get("body") or ""):
            acks.append({"pr_url": row["url"], "title": row.get("title") or "", "thread_id": "",
                         "url": c.get("url") or "", "author": c.get("author") or "",
                         "body": c.get("body") or "", "at": c.get("at") or "", "path": ""})
        else:
            comments.append(c)
    if not acks:
        return row, []
    out = {**row, "threads_waiting": threads, "unanswered_comments": comments}
    out["waiting"] = bool(threads or row.get("blockers") or comments)
    return out, acks


def age(since, now: datetime) -> str:
    """'today' or '5d', by local calendar date; '' when unknown."""
    then = _parse(since)
    if not then:
        return ""
    days = (now.astimezone().date() - then.astimezone().date()).days
    return "today" if days <= 0 else f"{days}d"


def tally(n: int, required: int) -> str:
    """'1 of 2 approvals'; past the requirement, just the count ('3 approvals')."""
    return f"{n} of {required} approvals" if n <= required else f"{n} approvals"


def _with_age(text: str, since, now: datetime) -> str:
    a = age(since, now)
    return f"{text} · {a}" if a else text


def _possessive(login: str, nick: dict[str, str]) -> str:
    return who(login, nick) + "'s"


# Auto-fix job statuses (watcher/autofix.py) that change a row of yours: a fix in
# flight takes its comment off your plate, and an escalation puts it back, in red.
FIXING_JOBS = ("queued", "running")
ESCALATED_JOB = "escalated"
REASON_MAX = 80


def autofix_overlay(row: dict, jobs) -> tuple[dict, list[dict], list[tuple[dict, dict]]]:
    """(row, fixing, escalated) for one of your PRs and its auto-fix jobs. `fixing` are
    the open threads a fix is queued or running for, taken out of the row's
    threads_waiting (and `waiting` recomputed); `escalated` pairs each open thread
    with the job that couldn't fix it. A job run as a dry run changes nothing."""
    live = [j for j in jobs or () if not j.get("dry_run")]
    if not live:
        return row, [], []
    fixing_ids = {j.get("thread_id") for j in live if j.get("status") in FIXING_JOBS}
    stuck = {j.get("thread_id"): j for j in live if j.get("status") == ESCALATED_JOB}
    kept, fixing, escalated = [], [], []
    for t in row.get("threads_waiting") or []:
        tid = t.get("thread_id")
        if tid and tid in fixing_ids:
            fixing.append(t)
            continue
        kept.append(t)
        if tid and tid in stuck:
            escalated.append((t, stuck[tid]))
    if fixing:
        row = {**row, "threads_waiting": kept,
               "waiting": bool(kept or row.get("blockers") or row.get("unanswered_comments"))}
    return row, fixing, escalated


def _short(text: str, limit: int = REASON_MAX) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _fixing_phrase(fixing: list[dict], nick: dict[str, str]) -> str:
    """'Claude is fixing Woods's nit' / 'Claude is fixing 3 comments'."""
    authors = _unique(t.get("author") or "?" for t in fixing)
    kinds = comment_kind.phrase(t.get("kind") or "comment" for t in fixing)
    if len(authors) == 1 and len(fixing) == 1:
        return f"Claude is fixing {_possessive(authors[0], nick)} {fixing[0].get('kind') or 'comment'}"
    return f"Claude is fixing {kinds} from {names(authors, nick)}"


def mine(row: dict, nick: dict[str, str], required: int = 2,
         dismissed_at: str | None = None, *, now: datetime | None = None,
         stale_after_days: float = 2, autofix=()) -> dict:
    """One of your PRs: {section, group, color, reason, why, waiting_since,
    activity_at, dismissed}. `now` defaults to the current time. `autofix` is the PR's
    auto-fix jobs (`autofix_overlay`): while a fix runs its comment doesn't count, and
    a row whose comments are all being fixed waits in Needs you with no dot; a fix that
    escalated makes the row red."""
    now = now or datetime.now(timezone.utc)
    row, fixing, escalated = autofix_overlay(row, autofix)
    if row.get("waiting"):
        p = _mine_needs_you(row, nick, required, escalated, fixing)
    elif fixing:
        p = {"group": NEEDS, "color": None, "action": _fixing_phrase(fixing, nick),
             "reason": f"{_fixing_phrase(fixing, nick)} · "
                       f"{tally(len(row.get('approvals') or []), required)}",
             "why": "Why no dot: Claude is fixing the comments waiting on you; the row turns "
                    "red if it can't",
             "waiting_since": "", "activity_at": "", "aged": False}
    else:
        p = _with_test_steps(row, _mine_not_on_you(row, nick, required, now, stale_after_days))
    # A row that waits on someone ends with how long; Ready, drafts and "no reviewer
    # requested" have nothing to age (`aged` False).
    aged = p.pop("aged", True)
    reason = _with_age(p["reason"], p["waiting_since"], now) if aged else p["reason"]
    p = {"who": "", **p, "approvals_n": len(row.get("approvals") or []),
         "required": required, "age": age(p["waiting_since"], now) if aged else ""}
    activity = p["activity_at"]
    dismissed = bool(p["color"] and dismissed_at and activity and activity <= dismissed_at)
    if dismissed:
        return {**p, "section": MINE, "color": None, "reason": f"Dismissed · {reason}",
                "why": "You dismissed this; it comes back when something new arrives",
                "dismissed": True}
    return {**p, "section": MINE, "reason": reason, "dismissed": False}


def _mine_needs_you(row: dict, nick: dict[str, str], required: int,
                    escalated=(), fixing=()) -> dict:
    """Something on the PR is waiting on you: red for a change request, any comment
    that isn't a nit or a suggestion, or a comment an auto-fix couldn't fix; yellow
    when only nits and suggestions wait."""
    asks = _asks(row)
    blockers = row.get("blockers") or []
    stamps = [a["at"] for a in asks if a["at"]] + [b.get("at") or "" for b in blockers]
    stamps += [j.get("escalated_at") or "" for _, j in escalated]
    stamps = [x for x in stamps if x]
    cr = _unique(b["author"] for b in blockers)
    authors = _unique(a["author"] for a in asks)
    kinds = [a["kind"] for a in asks]
    n = len(asks)
    red = (bool(cr) or bool(escalated) or not kinds
           or any(k not in YELLOW_KINDS for k in kinds))

    parts, why = [], []
    if escalated:
        t0, j0 = escalated[0]
        first = j0.get("reason") or "it stopped"
        parts.append(f"Claude couldn't auto-fix {_possessive(t0.get('author') or '?', nick)} "
                     f"{t0.get('kind') or 'comment'}: {_short(first)}" if len(escalated) == 1
                     else f"Claude couldn't auto-fix {len(escalated)} comments")
        why += [f"Claude couldn't auto-fix {_possessive(t.get('author') or '?', nick)} "
                f"{t.get('kind') or 'comment'}: {j.get('reason') or 'it stopped'}"
                for t, j in escalated]
    if cr:
        parts.append(f"{names(cr, nick)} requested changes")
        why.append(f"{names(cr, nick)} requested changes and you haven't re-requested them")
    if asks:
        if cr and set(authors) <= set(cr) and len(authors) == 1:
            parts[-1] += f": {comment_kind.phrase(kinds)}"
        else:
            parts.append(f"{names(authors, nick)} left {comment_kind.phrase(kinds)}")
        why.append(f"{_plural(n, 'comment')} from {names(authors, nick)} "
                   f"{'is' if n == 1 else 'are'} unanswered")
    if not red:
        why.append("only nits and suggestions are waiting")
    parts = parts or ["Something is waiting on you"]
    if fixing:
        parts.append(_fixing_phrase(fixing, nick))
    parts.append(tally(len(row.get("approvals") or []), required))
    if cr:
        action = "Address change request"
    elif asks:
        action = f"Answer {comment_kind.phrase(kinds) or _plural(n, 'comment')}"
    else:
        action = "Check your PR"
    if escalated:
        action += " (auto-fix stopped)"
    return {"group": NEEDS, "color": RED if red else YELLOW,
            "action": action, "who": few_names(_unique(cr + authors), nick, "people"),
            "reason": " · ".join(parts),
            "why": f"Why it's {'red' if red else 'yellow'}: " + "; ".join(why),
            "waiting_since": min(stamps, default=""),
            "activity_at": max(stamps, default="")}


def lacks_test_steps(row: dict) -> bool:
    """Whether the PR's ticket was read and has no testing section (triage/qa.py)."""
    return (row.get("ticket") or {}).get("test_steps") is False


def _with_test_steps(row: dict, p: dict) -> dict:
    """`p`, asking for the ticket's testing section when it has none and nobody has started
    testing: that puts the row on you, at least yellow. A GitHub draft only mentions it,
    since the section is due when the PR goes up for review."""
    if not lacks_test_steps(row) or p.get("qa") not in (None, qa.HANDOFF, qa.QUEUED, qa.NO_STEP):
        return p
    key = row["ticket"]["key"]
    if row.get("isDraft"):
        return {**p, "action": f"{p['action']}, ticket needs testing steps"}
    why = f"Why it's {p['color'] or YELLOW}: {key} has no testing section for QA to follow"
    before = p["why"].partition(": ")[2]
    return {**p, "group": NEEDS, "color": p["color"] or YELLOW, "action": "Write testing steps",
            "reason": f"Write testing steps · {p['reason']}",
            "why": why + (f"; {before}" if before else "")}


def _with_qa(row: dict, count: str, approved_at: str, now: datetime,
             stale_after_days: float) -> dict:
    """A PR whose code review is done, by its ticket's place in testing (triage/qa.py
    `stage`), which the entry carries as `qa`. Red while the ticket still sits in code
    review, since QA can't see it's ready; yellow when it's back in development, or has
    waited for a tester longer than `stale_after_days`."""
    ticket = row.get("ticket") or {}
    key, status, since = ticket.get("key") or "", ticket.get("status") or "", ticket.get("since") or ""
    stage = qa.stage(ticket)
    group, color, why, aged = READY, None, "", True
    if stage == qa.HANDOFF:
        group, color, since = NEEDS, RED, approved_at
        action = "Ready for QA"
        why = f"Why it's red: code review is done, but {key} is still in {status}"
    elif stage == qa.RETURNED:
        group, color, action = NEEDS, YELLOW, f"Approved, but ticket is {status}"
        why = f"Why it's yellow: testing sent {key} back, or it never reached code review"
    elif stage == qa.QUEUED:
        group, action = WAITING, "Waiting for a tester"
        if days_waiting(since, now) > stale_after_days:
            color, action = YELLOW, "Find a tester"
            why = (f"Why it's yellow: {key} has been in {status} for "
                   f"{_plural(int(days_waiting(since, now)), 'day')}")
    elif stage == qa.TESTING:
        group, action = WAITING, "QA is testing"
    elif stage == qa.PASSED:
        action = "QA passed"
    elif stage == qa.NO_STEP:
        action, aged = "Ready", False
        why = f"Why: {key} is a {ticket['type']}, which has no QA status in Jira"
    elif stage == qa.OTHER:
        action = f"Ticket is {status}"
    else:
        action, since, aged = "Ready", "", False
    return {"group": group, "color": color, "action": action, "reason": f"{action} · {count}",
            "why": why, "waiting_since": since, "activity_at": since, "aged": aged,
            "qa": stage}


def _mine_not_on_you(row: dict, nick: dict[str, str], required: int, now: datetime,
                     stale_after_days: float) -> dict:
    """Nothing to answer: waiting on a re-review or a review (yellow once the wait
    passes `stale_after_days`), or Ready. Ready is `required` approvals and no change
    request standing; in a repo whose rules require an approval of the latest push
    (`last_push_required`), one with no approval on its head commit says to get one
    before merging, still with no dot. Any other Ready PR that isn't a GitHub draft is
    done with code review, and `_with_qa` says where it stands with QA."""
    approvals = row.get("approvals") or []
    requested = row.get("requested") or []
    since_of = row.get("requested_since") or {}
    answered = row.get("answered_change_requests") or []
    on_head = [a for a in approvals if a.get("on_head", True)]
    reapprove = bool(row.get("last_push_required")) and not on_head
    count = tally(len(approvals), required)
    reapprove_why = "GitHub needs an approval of the latest push here, and none is on it yet"

    def waiting(reason: str, who_: list[str], since: str, why: str, again: bool = False) -> dict:
        stale = (bool(since) and not row.get("isDraft")
                 and days_waiting(since, now) > stale_after_days)
        if stale:
            why = (f"Why it's yellow: waiting {_plural(int(days_waiting(since, now)), 'day')}"
                   f", time to nudge {names(who_, nick)}" + (f"; {why}" if why else ""))
        elif why:
            why = "Why: " + why
        whom = few_names(who_, nick)
        action = (f"Nudge {whom}" if stale
                  else f"Waiting on {whom}" + (" to re-review" if again else ""))
        return {"group": WAITING, "color": YELLOW if stale else None, "reason": reason,
                "action": action, "why": why, "waiting_since": since, "activity_at": since}

    reapprovers = [a for a in approvals if a["author"] in requested]
    if answered or reapprovers:
        people = _unique([b["author"] for b in answered] + [a["author"] for a in reapprovers])
        stamps = [b.get("rerequested_at") or "" for b in answered]
        stamps += [since_of.get(a["author"]) or "" for a in reapprovers]
        why = [f"{who(b['author'], nick)} requested changes {ago(b.get('at'), now)} and you "
               f"re-requested them {ago(b.get('rerequested_at'), now)}" for b in answered]
        why += [f"you re-requested {who(a['author'], nick)} after their approval"
                for a in reapprovers]
        if reapprove:
            why.append(reapprove_why)
        return waiting(f"Waiting on {names(people, nick)} to re-review · {count}", people,
                       min((x for x in stamps if x), default=""), "; ".join(why), again=True)

    if len(approvals) >= required:
        if reapprove:
            return {"group": READY, "color": None, "action": "Ready, needs an approval of the latest push",
                    "reason": f"Ready · re-approve the latest push before merge · {count}",
                    "why": f"Why: {reapprove_why}", "waiting_since": "", "activity_at": "",
                    "aged": False}
        if not row.get("isDraft"):
            return _with_qa(row, count, approvals[required - 1]["at"], now, stale_after_days)
        return {"group": READY, "color": None, "action": "Ready", "reason": f"Ready · {count}",
                "why": "", "waiting_since": "", "activity_at": "", "aged": False}

    if row.get("isDraft"):
        return {"group": WAITING, "color": None, "action": "GitHub draft",
                "reason": "GitHub draft, nothing to answer",
                "why": "", "waiting_since": "", "activity_at": "", "aged": False}

    decided = {a["author"] for a in approvals}
    pending = [r for r in requested if r not in decided]
    if not pending:
        return {"group": WAITING, "color": None, "action": "No reviewer requested",
                "reason": f"No reviewer requested · {count}", "why": "",
                "waiting_since": "", "activity_at": "", "aged": False}
    since = min((since_of.get(r) or "" for r in pending if since_of.get(r)), default="")
    return waiting(f"Waiting on {names(pending, nick)} to review · {count}", pending, since, "")


# --- Follow-ups on your reviews -----------------------------------------------------


NEW_CHANGE = "new change you haven't seen"
_ASK_NEED = re.compile(r"^\w+ \(")


def settle_did(job: dict, nick: dict[str, str], author: str = "") -> str:
    """What the author did that a settle check looked at, saying plainly whether words
    came with it and whether any of the new code is theirs: 'DaVinci replied', 'DaVinci
    only merged #9564, no code of their own', 'DaVinci pushed 2 commits of their own, no
    reply'. A merged PR is one watcher/followup.py merged_pr_info found."""
    actor = who(job.get("actor") or author, nick)
    triggers = job.get("triggers") or []
    merged = job.get("merged_prs") or []
    if "commented" in triggers:
        return f"{actor} replied" + (" and pushed commits" if "pushed" in triggers else "")
    if job.get("merges_only"):
        what = ("merged " + ", ".join(f"#{m['number']}" for m in merged)) if merged else "merged the base branch"
        return f"{actor} only {what}, no code of their own"
    own = job.get("own_commits")
    if job.get("replied"):
        return f"{actor} replied" + (f" and pushed {_plural(own, 'commit')}" if own else "")
    if own:
        return f"{actor} pushed {own} commit{'s' if own != 1 else ''} of their own, no reply"
    if "pushed" in triggers:
        return f"{actor} pushed commits, no reply"
    return f"{actor} answered your comments"


def settle_left(job: dict, nick: dict[str, str] | None = None) -> str:
    """What a settle check leaves you, by kind: 'ready to re-approve' (a proposed
    re-approval while auto_settle is in shadow), '7 new changes to review', '1 of your
    comments still open', or 'nothing left for you'. Merged PRs are named with who
    approved them there."""
    merged = job.get("merged_prs") or []

    def source() -> str:
        if not merged:
            return ""
        by = _unique(a for m in merged for a in m.get("approvers") or [])
        src = ", ".join(f"#{m['number']}" for m in merged)
        return (f" ({src} approved there by {names(by, nick or {})})" if by
                else f" ({src} has no approvals there)")

    if job.get("would") == "re-approve" and job.get("status") == "ready":
        return "ready to re-approve" + (source() if job.get("merges_only") else "")
    needs = job.get("needs") or []
    new = sum(1 for n in needs if n.startswith(NEW_CHANGE))
    asks = sum(1 for n in needs if _ASK_NEED.match(n))
    other = len(needs) - new - asks
    bits = []
    if asks:
        bits.append(f"{asks} of your comments still open")
    if new:
        bits.append(f"{new} new change{'s' if new != 1 else ''} to review")
    if other:
        bits.append(f"{other} other point{'s' if other != 1 else ''} for you")
    return " and ".join(bits) + (source() if bits else "") or "nothing left for you"


def proposes_reapproval(job: dict) -> bool:
    """A finished settle check that would re-approve but, with auto_settle in shadow,
    didn't: the re-approval is yours to click on its follow-up page."""
    return (job.get("trigger") == "settle" and job.get("status") == "ready"
            and job.get("would") == "re-approve")


def quiet_job(job: dict) -> bool:
    """A follow-up that needs nothing from you (watcher/followup.py `needs_you` False:
    the author did what you asked, acknowledged it, or agreed and hasn't done it yet), or
    a settle check that isn't asking anything of you. Neither colors the row. A job
    without `needs_you` (auto_settle off, or from before it existed) counts as before."""
    if job.get("trigger") == "settle":
        return not (job.get("status") == "ready"
                    and (job.get("needs_you") or proposes_reapproval(job)))
    return job.get("status") == "ready" and job.get("needs_you") is False


def settled_by_check(jobs: list[dict]) -> bool:
    """The PR's latest settle check re-approved it, or found nothing that needs you
    (it would re-approve in shadow mode, or waits only on someone else), which answers
    a re-request."""
    checks = [j for j in jobs if j.get("trigger") == "settle"
              and j.get("status") in ("ready", "reapproved")]
    if not checks:
        return False
    latest = max(checks, key=lambda j: j.get("finished_at") or 0)
    if proposes_reapproval(latest):
        return False   # the re-approval waits for your click
    return latest["status"] == "reapproved" or not latest.get("needs_you")


def followup(jobs: list[dict], nick: dict[str, str], *, author: str = "",
             rerequested_at: str = "", dismissed_at: str | None = None,
             approvals: int | None = None, required: int = 2,
             approval: dict | None = None, now: datetime | None = None) -> dict | None:
    """Others' PR with something for you: the responses since your last comment and
    the @mentions of you (the watcher's follow-up jobs for the PR, any status) and a
    pending re-request. None when there's none of these, so it isn't a follow-up.
    `approvals`, when known, adds the PR's approval tally. `now`, when given, ends the
    reason with the age of the oldest of these (the menu passes it; popups don't).

    `approval` is watcher/approval.py `status` for the PR. When it's ready (Claude
    found everything your review asked for addressed), the row is red and leads with
    it: 'DaVinci addressed your blocking comment and change request · ready to
    approve'. Mentions still follow it, since approving doesn't answer them.

    When the PR's newest settle check has a standing (watcher/standing.py), the row leads
    with its label ("Quick approve", "Your call: pushed back", "1 of 3 unanswered") and
    the reason is its one-line count of how your comments were answered."""
    from watcher import standing
    check = standing.latest(jobs)
    st = check["standing"] if check else None
    every = [j for j in jobs if j.get("status") in ACTIVE_JOBS and not quiet_job(j)]
    if settled_by_check(jobs):
        # The check answers the re-request and stands in for "Ready to re-approve" (it
        # re-approved, or shows under Done for you as "Would have re-approved").
        rerequested_at = ""
        if approval and approval.get("verb") == "reapprove":
            approval = None
    if not every and not rerequested_at and not (approval and approval.get("ready")):
        return None
    author = author or ((every[0].get("pr") or {}).get("author") if every else "")
    mentions = [j for j in every if j.get("trigger") == "mention"]
    answers = [j for j in every if j.get("trigger") == "change_request"]
    checks = [j for j in every if j.get("trigger") == "settle"]
    active = [j for j in every if j.get("trigger") not in ("mention", "change_request", "settle")]
    blocking = [job_blocking(j) for j in active]
    urgent = [j for j in active if job_urgent(j)]
    color = followup_color(blocking + [True for _ in checks + urgent], bool(rerequested_at),
                           bool(mentions), bool(answers))
    stamps = [j.get("created_at") or "" for j in every] + [rerequested_at]
    stamps = [s for s in stamps if s]
    activity = max(stamps, default="")

    parts, why = [], []
    if rerequested_at:
        parts.append(f"{who(author, nick)} re-requested your review")
        why.append(f"{who(author, nick)} re-requested your review")
    if active:
        actors = _unique(j.get("actor") or author for j in active)
        triggers = {j.get("trigger") for j in active}
        verb = ("answered" if triggers == {"reply"}
                else "changed the code under" if "reply" not in triggers else "responded to")
        n, nb = len(active), sum(blocking)
        if n == 1:
            what = "your blocking comment" if nb else "your comment"
        else:
            what = f"{n} of your comments"
            if nb == n:
                what += ", both blocking" if n == 2 else ", all blocking"
            elif nb:
                what += f", {nb} blocking"
        actor = names(actors, nick)
        if rerequested_at and actors == [author]:
            parts[-1] += f" and {verb} {what}"
        else:
            parts.append(f"{actor} {verb} {what}")
        pairs = list(zip(active, blocking))
        repliers = _unique(j.get("actor") or author for j, b in pairs
                           if b and j.get("trigger") == "reply")
        replied = sum(1 for j, b in pairs if b and j.get("trigger") == "reply")
        changed = sum(1 for j, b in pairs if b and j.get("trigger") != "reply")
        if replied:
            why.append(f"{names(repliers, nick)} replied to your blocking comment"
                       + ("s" if replied > 1 else ""))
        if changed:
            why.append("the code changed under your blocking comment"
                       + ("s" if changed > 1 else ""))
        asked = sum(1 for j in urgent if j.get("response") == "question")
        wrong = sum(1 for j in urgent if j.get("broken"))
        if asked:
            why.append(f"{names(_unique(j.get('actor') or author for j in urgent), nick)} "
                       f"asked you {'a question' if asked == 1 else f'{asked} questions'}")
        if wrong:
            why.append("the change made for your comment looks wrong"
                       if wrong == 1 else f"the changes made for {wrong} of your comments look wrong")
        if color == YELLOW:
            why.append("the responses are all on comments that weren't blocking")
    if checks:
        job = max(checks, key=lambda j: j.get("finished_at") or 0)
        needs = job.get("needs") or []
        parts.append(f"{settle_did(job, nick, author)} · Claude: {settle_left(job, nick)}")
        why.append("; ".join(needs) or "Claude's check of your comments needs you")
    if answers:
        words, said = _cr_response(answers, author, nick)
        if rerequested_at and not active and parts:
            parts[-1] += " and " + words.split(" ", 1)[1]
        else:
            parts.append(words)
        why.append(said)
    if mentions:
        who_ = names(_unique(j.get("actor") or "" for j in mentions), nick)
        n = len(mentions)
        parts.append(f"{who_} mentioned you" + (f" {n} times" if n > 1 else ""))
        why.insert(0, f"{who_} mentioned you")
    if approval and approval.get("ready"):
        color = RED
        parts = [f"{who(author, nick)} addressed {approval['what']} · "
                 f"{approval['label'][:1].lower()}{approval['label'][1:]}"]
        why = ["Claude judged an answer that isn't what you asked for; read it in the draft, then approve there"
               if approval.get("read_first") else
               f"Claude found {approval['what']} addressed; approve from its follow-up page"]
        if mentions:
            who_ = names(_unique(j.get("actor") or "" for j in mentions), nick)
            parts.append(f"{who_} mentioned you" + (f" {len(mentions)} times"
                                                     if len(mentions) > 1 else ""))
            why.append(f"{who_} mentioned you")
    if st:
        parts = ([f"{who(author, nick)} re-requested your review"] if rerequested_at else []) + [
            st["line"]]
        if mentions:
            parts.append(f"{names(_unique(j.get('actor') or '' for j in mentions), nick)} "
                         f"mentioned you")
    if approvals is not None:
        parts.append(tally(approvals, required))
    reason = " · ".join(parts)
    if now is not None:
        reason = _with_age(reason, min(stamps, default=""), now)

    # The row's verb: what you do next, the most pressing first.
    proposed = any(proposes_reapproval(j) for j in checks)
    can_approve = bool(approval and approval.get("ready")) or proposed
    if st and (st["label"] != "quick" or can_approve):
        action = standing.action(st, "reapprove" if proposed or (
            approval or {}).get("verb") == "reapprove" else "approve")
    elif approval and approval.get("ready"):
        action = "Re-approve" if approval.get("verb") == "reapprove" else "Approve"
    elif proposed:
        action = "Re-approve"
    elif rerequested_at:
        action = "Re-review"
    elif any(j.get("response") == "question" for j in urgent):
        action = "Answer question"
    elif any(j.get("broken") for j in urgent):
        action = "Check the fix"
    elif answers or checks or active:
        action = "Check response"
    else:
        action = "Answer mention"
    actors = [a for a in _unique([j.get("actor") or author for j in every] or [author]) if a]
    dismissed = bool(dismissed_at and activity and activity <= dismissed_at)
    label = {RED: "red", YELLOW: "yellow"}.get(color, "")
    return {"section": FOLLOWUP, "color": None if dismissed else color, "reason":
            (f"Dismissed · {reason}" if dismissed else reason),
            "why": ("You dismissed this; it comes back when something new arrives"
                    if dismissed else f"Why it's {label}: " + "; ".join(why)),
            "waiting_since": min(stamps, default=""), "activity_at": activity,
            "dismissed": dismissed, "jobs": every, "approval": approval, "check": check,
            "action": action, "who": few_names(actors, nick, "people"),
            "approvals_n": approvals, "required": required,
            "age": age(min(stamps, default=""), now) if now is not None else ""}


_CR_VERBS = {"pushed": "pushed commits", "commented": "commented",
             "review": "answered in a review"}
_VERDICT_WORDS = {"addressed": "addressed", "partly": "partly addressed",
                  "not_addressed": "not addressed"}


def _cr_response(jobs: list[dict], author: str, nick: dict[str, str]) -> tuple[str, str]:
    """(row words, why) for the author's responses to your change request, from its
    newest job (each newer one covers everything since your last touch):
    'Daniel pushed commits and commented since your change request · Claude: partly
    addressed'."""
    job = max(jobs, key=lambda j: j.get("created_at") or "")
    triggers = [t for t in _CR_VERBS if any(t in (j.get("triggers") or [j.get("trigger")])
                                            for j in jobs)]
    actor = who(job.get("actor") or author, nick)
    verbs = [_CR_VERBS[t] for t in triggers] or ["responded"]
    did = verbs[0] if len(verbs) == 1 else ", ".join(verbs[:-1]) + " and " + verbs[-1]
    words = f"{actor} {did} since your change request"
    if job.get("status") == "ready" and job.get("verdict") in _VERDICT_WORDS:
        words += f" · Claude: {_VERDICT_WORDS[job['verdict']]}"
    return words, f"{actor} {did} while your change request stands"


# --- Reviews you owe ----------------------------------------------------------------


def owed(st: dict, nick: dict[str, str], now: datetime, *, required: int = 2,
         max_engaged: int = 1, dismissed_at: str | None = None, pod: bool = False,
         draft: str | None = None) -> dict:
    """A PR waiting on your first review (or a fresh one after yours was dismissed).
    `pod` (the author is in `[triage] pod`) makes it red from the start: a pod member's
    PR is yours to review first, however long it has waited.

    `draft` is the state of its automatic review draft (review/auto_draft.py: "draft
    ready", "draft outdated", "draft outdated, last update failed", "draft failed",
    "no draft"), given while `[review]
    auto_draft` is on, and the row says it: 'Dwight opened it · draft ready · 1 of 2
    approvals · 5d'.

    The row's age counts from when the PR was opened (`opened_at`: created, or last
    marked ready for review), since it follows "opened it". The color runs off
    `waiting_since` (when it landed on you), which the why line gives. A row whose
    review of yours was dismissed is aged from `waiting_since`."""
    since = st.get("waiting_since") or st.get("created_at") or ""
    engaged = list(st.get("engaged") or [])
    approvers = sorted(st.get("approvals") or [])
    n = len(approvers)
    waited = days_waiting(since, now)
    new = is_new(since, now)
    # With no arrival time, a review is neither new nor stale: there's nothing to age.
    stale = bool(since) and not new and n < required and len(engaged) <= max_engaged
    color = RED if pod else YELLOW if stale else GREEN
    approvals = "no approvals" if not n else _plural(n, "approval")
    dismissed_review = (st.get("mine") or [None])[0] == "DISMISSED"

    author = st.get("author") or ""
    if dismissed_review:
        event, aged_from = f"Your review on {_possessive(author, nick)} PR was dismissed", since
    else:
        event = f"{who(author, nick)} opened it"
        aged_from = st.get("opened_at") or st.get("created_at") or since
    extras = []
    if draft:
        extras.append(draft)
    elif color == GREEN and len(engaged) > max_engaged:
        extras.append(f"{names(engaged, nick)} are on it")
    reason = _with_age(" · ".join([event, *extras, tally(n, required)]), aged_from, now)
    # The row names the draft only when it isn't ready ("draft failed", "draft
    # outdated", "no draft"); "draft ready" is the usual case.
    action = "Re-review" if dismissed_review else "First review"
    if draft and draft != "draft ready":
        action += f" ({draft})"
    fields = {"action": action, "who": who(author, nick), "approvals_n": n,
              "required": required, "age": age(aged_from, now), "new": new, "pod": pod}

    if not engaged:
        people = "no one else has reviewed or commented"
    elif len(engaged) == 1:
        people = f"only {who(engaged[0], nick)} has reviewed or commented"
    else:
        people = f"{names(engaged, nick)} have reviewed or commented"
    asked = (f"{_plural(int(waited), 'day')} ago" if waited >= 2 else ago(since, now))
    label = {RED: "red", YELLOW: "yellow", GREEN: "green"}[color]
    lead = (f"{who(st.get('author') or '', nick)} is in your pod, so you review it first · "
            if pod else "")
    if st.get("team_ask"):
        lead += (f"{who(st.get('author') or '', nick)} is your teammate, so it counts as "
                 f"asking you though GitHub doesn't request you · ")
        asked_words = f"ready for review {asked}"
    else:
        asked_words = f"requested {asked}"
    if approvers:
        approvals += f" ({names(approvers, nick)})"
    why = f"Why it's {label}: {lead}{asked_words} · {approvals} · {people}"
    dismissed = bool(dismissed_at and since and since <= dismissed_at)
    if dismissed:
        return {"section": OWED, "color": None, "reason": f"Dismissed · {reason}",
                "why": "You dismissed this; it comes back when something new arrives",
                "waiting_since": since, "activity_at": since, "dismissed": True, **fields}
    return {"section": OWED, "color": color, "reason": reason, "why": why,
            "waiting_since": since, "activity_at": since, "dismissed": False, **fields}


# --- everything else ------------------------------------------------------------------


def parked_reason(st: dict) -> str:
    parked = [t for t in st.get("tags") or []
              if t.startswith("CI failing") or "approvals already" in t]
    return "parked — " + ("; ".join(parked) or "your review can't unblock it yet")


def other_reason(st: dict, nick: dict[str, str] | None = None) -> tuple[str, str, int]:
    """Why a review candidate needs nothing from you: (words for the row, the triage's
    detail, order inside the section). Updates where something happened come first.
    The author is named (`nick`), falling back to "The author" when unknown."""
    bucket = st.get("bucket")
    reason = st.get("reason", "")
    author = who(st["author"], nick or {}) if st.get("author") else "the author"
    lead = author if st.get("author") else "The author"
    if st.get("unreadable"):
        return "Couldn't read it from GitHub; it will be retried", reason, 7
    if bucket == "needs_you":
        if st.get("tier") == PARKED_TIER:
            parked = [t for t in st.get("tags") or []
                      if t.startswith("CI failing") or "approvals already" in t]
            words = [re.sub(r"^CI failing: (.*)$", r"CI failing (\1)", t) for t in parked]
            return ("Parked · " + ("; ".join(words) or "your review can't unblock it yet"),
                    parked_reason(st), 2)
        if "commits landed" in reason or "pushed since" in reason:
            return (f"{lead} pushed commits that touch none of your comments", reason, 0)
        if "commented on the PR" in reason:
            return f"{lead} commented, not to you", reason, 0
        if "replied in a review" in reason:
            return f"{lead} replied in a review, not to you", reason, 0
        return "Something moved, nothing aimed at you", reason, 0
    if bucket == "author":
        # Someone else's standing change request puts it on the author whether or not
        # you ever touched the PR (triage/reviews.py `_triage`).
        whom = names(st["standing"], nick or {}) if st.get("standing") else "you"
        return f"Waiting on {author} to answer {whom}", reason, 1
    if bucket == "done":
        return "You approved", reason, 3
    if bucket == "well_approved":
        n = len(st.get("approvals") or [])
        asked = " · GitHub still requests you" if st.get("requested") else ""
        return f"{lead} opened it · {n} approvals, no change requests{asked}", reason, 4
    return reason or "Not on you", reason, 6


def legacy(pr: dict, me: str, nick: dict[str, str] | None = None) -> tuple[str, str, int]:
    """The same for a PR only GitHub's searches found (not triaged): (row words,
    detail, order)."""
    sources = ", ".join(s.lower() for s in pr.get("sources") or []) or "search"
    if (pr.get("author") or "").lower() == (me or "").lower():
        return "Your PR, not triaged (check this)", f"matched: {sources}", 6
    if pr.get("draft"):
        whose = _possessive(pr["author"], nick or {}) + " " if pr.get("author") else ""
        return f"{whose}GitHub draft, not ready for review", "GitHub draft PR", 5
    if "Review requested" in (pr.get("sources") or []):
        return ("Review requested but not triaged (check this)", f"matched: {sources}", 6)
    return "Not on you", f"matched only: {sources}", 6


def _low(base: dict, words: str, detail: str, order: int) -> dict:
    return {**base, "section": OTHER, "group": NOTHING, "color": LOW, "reason": words,
            "why": f"Why: {detail}" if detail and detail != words else "",
            "order": order, "waiting_since": "", "activity_at": "", "dismissed": False,
            "jobs": []}


def _not_on_you(base: dict, st: dict, now: datetime, required: int = 2,
                nick: dict[str, str] | None = None) -> dict:
    """Someone else's PR with nothing for you. One you left comments or a change
    request on, whose author hasn't responded to them (other_reason orders 0 and 1),
    is Waiting on others: no dot, aged from your latest review or top-level comment
    (`touched_at`). So is one whose author owes someone else's standing change request
    an answer, aged from the oldest of those (`change_requested_at`). One the triage
    found well approved is Already N+ approvals (⚪, `group` APPROVED). The rest is
    Nothing needed (⚪). While your change request stands,
    the author's commits or comments reach here only once you've answered them (a new
    review or a comment); until then the watcher's change_request job makes the PR a
    follow-up."""
    e = _low(base, *other_reason(st, nick))
    if st.get("bucket") == "well_approved" and not st.get("unreadable"):
        return {**e, "group": APPROVED}
    if e["order"] not in WAITING_ORDERS:
        return e
    if st.get("standing"):
        asked = st.get("change_requested_at") or {}
        since = min((asked.get(u) or "" for u in st["standing"] if asked.get(u)), default="")
    else:
        since = st.get("touched_at") or (st.get("my_review") or ["", ""])[0] or ""
    reason = f"{e['reason']} · {tally(len(st.get('approvals') or []), required)}"
    return {**e, "group": WAITING, "color": None, "waiting_since": since,
            "reason": _with_age(reason, since, now)}


# --- Done for you ---------------------------------------------------------------------


def jobs_by_url(jobs) -> dict[str, list[dict]]:
    """Jobs grouped by their PR's url (no trailing slash)."""
    out: dict[str, list[dict]] = {}
    for j in jobs:
        url = ((j.get("pr") or {}).get("url") or "").rstrip("/")
        if url:
            out.setdefault(url, []).append(j)
    return out


def _on_day(epoch, day) -> bool:
    try:
        return bool(epoch) and datetime.fromtimestamp(int(epoch), timezone.utc).astimezone().date() == day
    except (TypeError, ValueError, OverflowError, OSError):
        return False


def _fixed_phrase(fixes: list[dict], nick: dict[str, str]) -> str:
    """'Fixed Woods's nit', 'Fixed 3 of Woods's nits, Mykal's suggestion'."""
    by: dict[str, list[str]] = {}
    for j in fixes:
        by.setdefault(j.get("reviewer") or "?", []).append(j.get("kind") or "comment")
    parts = []
    for login, kinds in by.items():
        if len(kinds) == 1:
            parts.append(f"{_possessive(login, nick)} {kinds[0]}")
            continue
        word = (comment_kind.phrase(kinds).split(" ", 1)[1] if len(set(kinds)) == 1
                else "comments")
        parts.append(f"{len(kinds)} of {_possessive(login, nick)} {word}")
    return "Fixed " + ", ".join(parts)


def _fix_proof(fixes: list[dict]) -> str:
    """'pushed a1b2c3d, replied, resolved'."""
    shas = [(j.get("commit_sha") or "")[:7] for j in fixes]
    pushed = f"pushed {shas[0]}" if len(shas) == 1 else f"pushed {len(shas)} commits"
    n, k = len(fixes), sum(1 for j in fixes if j.get("resolved"))
    resolved = "resolved" if k == n else "not resolved" if not k else f"resolved {k} of {n}"
    return f"{pushed}, replied, {resolved}"


def done_for_you(autofix_jobs: list[dict], followup_jobs: list[dict], nick: dict[str, str],
                 now: datetime, acks: list[dict] | None = None) -> list[dict]:
    """What pr-digest did for you, or in shadow mode would have, one entry per PR,
    newest first:
    - finished auto-fixes (watcher/autofix.py status done) and automatic re-approvals
      (watcher/followup.py status reapproved), each on the local day it happened;
    - settle checks that would have re-approved (`would` "re-approve", auto_settle
      shadow), while the check stands;
    - acknowledgement-only replies on your PRs (`acks`, split_acks plus
      watcher/followup.py's ack records): "would have cleared", or "cleared" once the
      "on" mode resolved the thread (that day only).
    Each stays until you dismiss it (`done_dismissed_at`, an ack's `dismissed_at`).
    Never counted. An entry is {url, title, section, color, reason, why, done_at (epoch
    seconds), fixes, reapprovals, would, acks, waiting_since, activity_at, dismissed}."""
    today = now.astimezone().date()
    fixes = [j for j in autofix_jobs if j.get("status") == "done"
             and not j.get("done_dismissed_at") and _on_day(j.get("done_at"), today)]
    reapprovals = [j for j in followup_jobs if j.get("status") == "reapproved"
                   and not j.get("done_dismissed_at")
                   and _on_day(j.get("reapproved_at") or j.get("finished_at"), today)]
    # A proposed re-approval (shadow) is a row under Replies to you with its button,
    # not something done for you.
    would: list[dict] = []
    shown_acks = [a for a in acks or [] if not a.get("dismissed_at")
                  and (not a.get("resolved_at") or _on_day(a["resolved_at"], today))]
    groups: dict[str, dict] = {}
    for key, js in (("fixes", fixes), ("reapprovals", reapprovals), ("would", would)):
        for url, items in jobs_by_url(js).items():
            g = groups.setdefault(url, {"fixes": [], "reapprovals": [], "would": [], "acks": [],
                                        "title": (items[0].get("pr") or {}).get("title") or ""})
            g[key] += items
    for a in shown_acks:
        url = (a.get("pr_url") or "").rstrip("/")
        g = groups.setdefault(url, {"fixes": [], "reapprovals": [], "would": [], "acks": [],
                                    "title": a.get("title") or ""})
        g["acks"].append(a)
    out = []
    for url, g in groups.items():
        parts = []
        if g["fixes"]:
            parts += [_fixed_phrase(g["fixes"], nick), _fix_proof(g["fixes"])]
        if g["reapprovals"]:
            who_ = names(_unique(j.get("actor") or "?" for j in g["reapprovals"]), nick)
            did = ("only merged" if all(j.get("merges_only") for j in g["reapprovals"])
                   else "did what you asked")
            parts.append(f"Re-approved: {who_} {did}")
        if g["would"]:
            who_ = names(_unique(j.get("actor") or "?" for j in g["would"]), nick)
            parts.append(f"Would have re-approved: {who_} did what you asked")
        if g["acks"]:
            who_ = names(_unique(a.get("author") or "?" for a in g["acks"]), nick)
            verb = ("Cleared" if all(a.get("resolved_at") for a in g["acks"])
                    else "Would have cleared")
            n = len(g["acks"])
            parts.append(f"{verb}: {who_}'s acknowledgement" + ("s" if n > 1 else ""))
        stamps = [j.get("done_at") or 0 for j in g["fixes"]]
        stamps += [j.get("reapproved_at") or j.get("finished_at") or 0
                   for j in g["reapprovals"] + g["would"]]
        stamps += [a.get("resolved_at") or _epoch(a.get("at")) for a in g["acks"]]
        out.append({"url": url, "title": g["title"], "section": DONE_SECTION, "color": DONE,
                    "reason": " · ".join(parts), "why": "", "done_at": max(stamps or [0]),
                    "fixes": g["fixes"], "reapprovals": g["reapprovals"], "would": g["would"],
                    "acks": g["acks"], "waiting_since": "", "activity_at": "",
                    "dismissed": False})
    out.sort(key=lambda e: -e["done_at"])
    return out


def _epoch(stamp) -> int:
    t = _parse(stamp)
    return int(t.timestamp()) if t else 0


# --- the whole menu ------------------------------------------------------------------


def _owed_review(st: dict) -> bool:
    """A first review you owe: the triage says it's on you and it isn't parked."""
    return st.get("bucket") == "needs_you" and st.get("tier") != PARKED_TIER


def _owed_pod_review(st: dict) -> bool:
    """A pod member's PR stays a review you owe even once others have approved it
    (parked on approvals, or in the well-approved bucket). Failing CI still parks it."""
    if any(t.startswith("CI failing") for t in st.get("tags") or []):
        return False
    return st.get("bucket") in ("needs_you", "well_approved")


def classify_config(cfg: dict) -> dict:
    """`classify`'s settings from config.toml, for a caller outside the menu that has to
    rank PRs the way the menu does."""
    return {"required": cfg["watcher"]["required_approvals"],
            "stale_after_days": cfg["priority"]["stale_after_days"],
            "max_engaged": cfg["priority"]["max_engaged_for_stale"],
            "pod": frozenset(cfg["triage"].get("pod") or ())}


def classify(mine_rows: list[dict], reviews: dict[str, list[dict]], jobs: list[dict], *,
             nick: dict[str, str], now: datetime, required: int = 2,
             stale_after_days: float = 2, max_engaged: int = 1,
             dismissed: dict[str, str] | None = None,
             autofix: list[dict] | None = None, pod=frozenset(),
             drafts: dict[str, dict] | None = None,
             approvals: dict[str, dict] | None = None,
             me: str = "", settle_acks: bool = False) -> list[dict]:
    """One entry per PR: {url, title, section, color, reason, why, waiting_since,
    activity_at, dismissed, row | st, jobs}. `pod` holds the logins whose PRs are
    red reviews from the start (`owed`). `reviews` is review_triage's buckets
    (needs_you in ranked order); `jobs` every follow-up job; `dismissed` url → the
    activity time it was dismissed at; `autofix` every auto-fix job, which only your
    PRs carry (an entry's `autofix`); `approvals` url → watcher/approval.py `status`,
    which a follow-up's entry carries as `approval` (`followup`).

    Answer jobs (follow-up jobs with `trigger` "answer", drafted replies to comments on
    your PRs) ride on your PR's entry as `answers`, never as follow-ups; while one is
    being written the row has no dot ("Claude is drafting replies").

    `drafts` (PR url → {"state", "tooltip"}, review/auto_draft.py states) is given
    while automatic drafts are on. A review you owe then carries its draft state in
    its reason and its `tooltip`. One with no state yet (its draft is still being
    written) is a `drafting` entry with no dot ("Claude is drafting your review"), so
    it's a notification, uncounted, until the draft is ready.

    With `settle_acks` (auto_settle isn't off), a reply on your PR that only
    acknowledges you isn't waiting on you (`split_acks`); your entry carries those as
    `acks`."""
    dismissed = dismissed or {}
    fixes = jobs_by_url(autofix or [])
    answers = jobs_by_url(j for j in jobs if j.get("trigger") == "answer")
    jobs = [j for j in jobs if j.get("trigger") != "answer"]
    out: list[dict] = []
    for row in mine_rows:
        url = row["url"].rstrip("/")
        row, acks = split_acks(row, me) if settle_acks else (row, [])
        p = mine(row, nick, required, dismissed.get(row["url"]), now=now,
                 stale_after_days=stale_after_days, autofix=fixes.get(url, []))
        if p["group"] == NEEDS and p["color"] and any(
                j.get("status") in ("queued", "running") for j in answers.get(url, [])):
            p = {**p, "color": None, "reason": f"Claude is drafting replies · {p['reason']}",
                 "why": "Why no dot yet: Claude is drafting your replies; the dot and the "
                        "popup come when they're ready"}
        out.append({**p, "url": row["url"], "title": row.get("title", ""), "row": row,
                    "st": None, "jobs": [], "autofix": fixes.get(url, []),
                    "answers": answers.get(url, []), "acks": acks})

    by_url: dict[str, list[dict]] = {}
    for j in jobs:
        url = ((j.get("pr") or {}).get("url") or "").rstrip("/")
        if url:
            by_url.setdefault(url, []).append(j)
    placed = {e["url"] for e in out}

    for bucket in ("needs_you", "author", "well_approved", "done", "unreadable"):
        for st in reviews.get(bucket) or []:
            url = st.get("pr_url", "")
            if not url or url in placed:
                continue
            placed.add(url)
            base = {"url": url, "title": st.get("title", ""), "row": None, "st": st}
            if st.get("unreadable"):
                out.append(_low(base, *other_reason(st, nick)))
                continue
            f = followup(by_url.get(url, []), nick, author=st.get("author", ""),
                         rerequested_at=st.get("rerequested_at") or "",
                         dismissed_at=dismissed.get(url),
                         approvals=len(st.get("approvals") or []), required=required,
                         approval=(approvals or {}).get(url), now=now)
            mine_state = (st.get("mine") or [None])[0]
            fresh = not (st.get("mine") or st.get("commented")) or mine_state == "DISMISSED"
            if f:
                out.append({**base, **f, "group": NEEDS})
            elif fresh and (_owed_review(st) or (st.get("author") in pod
                                                  and _owed_pod_review(st))):
                d = None if drafts is None else (drafts.get(url.rstrip("/")) or {})
                e = {**base, "jobs": [], "group": NEEDS,
                     "tooltip": (d or {}).get("tooltip") or "", **owed(
                         st, nick, now, required=required, max_engaged=max_engaged,
                         dismissed_at=dismissed.get(url), pod=st.get("author") in pod,
                         draft=(d or {}).get("state"))}
                if d is not None and not d.get("state"):
                    e = {**e, "color": None, "drafting": True,
                         "action": e["action"] + " (Claude is drafting it)",
                         "reason": f"Claude is drafting your review · {e['reason']}",
                         "why": "Why no dot yet: Claude is drafting your review; the dot "
                                "and the popup come when it's ready"}
                out.append(e)
            else:
                out.append(_not_on_you(base, st, now, required, nick))

    # Responses on a PR the review triage didn't return (it closed between fetches, or
    # the search missed it) still show as follow-ups.
    for url, js in by_url.items():
        if url in placed:
            continue
        f = followup(js, nick, dismissed_at=dismissed.get(url),
                     approval=(approvals or {}).get(url), now=now)
        if f:
            placed.add(url)
            out.append({**f, "url": url, "title": (js[0].get("pr") or {}).get("title", ""),
                        "row": None, "st": None, "group": NEEDS})
    return out


def counts(entries: list[dict]) -> dict[str, int]:
    """How many PRs carry each color."""
    return {c: sum(1 for e in entries if e.get("color") == c) for c in COLORS}


def title(entries: list[dict], new: int = 0) -> str:
    """The menu-bar title: '🔴2 🟡1 🆕3', counting the COUNTED colors and `new`, the
    new reviews you owe that aren't already counted by color, and omitting any that are
    zero; '✓' when all are."""
    n = counts(entries)
    parts = [f"{DOTS[c]}{n[c]}" for c in COUNTED if n[c]] + ([f"🆕{new}"] if new else [])
    return " ".join(parts) or "✓"


def other_entry(pr: dict, me: str, nick: dict[str, str] | None = None) -> dict:
    """A ⚪ entry for a PR only GitHub's searches found."""
    url = (pr.get("url") or "").rstrip("/")
    item = {"pr_url": url, "title": pr.get("title", ""), "author": pr.get("author", "")}
    return _low({"url": url, "title": pr.get("title", ""), "row": None, "st": item},
                *legacy(pr, me, nick))


def sort_key(entry: dict, order: int = 0) -> tuple:
    """Red, then yellow, then green, then no dot; inside a color the longest wait
    first (or `order`, the caller's ranking, for Reviews you owe)."""
    return (-rank(entry.get("color")), order, entry.get("waiting_since") or "~")
