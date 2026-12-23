"""Follow-ups: when someone responds to your review comment or to your change request,
check the new commits; when someone @mentions you, draft your answer; when a reviewer
comments on your own PR, draft your reply.

A job is one JSON file in state/watcher/jobs/<job_id>.json. A response's id is derived
from (thread id, your comment id), a mention's from the mentioning item, so the same
response or mention never queues twice. A mention job has `trigger` "mention" and
`where` (issue comment, review body, or inline comment); its reply posts as a reply in
the inline thread, or as a top-level comment otherwise.

A change-request job (`trigger` "change_request") is the author's response to your
standing change request outside any thread (watcher/events.py `_diff_change_request`):
real commits since it, a top-level comment, or a review body. Its id comes from your
change request and the responses it carries, so a later response queues a fresh job,
and that newer job replaces the older one (`cleared_jobs`): one verdict at a time,
always over everything since your last touch. Your change request's body is "your
comment"; Claude judges the commits and the author's words against it, like a
thread's follow-up. It never re-approves (your latest decision isn't an approval).

An answer job (`trigger` "answer") is a comment waiting on you on your own PR: an open
thread whose last word isn't yours, a top-level comment, or a change request's body
(`answer_asks`, from the triage/mine.py row). Its id comes from the comment that put
it on you, so a new reply in the same thread queues a fresh one. Claude reads the PR's
code and drafts the reply with a `stance`: answer (a question, answered from the
code), agree (a change worth making, said as a plan, never as done), push_back (with
the reason from the code), or needs_you (it needs your call; `note` says what). A
comment an auto-fix is working on gets no answer job. It clears once the comment is no
longer waiting on you (`stale_answers`). The menu never posts its reply. The reply goes
out from its draft page's Send reply (review/view_draft.py), except an "agree" reply,
which would promise a change nobody has made (`unsendable`): that one goes out from a
Claude session together with the change.

  queued  -> running (detached `python -m watcher followup-run <job>`) -> ready | failed
  ready   -> posted (you clicked Send reply on its draft page) | dismissed
  queued, ready or failed -> cleared, when you answer the thread yourself: you reply
          in it, resolve it, or submit a new review (`cleared_jobs`, run each tick);
          for a change-request job, when you submit a new review, leave a top-level
          comment, your change request is dismissed, or a newer response replaces it;
          or when the PR merges or closes (`cancel_for_pr`, `orphaned_prs`)

A settle check (`trigger` "settle", `run_settle`) looks at the whole PR instead of one
comment: every ask of yours (unresolved threads with your comment, and your top-level
comments and review bodies), how the author answered each (`response`: done,
agreed_pending, deferred, pushback, question, partial, different, ack, none), and what
else their commits since your approval changed (watcher/settle.py check). One starts when
the author answers your top-level comments (an "asks" event, watcher/events.py), and when
your review is re-requested on a PR you approved on an older commit, or the repo wants
the latest push approved (watcher/__main__.py settle_checks). One check per PR head; a
newer one clears the older (`enqueue_settle`), as does the PR moving past its commit or
your own review (`cleared_jobs`). It re-approves only when every ask needs nothing more,
nothing changed that you didn't ask for, and the rails in `reapproval_blockers` hold
(settle.route_approval). What it does then depends on `[watcher] auto_settle`
(`settle_mode`):

  shadow  (the default) posts nothing; the job records `would` "re-approve" and the
          exact text it would post (`would_post`), and the menu shows it under Done for
          you as "Would have re-approved"
  on      posts the re-approval (`reapprove`, reapproval_body citing the fixing
          commits), when `[watcher] auto_reapprove` is also on
  off     no settle checks, no asks events, no quiet rows: responses come to you as
          they did before

`needs` lists what in the check needs your judgment (pushback, a question, a partial or
different fix, a deferral, or a change you haven't seen); with none, the PR's row has no
dot and no popup (triage/priority.py quiet_job, settled_by_check). A check held only by
another reviewer's change request or blocking comment is re-routed from its saved
verdicts each tick, with no new Claude run (`recheck_settles`).

Thread and change-request follow-ups also carry `response`, and, unless auto_settle is
off, `needs_you` (`ask_needs_you`): one that needs nothing doesn't color the row. A
nit (`is_optional`, NIT_DEFINITION: formatting, naming, DRY, never a wrong doc) needs you
only when the change made for it is wrong (`broken`) or the author asked you something;
whether they did it at all doesn't. A question or a wrong change makes the row red
(triage/priority.py job_urgent).

A finished run doesn't pop up a notification: the watcher already sent the PR's one
notification when the response arrived, and the menu row updates with the verdict.

The run collects only the commits since your comment, asks claude (models.followup)
for a verdict and a drafted reply, and writes the report itself. A response that did
exactly what you asked (verdict addressed, mechanical) gets no reply: the job has no
`reply_file`, and approving is the answer. claude gets read-only
tools scoped to the repo clone and cannot post: posting happens only in post(), which
the menu bar calls when you click, and which posts exactly the reply file's text.
"""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import notify  # noqa: E402
import settings  # noqa: E402
from watcher import render, standing  # noqa: E402
from watcher.state import JOBS_DIR  # noqa: E402

FOOTER = "Drafted with Claude 🤖"
# How the author answered one of your comments (the follow-up's `response`, and
# watcher/settle.py's per-ask verdict).
RESPONSES = ("done", "agreed_pending", "deferred", "pushback", "question", "partial",
             "different", "ack", "none")
# Responses that leave you something to judge now; the rest need nothing (done, ack) or
# wait on the author (agreed_pending, none).
NEEDS_YOU = ("pushback", "question", "partial", "different", "deferred")
SETTLE_MODES = ("shadow", "on", "off")


def settle_mode(cfg: dict) -> str:
    """`[watcher] auto_settle`: "shadow" (the default, and what anything unrecognized
    reads as) decides everything and posts nothing, "on" also posts re-approvals and
    resolves acknowledged threads, "off" leaves responses to you as they come."""
    value = str((cfg.get("watcher") or {}).get("auto_settle", "shadow")).strip().lower()
    return value if value in SETTLE_MODES else "shadow"


def response_needs_you(response: str) -> bool:
    return response in NEEDS_YOU


# What a nit is, for Claude's `optional` verdict: a change that can be ignored.
NIT_DEFINITION = (
    "a nit: the wording of a comment, a variable or function name, formatting, a small "
    "local repeat, or fixing in-code documentation (a comment, docstring, README or doc "
    "file) that says something wrong or has gone stale: a change that leaves behavior alone "
    "and is safe to apply without review. Updating an out-of-date or wrong PR description is "
    "a nit too. Larger code structure, replacing custom code with a library, a missing test, "
    "and anything that changes what the code does are not nits")


def is_optional(body: str, judged: bool | None = None, required: bool = False) -> bool:
    """Whether a comment of yours asks only for nits, which can be ignored. Claude's
    verdict (`judged`, against NIT_DEFINITION) decides when there is one, whatever the
    label says; without one, a "Nit:" label (triage/comment_kind.py) does. Never for a
    comment labeled Blocking or a `required` one (a change request)."""
    from triage import comment_kind
    kind = comment_kind.kind(body)
    if required or kind == "blocking":
        return False
    return judged if judged is not None else kind == "nit"


def ask_needs_you(response: str, optional: bool, broken: bool = False) -> bool:
    """Whether the author's answer to one comment of yours needs you. A change the
    author made for it that is wrong (`broken`) always does. An optional comment
    (`is_optional`) otherwise needs you only for a question put to you: doing it,
    skipping it, doing part of it, doing it another way, deferring it or declining it
    needs nothing. Any other comment needs you for the NEEDS_YOU answers."""
    if broken:
        return True
    if optional:
        return response == "question"
    return response_needs_you(response)
DIFF_LIMIT = 60_000
VERDICTS = ("addressed", "partly", "not_addressed")

CR_PROMPT = """@{me} requested changes on a coworker's pull request. Since then, {trigger_text}.
Decide whether the author has addressed the change request, and draft @{me}'s reply.

PR: {org}/{repo}#{number} — {title}
PR author: @{author}
@{me}'s change request ({comment_url}):
---
{my_comment}
---
{inline}
The author's words since the change request, in order:
{responses}

Commits since @{me}'s last review or comment ({arm_short}..{head_short}){rebased_note}:
{commits}

Files changed over that range:
{stat}

Diff over that range (may be cut off):
```diff
{diff}
```

The clone is at {clone}. You may read more with `git -C {clone} show|log|diff` at
these commits. Judge only against what @{me}'s change request asked for. Don't review
anything else. When the author answered in words instead of code, judge whether their
answer settles what was asked.

Reply rules: leave "reply" empty ("") when the author did what was asked. A reply that only
says it's fixed, thanks the author, or calls it good is noise: the approval is the answer.
Write a reply only when it has something the author needs: what is still missing (say it
concretely), a question they asked, or a word on a fix that went a different way than
asked. Then address the PR author by handle, plain English, at most 3 sentences. No bare
acceptance-criteria labels. Don't add a signature.

"mechanical" is true only when the commits do exactly what @{me}'s change request asked,
as it was asked: no pushback, no different approach, nothing asked left open.

"response" is how the author answered, one of: "done" (the commits do it, replied to or
not), "agreed_pending" (they agreed, but no commit does it yet), "deferred" (moved to a
follow-up ticket), "pushback" (declined or argued), "question" (they asked something
back), "partial" (part of it is done), "different" (the code change differs from what was
asked), "ack" (only thanks or agreement, nothing asked still open), "none" (nothing that
answers it yet). Judge the code change, not the timing: a change made sooner than asked,
as described, is "done". A comment that names an outcome it would accept ("if product is
fine with X, the code can stay as it is") is "done" when the author reports that outcome,
even if a change the comment also suggested wasn't made.

"broken" is true only when a change the author made for this comment is wrong: it
introduces a bug, breaks behavior it shouldn't touch, or doesn't do what the change itself
sets out to do. Not making the change, making part of it, or making it a different way
that works is not broken. Say what is wrong in "reply".

"optional" is true when everything @{me}'s comment asks for is {nit}. false when any
part of it is more than that, whatever label the comment carries.

{followup_rule}

Output ONLY a JSON object, no prose, no code fences:
{{"verdict": "addressed" | "partly" | "not_addressed",
  "mechanical": true | false,
  "response": "done" | "agreed_pending" | "deferred" | "pushback" | "question" | "partial" | "different" | "ack" | "none",
  "broken": true | false,
  "optional": true | false,
  "followup": "none" | "open" | "linked" | "not_needed",
  "ticket": "<key or empty>",
  "evidence": [{{"file": "...", "line": 0, "sha": "<full or short sha of the fixing commit>", "note": "..."}}],
  "reply": "..."}}
"""


PROMPT = """@{me} left a review comment on a coworker's pull request. Since then, {trigger_text}.
Decide whether the commits since that comment address it, and draft @{me}'s reply.

PR: {org}/{repo}#{number} — {title}
PR author: @{author}
File: {path}{line_suffix}

The PR description as it reads now (may be cut off):
---
{description}
---

@{me}'s comment ({comment_url}):
---
{my_comment}
---

The thread, in order:
{thread}

Commits since @{me}'s comment ({arm_short}..{head_short}){rebased_note}:
{commits}

Diff of {path} over that range:
```diff
{file_diff}
```

Files changed over that range:
{stat}

The clone is at {clone}. You may read more with `git -C {clone} show|log|diff` at
these commits. Judge only against what @{me}'s comment asked for. Don't review anything else.

Reply rules: leave "reply" empty ("") when the author did what was asked. A reply that only
says it's fixed, thanks the author, or calls it good is noise: the approval is the answer.
Write a reply only when it has something the author needs: what is still missing (say it
concretely), a question they asked in the thread, or a word on a fix that went a different
way than asked. Then address the PR author by handle, plain English, at most 3 sentences.
No bare acceptance-criteria labels. Don't add a signature.

"mechanical" is true only when the commits do exactly what @{me}'s comment asked, as it was
asked: no pushback, no different approach, nothing asked left open. Explaining a separate
question from someone else in the thread doesn't make it false.

"response" is how the author answered, one of: "done" (the commits do it, replied to or
not), "agreed_pending" (they agreed, but no commit does it yet), "deferred" (moved to a
follow-up ticket), "pushback" (declined or argued), "question" (they asked something
back), "partial" (part of it is done), "different" (the code change differs from what was
asked), "ack" (only thanks or agreement, nothing asked still open), "none" (nothing that
answers it yet). Judge the code change, not the timing: a change made sooner than asked,
as described, is "done". A comment that names an outcome it would accept ("if product is
fine with X, the code can stay as it is") is "done" when the author reports that outcome,
even if a change the comment also suggested wasn't made. A request to edit the PR description is
judged against the description above, not the commits: "done" when it now says what was
asked. Say the description still has something to remove only when you can quote
it from the description above; when you can't find it, it's gone, and that part is done.

"broken" is true only when a change the author made for this comment is wrong: it
introduces a bug, breaks behavior it shouldn't touch, or doesn't do what the change itself
sets out to do. Not making the change, making part of it, or making it a different way
that works is not broken. Say what is wrong in "reply".

"optional" is true when everything @{me}'s comment asks for is {nit}. false when any
part of it is more than that, whatever label the comment carries.

{followup_rule}

Output ONLY a JSON object, no prose, no code fences:
{{"verdict": "addressed" | "partly" | "not_addressed",
  "mechanical": true | false,
  "response": "done" | "agreed_pending" | "deferred" | "pushback" | "question" | "partial" | "different" | "ack" | "none",
  "broken": true | false,
  "optional": true | false,
  "followup": "none" | "open" | "linked" | "not_needed",
  "ticket": "<key or empty>",
  "evidence": [{{"file": "...", "line": 0, "sha": "<full or short sha of the fixing commit>", "note": "..."}}],
  "reply": "..."}}
"""


MENTION_PROMPT = """@{actor} mentioned @{me} on a pull request. Draft @{me}'s answer.

PR: {org}/{repo}#{number} — {title}
PR author: @{author}
Where: {where}
Their comment ({url}):
---
{body}
---
{thread}
{clone_text}

Reply rules: address @{actor} by handle, plain English, at most 4 sentences, and answer
what they asked. Ground every claim in the code or the PR; when the answer needs @{me}'s
own decision or knowledge you can't find, say in the reply that they'll follow up, and
never invent facts. No bare acceptance-criteria labels. Don't add a signature.

Output ONLY a JSON object, no prose, no code fences:
{{"summary": "<one line: what they asked or told @{me}>", "reply": "..."}}
"""


ANSWER_PROMPT = """@{actor} left a {kind} on @{me}'s own pull request. Draft @{me}'s reply.

PR: {org}/{repo}#{number} — {title}
Where: {where}
Their comment ({url}):
---
{body}
---
{thread}
{clone_text}

First decide what the reply does (its "stance"):
- "answer": they asked a question or want an explanation. Answer it from the code.
- "agree": they asked for a change that is worth making. Say briefly what will change.
  Nothing has been pushed yet, so never say or imply that it's done or fixed.
- "push_back": the change isn't warranted. Say why, grounded in the code, politely.
- "needs_you": the reply needs @{me}'s own decision or knowledge you can't find in the
  code. The reply says @{me} will follow up; "note" says what @{me} has to decide.

Reply rules: address @{actor} by handle, plain English, at most 4 sentences. Ground every
claim in the code or the PR and never invent facts. No bare acceptance-criteria labels.
Don't add a signature.

Also rate the comment for @{me}'s glance at the menu:
- "category": what kind of point it is: "bug" (wrong behavior), "design" (structure or
  approach), "convention" (a repo or team standard), "readability", "test_gap",
  "question", or "nit".
- "effort": how much of @{me} it needs, 1 to 5. 1 = a mechanical change anyone could
  make unattended; 2 = small, needs a glance; 3 = needs judgment in the code; 4 = a design
  or multi-file change; 5 = needs @{me}'s own decision or a conversation.

Output ONLY a JSON object, no prose, no code fences:
{{"stance": "answer" | "agree" | "push_back" | "needs_you",
  "category": "bug" | "design" | "convention" | "readability" | "test_gap" | "question" | "nit",
  "effort": 1,
  "summary": "<one line: what they asked or told @{me}>",
  "note": "<one line for @{me}: why this stance, or what to decide>",
  "reply": "..."}}
"""

ANSWER_CATEGORIES = ("bug", "design", "convention", "readability", "test_gap", "question", "nit")

STANCES = ("answer", "agree", "push_back", "needs_you")
# What each stance means, in the menu and on the page of drafted replies.
STANCE_WORDS = {"answer": "answers it", "agree": "agrees to change it",
                "push_back": "pushes back", "needs_you": "needs your call"}


def org_of(pr: dict | None = None) -> str:
    """The PR's GitHub owner: from its url, else the configured org."""
    m = re.match(r"https://github\.com/([^/]+)/", (pr or {}).get("url") or "")
    if m:
        return m.group(1)
    try:
        return settings.load().get("org") or "avetta"
    except Exception:  # noqa: BLE001
        return "avetta"


def job_id(thread_id: str, arm_id: int) -> str:
    return hashlib.sha1(f"{thread_id}:{arm_id}".encode()).hexdigest()[:12]


def mention_job_id(where: str, comment_id: int) -> str:
    return hashlib.sha1(f"mention:{where}:{comment_id}".encode()).hexdigest()[:12]


def cr_job_id(review_id, response_key: str) -> str:
    """A change-request job's id, from your change request and the responses it
    carries."""
    return hashlib.sha1(f"cr:{review_id}:{response_key}".encode()).hexdigest()[:12]


def answer_job_id(ask: dict) -> str:
    """An answer job's id, from the comment that put it on you (`ask["key"]`)."""
    return hashlib.sha1(f"answer:{ask['key']}".encode()).hexdigest()[:12]


def answer_asks(row: dict) -> list[dict]:
    """Every comment waiting on you on one of your PRs (a triage/mine.py row), as the
    asks an answer job drafts a reply to: {key, where, kind, actor, body, url,
    thread_id, path, thread}. A thread's key is its id and the time of the comment
    that put it on you; a top-level comment's and a change request's is its url."""
    from triage import comment_kind
    out = []
    for t in row.get("threads_waiting") or []:
        # The comment to answer is the thread's last, which put it back on you; the
        # whole thread goes along for context.
        bodies = t.get("bodies") or []
        body = bodies[-1]["body"] if bodies else ""
        out.append({"key": f"{t.get('thread_id')}@{t.get('last_at')}", "where": "inline",
                    "kind": t.get("kind") or comment_kind.kind(body),
                    "actor": t.get("last_author") or t.get("author") or "",
                    "body": body,
                    "url": t.get("url") or "", "thread_id": t.get("thread_id") or "",
                    "path": t.get("path") or "", "thread": bodies})
    for c in row.get("unanswered_comments") or []:
        out.append({"key": c.get("url") or f"{c.get('author')}@{c.get('at')}", "where": "issue",
                    "kind": c.get("kind") or comment_kind.kind(c.get("body") or ""),
                    "actor": c.get("author") or "", "body": c.get("body") or "",
                    "url": c.get("url") or "", "thread_id": "", "path": "", "thread": []})
    for b in row.get("blockers") or []:
        if not (b.get("body") or "").strip():
            continue
        out.append({"key": b.get("url") or f"cr:{b.get('author')}@{b.get('at')}", "where": "review",
                    "kind": "blocking", "actor": b.get("author") or "", "body": b.get("body") or "",
                    "url": b.get("url") or "", "thread_id": "", "path": "", "thread": []})
    return out


def answers_to_queue(pr: dict, asks: list[dict], jobs: list[dict],
                     fixing_threads: set[str]) -> list[dict]:
    """The asks on one of your PRs that need an answer job: none queued for it yet, and
    no auto-fix working on its thread (`fixing_threads`). Pure."""
    known = {j["id"] for j in jobs}
    return [a for a in asks if answer_job_id(a) not in known
            and not (a["thread_id"] and a["thread_id"] in fixing_threads)]


def stale_answers(pr_id: str, asks: list[dict], jobs: list[dict]) -> list[tuple[str, str]]:
    """(job id, why) for the open answer jobs on a PR whose comment is no longer
    waiting on you (`asks` is what still is): you replied, resolved the thread, or
    re-requested the reviewer. Pure."""
    live = {answer_job_id(a) for a in asks}
    return [(j["id"], "you answered it") for j in jobs
            if j.get("trigger") == "answer" and (j.get("pr") or {}).get("id") == pr_id
            and j.get("status") in CLEARABLE and j["id"] not in live]


def answer_job(pr: dict, ask: dict, root_id: int | None, now: str) -> dict:
    """A queued answer job. `pr` is the watcher snapshot's PR ref; `root_id` the
    thread's first comment, which an inline reply posts under."""
    return {"id": answer_job_id(ask), "status": "queued", "trigger": "answer", "created_at": now,
            **{k: ask.get(k) for k in ("where", "kind", "actor", "body", "url", "thread_id",
                                       "path", "thread")},
            "root_id": root_id if ask["where"] == "inline" else None,
            "head": pr.get("head"), "my_comment": "", "blocking": ask["kind"] == "blocking",
            "pr": {k: pr.get(k) for k in ("id", "repo", "number", "title", "url", "author", "head",
                                         "created_at")}}


def enqueue_answer(job: dict) -> str | None:
    if job_path(job["id"]).exists():
        return None
    save_job(job)
    return job["id"]


def event_job_id(event: dict) -> str:
    """The id of the job an event queues."""
    if event["type"] == "mention":
        return mention_job_id(event["where"], event["comment_id"])
    if event["type"] == "change_request":
        return cr_job_id(event["review_id"], event["response_key"])
    return job_id(event["thread_id"], event["arm_id"])


def job_path(jid: str) -> Path:
    return JOBS_DIR / f"{jid}.json"


def load_job(jid: str) -> dict:
    return json.loads(job_path(jid).read_text())


def save_job(job: dict) -> None:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = job_path(job["id"]).with_suffix(".tmp")
    tmp.write_text(json.dumps(job, indent=2) + "\n")
    os.replace(tmp, job_path(job["id"]))


def all_jobs() -> list[dict]:
    """Every job file, `<job id>.json`. Other files in the folder, such as a
    re-approval's review payload (`<job id>.reapprove.json`), aren't jobs."""
    if not JOBS_DIR.exists():
        return []
    return [json.loads(p.read_text()) for p in sorted(JOBS_DIR.glob("*.json"))
            if "." not in p.stem]


def enqueue(event: dict) -> str | None:
    """Queue a follow-up for a thread event; None when this response already has one."""
    jid = job_id(event["thread_id"], event["arm_id"])
    if job_path(jid).exists():
        return None
    save_job({
        "id": jid, "status": "queued",
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **{k: event[k] for k in ("trigger", "actor", "thread_id", "root_id", "arm_id",
                                 "arm_commit", "head", "path", "line", "my_comment",
                                 "my_comment_url", "thread", "url")},
        "blocking": bool(event.get("blocking")),
        "pr": event["pr"],
    })
    return jid


def enqueue_mention(event: dict) -> str | None:
    """Queue a drafted answer to an @mention; None when this one already has one."""
    jid = mention_job_id(event["where"], event["comment_id"])
    if job_path(jid).exists():
        return None
    save_job({
        "id": jid, "status": "queued", "trigger": "mention",
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **{k: event.get(k) for k in ("actor", "where", "comment_id", "thread_id", "root_id",
                                     "path", "line", "body", "thread", "url",
                                     "mentioned_at", "head")},
        "my_comment": "", "blocking": False, "pr": event["pr"],
    })
    return jid


def enqueue_change_request(event: dict) -> str | None:
    """Queue a follow-up for the author's response to your change request; None when
    this response already has one."""
    jid = event_job_id(event)
    if job_path(jid).exists():
        return None
    save_job({
        "id": jid, "status": "queued", "trigger": "change_request",
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **{k: event.get(k) for k in ("actor", "triggers", "review_id", "response_key",
                                     "arm_commit", "head", "since", "my_comment",
                                     "my_comment_url", "my_inline", "responses", "url")},
        "thread_id": None, "root_id": None, "blocking": True, "pr": event["pr"],
    })
    return jid


def settle_job_id(pr_id: str, head: str, key: str = "") -> str:
    """A settle check's id: one per PR head and response key ("" for a check that a
    re-request started)."""
    return hashlib.sha1(f"settle:{pr_id}:{head}:{key}".encode()).hexdigest()[:12]


def settle_job(pr: dict, head: str, now: str, event: dict | None = None) -> dict:
    """A queued settle check of the PR at `head` (watcher/settle.py check): every ask
    of yours, how the author answered, what else changed, and whether to re-approve.
    `event` is the "asks" event that started it; None when a re-request (or a repo that
    wants the latest push approved) did."""
    e = event or {}
    return {"id": settle_job_id(pr["id"], head, e.get("response_key") or ""),
            "status": "queued", "trigger": "settle", "created_at": now,
            "actor": pr.get("author") or "", "head": head, "pr": pr,
            "triggers": e.get("triggers") or ["rerequest"],
            "response_key": e.get("response_key") or "",
            "arm_commit": e.get("arm_commit") or "", "responses": e.get("responses") or [],
            "url": e.get("url") or pr.get("url"), "first_line": e.get("first_line") or "",
            "blocking": bool(e.get("blocking")), "thread_id": None, "root_id": None,
            "my_comment": ""}


def enqueue_settle(job: dict, jobs: list[dict] | None = None) -> str | None:
    """Queue a settle check; None when it already exists, or when it's a re-request's
    check and the PR's head already has one. Older checks on the PR are cleared: the
    newest one covers everything since."""
    if job_path(job["id"]).exists():
        return None
    jobs = all_jobs() if jobs is None else jobs
    same = [j for j in jobs if j.get("trigger") == "settle"
            and (j.get("pr") or {}).get("id") == job["pr"]["id"]]
    if not job["response_key"] and any(j.get("head") == job["head"] for j in same):
        return None
    for j in same:
        if j.get("status") in CLEARABLE:
            clear(j["id"], "a newer check replaced it")
    save_job(job)
    return job["id"]


CLEARABLE = ("queued", "ready", "failed")
_RESPONSE_TRIGGERS = ("reply", "outdated", "moved", "change_request")


def needs_recheck(pr: dict, jobs: list[dict]) -> str:
    """A key for the settle check someone else's PR needs, '' when it needs none. The
    author's answers to your comments (open thread and change-request jobs) must be
    covered by one check of the whole PR, so it needs one when its head has none, when
    an answer came after the newest one read the PR, or when that one has no
    `standing`. A failed check isn't retried until something new arrives. Pure."""
    from watcher import approval
    here = [j for j in jobs if (j.get("pr") or {}).get("id") == pr["id"]]
    answers = [j for j in here if j.get("trigger") in _RESPONSE_TRIGGERS
               and j.get("status") in ("queued", "running", "ready", "failed")]
    if not answers:
        return ""
    checks = [j for j in here if j.get("trigger") == "settle" and j.get("head") == pr["head"]]
    if not checks:
        return "answers:" + ",".join(sorted(j["id"] for j in answers))
    last = max(checks, key=lambda j: approval._stamp(j.get("created_at")))
    if last.get("status") in ("queued", "running"):
        return ""
    seen = last.get("read_at") or last.get("finished_at") or 0
    late = sorted(j["id"] for j in answers if approval._stamp(j.get("created_at")) > seen)
    if late:
        return "answers:" + ",".join(late)
    if last.get("status") == "ready" and not last.get("standing") and not last.get("read_at"):
        return f"standing:{last['id']}"
    return ""


def responded(pr: dict, me: str, since: str) -> str:
    """Why you count as having responded on the PR after `since`, '' if you haven't:
    any review of yours (an approval, a change request, or a comment, including a
    review that is only inline comments or a thread reply), or a top-level comment.
    Sending out a comment or an approval answers whatever the PR asked of you."""
    for r in pr["reviews"]:
        if r["author"] == me and (r.get("submitted_at") or "") > since:
            if r["state"] == "APPROVED":
                return "you approved"
            if r["state"] == "CHANGES_REQUESTED":
                return "you requested changes"
            if r["state"] == "COMMENTED":
                return "you commented"
    if any(c["author"] == me and (c.get("created_at") or "") > since
           for c in pr["issue_comments"]):
        return "you commented on the PR"
    if any(c["author"] == me and (c.get("created_at") or "") > since
           for t in pr["threads"] for c in t["comments"]):
        return "you commented"
    return ""


def _cr_cleared(job: dict, pr: dict, jobs: list[dict], me: str, reviewed: str) -> str:
    """Why a change-request job no longer stands, '' while it does."""
    since = job.get("created_at") or ""
    if reviewed:
        return reviewed
    decisions = [r for r in sorted(pr["reviews"], key=lambda r: r.get("submitted_at") or "")
                 if r["author"] == me and r["state"] in ("APPROVED", "CHANGES_REQUESTED",
                                                         "DISMISSED")]
    if not decisions or decisions[-1]["state"] != "CHANGES_REQUESTED":
        return "your change request was dismissed"
    if any(j is not job and j.get("trigger") == "change_request"
           and (j.get("pr") or {}).get("id") == pr["id"]
           and j.get("review_id") == job.get("review_id")
           and (j.get("created_at") or "") > since for j in jobs):
        return "a newer response replaced it"
    return ""


def cleared_jobs(pr: dict, jobs: list[dict], me: str) -> list[tuple[str, str]]:
    """(job id, why) for each of the PR's open jobs that you have answered yourself since
    the job was queued: you responded anywhere on the PR (`responded`: a review, a
    thread reply or a top-level comment), or resolved the job's thread. Pure; `pr` is
    a watcher snapshot (watcher/gh.py normalize_pr). A running job is left for the next
    tick, so its run doesn't overwrite the status."""
    threads = {t["id"]: t for t in pr["threads"]}
    out = []
    for job in jobs:
        if job.get("status") not in CLEARABLE or (job.get("pr") or {}).get("id") != pr["id"]:
            continue
        since = job.get("created_at") or ""
        reviewed = responded(pr, me, since)
        if job.get("trigger") == "change_request":
            why = _cr_cleared(job, pr, jobs, me, reviewed)
            if why:
                out.append((job["id"], why))
            continue
        if job.get("trigger") == "settle":
            if reviewed or job.get("head") != pr.get("head"):
                out.append((job["id"], reviewed or "the PR moved past the checked commit"))
            continue
        t = threads.get(job.get("thread_id"))
        if job.get("trigger") == "mention":
            after = min(job.get("mentioned_at") or since, since)
            answered = (responded(pr, me, after)
                        or (t and any(c["author"] == me and c["id"] > job.get("comment_id", 0)
                                      for c in t["comments"])))
            if answered:
                out.append((job["id"], "you answered the mention"))
            continue
        if reviewed:
            out.append((job["id"], reviewed))
        elif t and t["resolved"]:
            out.append((job["id"], "the thread is resolved"))
        elif t and any(c["author"] == me and c["id"] > job.get("arm_id", 0)
                       for c in t["comments"]):
            out.append((job["id"], "you replied in the thread"))
    return out


def clear(jid: str, why: str) -> None:
    job = load_job(jid)
    job.update(status="cleared", cleared=why)
    save_job(job)


def _alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


COURSIER_BIN = Path("~/Library/Application Support/Coursier/bin").expanduser()
SDKMAN_JAVA = Path("~/.sdkman/candidates/java/current").expanduser()


def _env() -> dict:
    """The environment for every command the watcher runs (claude, gh, git, a fix's
    validate command). launchd starts the watcher with a bare PATH, so this adds the
    tool dirs a login shell would have: Homebrew, ~/.local/bin, and Coursier's bin,
    where sbt lives. With no JAVA_HOME set it uses sdkman's current Java, the one a
    login shell runs sbt with, rather than whatever /usr/bin/java resolves to."""
    env = dict(os.environ)
    extra = [str(Path("~/.local/bin").expanduser()), "/opt/homebrew/bin", "/usr/local/bin",
             str(COURSIER_BIN)]
    if not env.get("JAVA_HOME") and (SDKMAN_JAVA / "bin" / "java").exists():
        env["JAVA_HOME"] = str(SDKMAN_JAVA)
    if env.get("JAVA_HOME"):
        extra.insert(0, str(Path(env["JAVA_HOME"]) / "bin"))
    env["PATH"] = ":".join(extra + [env.get("PATH", "/usr/bin:/bin")])
    return env


def claude_logged_in() -> bool | None:
    try:
        out = subprocess.run(["claude", "auth", "status", "--json"], capture_output=True,
                             text=True, timeout=30, env=_env()).stdout
        value = json.loads(out).get("loggedIn")
        return value if isinstance(value, bool) else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def start_queued(cfg: dict) -> tuple[int, bool]:
    """Start every queued job. Returns (started, claude_logged_out)."""
    jobs = all_jobs()
    for job in jobs:   # a run that died (crash, reboot) without finishing
        if job["status"] == "running" and not _alive(job.get("pid")):
            job.update(status="failed", error="the follow-up process died")
            save_job(job)
    queued = [j for j in jobs if j["status"] == "queued"]
    if not queued:
        return 0, False
    if claude_logged_in() is False:
        return 0, True
    started = 0
    for job in queued:
        # Its stderr (git and Python errors) goes to a log beside the job, which a
        # failed job's `error` can point at; stdout stays quiet.
        err = open(JOBS_DIR / f"{job['id']}.stderr.log", "w")
        proc = subprocess.Popen(
            [sys.executable, "-m", "watcher", "followup-run", job["id"]],
            cwd=settings.REPO_DIR, start_new_session=True, env=_env(),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
        )
        err.close()
        job.update(status="running", pid=proc.pid, started_at=int(time.time()))
        save_job(job)
        started += 1
    return started, False


# --- the run -----------------------------------------------------------------------


def _git(clone: Path, *args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(clone), *args], capture_output=True, text=True,
                          timeout=300, check=check)


def _fetch(clone: Path, ref: str) -> subprocess.CompletedProcess:
    """`git fetch` of one ref into the clone, holding the clone's fetch lock: two jobs on
    the same repo (follow-ups often start in the same second) otherwise fetch at once and
    one can come back without the commit it needed."""
    import fcntl
    lock = clone / ".git" / "pr-digest-fetch.lock"
    try:
        f = open(lock, "a")
    except OSError:   # no .git folder (no clone): let git report it
        return _git(clone, "fetch", "-q", "--no-write-fetch-head", "origin", ref)
    with f:
        fcntl.flock(f, fcntl.LOCK_EX)
        return _git(clone, "fetch", "-q", "--no-write-fetch-head", "origin", ref)


def _has_commit(clone: Path, sha: str) -> bool:
    return _git(clone, "cat-file", "-e", f"{sha}^{{commit}}").returncode == 0


def _git_out(clone: Path, *args: str) -> str:
    """stdout of a git command that must succeed; a failure raises instead of reading as
    empty output."""
    proc = _git(clone, *args)
    if proc.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed in {clone}: {proc.stderr.strip()[:200]}")
    return proc.stdout


def collect_range(clone: Path, number: int, arm: str, head: str, path: str | None) -> dict:
    """Commits and diffs between your comment's commit and the current head. With no
    `path`, `file_diff` is the whole diff.

    Raises RuntimeError when either commit can't be read or a git command fails. Without
    that, a missing head reads as "rebased" (the ancestry check fails) and its diff as
    empty, and the model concludes nothing changed."""
    fetched = _fetch(clone, f"pull/{number}/head")
    for sha in (arm, head):
        if not _has_commit(clone, sha):
            _fetch(clone, sha)
        if not _has_commit(clone, sha):
            raise RuntimeError(f"couldn't fetch {sha[:8]} into {clone}: "
                               f"{fetched.stderr.strip()[:200] or 'commit not on origin'}")
    ancestry = _git(clone, "merge-base", "--is-ancestor", arm, head)
    if ancestry.returncode not in (0, 1):   # 1 means not an ancestor; anything else is an error
        raise RuntimeError(f"git merge-base failed in {clone}: {ancestry.stderr.strip()[:200]}")
    rebased = ancestry.returncode == 1
    if rebased:
        commits = "(the branch was rebased or force-pushed since the comment; showing the tree diff)"
    else:
        commits = _git_out(clone, "log", "--first-parent", "--format=%h %an: %s", f"{arm}..{head}").strip()
    file_diff = _git_out(clone, "diff", arm, head, *(["--", path] if path else []))
    stat = _git_out(clone, "diff", "--stat", arm, head).strip()
    return {"rebased": rebased, "commits": commits or "(none)",
            "file_diff": file_diff[:DIFF_LIMIT] or "(no change to this file)",
            "stat": stat[-4000:] or "(no files changed)"}


DESCRIPTION_LIMIT = 8_000


def pr_description(pr: dict) -> str:
    """The PR's description as it reads now, for a follow-up to judge a comment that asked
    for a description edit; "" when GitHub can't be read."""
    try:
        proc = subprocess.run(["gh", "api", f"repos/{org_of(pr)}/{pr['repo']}/pulls/{pr['number']}",
                               "--jq", ".body // \"\""],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def build_prompt(job: dict, rng: dict, clone: Path, me: str, description: str = "") -> str:
    pr = job["pr"]
    trigger_text = {
        "reply": f"@{job['actor']} replied in the thread",
        "outdated": "a commit changed the lines the comment was on",
        "moved": "commits landed that touch the file the comment was on",
    }[job["trigger"]]
    thread = "\n".join(f"- @{c['author']}: {c['body'][:1500]}" for c in job["thread"])
    return PROMPT.format(
        nit=NIT_DEFINITION, followup_rule=standing.FOLLOWUP_RULE,
        org=org_of(pr), me=me, trigger_text=trigger_text, repo=pr["repo"], number=pr["number"], title=pr["title"],
        author=pr["author"], path=job["path"],
        line_suffix=f":{job['line']}" if job.get("line") else "",
        description=description[:DESCRIPTION_LIMIT] or "(empty or unavailable)",
        comment_url=job.get("my_comment_url") or "", my_comment=job["my_comment"],
        thread=thread, arm_short=job["arm_commit"][:8], head_short=job["head"][:8],
        rebased_note=" — rebased, tree diff" if rng["rebased"] else "",
        commits=rng["commits"], file_diff=rng["file_diff"], stat=rng["stat"], clone=clone,
    )


CR_TRIGGER_WORDS = {"pushed": "pushed commits", "commented": "commented on the PR",
                    "review": "answered in a review"}


def build_cr_prompt(job: dict, rng: dict, clone: Path, me: str) -> str:
    pr = job["pr"]
    did = [CR_TRIGGER_WORDS[t] for t in job.get("triggers") or [] if t in CR_TRIGGER_WORDS]
    trigger_text = f"@{job['actor']} " + (" and ".join(did) or "responded")
    inline = ""
    if job.get("my_inline"):
        inline = "Its inline comments:\n" + "\n".join(
            f"- {c.get('path')}" + (f":{c['line']}" if c.get("line") else "")
            + f": {(c.get('body') or '')[:800]}" for c in job["my_inline"]) + "\n"
    said = [r for r in job.get("responses") or [] if r.get("trigger") != "pushed"]
    responses = "\n".join(f"- ({r.get('trigger')}, {r.get('url') or ''}) {(r.get('body') or '')[:2000]}"
                          for r in said) or "(none; the author only pushed commits)"
    return CR_PROMPT.format(
        nit=NIT_DEFINITION, followup_rule=standing.FOLLOWUP_RULE,
        org=org_of(pr), me=me, trigger_text=trigger_text, repo=pr["repo"], number=pr["number"],
        title=pr["title"], author=pr["author"], comment_url=job.get("my_comment_url") or "",
        my_comment=job.get("my_comment") or "(no body; see the inline comments)",
        inline=inline, responses=responses, arm_short=(job.get("arm_commit") or "")[:8],
        head_short=(job.get("head") or "")[:8],
        rebased_note=" — rebased, tree diff" if rng["rebased"] else "",
        commits=rng["commits"], stat=rng["stat"],
        diff=rng["file_diff"].replace("(no change to this file)", "(no changes)"), clone=clone)


def parse_result(text: str) -> dict:
    """The model's JSON verdict; raises ValueError when it isn't one."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in the result")
    data = json.loads(text[start:end + 1])
    if data.get("verdict") not in VERDICTS:
        raise ValueError(f"bad verdict: {data.get('verdict')!r}")
    data["evidence"] = [e for e in data.get("evidence") or [] if isinstance(e, dict)]
    data["mechanical"] = data.get("mechanical") is True
    data["broken"] = data.get("broken") is True
    data["optional"] = data["optional"] if isinstance(data.get("optional"), bool) else None
    if data["broken"]:
        data["mechanical"] = False
    if data.get("response") not in RESPONSES:
        data["response"] = {"addressed": "done" if data["mechanical"] else "different",
                            "partly": "partial"}.get(data["verdict"], "none")
    data["reply"] = str(data.get("reply") or "").strip()
    if data["verdict"] == "addressed" and data["mechanical"]:
        # Done exactly as asked: the approval answers it, so no reply is drafted.
        data["reply"] = ""
    elif not data["reply"] and data["verdict"] != "addressed":
        raise ValueError("empty reply on a comment that isn't addressed")
    return data


# --- re-approval: the body, the rails, and the settle check --------------------------


def reapproval_body(repo: str, shas: list[str], org: str | None = None) -> str:
    org = org or org_of()
    links = [f"[{s[:7]}](https://github.com/{org}/{repo}/commit/{s})" for s in shas]
    if len(links) == 1:
        lead = f"the author's commit {links[0]} addresses"
    else:
        lead = f"the author's commits {', '.join(links[:-1])} and {links[-1]} address"
    return f"Reapproving, {lead} my comment.\n\n{FOOTER}"


DONE_JOBS = ("ready", "reapproved", "posted")


def _addressed(job: dict) -> bool:
    return (job.get("status") in DONE_JOBS and job.get("verdict") == "addressed"
            and job.get("mechanical") is True)


def _names(logins: list[str]) -> str:
    logins = sorted(set(logins))
    return logins[0] if len(logins) == 1 else f"{', '.join(logins[:-1])} and {logins[-1]}"


def reapproval_blockers(snap: dict, job: dict, jobs: list[dict], me: str) -> list[str]:
    """Why the PR can't be re-approved for you yet; empty when it can. Pure: `snap` is
    a fresh watcher snapshot (watcher/gh.py normalize_pr), `jobs` every follow-up job.

    All of these must hold:
    - the PR is open and its head is the one the follow-up checked;
    - your latest decision is an approval given on an older commit;
    - every unresolved thread with a comment of yours has a follow-up, armed on your
      latest comment there, that found the author did exactly what you asked;
    - no other reviewer has a change request standing that hasn't been re-requested
      since, and no unresolved thread holds another reviewer's blocking comment with
      someone other than the author having the last word.
    """
    from triage import comment_kind, priority

    author = snap["author"]
    if snap.get("state") != "OPEN" or snap.get("head") != job["head"]:
        return ["the PR moved or closed after the follow-up ran"]
    decisions = [r for r in snap["reviews"] if r["author"] == me
                 and r["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")]
    if not decisions or decisions[-1]["state"] != "APPROVED":
        return ["your latest decision on the PR isn't an approval"]
    if decisions[-1].get("commit") == job["head"]:
        return ["you already approved the current head"]

    why = []
    pr_jobs = [j for j in jobs if (j.get("pr") or {}).get("id") == snap["id"]
               and j.get("trigger") != "mention"]
    unaddressed = 0
    for t in snap["threads"]:
        humans = [c for c in t["comments"] if not c["is_bot"]]
        mine = [c for c in humans if c["author"] == me]
        if t["resolved"] or not mine:
            continue
        latest = mine[-1]["id"]
        if not any(j["thread_id"] == t["id"] and j.get("arm_id") == latest
                   and (j["id"] == job["id"] or _addressed(j)) for j in pr_jobs):
            unaddressed += 1
    if unaddressed:
        why.append(f"{unaddressed} of your comments {'isn' if unaddressed == 1 else 'aren'}'t "
                   f"addressed yet")

    latest_decision: dict[str, dict] = {}
    for r in snap["reviews"]:
        if (not r["is_bot"] and r["author"] not in (me, author)
                and r["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")):
            latest_decision[r["author"]] = r
    standing = [who for who, r in latest_decision.items() if r["state"] == "CHANGES_REQUESTED"
                and not any(q["reviewer"] == who and (q.get("at") or "") > (r.get("submitted_at") or "")
                            for q in snap.get("review_requests") or [])]
    if standing:
        why.append(f"{_names(standing)}'s change request{'s are' if len(set(standing)) > 1 else ' is'} "
                   f"still unanswered")

    blocked_by = []
    for t in snap["threads"]:
        humans = [c for c in t["comments"] if not c["is_bot"]]
        if t["resolved"] or not humans or any(c["author"] == me for c in humans):
            continue
        if humans[-1]["author"] == author:
            continue
        blockers = [c["author"] for c in humans if c["author"] != author
                    and priority.is_blocking(comment_kind.kind(c["body"]), c.get("review_state"))]
        blocked_by += blockers[:1]
    if blocked_by:
        n = len(blocked_by)
        why.append(f"{_names(blocked_by)}'s blocking comment{'s are' if n > 1 else ' is'} still unanswered")
    return why


def reapprove(job: dict, body: str) -> str | None:
    """Post the APPROVE review with `body` on the job's head. Returns its URL, or None
    on failure."""
    pr = job["pr"]
    payload = JOBS_DIR / f"{job['id']}.reapprove.json"
    payload.write_text(json.dumps({"commit_id": job["head"], "event": "APPROVE", "body": body}))
    proc = subprocess.run(["gh", "api", "-X", "POST",
                           f"repos/{org_of(pr)}/{pr['repo']}/pulls/{pr['number']}/reviews",
                           "--input", str(payload), "--jq", ".html_url"],
                          capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else None


def build_mention_prompt(job: dict, clone: Path, me: str) -> str:
    pr = job["pr"]
    where = {"issue": "a top-level comment on the PR", "review": "a review's body",
             "inline": f"an inline comment on {job.get('path')}"
                       + (f":{job['line']}" if job.get("line") else "")}[job["where"]]
    thread = ""
    if job.get("thread"):
        thread = "The thread, in order:\n" + "\n".join(
            f"- @{c['author']}: {c['body'][:1500]}" for c in job["thread"])
    clone_text = "(no local clone of this repo; answer from the comment and the thread)"
    if (clone / ".git").exists():
        _fetch(clone, f"pull/{pr['number']}/head")
        clone_text = (f"The clone is at {clone}; the PR head is {str(job.get('head') or '')[:12]}. "
                      f"You may read with `git -C {clone} show|log|diff` at that commit.")
    return MENTION_PROMPT.format(
        org=org_of(pr), actor=job["actor"], me=me, repo=pr["repo"], number=pr["number"], title=pr["title"],
        author=pr["author"], where=where, url=job.get("url") or "", body=job.get("body") or "",
        thread=thread, clone_text=clone_text)


def build_answer_prompt(job: dict, clone: Path, me: str) -> str:
    pr = job["pr"]
    from triage import comment_kind
    where = {"issue": "a top-level comment on the PR", "review": "the body of their change request",
             "inline": f"an inline comment on {job.get('path')}"}[job["where"]]
    thread = ""
    if job.get("thread"):
        thread = "The thread, in order:\n" + "\n".join(
            f"- @{c['author']}: {c['body'][:1500]}" for c in job["thread"])
    clone_text = "(no local clone of this repo; answer from the comment and the thread)"
    if (clone / ".git").exists():
        _fetch(clone, f"pull/{pr['number']}/head")
        clone_text = (f"The clone is at {clone}; the PR head is {str(job.get('head') or '')[:12]}. "
                      f"You may read with `git -C {clone} show|log|diff` at that commit.")
    return ANSWER_PROMPT.format(
        org=org_of(pr), actor=job["actor"], me=me, kind=comment_kind.WORDS.get(job.get("kind"), "comment").lower(),
        repo=pr["repo"], number=pr["number"], title=pr["title"], where=where,
        url=job.get("url") or "", body=job.get("body") or "", thread=thread, clone_text=clone_text)


def parse_answer_result(text: str) -> dict:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in the result")
    data = json.loads(text[start:end + 1])
    if not str(data.get("reply") or "").strip():
        raise ValueError("empty reply")
    stance = data.get("stance") if data.get("stance") in STANCES else "needs_you"
    effort = data.get("effort")
    return {"verdict": stance, "mechanical": False, "evidence": [],
            "summary": str(data.get("summary") or "").strip(),
            "note": str(data.get("note") or "").strip(), "reply": data["reply"],
            "category": data.get("category") if data.get("category") in ANSWER_CATEGORIES else "",
            "effort": effort if isinstance(effort, int) and 1 <= effort <= 5 else None}


def answer_report(job: dict, result: dict) -> str:
    pr = job["pr"]
    quoted = "\n".join(f"> {ln}" for ln in (job.get("body") or "").splitlines())
    where = f" on `{job['path']}`" if job.get("path") else ""
    return "\n".join([
        f"# Reply to @{job['actor']}: {render.subtitle(pr)}", "", f"🔗 {pr['url']}",
        f"Their comment{where}: {job.get('url') or ''}", "",
        f"**@{job['actor']}:** {result.get('summary') or ''}", "", quoted, "",
        f"**Claude {STANCE_WORDS.get(result['verdict'], result['verdict'])}.** "
        f"{result.get('note') or ''}", "",
        *([f"**Rated:** {result['category'].replace('_', ' ')} · effort {result['effort']} "
           "(1 mechanical … 5 needs your call)", ""]
          if result.get("category") and result.get("effort") else []),
        "## Suggested reply", "", with_footer(result["reply"]), "",
        f"Work through the comments with Claude: {respond_link(pr['url'])}", ""])


def respond_link(pr_url: str) -> str:
    import session
    return session.respond_url(pr_url)


def parse_mention_result(text: str) -> dict:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in the result")
    data = json.loads(text[start:end + 1])
    if not str(data.get("reply") or "").strip():
        raise ValueError("empty reply")
    return {"verdict": "mention", "mechanical": False, "evidence": [],
            "summary": str(data.get("summary") or "").strip(), "reply": data["reply"]}


def mention_report(job: dict, result: dict) -> str:
    pr = job["pr"]
    quoted = "\n".join(f"> {ln}" for ln in (job.get("body") or "").splitlines())
    return "\n".join([
        f"# Mention: {render.subtitle(pr)}", "", f"🔗 {pr['url']}",
        f"Their comment: {job.get('url') or ''}", "",
        f"**@{job['actor']} asked:** {result.get('summary') or ''}", "", quoted, "",
        "## Drafted reply", "", with_footer(result["reply"]), ""])


def with_footer(reply: str) -> str:
    reply = reply.strip()
    return reply if reply.endswith(FOOTER) else f"{reply}\n\n{FOOTER}"


def fixes_of(evidence: list[dict], clone: Path | None = None, limit: int = 3) -> list[dict]:
    """The commits and lines a verdict cites as the fix ({sha, file, line}), at most
    `limit`, one per commit and file, with each sha made full from the clone when it can
    be (a short one still links)."""
    out, seen = [], set()
    for e in evidence or []:
        sha = str(e.get("sha") or "").strip()
        if not re.fullmatch(r"[0-9a-f]{7,40}", sha) or (sha, e.get("file")) in seen:
            continue
        seen.add((sha, e.get("file")))
        if clone is not None and (clone / ".git").exists() and len(sha) < 40:
            sha = _git(clone, "rev-parse", "--verify", f"{sha}^{{commit}}").stdout.strip() or sha
        line = e.get("line") if isinstance(e.get("line"), int) and e["line"] > 0 else None
        out.append({"sha": sha, "file": e.get("file") or "", "line": line})
        if len(out) == limit:
            break
    return out


def fix_url(pr: dict, fix: dict) -> str:
    """The fixing commit's diff, scrolled to the file and line (GitHub anchors a file in
    a commit's diff by the sha-256 of its path, and a new-side line with R<line>)."""
    url = f"https://github.com/{org_of(pr)}/{pr['repo']}/commit/{fix['sha']}"
    if fix.get("file"):
        url += "#diff-" + hashlib.sha256(fix["file"].encode()).hexdigest()
        if fix.get("line"):
            url += f"R{fix['line']}"
    return url


def reply_url(job: dict) -> str:
    """The author's exact reply that set the follow-up off, or "" when they only pushed."""
    if job.get("trigger") in ("reply", "mention"):
        return job.get("url") or ""
    if job.get("trigger") == "change_request":
        said = [r for r in job.get("responses") or [] if r.get("trigger") != "pushed" and r.get("url")]
        return said[-1]["url"] if said else ""
    return ""


def job_fixes(job: dict) -> list[dict]:
    """The job's cited fixes: saved on it when it ran, else read back from its report's
    saved verdict (jobs from before fixes were saved)."""
    if "fixes" in job:
        return job["fixes"]
    try:
        saved = json.loads(Path(job.get("report") or "").with_suffix(".json").read_text())
    except (OSError, ValueError):
        return []
    return fixes_of(saved.get("evidence") or [])


def job_links(job: dict) -> list[tuple[str, str, str]]:
    """(kind, label, url) for a follow-up: the author's reply, each cited fix at its line,
    then your own comment. kind is "reply", "fix" or "yours"."""
    from triage import comment_kind as ck
    pr, out = job["pr"], []
    reply = reply_url(job)
    if reply:
        body = next((c.get("body") for c in reversed(job.get("thread") or [])
                     if c.get("author") == job.get("actor")), "")
        if job.get("trigger") == "change_request":
            body = next((r.get("body") for r in reversed(job.get("responses") or [])
                         if r.get("url") == reply), body)
        out.append(("reply", f"reply: “{ck.summary(body or '', 60)}”" if body else "reply", reply))
    for f in job_fixes(job):
        where = Path(f["file"]).name + (f":{f['line']}" if f.get("line") else "") if f["file"] else ""
        out.append(("fix", f"Fix: {f['sha'][:7]}" + (f" · {where}" if where else ""), fix_url(pr, f)))
    mine = job.get("my_comment_url") or (
        job.get("url") if job.get("trigger") in ("outdated", "moved") else "")
    if mine and job.get("my_comment"):
        out.append(("yours", f"Your {'change request' if job.get('trigger') == 'change_request' else 'comment'}: "
                             f"“{ck.summary(job.get('my_comment') or '', 60)}”", mine))
    return out


def report_markdown(job: dict, result: dict) -> str:
    pr = job["pr"]
    cr = job.get("trigger") == "change_request"
    trigger = (" and ".join(CR_TRIGGER_WORDS.get(t, t) for t in job.get("triggers") or [])
               if cr else job["trigger"])
    lines = [
        f"# Follow-up: {render.subtitle(pr)}",
        "",
        f"🔗 {pr['url']}",
        f"Your {'change request' if cr else 'comment'}: {job.get('my_comment_url') or ''}",
        f"Trigger: {trigger} by @{job['actor']} · range {job['arm_commit'][:8]}..{job['head'][:8]}",
        "",
        f"**Verdict:** {result['verdict'].replace('_', ' ')}",
        "",
    ]
    links = job_links({**job, "fixes": job.get("fixes", fixes_of(result["evidence"]))})
    if links:
        lines += ["## Links", ""]
        for kind, label, url in links:
            lead = f"@{job['actor']}'s {label}" if kind == "reply" else label
            lines.append(f"- {lead}: {url}")
        lines.append("")
    lines += [
        "## Evidence",
    ]
    for e in result["evidence"]:
        lines.append(f"- `{e.get('file')}:{e.get('line')}` @ {str(e.get('sha') or '')[:8]} — {e.get('note')}")
    if result["reply"]:
        lines += ["", "## Drafted reply", "", with_footer(result["reply"]), ""]
    else:
        lines += ["", "## No reply", "",
                  "Done as asked, so there's nothing to say in the thread: approving answers it.", ""]
    return "\n".join(lines)


def run(jid: str, cfg: dict | None = None) -> int:
    cfg = cfg or settings.load()
    job = load_job(jid)
    if job.get("trigger") == "settle":
        return run_settle(job, cfg)
    pr = job["pr"]
    clone = settings.path_of(cfg["repos_root"]) / pr["repo"]
    reports = settings.path_of(cfg["watcher"]["reports_dir"])
    reports.mkdir(parents=True, exist_ok=True)
    mention = job.get("trigger") == "mention"
    answer = job.get("trigger") == "answer"
    cr = job.get("trigger") == "change_request"
    if cr:
        stem = reports / f"{pr['repo']}-{pr['number']}-cr-{jid}"
    elif answer:
        stem = reports / f"{pr['repo']}-{pr['number']}-answer-{jid}"
    elif mention:
        stem = reports / f"{pr['repo']}-{pr['number']}-mention-{job['comment_id']}"
    else:
        stem = reports / f"{pr['repo']}-{pr['number']}-{job['root_id']}-{job['arm_id']}"
    try:
        if answer:
            prompt = build_answer_prompt(job, clone, cfg["me"])
        elif mention:
            prompt = build_mention_prompt(job, clone, cfg["me"])
        elif not (clone / ".git").exists():
            raise RuntimeError(f"no local clone at {clone}")
        elif cr:
            rng = collect_range(clone, pr["number"], job["arm_commit"], job["head"], None)
            prompt = build_cr_prompt(job, rng, clone, cfg["me"])
        else:
            rng = collect_range(clone, pr["number"], job["arm_commit"], job["head"], job["path"])
            prompt = build_prompt(job, rng, clone, cfg["me"], pr_description(pr))
        job["prompt_sha256"] = hashlib.sha256(prompt.encode()).hexdigest()
        argv = ["claude", "-p", "--model", cfg["models"]["followup"], "--output-format", "json",
                "--permission-mode", "dontAsk",
                "--allowedTools", "Read", "Grep", "Glob",
                f"Bash(git -C {clone} show:*)", f"Bash(git -C {clone} log:*)",
                f"Bash(git -C {clone} diff:*)",
                "--disallowedTools", "Write", "Edit", "Bash(gh:*)", "Bash(curl:*)",
                "Bash(git push:*)", "WebFetch", "WebSearch", "Agent"]
        proc = subprocess.run(argv, input=prompt, capture_output=True, text=True,
                              cwd=settings.workspace(cfg), env=_env(),
                              timeout=cfg["watcher"]["followup_timeout"])
        envelope = json.loads(proc.stdout or "{}")
        if envelope.get("is_error") or not envelope.get("result"):
            raise RuntimeError(f"claude failed: {str(envelope.get('result') or proc.stderr)[:200]}")
        result = (parse_answer_result if answer else parse_mention_result if mention
                  else parse_result)(envelope["result"])
    except (RuntimeError, ValueError, subprocess.SubprocessError, OSError) as exc:
        job.update(status="failed", error=str(exc)[:300])
        save_job(job)
        notify.banner("⚠️ Follow-up failed", render.subtitle(pr), str(exc)[:200], href=job["url"])
        return 1

    if not (mention or answer):
        job["fixes"] = fixes_of(result["evidence"], clone)
    stem.with_suffix(".md").write_text(
        (answer_report if answer else mention_report if mention else report_markdown)(job, result))
    reply_path = stem.with_name(stem.name + ".reply.md")
    if result["reply"]:
        reply_path.write_text(with_footer(result["reply"]) + "\n")
    else:
        reply_path.unlink(missing_ok=True)
    stem.with_suffix(".json").write_text(json.dumps({**result, "job": jid}, indent=2) + "\n")
    job.update(status="ready", verdict=result["verdict"], mechanical=result["mechanical"],
               report=str(stem.with_suffix(".md")),
               reply_file=str(reply_path) if result["reply"] else None,
               cost_usd=envelope.get("total_cost_usd"), finished_at=int(time.time()))
    if answer:
        job.update(note=result.get("note") or "", category=result.get("category") or "",
                   effort=result.get("effort"))
    if not (mention or answer):
        job["response"] = result.get("response") or "none"
        if settle_mode(cfg) != "off":
            from triage import priority
            job["broken"] = bool(result.get("broken"))
            job["optional"] = is_optional(
                job.get("my_comment") or "", result.get("optional"),
                job.get("trigger") == "change_request" or priority.job_blocking(job))
            job["followup"] = standing.verify(
                result, [c.get("body") or "" for c in (job.get("thread") or [])[1:]]
                + [x.get("body") or "" for x in job.get("responses") or []], pr.get("title") or "")
            # A follow-up's own state needs you only while you owe an approval, which the
            # check of the whole PR knows (watcher/settle.py needs_you).
            job["needs_you"] = ask_needs_you(job["response"], job["optional"], job["broken"])
    save_job(job)
    return 0


def resolve_shas(clone: Path, base: str, head: str, shas: list[str]) -> list[str]:
    """Full shas of the cited commits that sit after `base` and at or before `head`."""
    out = []
    for sha in shas:
        full = _git(clone, "rev-parse", "--verify", f"{sha}^{{commit}}").stdout.strip()
        if (full and full not in out and full != base
                and _git(clone, "merge-base", "--is-ancestor", base, full).returncode == 0
                and _git(clone, "merge-base", "--is-ancestor", full, head).returncode == 0):
            out.append(full)
    return out


def settle_report(job: dict, r: dict, mode: str) -> str:
    """The settle check as a page: where the PR stands, each ask with its verdict, what
    changed beyond them, and what the watcher did or would do."""
    pr = job["pr"]
    result = r.get("result") or {}
    lines = [f"# Your comments: {render.subtitle(pr)}", "", f"🔗 {pr['url']}",
             f"Range {r.get('base', '')[:8]}..{job['head'][:8]}", ""]
    st = job.get("standing")
    if st:
        verb = "reapprove" if r.get("decision") != "none" else "approve"
        lines += [f"## {standing.action(st, verb)}", "", st["line"], ""]
        lines += [f"- {standing.item_text(i)}" + (f" ([comment]({i['url']}))" if i["url"] else "")
                  for i in st["items"]]
        lines += [f"- 🆕 {n['what']}" + (f" ({n['why']})" if n["why"] else "") for n in st["new"]]
        lines += [""]
    if result.get("summary"):
        lines += [f"**Claude:** {result['summary']}", ""]
    if job.get("status") == "reapproved":
        lines += [f"**Re-approved:** {job.get('posted_url') or ''}", ""]
    elif job.get("would") == "re-approve":
        lines += ["**Would have re-approved** (auto_settle is shadow, so nothing was posted). "
                  "It would post:", "", job.get("would_post") or "", ""]
    elif r.get("decision") == "hold":
        lines += ["**Not re-approving:** " + "; ".join(r.get("why") or []), ""]
    if r.get("needs"):
        lines += ["## Needs you", ""] + [f"- {n}" for n in r["needs"]] + [""]
    lines += ["## Your comments", ""]
    for a in r.get("asks") or []:
        v = (result.get("asks") or {}).get(a["id"]) or {}
        what = ("asks nothing" if v and not v.get("asks")
                else (v.get("response") or "no verdict").replace("_", " "))
        exact = " exactly as asked" if v.get("exactly") else ""
        lines.append(f"- **{a['id']}** ({a['where']}, {a['url']}): {what}{exact}"
                     + (f", {v['evidence']}" if v.get("evidence") else "")
                     + (f". {v['note']}" if v.get("note") else ""))
    beyond = result.get("beyond") or []
    if beyond:
        lines += ["", "## Other changes since then", ""]
        lines += [f"- {b.get('what') or ''} [{', '.join(b.get('files') or [])}]"
                  + (f" ({b['why']})" if b.get("why") else "")
                  + (f" — serves {b['for']}" if b.get("for") else "") for b in beyond]
    return "\n".join(lines) + "\n"


def run_settle(job: dict, cfg: dict, snapshot: dict | None = None,
               last_push_required: bool | None = None) -> int:
    """Run one settle check (watcher/settle.py check) on a fresh snapshot and act on it
    by `settle_mode`: "on" posts the re-approval (reapproval_body, citing the fixing
    commits); "shadow" records what it would post (`would`, `would_post`) and posts
    nothing. Either way the job keeps `needs` (what needs your judgment, which colors the
    row) and `reapproval` (why it's held)."""
    from triage import mine
    from watcher import gh, settle
    pr, me, mode = job["pr"], cfg["me"], settle_mode(cfg)
    # What the check has seen: a reply after this needs a new one (`needs_recheck`).
    job["read_at"] = int(time.time())
    if snapshot is None:
        try:
            snapshot = gh.details({pr["id"]: "others"}, set(cfg["watcher"]["bots"]),
                                  gh.token()).get(pr["id"])
        except (gh.GhError, gh.gh_prs.DigestError) as exc:
            job.update(status="failed", error=f"couldn't read the PR: {exc}"[:300])
            save_job(job)
            return 1
    if snapshot is None or snapshot.get("state") != "OPEN":
        job.update(status="dismissed", error="the PR isn't open")
        save_job(job)
        return 1
    if snapshot["head"] != job["head"]:
        job.update(status="cleared", cleared_why="the PR moved; a newer check covers it")
        save_job(job)
        return 0
    if last_push_required is None:
        last_push_required = mine.last_push_required(cfg["org"], snapshot["repo"],
                                                     snapshot.get("base_ref") or "main")
    approval = settle.approval_candidate(snapshot, me, last_push_required)
    base = (approval or {}).get("commit") or job.get("arm_commit") or snapshot["head"]
    r = settle.check(snapshot, cfg, base, approval)
    if r.get("error"):
        job.update(status="failed", error=r["error"])
        save_job(job)
        return 1
    settle_outcome(job, r, cfg)
    return 0


MERGED_PR_QUERY = """
query($owner: String!, $repo: String!, $n: Int!) { repository(owner: $owner, name: $repo) {
  pullRequest(number: $n) { number title url state baseRefName author { login }
    mergeCommit { oid }
    reviews(last: 100) { nodes { state author { login } } } } } }
"""


def merged_pr_info(pr: dict, numbers: list[int], cfg: dict, graphql=None) -> list[dict]:
    """{number, title, url, merge_commit, approvers, changes_requested, approved} for each
    PR the push squash-merged into this PR's branch (watcher/settle.py merged_prs) that
    GitHub shows as merged, so the check can tell reviewed code from the author's own.
    `approvers` and `changes_requested` go by each reviewer's latest decision, the PR's
    author left out; `approved` is at least the required approvals
    (`[watcher] required_approvals`) and no change request standing. A lookup that fails
    leaves that PR out."""
    if not numbers:
        return []
    from watcher import gh
    owner = (pr.get("url") or "").split("/")[3] if pr.get("url") else cfg["org"]
    out = []
    for n in numbers[:5]:
        try:
            if graphql is None:
                data, _ = gh.graphql(MERGED_PR_QUERY, {"owner": owner, "repo": pr["repo"], "n": n},
                                     gh.token())
            else:
                data = graphql(n)
        except Exception:  # noqa: BLE001 — the check stands without it
            continue
        node = ((data or {}).get("repository") or {}).get("pullRequest") or {}
        if node.get("state") != "MERGED" or node.get("number") == pr.get("number"):
            continue
        author = (node.get("author") or {}).get("login")
        latest: dict[str, str] = {}
        for r in (node.get("reviews") or {}).get("nodes") or []:
            login = (r.get("author") or {}).get("login")
            if login and login != author and r.get("state") in (
                    "APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                latest[login] = r["state"]
        approvers = [a for a, st in latest.items() if st == "APPROVED"]
        blocked = [a for a, st in latest.items() if st == "CHANGES_REQUESTED"]
        required = int(((cfg.get("watcher") or {}).get("required_approvals")) or 2)
        out.append({"number": node["number"], "title": node.get("title") or "",
                    "url": node.get("url") or "",
                    "merge_commit": (node.get("mergeCommit") or {}).get("oid") or "",
                    "approvers": approvers, "changes_requested": blocked,
                    "approved": len(approvers) >= required and not blocked})
    return out


def merge_reapproval_body(merged: list[dict], base_merges: int = 0) -> str:
    """The re-approval for a PR whose only changes since your approval are merges: PRs
    their own reviewers approved (named by number, which GitHub links) and, when there
    were any, merges from the base branch."""
    links = [f"#{m['number']}" for m in merged if m.get("approved")]
    parts = []
    if links:
        parts.append("the merge of " + (links[0] if len(links) == 1
                                        else ", ".join(links[:-1]) + " and " + links[-1])
                     + ", reviewed and approved there")
    if base_merges or not parts:
        parts.append("merges from the base branch")
    what = " and ".join(parts) if len(parts) < 2 else f"{parts[0]}, and {parts[1]}"
    return f"Reapproving: the only changes since my approval are {what}.\n\n{FOOTER}"


def settle_outcome(job: dict, r: dict, cfg: dict) -> None:
    """Record a settle check's outcome `r` (watcher/settle.py check) on the job, act on
    it by mode, and write its page (`report`) and saved verdicts (<report>.json)."""
    from watcher import settle
    pr, mode = job["pr"], settle_mode(cfg)
    reports = settings.path_of(cfg["watcher"]["reports_dir"])
    reports.mkdir(parents=True, exist_ok=True)
    stem = reports / f"{pr['repo']}-{pr['number']}-settle-{job['id']}"
    base = r.get("base") or job.get("base") or ""
    for k in ("would", "would_post", "would_shas"):
        job.pop(k, None)
    job.update(status="ready", decision=r["decision"], needs=r["needs"],
               needs_you=bool(r["needs"]), base=base, rebased=r["rebased"],
               summary=((r.get("result") or {}).get("summary") or ""),
               reapproval="; ".join(r["why"]) if r["decision"] == "hold" else "",
               verdict="addressed" if r["decision"] == "approve" else "checked",
               mechanical=r["decision"] == "approve", report=str(stem.with_suffix(".md")),
               reply_file=None, finished_at=int(time.time()), mode=mode)
    job.update(merged_prs=r.get("merged") or [], merges_only=bool(r.get("merges_only")),
               own_commits=len(r.get("own_commits") or []))
    stem.with_suffix(".json").write_text(json.dumps({**r, "job": job["id"]}, indent=2) + "\n")
    if r["decision"] == "approve":
        clone = settings.path_of(cfg["repos_root"]) / pr["repo"]
        shas = resolve_shas(clone, base, job["head"], settle.evidence_shas(r["asks"], r["result"]))
        body = reapproval_body(pr["repo"], shas) if shas else ""
        if not shas and r.get("merges_only"):
            body = merge_reapproval_body(job["merged_prs"], r.get("base_merges") or 0)
        if not body:
            # Only nits were left undone and nothing was fixed: there's no commit for the
            # re-approval to cite, so the re-request is yours to answer.
            job.update(decision="hold", reapproval="no fixing commit to cite", verdict="checked",
                       mechanical=False, needs_you=True,
                       needs=(job.get("needs") or []) + [
                           "nothing to cite in a re-approval (no comment of yours was fixed), "
                           "so re-approve by hand"])
        elif mode == "on" and cfg["watcher"].get("auto_reapprove", False):
            url = reapprove(job, body)
            if url:
                job.update(status="reapproved", posted_url=url, reapproved_at=int(time.time()))
                import names
                who = names.book(fetch=True).get(job["actor"], job["actor"])
                title = (f"✅ Re-approved: {who} only merged" if not shas
                         else f"✅ Re-approved: {who} did what you asked")
                detail = (f"Fixed in {', '.join(x[:7] for x in shas)}" if shas
                          else "No code of their own since your approval")
                notify.banner(title, render.subtitle(pr), detail, href=url)
            else:
                job.update(decision="hold", reapproval="posting the approval failed; decide yourself")
        else:
            job.update(would="re-approve", would_post=body, would_shas=shas)
    job["standing"] = standing.build(
        r.get("asks") or [], r.get("result"), settle.ask_clear, decision=job["decision"],
        why=r["why"] or ([job["reapproval"]] if job.get("reapproval") else []),
        rebased=bool(r.get("rebased")), merges_only=bool(r.get("merges_only")),
        author=pr.get("author") or job.get("actor") or "")
    job["replied"] = any(c.get("author") == job.get("actor")
                         for a in r.get("asks") or [] for c in a.get("later") or [])
    stem.with_suffix(".md").write_text(settle_report(job, r, mode))
    save_job(job)
    shadow_log_settle(job, mode, cfg)


def shadow_log_settle(job: dict, mode: str, cfg: dict) -> None:
    """In shadow mode, log the settle check's would-be re-approval, or its hold, in the
    shadow ledger (watcher/shadow.py) for comparison with what you then do."""
    from watcher import shadow
    if mode != "shadow" or not shadow.enabled(cfg):
        return
    pr, head = job["pr"], job["head"]
    if job.get("would") == "re-approve":
        shadow.predict("reapprove", f"reapprove:{pr['id']}:{head}", pr, {
            "head": head, "link": job.get("report") or pr.get("url"),
            "would": f"re-approve at {head[:7]}: {job.get('summary') or ''}".strip(),
            "would_post": job.get("would_post") or ""})
    elif job.get("decision") == "hold":
        shadow.predict("hold_reapprove", f"hold_reapprove:{pr['id']}:{head}", pr, {
            "head": head, "link": job.get("report") or pr.get("url"),
            "reason": job.get("reapproval") or "",
            "would": f"leave it to you: {job.get('reapproval') or 'held'}"})


def held_settles(snap: dict, jobs: list[dict]) -> list[dict]:
    """The PR's finished settle checks on the head it still has that hold only for a
    reason that can change by itself (another reviewer's change request or blocking
    comment): re-checking those needs no new Claude run. Pure."""
    rails = ("change request", "blocking comment")
    return [j for j in jobs if j.get("trigger") == "settle" and j.get("status") == "ready"
            and (j.get("pr") or {}).get("id") == snap["id"] and j.get("head") == snap.get("head")
            and j.get("decision") == "hold" and j.get("reapproval")
            and all(any(w in part for w in rails) for part in j["reapproval"].split("; "))]


def recheck_settles(snapshots: list[dict], jobs: list[dict], cfg: dict,
                    dry_run: bool = False) -> list[tuple[str, str]]:
    """Re-route held settle checks against this tick's fresh snapshots, from their saved
    verdicts, so a check held only by someone else's change request goes through once
    it's answered. Returns (job id, outcome)."""
    from watcher import settle
    if settle_mode(cfg) == "off":
        return []
    out = []
    for snap in snapshots:
        for job in held_settles(snap, jobs):
            try:
                saved = json.loads(Path(job["report"]).with_suffix(".json").read_text())
            except (OSError, ValueError, KeyError):
                continue
            asks = settle.my_asks(snap, cfg["me"], saved.get("base") or "")
            if [a["id"] for a in asks] != [a["id"] for a in saved.get("asks") or []]:
                continue
            decision, why = settle.route_approval(snap, cfg["me"], asks, saved.get("result"),
                                                  bool(job.get("rebased")), False)
            if decision == "hold" and "; ".join(why) == job["reapproval"]:
                continue
            outcome = "approve" if decision == "approve" else "; ".join(why)
            if not dry_run:
                settle_outcome(job, {**saved, "asks": asks, "decision": decision, "why": why},
                               cfg)
            out.append((job["id"], outcome))
    return out


# --- Acknowledgements on your own PRs -----------------------------------------------------

ACKS_PATH = JOBS_DIR.parent / "acks.json"


def load_acks(path: Path | None = None) -> dict[str, dict]:
    try:
        data = json.loads((path or ACKS_PATH).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def mark_ack(key: str, ack: dict | None = None, path: Path | None = None, **fields) -> None:
    """Record or update one acknowledgement (keyed by its reply's url): `ack` is
    triage/priority.py split_acks's item, `fields` such as resolved_at or dismissed_at."""
    path = path or ACKS_PATH
    data = load_acks(path)
    data[key] = {**(data.get(key) or {}), **(ack or {}), **fields}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    os.replace(tmp, path)


def prune_acks(open_urls: set[str], path: Path | None = None) -> None:
    """Forget the records of PRs no longer open."""
    path = path or ACKS_PATH
    data = load_acks(path)
    kept = {k: a for k, a in data.items() if (a.get("pr_url") or "").rstrip("/") in open_urls}
    if kept != data:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(kept, indent=1, sort_keys=True) + "\n")
        os.replace(tmp, path)


def dismiss_ack(key: str, when: int | None = None, path: Path | None = None) -> None:
    """Take an acknowledgement off the menu's Done for you section."""
    mark_ack(key, path=path, dismissed_at=int(when if when is not None else time.time()))


def resolve_thread(thread_id: str) -> bool:
    """Resolve a review thread through GraphQL. Only the "on" mode calls this."""
    proc = subprocess.run(["gh", "api", "graphql", "-f",
                           "query=mutation($id:ID!){resolveReviewThread(input:{threadId:$id})"
                           "{thread{isResolved}}}", "-F", f"id={thread_id}"],
                          capture_output=True, text=True, env=_env())
    return proc.returncode == 0


# --- Your actions from the menu --------------------------------------------------------


def reply_endpoint(repo: str, number: int, root_id: int | None, org: str | None = None) -> str:
    """The REST endpoint a reply posts to: a reply in the inline thread whose first
    comment is `root_id`, or a top-level PR comment when there's no thread."""
    org = org or org_of()
    if root_id:
        return f"repos/{org}/{repo}/pulls/{number}/comments/{root_id}/replies"
    return f"repos/{org}/{repo}/issues/{number}/comments"


@contextmanager
def post_lock(key: str):
    """Held around every post a page click starts (a reply, an approval, a review): a
    double click runs two handlers, and the second must wait and then see the first's
    result instead of posting again."""
    import fcntl
    folder = settings.STATE_DIR / "locks"
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / f"{re.sub(r'[^A-Za-z0-9_.#-]', '_', key)}.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def postable_text(job: dict) -> str:
    """The exact text `post` sends for a job: its reply file, with the footer added
    when the file lacks it."""
    text = Path(job["reply_file"]).read_text()
    return text if text.rstrip().endswith(FOOTER) else with_footer(text) + "\n"


def text_sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def unsendable(job: dict) -> str:
    """Why the draft page offers no Send for this job; '' when it does. A reply on your
    own PR that agrees to a change would promise work nobody has done, so it goes out
    from a Claude session together with the change instead."""
    if job.get("status") == "posted":
        return "already posted"
    if job.get("status") != "ready":
        return f"the draft is {job.get('status')}"
    if not job.get("reply_file") or not Path(job["reply_file"]).is_file():
        return "there's no reply to send"
    if job.get("trigger") == "answer" and job.get("verdict") == "agree":
        return "the change isn't made yet: make it in Claude, and reply with it"
    return ""


def job_for_report(report: Path) -> dict | None:
    """The job whose report is `report`, if any."""
    target = str(report.resolve())
    return next((j for j in all_jobs()
                 if j.get("report") and str(Path(j["report"]).resolve()) == target), None)


def post(jid: str, expect_sha: str = "") -> int:
    """Post the reply file's exact text as a threaded reply. The draft page's Send
    calls this with `expect_sha`, the hash of the text the page showed, and nothing
    posts unless the reply still hashes to it. Runs under the job's post lock."""
    with post_lock(f"reply-{jid}"):
        return _post(jid, expect_sha)


def _post(jid: str, expect_sha: str = "") -> int:
    job = load_job(jid)
    why = unsendable(job) if expect_sha else ""
    if job["status"] != "ready" or not job.get("reply_file") or why:
        msg = why or (f"job {jid} is {job['status']}, not ready" if job["status"] != "ready"
                      else f"job {jid} has no reply to post")
        print(msg, file=sys.stderr)
        if expect_sha:
            notify.banner("⚠️ Reply not sent", render.subtitle(job["pr"]), msg,
                          href=job.get("posted_url") or None)
        return 1
    pr = job["pr"]
    text = postable_text(job)
    digest = text_sha(text)
    if expect_sha and digest != expect_sha:
        notify.banner("⚠️ Reply not sent", render.subtitle(pr),
                      "The reply changed after the page opened. Reopen the page to see it.")
        return 1
    state = subprocess.run(["gh", "pr", "view", str(pr["number"]), "--repo", f"{org_of(pr)}/{pr['repo']}",
                            "--json", "state", "-q", ".state"], capture_output=True, text=True).stdout.strip()
    if state != "OPEN":
        job.update(status="dismissed", error=f"PR is {state or 'unreadable'}; nothing posted")
        save_job(job)
        return 1
    reply_file = Path(job["reply_file"])
    if reply_file.read_text() != text:
        reply_file.write_text(text)
    if job.get("posted_sha256") == digest:
        return 0
    endpoint = reply_endpoint(pr["repo"], pr["number"], job.get("root_id"), org_of(pr))
    # Post from a private copy of the hashed text: gh reads `body=@file` itself, and the
    # reply file could change between the hash check and that read.
    sent = JOBS_DIR / f"{jid}.sending.md"
    sent.write_text(text)
    proc = subprocess.run(
        ["gh", "api", "-X", "POST", endpoint, "-F", f"body=@{sent}", "--jq", ".html_url"],
        capture_output=True, text=True,
    )
    sent.unlink(missing_ok=True)
    if proc.returncode != 0:
        job.update(error=f"post failed: {proc.stderr.strip()[:200]}")
        save_job(job)
        notify.banner("⚠️ Reply not posted", render.subtitle(pr), proc.stderr.strip()[:200])
        return 1
    job.update(status="posted", posted_sha256=digest, posted_url=proc.stdout.strip(),
               posted_at=int(time.time()))
    save_job(job)
    notify.banner("✅ Reply posted", render.subtitle(pr), proc.stdout.strip(), href=proc.stdout.strip())
    return 0


def approve(pr_id: str, head: str, cfg: dict, expect_verb: str = "") -> int:
    """Post your approval of someone else's PR from its follow-up page's "Approve" (the
    click is your approval of approval.body's exact text). Re-reads the PR first and
    posts only when watcher/approval.py still finds it ready on `head`, the commit the
    page showed, with the verb the page showed (`expect_verb`: "approve" or "reapprove",
    which changes the text); then clears the PR's follow-ups, since the approval answers
    them. Runs under the PR's post lock, so a double click approves once."""
    with post_lock(f"approve-{pr_id}"):
        return _approve(pr_id, head, cfg, expect_verb)


def _approve(pr_id: str, head: str, cfg: dict, expect_verb: str = "") -> int:
    from watcher import approval, gh
    try:
        snap = gh.details({pr_id: "others"}, set(cfg["watcher"]["bots"]), gh.token()).get(pr_id)
    except (gh.GhError, gh.gh_prs.DigestError) as exc:
        notify.banner("⚠️ Not approved", "Couldn't read the PR", str(exc)[:200])
        return 1
    if snap is None:
        notify.banner("⚠️ Not approved", "Couldn't read the PR", pr_id)
        return 1
    jobs = all_jobs()
    from triage import mine
    snap["last_push_required"] = mine.last_push_required(cfg["org"], snap["repo"],
                                                         snap.get("base_ref") or "main")
    st = approval.status(approval.needs(snap, cfg["me"]), jobs)
    why = ("the author pushed since the menu showed it; check again" if snap["head"] != head
           else "" if st and st["ready"] else (st or {}).get("why") or "there's nothing to approve")
    if not why and expect_verb and st["verb"] != expect_verb:
        why = "the approval's wording changed since the page showed it; reopen it"
    if why:
        notify.banner("⚠️ Not approved", render.subtitle(snap), why)
        return 1
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    payload = JOBS_DIR / f"{pr_id}.approve.json"
    payload.write_text(json.dumps({"commit_id": head, "event": "APPROVE",
                                   "body": approval.body(snap["repo"], head, st["verb"],
                                                         cfg["org"])}))
    proc = subprocess.run(["gh", "api", "-X", "POST",
                           f"repos/{cfg['org']}/{snap['repo']}/pulls/{snap['number']}/reviews",
                           "--input", str(payload), "--jq", ".html_url"],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        notify.banner("⚠️ Approval not posted", render.subtitle(snap), proc.stderr.strip()[:200])
        return 1
    url = proc.stdout.strip()
    for j in jobs:
        if (j.get("pr") or {}).get("id") == pr_id and j.get("status") in CLEARABLE:
            clear(j["id"], "you approved the PR")
    notify.banner("✅ Re-approved" if st["verb"] == "reapprove" else "✅ Approved",
                  render.subtitle(snap), url, href=url)
    return 0


def post_reapproval(jid: str, expect_sha: str, cfg: dict) -> int:
    """Post a settle check's proposed re-approval (`would_post`) from its follow-up
    page's "Re-approve" while auto_settle is in shadow (the click is your approval of
    that exact text). Posts only when the text still hashes to `expect_sha` and a fresh
    read of the PR finds it open, on the head the check covered, with your latest
    decision an approval of an older commit and no other reviewer's change request
    standing (`reapproval_blockers`). Runs under the job's post lock."""
    with post_lock(f"reapprove-{jid}"):
        return _post_reapproval(jid, expect_sha, cfg)


def _post_reapproval(jid: str, expect_sha: str, cfg: dict) -> int:
    from watcher import gh
    job = load_job(jid)
    pr = job["pr"]
    text = job.get("would_post") or ""
    why = ("it was already re-approved" if job.get("status") == "reapproved"
           else "nothing is proposed for this check" if job.get("would") != "re-approve" or not text
           else "the text changed after the page opened; reopen it" if text_sha(text) != expect_sha
           else "")
    snap = None
    if not why:
        try:
            snap = gh.details({pr["id"]: "others"}, set(cfg["watcher"]["bots"]),
                              gh.token()).get(pr["id"])
        except (gh.GhError, gh.gh_prs.DigestError) as exc:
            why = f"couldn't read the PR: {exc}"[:200]
    if not why and snap is None:
        why = "couldn't read the PR"
    if not why and snap.get("head") != job["head"]:
        why = "the author pushed since the check; it runs again on the new head"
    if not why:
        why = "; ".join(b for b in reapproval_blockers(snap, job, all_jobs(), cfg["me"])
                        if not b.endswith("addressed yet"))
    if why:
        notify.banner("⚠️ Not re-approved", render.subtitle(pr), why)
        return 1
    url = reapprove(job, text)
    if not url:
        notify.banner("⚠️ Re-approval not posted", render.subtitle(pr), "GitHub refused it")
        return 1
    job.update(status="reapproved", posted_url=url, reapproved_at=int(time.time()),
               reapproved_by="you")
    save_job(job)
    notify.banner("✅ Re-approved", render.subtitle(pr), url, href=url)
    return 0


def dismiss(jid: str) -> int:
    job = load_job(jid)
    job.update(status="dismissed")
    save_job(job)
    return 0


def dismiss_done(jid: str, when: int | None = None) -> None:
    """Take a re-approval off the menu's Done for you section. The job keeps its
    status, so it still counts as addressed for later re-approval checks."""
    job = load_job(jid)
    job["done_dismissed_at"] = int(when if when is not None else time.time())
    save_job(job)


def cancel_for_pr(pr_id: str, state: str = "CLOSED") -> list[str]:
    """Clear every open job (CLEARABLE) on a PR that merged or closed, so its menu row
    goes away; returns their ids. A running job is left alone: once it finishes, the
    next tick finds it through `orphaned_prs` and clears it then."""
    why = "the PR merged" if state == "MERGED" else "the PR closed"
    out = []
    for job in all_jobs():
        if (job.get("pr") or {}).get("id") == pr_id and job.get("status") in CLEARABLE:
            clear(job["id"], why)
            out.append(job["id"])
    return out


def orphaned_prs(jobs: list[dict], open_ids) -> set[str]:
    """Ids of PRs that have an open job (CLEARABLE) but aren't among `open_ids`, the
    open PRs the watcher's search returned. Pure. The tick asks GitHub for their state
    and clears the jobs of any that merged or closed."""
    return {j["pr"]["id"] for j in jobs
            if j.get("status") in CLEARABLE and (j.get("pr") or {}).get("id")
            and j["pr"]["id"] not in open_ids}


def label(job: dict) -> str:
    return re.sub(r"\s+", " ", job.get("verdict", job["status"]).replace("_", " "))
