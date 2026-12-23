"""PR activity watcher. launchd runs `tick` every poll_interval seconds.

    python -m watcher tick [--dry-run] [--since 24h]   one poll (dry-run: print, send nothing)
    python -m watcher status                           last poll, backoff, follow-ups
    python -m watcher post <job>[,<job>…] | dismiss <job>[,<job>…]   menu actions on follow-ups
    python -m watcher followup-run <job>               one follow-up (started by tick)
    python -m watcher reapprove <job> --expect <sha>   post a settle check's proposed re-approval
                                                       (its page's Re-approve, in shadow mode)
    python -m watcher approve <PR id> <head>           approve someone else's PR (the menu's
                                                       "Approve"; re-checks it's still ready)
    python -m watcher settle                           one tick once any running tick ends;
                                                       every menu action starts it (`settle`)
    python -m watcher autofix-run <job | comment link> [--dry-run]
                                                       one auto-fix (started by tick); --dry-run
                                                       runs it up to the commit and prints it
    python -m watcher drafts [--dry-run] [--limit N] [--only <PR url>] [--print-popups]
                                                       one pass of the automatic review drafts
                                                       (review/auto_draft.py), on its own
    python -m watcher draft-run <repo>#<n>             one draft or update (started by a pass)
    python -m watcher rollup-run <KEY>                 one story's contract check across its PRs
                                                       (review/story_rollup.py, started by a pass)
    python -m watcher notify-test [--withdraw-after S]  a red alert and a yellow banner, each with
                                                       its sound; optionally withdrawn S seconds later
    python -m watcher alert-app                        build the app red alerts go through
                                                       (~/Applications/PR Digest Alerts.app)
    python -m watcher install                          write and load the launchd jobs (the
                                                       watcher, and the weekly lessons refresh)

The first tick with no saved state records everything as seen and sends nothing.

Notifications go out per PR, not per event (`notifications`). After a tick's events,
each PR that had any is classified through triage/priority.py: your PRs from a fresh
triage/mine.py row, others' PRs from their follow-up jobs and any pending re-request.
A PR notifies only when its color rises above the color it last notified at
(`state["notified"]`), so all of a tick's events make one notification, a later event
at the same or a lower color only updates the menu, and yellow → red pops up again.
The stored color is dropped once the PR has no color (the row cleared: you answered,
posted the drafted replies, re-reviewed) or you dismissed its menu row
(state/watcher/cleared.json); the next response then notifies afresh. The PR's popup
is withdrawn then too. A menu action (Approve, Post, Dismiss) runs a tick right away
(`settle`), so that happens seconds after the click; what you do on github.com or in
a Claude session is picked up by the next scheduled tick. Uncolored
activity, green review requests and approvals never notify.

On others' PRs, the author's response to your standing change request outside any
thread (real commits, a top-level comment or a review body; watcher/events.py
`_diff_change_request`) queues a change-request follow-up like a thread response: the
PR goes red, its one popup waits for Claude's verdict on whether the change request is
addressed, and a new review of yours, a comment, or the change request's dismissal
clears it. Real commits are judged by `_real_work` (triage/reviews.py's rule, with your
own commits ruled out).

Each fetch of someone else's PR saves what your approval waits on as its state's
`approval` (watcher/approval.py `needs`). Once Claude's follow-ups find your change
request and blocking comments addressed, the PR's row and popup say "Ready to approve",
and the menu's "Approve" posts the approval (`approve`, followup.approve).

Comments on your PRs get drafted replies (watcher/followup.py answer jobs,
`plan_answers`): each comment newly waiting on you that no auto-fix is working on
queues one, the PR's popup waits for them like a follow-up's, and then opens them.

Auto-fixes (watcher/autofix.py), while `[autofix] enabled` is on: a new nit or
suggestion that opens a thread on your PR (events.opened_threads) queues a fix before
the PR is classified, and a comment being fixed doesn't count, so it pops nothing up.
The fix's run sends its own quiet "✅ Fixed for you", or a red alert when it escalates.

Automatic review drafts (review/auto_draft.py), while `[review] auto_draft` is on: each
tick ends with a pass that starts a draft for every review you owe that has none,
updates drafts the author has pushed past, and sends a review's one notification once
its draft is ready (or failed, or late).

Every PR popup goes out through watcher/popups.py, which records it: red as an alert
through the alert app (notify.py), the rest as banners. Each tick fetches every PR with
a popup out and withdraws the popups whose item is done (`settle_popups`): the PR has
no color left, the review you owed was given, the escalated auto-fix was answered, or
the PR merged or closed. The menu refetches when one is withdrawn.

Each tick also finds FYIs (watcher/fyi.py): approvals of your PRs that ask nothing
(`approval_fyis`), a PR of yours becoming Ready, and reviews you owed that stopped being
owed without you (`owed_fyis`). Each is a ⚪ menu row and one quiet banner.

A notification only links to something that exists. Yours open a Claude session on
the PR's comments (prdigest://respond). A follow-up or mention waits in
`state["pending"]` until Claude's drafted replies are written (`hold_for_drafts`),
then links to them as a rendered page; if the drafts never come (claude logged out,
a run failing) it goes out after PENDING_MAX_MINUTES linking to the comment on
GitHub. A re-request on its own links to the PR.
"""

from __future__ import annotations

import argparse
import json
import plistlib
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gh_prs  # noqa: E402
import names  # noqa: E402
import notify  # noqa: E402
import settings  # noqa: E402
from watcher import events as ev  # noqa: E402
from triage import mine as mine_triage  # noqa: E402
from triage import comment_kind  # noqa: E402
from triage import priority  # noqa: E402
from watcher import approval, autofix, followup, fyi, gh, history, popups, render, state  # noqa: E402

LABEL = "com.josh.pr-digest-watcher"
PLIST = Path(f"~/Library/LaunchAgents/{LABEL}.plist").expanduser()
LOG = Path("~/.cache/pr-digest/watcher.log").expanduser()
# The weekly review-lessons refresh (review/harvest_lessons.py --apply), Mondays 07:00.
LESSONS_LABEL = "com.josh.pr-digest-lessons"
LESSONS_PLIST = Path(f"~/Library/LaunchAgents/{LESSONS_LABEL}.plist").expanduser()
LESSONS_LOG = Path("~/.cache/pr-digest/lessons.log").expanduser()
SWEEP_EVERY = 900
# How long a follow-up notification waits for its drafted replies before it goes out
# linking to the comment on GitHub instead.
PENDING_MAX_MINUTES = 30
UNFINISHED = ("queued", "running")
FIRST_SIGHT_GRACE = timedelta(minutes=5)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _server_now(date_header: str | None) -> datetime:
    try:
        return parsedate_to_datetime(date_header)
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)


def _parse_since(text: str) -> timedelta:
    unit = text[-1]
    n = int(text.rstrip("hmd").lstrip("-"))
    return {"h": timedelta(hours=n), "m": timedelta(minutes=n), "d": timedelta(days=n)}[unit]


def _paths_changed(tok: str, org: str = "avetta"):
    def changed(repo: str, base: str, head: str) -> set[str] | None:
        try:
            data = gh_prs._get(f"{gh_prs.API_ROOT}/repos/{org}/{repo}/compare/{base}...{head}", tok)
        except gh_prs.DigestError:
            return None
        return {f["filename"] for f in data.get("files") or []}
    return changed


def _real_work(tok: str, org: str, me: str):
    """ctx.real_work: whether real commits by someone other than you landed between two
    shas (triage/reviews.py `_new_work_since`, which needs the repo cloned and errs
    toward True). None when GitHub can't be read."""
    def check(repo: str, number: int, base: str, head: str) -> bool | None:
        try:
            data = gh_prs._get(f"{gh_prs.API_ROOT}/repos/{org}/{repo}/compare/{base}...{head}", tok)
        except gh_prs.DigestError:
            return None
        commits = data.get("commits") or []
        mine = {(c.get("sha") or "").lower() for c in commits
                if ((c.get("author") or {}).get("login") or "") == me}
        if commits and len(mine) == len(commits):
            return False
        from triage import reviews
        return reviews._new_work_since(f"{org}/{repo}", number, base, head,
                                       passes=lambda _git, sha: sha.lower() in mine)
    return check


def pr_priority(pr: dict, cfg: dict, jobs: list[dict],
                groups: dict[str, dict] | None = None) -> tuple[str | None, str]:
    """(color, reason) for one PR snapshot, through triage/priority.py. Your PRs take
    a fresh triage/mine.py row (one gh call); others' take their open follow-up jobs
    (`jobs`, including this tick's new responses) and any pending re-request. A PR of
    yours also leaves its sub-header, reason and the comments waiting on you in
    `groups` (PR id -> {group, reason, asks}, followup.answer_asks)."""
    nick = names.book(fetch=True)
    if pr["kind"] == "mine":
        try:
            row = mine_triage.row_for(cfg["org"], pr["repo"], pr["number"], pr["title"],
                                      pr["url"], cfg["me"], set(cfg["watcher"]["bots"]))
        except (mine_triage.GhError, KeyError, ValueError, TypeError):
            return None, ""
        fixes = [j for j in autofix.all_jobs() if (j.get("pr") or {}).get("id") == pr["id"]]
        acks = []
        if followup.settle_mode(cfg) != "off":
            row, acks = priority.split_acks(row, cfg["me"])
        p = priority.mine(row, nick, cfg["watcher"]["required_approvals"],
                          stale_after_days=cfg["priority"]["stale_after_days"], autofix=fixes)
        if groups is not None:
            groups[pr["id"]] = {"group": p["group"], "reason": p["reason"],
                                "asks": followup.answer_asks(row), "acks": acks}
        return p["color"], p["reason"]
    pr_jobs = [j for j in jobs if (j.get("pr") or {}).get("id") == pr["id"]]
    f = priority.followup(pr_jobs, nick, author=pr["author"],
                          rerequested_at=ev.pending_rerequest(pr, cfg["me"]),
                          approvals=len(pr.get("approved_by") or []),
                          required=cfg["watcher"]["required_approvals"],
                          approval=approval.status(approval.needs(pr, cfg["me"]), pr_jobs))
    return (f["color"], f["reason"]) if f else (None, "")


JOB_EVENTS = ("thread", "mention", "change_request")


def _event_job(e: dict, now: str) -> dict:
    """A thread, mention or change-request event in the shape of the follow-up job it
    queues, so a dry run classifies this tick's responses the same way as a real one."""
    trigger = e["type"] if e["type"] in ("mention", "change_request") else e.get("trigger")
    return {"id": followup.event_job_id(e), "status": "queued", "created_at": now,
            "pr": e["pr"], "trigger": trigger,
            **{k: e.get(k) for k in ("actor", "thread_id", "arm_id", "path", "line", "url",
                                     "blocking", "where", "comment_id", "body", "mentioned_at",
                                     "review_id", "triggers", "my_comment")}}


def event_jobs(events: list[dict], jobs: list[dict], now: str) -> list[dict]:
    """Jobs for this tick's thread, mention, change-request and asks events that aren't
    queued yet (an asks event's job is its settle check)."""
    known = {j["id"] for j in jobs}
    out = [_event_job(e, now) for e in events
           if e["type"] in JOB_EVENTS and followup.event_job_id(e) not in known]
    out += [j for j in (followup.settle_job(e["pr"], e["head"], now, e) for e in events
                        if e["type"] == "asks") if j["id"] not in known]
    return out


def push_rule(pr: dict, st: dict, cfg: dict) -> bool:
    """Whether the PR's repo only counts an approval of the latest push on its base
    (triage/mine.py last_push_required), read once a day per repo and base and kept in
    `st["push_rules"]`."""
    from triage import mine as mine_triage_
    rules = st.setdefault("push_rules", {})
    key = f"{pr['repo']}/{pr.get('base_ref') or 'main'}"
    cached = rules.get(key)
    if not cached or time.time() - cached[1] > 86400:
        cached = [mine_triage_.last_push_required(cfg["org"], pr["repo"],
                                                  pr.get("base_ref") or "main"),
                  int(time.time())]
        rules[key] = cached
    return bool(cached[0])


def mark_push_rule(pr: dict, st: dict, cfg: dict) -> None:
    """Set `last_push_required` on someone else's PR you approved on an older commit,
    which watcher/approval.py `needs` reads to tell whether that approval still counts.
    Other PRs skip the lookup."""
    from watcher import settle
    if pr.get("kind") != "others":
        return
    d = settle.my_decision(pr, cfg["me"])
    if d and d["state"] == "APPROVED" and d.get("commit") not in (None, "", pr["head"]):
        pr["last_push_required"] = push_rule(pr, st, cfg)


def settle_checks(detail: dict[str, dict], st: dict, cfg: dict, now: str) -> list[dict]:
    """Settle checks to start this tick (watcher/settle.py approval_candidate): others'
    PRs you approved on an older commit whose head has no check yet, where your review
    was re-requested since or the repo wants the latest push approved. Which repos want
    that is read once a day per repo and base (`push_rule`). Also others' PRs where the author
    answered a comment of yours that no check of the whole PR covers yet
    (followup.needs_recheck), so every answered PR has one verdict."""
    from watcher import settle
    me = cfg["me"]
    have: dict[str, set] = {}
    jobs = followup.all_jobs()
    for j in jobs:
        if j.get("trigger") == "settle":
            have.setdefault((j.get("pr") or {}).get("id"), set()).add(j.get("head"))
    out = []
    for pr in detail.values():
        if pr["kind"] != "others":
            continue
        key = followup.needs_recheck(pr, jobs)
        if key:
            mine = [r for r in pr["reviews"] if r["author"] == me and r["state"] != "PENDING"]
            seen = max(mine, key=lambda r: r.get("submitted_at") or "", default=None)
            out.append(followup.settle_job(ev._pr_ref(pr), pr["head"], now, {
                "triggers": ["answered"], "response_key": key,
                "arm_commit": (seen or {}).get("commit") or ""}))
            continue
        if pr["head"] in have.get(pr["id"], set()):
            continue
        d = settle.my_decision(pr, me)
        if not d or d["state"] != "APPROVED" or d.get("commit") in (None, "", pr["head"]):
            continue
        strict = False if ev.pending_rerequest(pr, me) else push_rule(pr, st, cfg)
        if settle.approval_candidate(pr, me, strict):
            out.append(followup.settle_job(ev._pr_ref(pr), pr["head"], now))
    return out


def shadow_pass(cfg: dict, groups: dict, detail: dict, mode: str, tok: str) -> None:
    """The shadow ledger's tick (watcher/shadow.py): log this tick's acknowledgements as
    would-be clears (shadow mode), read every PR with an open prediction, record what
    you did about it, and rewrite the report. Never fails the tick."""
    from watcher import shadow
    if not shadow.enabled(cfg):
        return
    me, org = cfg["me"], cfg["org"]
    try:
        if mode == "shadow":
            for pid, g in groups.items():
                pr = detail.get(pid) or {}
                for a in g.get("acks") or []:
                    shadow.predict("ack", f"ack:{a['url']}", {
                        "id": pid, "repo": pr.get("repo"), "number": pr.get("number"),
                        "url": a["pr_url"], "title": a.get("title")}, {
                        "thread_id": a.get("thread_id"), "link": a.get("url"),
                        "ack_at": a.get("at"),
                        "would": f"treat {a.get('author')}'s “{shadow._clip(a.get('body'), 60)}” "
                                 "as answered and resolve the thread"})
        open_ = shadow.load_open()
        if open_:
            mine = ("autofix", "hold_autofix", "ack")
            kinds = {p["pr"]["id"]: "mine" if p["kind"] in mine else "others"
                     for p in open_.values() if (p.get("pr") or {}).get("id")}
            snaps = gh.details(kinds, set(cfg["watcher"]["bots"]), tok)
            done = shadow.reconcile(
                snaps, me, commits=lambda pred: your_files(pred, snaps, tok, me, org))
            for key, outcome, what in done:
                print(f"{_iso(datetime.now(timezone.utc))} shadow: {key} → {outcome}: {what}",
                      flush=True)
        shadow.write_report()
    except Exception as exc:  # noqa: BLE001 — the ledger must never break a tick
        print(f"{_iso(datetime.now(timezone.utc))} shadow ledger skipped: {str(exc)[:200]}",
              flush=True)


def your_files(pred: dict, snaps: dict, tok: str, me: str, org: str) -> set[str] | None:
    """The files your own commits (not merges) changed on the prediction's PR between
    the head it was made at and now; None when GitHub can't say."""
    snap = snaps.get(pred["pr"]["id"]) or {}
    base, head = pred.get("base"), snap.get("head")
    if not base or not head or base == head:
        return set()
    root = f"{gh_prs.API_ROOT}/repos/{org}/{snap['repo']}"
    try:
        cmp = gh_prs._get(f"{root}/compare/{base}...{head}", tok)
        files = set()
        for c in cmp.get("commits") or []:
            if (c.get("author") or {}).get("login") != me or len(c.get("parents") or []) > 1:
                continue
            one = gh_prs._get(f"{root}/commits/{c['sha']}", tok)
            files |= {f["filename"] for f in one.get("files") or []}
        return files
    except gh_prs.DigestError:
        return None


def settle_acks(acks: list[dict], mode: str, open_urls: set[str]) -> None:
    """Acknowledgement-only replies on your PRs (triage/priority.py split_acks): the
    "on" mode resolves each one's thread and records it; shadow records nothing, since
    the menu shows them from the rows. Records of closed PRs are forgotten."""
    if mode == "on":
        for a in acks:
            if a.get("thread_id") and followup.resolve_thread(a["thread_id"]):
                followup.mark_ack(a["url"], a, resolved_at=int(time.time()))
                print(f"{_iso(datetime.now(timezone.utc))} resolved {a['author']}'s "
                      f"acknowledgement: {a['url']}", flush=True)
    followup.prune_acks(open_urls)


def notifications(detail: dict[str, dict], events: list[dict], jobs: list[dict],
                  notified: dict[str, dict], cleared: dict[str, str], now: str,
                  classify, seed: bool = False,
                  refresh: list | None = None) -> list[tuple[dict, str, str, list[dict]]]:
    """The tick's notifications, [(pr, color, reason, events)], updating `notified`
    (PR id -> {"color", "at", "url", "reason"}) in place. `classify(pr, jobs)` gives a
    PR's (color, reason). `seed` records every PR's color without notifying. A PR still
    colored whose color dropped or whose reason changed goes on `refresh` (pr, color,
    reason, events), for its popup to be replaced quietly in its new color and words."""
    by_pr: dict[str, list[dict]] = {}
    for e in events:
        by_pr.setdefault(e["pr"]["id"], []).append(e)
    extra = event_jobs(events, jobs, now)
    out = []
    for pid, pr in detail.items():
        pev = by_pr.get(pid, [])
        prior = notified.get(pid)
        if prior and (cleared.get(pr["url"]) or "") > (prior.get("at") or ""):
            notified.pop(pid, None)
            prior = None
        if not pev and not prior and not seed:
            continue
        color, reason = classify(pr, jobs + extra)
        if not color:
            notified.pop(pid, None)
            continue
        before = (prior or {}).get("color")
        if seed or (pev and priority.rank(color) > priority.rank(before)):
            notified[pid] = {"color": color, "at": now, "url": pr["url"], "reason": reason}
            if not seed:
                out.append((pr, color, reason, pev))
        elif prior and priority.rank(color) < priority.rank(before):
            prior["color"] = color      # so a later rise notifies again
            prior["reason"] = reason
            if refresh is not None:
                refresh.append((pr, color, reason, pev))
        elif prior and prior.get("reason") and reason != prior["reason"]:
            prior["reason"] = reason
            if refresh is not None:
                refresh.append((pr, color, reason, pev))
        elif prior:
            prior.setdefault("reason", reason)
    return out


_EVENT_KEYS = ("type", "actor", "state", "first_line", "count", "trigger", "path",
               "blocking", "url")


def hold_for_drafts(notes: list[tuple[dict, str, str, list[dict]]], pending: dict[str, dict],
                    jobs: list[dict], now: str, nick: dict[str, str], me: str,
                    max_minutes: int = PENDING_MAX_MINUTES, required: int = 2,
                    still_colored: set[str] | None = None,
                    needs: dict[str, dict | None] | None = None) -> list[tuple]:
    """Which notifications go out now, as [(pr, color, reason, events, pr_jobs)].

    A PR whose drafts are still being written waits in `pending` (PR id -> {pr, events,
    rerequested_at, since, color, reason}): a follow-up or mention on someone else's PR,
    or comments on yours whose replies Claude is drafting (answer jobs). Each tick
    releases the ones whose jobs have all finished, or that waited longer than
    `max_minutes`. Someone else's PR is reclassified from its jobs then; yours goes out
    at the color it was held at, unless its row cleared meanwhile (it's no longer in
    `still_colored`, the PR ids in `notified`), which drops it. `needs` (PR id ->
    watcher/approval.py needs) lets a released popup say the PR is ready to approve."""
    def pr_jobs(pid: str) -> list[dict]:
        return [j for j in jobs if (j.get("pr") or {}).get("id") == pid]

    out, held_now = [], set()
    for pr, color, reason, evs in notes:
        js = pr_jobs(pr["id"])
        if any(j.get("status") in UNFINISHED for j in js):
            pending[pr["id"]] = {
                "pr": {k: pr.get(k) for k in ("id", "kind", "repo", "number", "title", "url",
                                              "author", "head", "created_at")},
                "events": [{k: e.get(k) for k in _EVENT_KEYS} for e in evs],
                "rerequested_at": (ev.pending_rerequest(pr, me)
                                   if "reviews" in pr and pr["kind"] == "others" else ""),
                "since": now, "color": color, "reason": reason}
            held_now.add(pr["id"])
        else:
            out.append((pr, color, reason, evs, js))
    for pid, p in list(pending.items()):
        if pid in held_now:
            continue
        js = pr_jobs(pid)
        waited = (datetime.fromisoformat(now.replace("Z", "+00:00"))
                  - datetime.fromisoformat(p["since"].replace("Z", "+00:00")))
        if any(j.get("status") in UNFINISHED for j in js) and waited < timedelta(minutes=max_minutes):
            continue
        pending.pop(pid)
        if p["pr"].get("kind") == "mine":
            if still_colored is None or pid in still_colored:
                out.append((p["pr"], p.get("color"), p.get("reason") or "", p["events"], js))
            continue
        known = "approved_by" in p["pr"]
        f = priority.followup(js, nick, author=p["pr"]["author"],
                              rerequested_at=p.get("rerequested_at") or "",
                              approvals=len(p["pr"]["approved_by"]) if known else None,
                              required=required,
                              approval=approval.status((needs or {}).get(pid), js))
        if f and f["color"]:
            out.append((p["pr"], f["color"], f["reason"], p["events"], f["jobs"]))
    return out


def _report_page(pr: dict, ready: list[dict], cfg: dict) -> str:
    """Claude's drafted replies for a PR as a prdigest://open link (review/view_draft.py
    open_url), whose handler checks the PR is still open before rendering the page.
    Several reports are joined into <repo>-<n>-responses.md in the reports folder first."""
    from review import view_draft
    ready = sorted(ready, key=lambda j: (j.get("trigger") != "mention", not j.get("blocking")))
    if len(ready) == 1:
        md = Path(ready[0]["report"])
    else:
        md = settings.path_of(cfg["watcher"]["reports_dir"]) / f"{pr['repo']}-{pr['number']}-responses.md"
        parts = [f"# Claude's drafted replies: {render.heading(pr)}", "", f"🔗 {pr['url']}", ""]
        for j in ready:
            parts += ["---", "", Path(j["report"]).read_text(errors="replace"), ""]
        md.write_text("\n".join(parts))
    return view_draft.open_url(pr["url"], md)


def notification_href(pr: dict, pr_jobs: list[dict], cfg: dict, dry_run: bool) -> str:
    """Where clicking the notification goes, always somewhere that exists: Claude's
    drafted replies as a page, for comments on your PR or a follow-up or mention on
    someone else's; with no drafts ready, your PR opens a Claude session on its
    comments, and a re-request or responses whose drafts failed open GitHub."""
    ready = [j for j in pr_jobs if j.get("status") == "ready" and j.get("report")
             and Path(j["report"]).exists()]
    if pr["kind"] == "mine" and not ready:
        import session
        return session.respond_url(pr["url"])
    if ready:
        if dry_run:
            return f"(page of Claude's drafted replies: {', '.join(j['report'] for j in ready)})"
        return _report_page(pr, ready, cfg)
    first = next((j.get("url") for j in pr_jobs if j.get("url")), None)
    return first or pr["url"]


def fix_note(jobs: list[dict]) -> str:
    """" · fixed in abc1234 at Foo.elm:131" for a notification whose follow-ups cite the
    commit that addressed your comment (the first cited fix); "" otherwise. The page the
    notification opens links that commit at the line."""
    for j in jobs or []:
        if j.get("status") != "ready" or j.get("trigger") == "answer":
            continue
        for f in followup.job_fixes(j)[:1]:
            where = (Path(f["file"]).name + (f":{f['line']}" if f.get("line") else "")) if f.get("file") else ""
            return f" · fixed in {f['sha'][:7]}" + (f" at {where}" if where else "")
    return ""


def deliver(notes: list[tuple], cfg: dict, dry_run: bool, quiet: bool = False) -> None:
    """One popup per PR, red first, in its color's style and with its sound
    (watcher/popups.py send, which records it so it can be withdrawn once resolved);
    past max_notifs_per_tick, one summary banner. `notes` are (pr, color, reason,
    events, pr_jobs). `quiet` replaces popups already out with new text: no sound."""
    nick = names.book(fetch=True)
    if quiet:
        cfg = {**cfg, "notify": {**cfg["notify"], "sounds": False}}
    shown = [{**render.render_pr(pr, color, reason + fix_note(js), evs, nick,
                                 notification_href(pr, js, cfg, dry_run)), "pr": pr}
             for pr, color, reason, evs, js in notes]
    shown.sort(key=lambda n: -priority.rank(n["color"]))
    room = cfg["watcher"]["max_notifs_per_tick"]
    for n in shown[:room]:
        if dry_run:
            print(f"[{n['color']}] {n['title']}\n    {n['subtitle']}\n    {n['body']}\n    {n['href']}")
            continue
        sent = popups.send(popups.PR, n["pr"], n["color"], n["title"], n["subtitle"], n["body"],
                           cfg, href=n["href"])
        _log_sent({**n, "style": sent["style"]})
        if not quiet:
            history.note(n["pr"], "notified", n["body"])
    overflow = shown[room:]
    if overflow:
        msg = f"{len(overflow)} more PR{'s' if len(overflow) != 1 else ''} need you"
        if dry_run:
            print(f"[banner] {msg}")
        else:
            notify.banner("📬 More PR activity", msg, "Open the menu bar for the list")
            _log_sent({"style": "banner", "title": "📬 More PR activity", "subtitle": msg,
                       "body": "", "href": None})


def _log_sent(n: dict) -> None:
    """One line per notification handed to macOS, on stdout, which launchd appends to
    LOG. It records what was sent; whether macOS showed it is up to Focus and the
    notification settings."""
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{stamp} sent {n['style']}: {n['title']} | {n['subtitle']} | {n['body']} "
          f"→ {n.get('href') or '-'}", flush=True)


def _notice(cfg: dict, title: str, body: str, style: str = "banner") -> None:
    """A watcher health notice (not about a PR)."""
    n = render.render({"type": "notice", "title": title, "body": body, "style": style}, {})
    if style == "alert":
        notify.alert(n["title"], n["subtitle"], n["body"], href=n["href"],
                     plugin=cfg["notify"]["swiftbar_plugin"], **notify.sound_options(cfg))
    else:
        notify.banner(n["title"], n["subtitle"], n["body"], href=n["href"], group=n["group"])
    _log_sent(n)


def tick(cfg: dict, dry_run: bool = False, since: str | None = None) -> int:
    held = state.lock()
    if held is None:
        return 0
    st = state.load()
    now = time.time()
    if not dry_run and st["backoff"]["next_at"] > now:
        followup.start_queued(cfg)
        autofix.start_queued(cfg)
        return 0

    me, bots = cfg["me"], set(cfg["watcher"]["bots"])
    try:
        tok = gh.token()
        found, date = gh.search(me, cfg["org"], tok)
        if found["viewer"] != me:
            raise gh.GhError(f"GitHub token is for {found['viewer']}, config says {me}", 401)
        replay = since is not None
        prev = {} if replay else st["prs"]
        # The first tick that tracks notified colors records every PR's current color.
        seed_colors = not replay and "notified" not in st
        sweep = replay or seed_colors or now - (st.get("last_sweep_at") or 0) > SWEEP_EVERY
        # Every PR with a popup out is fetched on every tick, so its popup is withdrawn
        # within a tick of the work being done (watcher/popups.py).
        watched = set() if replay else popups.watched_ids(popups.load())
        # A PR whose saved approval needs predate `strict` (watcher/approval.py) is
        # fetched once more so they're recomputed with it.
        todo = {pid: v["kind"] for pid, v in found["prs"].items()
                if sweep or pid in watched or pid not in prev
                or prev[pid].get("updated_at") != v["updated_at"]
                or prev[pid].get("head") != v["head"]
                or "strict" not in (prev[pid].get("approval") or {"strict": False})}
        detail = gh.details(todo, bots, tok) if todo else {}
        gone = [pid for pid in prev if pid not in found["prs"]]
        # PRs whose follow-ups are still open but that the search no longer returns:
        # a PR that merged on an earlier tick while a job on it was running.
        orphans = (followup.orphaned_prs(followup.all_jobs(), found["prs"])
                   | autofix.orphaned_prs(autofix.all_jobs(), found["prs"])) - set(gone)
        check = gone + sorted(orphans)
        gone_states = gh.states(check, tok) if check else {}
    except gh.GhError as exc:
        if dry_run:
            print(f"GitHub error: {exc}", file=sys.stderr)
            return 1
        b = st["backoff"]
        b["fails"] += 1
        b["next_at"] = now + state.backoff_delay(b["fails"])
        b["last_error"] = str(exc)[:200]
        if (exc.status == 401 or b["fails"] >= 6) and not b["alerted"]:
            _notice(cfg, "⚠️ PR watcher can't reach GitHub", str(exc)[:200], "alert")
            b["alerted"] = True
        state.save(st)
        return 1

    server_now = _server_now(date)
    seeding = st["seeded_at"] is None and not replay
    if replay:
        cutoff = _iso(server_now - _parse_since(since))
    else:
        last_ok = st.get("last_ok_at")
        cutoff = _iso(datetime.fromisoformat(last_ok.replace("Z", "+00:00")) - FIRST_SIGHT_GRACE) if last_ok else None
    mode = followup.settle_mode(cfg)
    ctx = ev.Ctx(me=me, seeding=seeding, cutoff=cutoff, paths_changed=_paths_changed(tok, cfg["org"]),
                 real_work=_real_work(tok, cfg["org"], me), track_asks=mode != "off")

    events, prs = [], dict(prev)
    for pid, pr in detail.items():
        mark_push_rule(pr, st, cfg)
        found_events, prs[pid] = ev.diff_pr(pr, prev.get(pid), ctx)
        if pr["kind"] == "others":
            prs[pid]["approval"] = approval.needs(pr, me)
        events += found_events
    closed: dict[str, str] = {}     # PR id -> MERGED or CLOSED, for withdrawing its popups
    for pid in gone:
        if gone_states.get(pid) in ("CLOSED", "MERGED") or prs[pid].get("missing_ticks", 0) >= 30:
            prs.pop(pid, None)
            closed[pid] = gone_states.get(pid) or "CLOSED"
            if not dry_run:
                followup.cancel_for_pr(pid, gone_states.get(pid) or "CLOSED")
                autofix.cancel_for_pr(pid, gone_states.get(pid) or "CLOSED", cfg)
        else:
            prs[pid]["missing_ticks"] = prs[pid].get("missing_ticks", 0) + 1
    for pid in orphans:
        if gone_states.get(pid) in ("CLOSED", "MERGED"):
            closed[pid] = gone_states[pid]
            if not dry_run:
                followup.cancel_for_pr(pid, gone_states[pid])
                autofix.cancel_for_pr(pid, gone_states[pid], cfg)

    # Follow-ups you have answered yourself (replied, resolved, re-reviewed) stop counting.
    now_iso = _iso(server_now)
    jobs = followup.all_jobs()
    answered = [c for pr in detail.values() if pr["kind"] == "others"
                for c in followup.cleared_jobs(pr, jobs, me)]
    gone_jobs = {jid for jid, _ in answered}
    fixes_answered = [c for pr in detail.values() if pr["kind"] == "mine"
                      for c in autofix.cleared_jobs(pr, autofix.all_jobs(), me)]
    to_fix = autofix_candidates(detail, prev, ctx, cfg)
    if not dry_run:
        for jid, why in fixes_answered:
            autofix.clear(jid, why)
        for pr, t in to_fix:
            autofix.enqueue(pr, t, cfg)
        for jid, why in answered:
            followup.clear(jid, why)
        for e in events:
            if e["type"] == "thread":
                followup.enqueue(e)
            elif e["type"] == "mention":
                followup.enqueue_mention(e)
            elif e["type"] == "change_request":
                followup.enqueue_change_request(e)
            elif e["type"] == "asks":
                followup.enqueue_settle(followup.settle_job(e["pr"], e["head"], now_iso, e))
    checks = settle_checks(detail, st, cfg, now_iso) if mode != "off" else []
    if not dry_run:
        for job in checks:
            followup.enqueue_settle(job)
    jobs = [j for j in followup.all_jobs() if j["id"] not in gone_jobs]
    rechecked = followup.recheck_settles(
        [pr for pr in detail.values() if pr["kind"] == "others"], jobs, cfg, dry_run)
    notified = {} if replay else st.get("notified", {})
    groups_now: dict[str, dict] = {}
    refreshed: list[tuple] = []
    notes = notifications(detail, events, jobs, notified, state.load_cleared(), now_iso,
                          lambda pr, js: pr_priority(pr, cfg, js, groups_now),
                          seed=seeding or seed_colors, refresh=refreshed)
    out_now = popups.load()
    refresh = [(pr, color, reason, evs,
                [j for j in jobs if (j.get("pr") or {}).get("id") == pr["id"]])
               for pr, color, reason, evs in refreshed
               if popups.group_for(popups.PR, pr["repo"], pr["number"]) in out_now
               and not any(j.get("status") in UNFINISHED for j in jobs
                           if (j.get("pr") or {}).get("id") == pr["id"])]
    acks_found = [a for g in groups_now.values() for a in g.get("acks") or []]
    new_answers, stale = plan_answers(detail, groups_now, jobs, autofix.all_jobs(), now_iso)
    if not dry_run:
        for jid, why in stale:
            followup.clear(jid, why)
        for job in new_answers:
            followup.enqueue_answer(job)
    stale_ids = {jid for jid, _ in stale}
    jobs = [j for j in jobs if j["id"] not in stale_ids] + new_answers
    pending = {} if replay else st.get("pending", {})
    ready = hold_for_drafts(notes, pending, jobs + event_jobs(events, jobs, now_iso), now_iso,
                            names.book(fetch=True), me,
                            required=cfg["watcher"]["required_approvals"],
                            still_colored=set(notified),
                            needs={pid: v.get("approval") for pid, v in prs.items()})
    deliver(ready, cfg, dry_run)
    if refresh and not dry_run:
        deliver(refresh, cfg, dry_run, quiet=True)
    owed_urls = set(st["owed"]) if isinstance(st.get("owed"), dict) else None
    settled = {} if replay else settle_popups(popups.load(), set(detail), set(notified), closed,
                                              me, tok, cfg, owed=owed_urls)
    fyis = []
    if not (replay or seeding or seed_colors):
        nick = names.book(fetch=True)
        fyis = approval_fyis(detail, events, groups_now, st.get("mine_groups") or {},
                             {n[0]["id"] for n in ready}, nick, cfg)
        fyis += owed_fyis(st, cfg, me, tok, nick, now_iso)
    st["mine_groups"] = {pid: g for pid, g in {**(st.get("mine_groups") or {}),
                                               **{k: v["group"] for k, v in groups_now.items()}}.items()
                         if pid in prs}
    if dry_run:
        for group, why in settled.items():
            print(f"-- would withdraw popup {group}: {why}")
        for it in fyis:
            print(f"-- would add FYI ⚪ {it['headline']} ({it['id']})")
        for pid, p in pending.items():
            print(f"[{notified.get(pid, {}).get('color')} · waits for Claude's drafted replies] "
                  f"{p['pr']['repo']}#{p['pr']['number']} · {p['pr']['title']}")
        for jid, why in answered + stale:
            print(f"-- would clear follow-up {jid}: {why}")
        for job in new_answers:
            print(f"-- would draft a reply to {job['actor']}'s {job['kind']} on "
                  f"{job['pr']['repo']}#{job['pr']['number']} ({job.get('url')})")
        for job in checks:
            print(f"-- would start a settle check (auto_settle {mode}) on "
                  f"{job['pr']['repo']}#{job['pr']['number']} at {job['head'][:8]}")
        for jid, outcome in rechecked:
            print(f"-- settle re-check {jid}: {outcome}")
        for a in acks_found:
            verb = "would resolve" if mode == "on" else "shadow: would clear and resolve"
            print(f"-- {verb} {a['author']}'s acknowledgement on {a['pr_url']} ({a['url']})")
        for pr, color, reason, evs, js in refresh:
            print(f"-- would quietly update the popup for {pr['repo']}#{pr['number']}: {reason}")
        for jid, why in fixes_answered:
            print(f"-- would clear auto-fix {jid}: {why}")
        for pr, t in to_fix:
            print(f"-- would queue an auto-fix: {pr['repo']}#{pr['number']} {t['author']}'s "
                  f"{t['kind']} on {t.get('path')} ({t.get('url')})")
        print(f"-- {len(events)} event(s) on {len({e['pr']['id'] for e in events})} PR(s); "
              f"{len(ready)} notification(s) now, {len(pending)} waiting for drafts; "
              f"{len(todo)} PR(s) fetched in detail; cutoff {cutoff}")
        drafts_pass(cfg, dry_run=True)
        return 0

    st["notified"] = {pid: n for pid, n in notified.items() if pid in prs}
    st["pending"] = pending
    if st["backoff"]["alerted"]:
        _notice(cfg, "✅ PR watcher reconnected", "GitHub is reachable again")
    st.update(prs=prs, last_ok_at=_iso(server_now), rate=found["rate"],
              backoff={"fails": 0, "next_at": 0, "alerted": False})
    if sweep:
        st["last_sweep_at"] = now
    if seeding:
        st["seeded_at"] = _iso(server_now)
    settle_acks(acks_found, mode, {p["url"].rstrip("/") for p in detail.values()
                                    if p["kind"] == "mine"} | {
        (v.get("url") or "").rstrip("/") for v in found["prs"].values()})
    shadow_pass(cfg, groups_now, detail, mode, tok)
    popups.prune()
    started, logged_out = followup.start_queued(cfg)
    _, fixes_logged_out = autofix.start_queued(cfg)
    logged_out = logged_out or fixes_logged_out
    if logged_out and not st["claude_auth_alerted"]:
        _notice(cfg, "⚠️ claude CLI is logged out", "Follow-ups are waiting. Run: claude auth login", "alert")
    st["claude_auth_alerted"] = logged_out
    state.save(st)
    save_history(detail, closed, bots, tok, now_iso)
    if settled:
        popups.withdraw(settled, log=lambda m: print(m, flush=True))
        _refetch_menu()
    for it in fyi.add(fyis, cfg):
        print(f"{_iso(datetime.now(timezone.utc))} sent fyi: {it['headline']} → "
              f"{it['pr'].get('url')}", flush=True)
    drafts_pass(cfg)
    _refresh_menu(cfg)
    return 0


def save_history(detail: dict[str, dict], closed: dict[str, str], bots: set[str], tok: str,
                 now: str) -> None:
    """Record what this tick saw (watcher/history.py). A PR that just merged or closed has
    left the search, so it's fetched once more for its last events. Never fails the tick."""
    try:
        last = gh.details({pid: "others" for pid in closed if pid not in detail}, bots, tok) if closed else {}
        history.record_tick(list(detail.values()) + list(last.values()), followup.all_jobs(),
                            state.load_cleared(), now)
    except Exception as exc:  # noqa: BLE001 — the record matters less than the tick
        print(f"history not saved: {exc}", flush=True)


def settle_popups(entries: dict[str, dict], checked: set[str], still_colored: set[str],
                  closed: dict[str, str], me: str, tok: str, cfg: dict,
                  owed: set[str] | None = None) -> dict[str, str]:
    """group -> why, for each popup whose item is done (watcher/popups.py): its PR
    merged or closed; a PR row classified this tick (`checked`) has no color left
    (`still_colored`, the PR ids in `notified`); an escalated auto-fix isn't escalated
    any more; or you reviewed a PR whose review-owed popup is out, or pushed past the
    head a self-review popup covers, which one GraphQL call reads for all of them, or (a teammate's PR) it left `owed`, the reviews you
    owe as of the last menu fetch (`st["owed"]`, kept by `owed_fyis`)."""
    out = popups.resolved_closed(entries, closed)
    out.update({g: w for g, w in popups.resolved_rows(entries, checked, still_colored).items()
                if g not in out})
    for g, e in entries.items():
        if e.get("kind") == popups.AUTOFIX and g not in out:
            try:
                job = autofix.load_job(e.get("job") or "")
            except (OSError, ValueError):
                job = None
            why = popups.autofix_resolution(e, job)
            if why:
                out[g] = why
    reviews = {g: e for g, e in popups.review_entries(entries).items() if g not in out}
    if reviews:
        try:
            live = gh.review_states([e["pr"]["url"] for e in reviews.values()], me, tok)
        except gh.GhError as exc:
            print(f"popups: couldn't read review states: {str(exc)[:200]}", flush=True)
            live = {}
        for g, e in reviews.items():
            pr_live = live.get((e["pr"]["url"] or "").rstrip("/"))
            why = (popups.self_resolution(e, pr_live) if e.get("kind") == popups.SELF
                   else popups.review_resolution(e, pr_live, me, owed))
            if why:
                out[g] = why
    return out


def _pr_of(pr: dict) -> dict:
    return {"url": pr["url"].rstrip("/"), "repo": pr["repo"], "number": pr["number"],
            "title": pr.get("title") or "", "id": pr.get("id")}


def _fyi_item(kind: str, pr: dict, headline: str, row: str, detail: str = "",
              who: str = "") -> dict:
    rest = priority.title_without_keys(pr.get("title") or "")
    return {"id": fyi.item_id(kind, pr, who), "kind": kind, "pr": _pr_of(pr),
            "headline": headline, "row": row, "detail": detail, "subtitle": rest}


def approval_fyis(detail: dict[str, dict], events: list[dict], groups_now: dict[str, dict],
                  groups_before: dict[str, str], delivered: set[str], nick: dict[str, str],
                  cfg: dict, praise=None) -> list[dict]:
    """FYIs for this tick's approvals of your PRs (watcher/fyi.py): one per approval
    that asks nothing (no inline comments, and a body that's empty or only praises),
    or, when the PR became Ready this tick, one Ready item instead. A PR that got an
    action popup this tick (`delivered`) gets none: that popup already says it.

    Became Ready: its sub-header is Ready now (`groups_now`, from this tick's
    classification) and wasn't at the last classification (`groups_before`), or,
    with no earlier classification, it had fewer than the required approvals before
    this tick's approvals."""
    praise = praise or (lambda body: fyi.praise_only(body, cfg))
    required = cfg["watcher"]["required_approvals"]
    by_pr: dict[str, list[dict]] = {}
    for e in events:
        if e["type"] == "decision" and e.get("state") == "APPROVED":
            by_pr.setdefault(e["pr"]["id"], []).append(e)
    out = []
    for pid, approvals in by_pr.items():
        pr = detail.get(pid)
        if not pr or pr["kind"] != "mine" or pid in delivered:
            continue
        key = priority.ticket(pr["title"], pr["url"])
        quiet = [e for e in approvals if not e.get("count") and praise(e.get("body") or "")]
        now = groups_now.get(pid) or {}
        before = groups_before.get(pid)
        if before is None:
            was_ready = len(pr.get("approved_by") or []) - len(approvals) >= required
        else:
            was_ready = before == priority.READY
        if now.get("group") == priority.READY and not was_ready and len(quiet) == len(approvals):
            who = priority.names([e["actor"] for e in approvals], nick)
            out.append(_fyi_item(fyi.READY, pr, f"{key} · {now.get('reason') or 'Ready'}",
                                 f"{now.get('reason') or 'Ready'} · {who} approved",
                                 f"{who} approved"))
            continue
        for e in quiet:
            who = priority.who(e["actor"], nick)
            said = fyi.strip_footer(e.get("body") or "")
            if said:
                line = comment_kind.summary(said, 60)
                out.append(_fyi_item(fyi.APPROVED, pr, f"{who} approved {key}: “{line}”",
                                     f"{who} approved: “{line}”", who=e["actor"]))
            else:
                out.append(_fyi_item(fyi.APPROVED, pr, f"{who} approved {key}, no comment",
                                     f"{who} approved, no comment", who=e["actor"]))
    return out


def owed_fyis(st: dict, cfg: dict, me: str, tok: str, nick: dict[str, str],
              now_iso: str) -> list[dict]:
    """FYIs for reviews you owed that stopped being owed without you: the PR merged or
    closed, or you were removed as a reviewer (popups.review_outcome). Reads the
    reviews you owe from the menu's cached triage (review/auto_draft.py
    classify_owed), once per new fetch, and keeps the last set in `st["owed"]` (url ->
    {since, title, team}); the first look only records it. One GraphQL call reads the
    PRs that left the set. A GitHub error leaves the set as it was, to retry next tick.
    A teammate's PR (`team`, triage/priority.py team_pr) never requested you, so for it
    only the PR closing counts: leaving the set otherwise (approvals in, a change
    request waiting on the author) is no news."""
    from review import auto_draft
    cache, _ = auto_draft.cached_triage()
    stamp = cache.get("fetched_at")
    if not stamp or stamp == st.get("owed_fetched_at") or "reviews" not in cache:
        return []
    now_dt = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
    owed_now = {e["url"].rstrip("/"): e
                for e in auto_draft.classify_owed(cache, cfg, [], nick, now_dt, None)}
    before = st.get("owed")
    vanished = {u: v for u, v in (before or {}).items() if u not in owed_now}
    live = {}
    if vanished:
        try:
            live = gh.review_states(list(vanished), me, tok)
        except gh.GhError as exc:
            print(f"fyi: couldn't read the reviews no longer owed: {str(exc)[:200]}", flush=True)
            return []
    st["owed_fetched_at"] = stamp
    st["owed"] = {u: {**((before or {}).get(u) or {"since": now_iso, "title": e.get("title") or ""}),
                      "team": bool((e.get("st") or {}).get("team_ask"))}
                  for u, e in owed_now.items()}
    out = []
    for url, v in vanished.items():
        outcome = popups.review_outcome(live.get(url), v.get("since") or "", bool(v.get("team")))
        if not outcome or outcome[0] == "reviewed":
            continue
        parts = url.split("/")
        pr = {"url": url, "repo": parts[-3], "number": int(parts[-1]), "title": v.get("title") or ""}
        key = priority.ticket(pr["title"], url)
        out.append(_fyi_item(fyi.NOT_OWED, pr, f"Review no longer needed: {key} · {outcome[1]}",
                             f"Review no longer needed: {outcome[1]}"))
    return out


def _refetch_menu() -> None:
    """Start the menu's background fetch now (unless one is running), so a row whose
    popup was just withdrawn leaves the menu in the same minute."""
    from review import auto_draft
    auto_draft.refresh_triage()


def plan_answers(detail: dict[str, dict], groups_now: dict[str, dict], jobs: list[dict],
                 fix_jobs: list[dict], now: str) -> tuple[list[dict], list[tuple[str, str]]]:
    """(answer jobs to queue, (job id, why) to clear) for your PRs classified this tick
    (`groups_now` carries each one's asks): a reply draft for each comment newly waiting
    on you that no auto-fix is working on, and clearing for each whose comment no longer
    waits on you (watcher/followup.py)."""
    new, stale = [], []
    for pid, g in groups_now.items():
        pr = detail.get(pid)
        if not pr or pr["kind"] != "mine":
            continue
        asks = g.get("asks") or []
        fixing = {j.get("thread_id") for j in fix_jobs
                  if (j.get("pr") or {}).get("id") == pid and j.get("status") in UNFINISHED}
        roots = {t["id"]: (t["comments"][0]["id"] if t.get("comments") else None)
                 for t in pr.get("threads") or []}
        for ask in followup.answers_to_queue(pr, asks, jobs, fixing):
            new.append(followup.answer_job(ev._pr_ref(pr), ask, roots.get(ask["thread_id"]), now))
        stale += followup.stale_answers(pid, asks, jobs)
    return new, stale


def drafts_pass(cfg: dict, dry_run: bool = False, **kw) -> list[dict]:
    """The review-request pass: while `[review] auto_draft` is on, the automatic
    drafts (review/auto_draft.py tick), whose popups come with each draft; while it's
    off, a popup for each new review you owe, with no draft (auto_draft.announce). A
    failure is logged and never stops the watcher."""
    from review import auto_draft
    log = lambda m: print(m, flush=True)  # noqa: E731
    try:
        if auto_draft.enabled(cfg):
            return auto_draft.tick(cfg, dry_run, log=log, **kw)
        return auto_draft.announce(cfg, dry_run, log=log)
    except Exception as exc:  # noqa: BLE001
        print(f"drafts: the pass failed: {str(exc)[:200]}", flush=True)
        return []


def autofix_candidates(detail: dict[str, dict], prev: dict, ctx: ev.Ctx,
                       cfg: dict) -> list[tuple[dict, dict]]:
    """(PR, thread) for each thread a nit or suggestion opened on your PRs this tick
    (events.opened_threads, autofix.candidates); none while `[autofix] enabled` is off."""
    if not cfg["autofix"]["enabled"]:
        return []
    return [(pr, t) for pid, pr in detail.items() if pr["kind"] == "mine"
            for t in autofix.candidates(ev.opened_threads(pr, prev.get(pid), ctx),
                                        cfg["autofix"]["categories"])]


SETTLE_WAIT = 120   # seconds `settle` waits for a running tick to finish


def settle(cfg: dict, wait: float = SETTLE_WAIT, sleep=time.sleep) -> int:
    """One tick right after a menu or page action (Approve, Send reply, Dismiss), so the
    popup for what you just did is withdrawn, and the menu row updated, within seconds
    instead of at the next scheduled tick. The tick does the deciding: it re-reads the
    PR, clears the follow-ups you answered, and withdraws the popup only when nothing
    is left on you (`settle_popups`); a PR that still needs you keeps it.

    A tick already running may have read the PR before the action, so this waits for
    it to finish (up to `wait` seconds) and then runs its own. If a scheduled tick
    takes the lock in between, that tick started after the action and does the same."""
    deadline = time.time() + wait
    while (held := state.lock()) is None:
        if time.time() > deadline:
            return 0
        sleep(1)
    held.close()
    return tick(cfg)


FETCH_WAIT = 120   # seconds `reviewed` waits for a menu fetch already running


def reviewed(url: str, event: str, cfg: dict, sleep=time.sleep) -> int:
    """Bring the menu and Notification Center in step with a review just posted from a
    draft page: the row leaves the reviews you owe at once, the menu refetches, and
    `settle` withdraws the PR's popup. A fetch already running may have read the PR before
    the review and would put the row back, so this waits for it and marks the row again."""
    import swiftbar_plugin as menu
    if menu.mark_reviewed(url, event):
        _refresh_menu(cfg)
    deadline = time.time() + FETCH_WAIT
    if menu.is_fetching():
        while menu.is_fetching() and time.time() < deadline:
            sleep(1)
        if menu.mark_reviewed(url, event):
            _refresh_menu(cfg)
    _refetch_menu()
    return settle(cfg)


def settle_soon(popen=subprocess.Popen, args: tuple = ("settle",)) -> None:
    """Start `settle` (or `args`, such as `reviewed`) detached, logging to LOG, so the
    menu action returns at once."""
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as log:
        popen([sys.executable, "-m", "watcher", *args], cwd=str(Path(__file__).resolve().parent.parent),
              stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
              start_new_session=True)


def _refresh_menu(cfg: dict) -> None:
    subprocess.run(["open", "-g", f"swiftbar://refreshplugin?name={cfg['notify']['swiftbar_plugin']}"],
                   capture_output=True)


def status(cfg: dict) -> int:
    st = state.load()
    jobs = followup.all_jobs()
    counts: dict[str, int] = {}
    for j in jobs:
        counts[j["status"]] = counts.get(j["status"], 0) + 1
    print(json.dumps({
        "seeded_at": st["seeded_at"], "last_ok_at": st["last_ok_at"],
        "backoff": st["backoff"], "rate": st["rate"],
        "prs_tracked": len(st["prs"]),
        "threads_armed": sum(len(p.get("threads", {})) for p in st["prs"].values()),
        "followups": counts,
        "autofixes": {s: sum(1 for j in autofix.all_jobs() if j["status"] == s)
                      for s in sorted({j["status"] for j in autofix.all_jobs()})},
        "autofix_enabled": cfg["autofix"]["enabled"], "autofix_dry_run": cfg["autofix"]["dry_run"],
        "auto_draft": cfg["review"]["auto_draft"],
        "drafts": _draft_counts(),
        "launchd_loaded": subprocess.run(["launchctl", "print", f"gui/{_uid()}/{LABEL}"],
                                         capture_output=True).returncode == 0,
    }, indent=2))
    return 0


def _draft_counts() -> dict[str, int]:
    from review import auto_draft
    out: dict[str, int] = {}
    for job in auto_draft.all_jobs().values():
        out[job.get("status") or "?"] = out.get(job.get("status") or "?", 0) + 1
    return out


def _uid() -> int:
    import os
    return os.getuid()


def install(cfg: dict) -> int:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    plist = {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, "-m", "watcher", "tick"],
        "WorkingDirectory": str(settings.REPO_DIR),
        "StartInterval": int(cfg["watcher"]["poll_interval"]),
        "RunAtLoad": True,
        "Nice": 5,
        "StandardOutPath": str(LOG),
        "StandardErrorPath": str(LOG),
        "EnvironmentVariables": {
            "PATH": f"{Path('~/.local/bin').expanduser()}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        },
    }
    lessons = {
        "Label": LESSONS_LABEL,
        "ProgramArguments": [sys.executable, str(settings.REPO_DIR / "review" / "harvest_lessons.py"),
                             "--apply"],
        "WorkingDirectory": str(settings.REPO_DIR),
        "StartCalendarInterval": {"Weekday": 1, "Hour": 7, "Minute": 0},
        "Nice": 10,
        "StandardOutPath": str(LESSONS_LOG),
        "StandardErrorPath": str(LESSONS_LOG),
        "EnvironmentVariables": plist["EnvironmentVariables"],
    }
    rc = 0
    for label, path, body in ((LABEL, PLIST, plist), (LESSONS_LABEL, LESSONS_PLIST, lessons)):
        path.write_bytes(plistlib.dumps(body))
        subprocess.run(["launchctl", "bootout", f"gui/{_uid()}/{label}"], capture_output=True)
        proc = subprocess.run(["launchctl", "bootstrap", f"gui/{_uid()}", str(path)],
                              capture_output=True, text=True)
        print(f"wrote {path}; launchctl bootstrap exit {proc.returncode} {proc.stderr.strip()}")
        rc = rc or proc.returncode
    return rc


def notify_test(cfg: dict, withdraw_after: int = 0) -> int:
    """A red popup, then a yellow one, each in its style and with its sound, so you can
    see and hear both. With `withdraw_after`, both are withdrawn that many seconds
    later, as a resolved item's popup would be."""
    groups = []
    for color, title, body in (
            ("red", "🔴 ABC-123 · Test: someone answered your blocking comment",
             "Red: needs you now. This one stays until you close it."),
            ("yellow", "🟡 ABC-124 · Test: someone answered your nit",
             "Yellow: act soon. It slides away, with the softer chime.")):
        group = f"pr-digest-test-{color}"
        style = notify.popup(color, title, "Test notification from the PR watcher", body, cfg,
                             group=group)
        print(f"sent {color} as {'an alert' if style == 'alert' else 'a banner'} ({group})")
        groups.append(group)
        time.sleep(2)
    if not notify.alert_notifier():
        print("The alert app isn't installed, so red went through SwiftBar and can't be "
              "withdrawn. Build it with: bin/watcher alert-app")
    if withdraw_after:
        time.sleep(withdraw_after)
        for group in groups:
            notify.withdraw(group)
        print(f"withdrew both after {withdraw_after}s")
    return 0


def alert_app(cfg: dict) -> int:
    """Build the alert app (notify.install_alert_app), then send one alert through it
    so macOS asks to allow its notifications."""
    try:
        path = notify.install_alert_app()
    except (OSError, RuntimeError) as exc:
        print(f"couldn't build the alert app: {exc}", file=sys.stderr)
        return 1
    print(f"built {path}")
    notify.alert("🔴 PR Digest Alerts is set up", "Red PR notifications come from this app",
                 "Allow its notifications, and keep its style on Alerts in System Settings → "
                 "Notifications → PR Digest Alerts.", plugin=cfg["notify"]["swiftbar_plugin"],
                 group="pr-digest-alert-app", **notify.sound_options(cfg))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="watcher")
    sub = parser.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("tick")
    t.add_argument("--dry-run", action="store_true")
    t.add_argument("--since", help="with --dry-run: replay this window, e.g. 24h")
    sub.add_parser("status")
    hi = sub.add_parser("history", help="everything recorded on a PR, oldest first")
    hi.add_argument("pr", help="<repo>#<n>")
    sub.add_parser("settle", help="one tick after a menu action, once a running tick ends")
    rv = sub.add_parser("reviewed", help="update the menu and popups after a draft page posts")
    rv.add_argument("url")
    rv.add_argument("event", choices=("APPROVE", "REQUEST_CHANGES", "COMMENT"))
    nt = sub.add_parser("notify-test")
    nt.add_argument("--withdraw-after", type=int, default=0, metavar="SECONDS",
                    help="withdraw both test popups this many seconds later")
    sub.add_parser("alert-app")
    sub.add_parser("shadow-report", help="what the automation would have done vs what you did")
    sub.add_parser("install")
    for name in ("dismiss", "followup-run"):
        sub.add_parser(name).add_argument("job")
    po = sub.add_parser("post", help="post a drafted reply (the draft page's Send reply)")
    po.add_argument("job")
    po.add_argument("--expect", default="", metavar="SHA256",
                    help="post only if the reply's text still hashes to this")
    ap = sub.add_parser("approve", help="approve someone else's PR (the menu's Approve)")
    ap.add_argument("pr", help="the PR's GraphQL node id")
    ap.add_argument("head", help="the head commit the menu showed as ready")
    ap.add_argument("--verb", default="", choices=("", "approve", "reapprove"),
                    help="post only if the approval's verb is still this (the page's)")
    au = sub.add_parser("autosettle", help="which responses would settle without you "
                        "(watcher/settle.py); read-only, --dry-run only")
    au.add_argument("--dry-run", action="store_true", help="required: the live mode isn't built")
    au.add_argument("--only", help="evaluate this PR url only")
    au.add_argument("--out", help="write the markdown report here instead of printing it")
    au.add_argument("--no-claude", action="store_true", help="skip every Claude run")
    d = sub.add_parser("drafts")
    d.add_argument("--dry-run", action="store_true", help="say what it would do; change nothing")
    d.add_argument("--limit", type=int, help="start at most this many drafts or updates")
    d.add_argument("--only", help="act on this PR url only")
    d.add_argument("--print-popups", action="store_true",
                   help="print the notifications instead of sending them")
    sub.add_parser("draft-run").add_argument("job", help="<repo>#<n>")
    sub.add_parser("rollup-run").add_argument("key", help="the story's ticket key")
    rp = sub.add_parser("reapprove", help="post a settle check's proposed re-approval "
                        "(the follow-up page's Re-approve)")
    rp.add_argument("job", help="the settle check's job id")
    rp.add_argument("--expect", required=True, help="sha256 of the text the page showed")
    a = sub.add_parser("autofix-run")
    a.add_argument("job", help="a job id, or (with --dry-run) a review comment link")
    a.add_argument("--dry-run", action="store_true",
                   help="assess, edit, scope-check and validate, then stop and print")
    args = parser.parse_args(argv)

    cfg = settings.load()
    if not cfg["me"]:
        print("Set `me` in ~/.config/pr-digest/config.toml", file=sys.stderr)
        return 2
    if args.cmd == "tick":
        if args.since and not args.dry_run:
            parser.error("--since only works with --dry-run")
        return tick(cfg, args.dry_run, args.since)
    if args.cmd == "status":
        return status(cfg)
    if args.cmd == "history":
        repo, _, number = args.pr.partition("#")
        if not number.isdigit():
            parser.error("give the PR as <repo>#<n>")
        for e in history.load(repo, int(number)):
            to = f" (to {e['to']})" if e.get("to") else ""
            print(f"{history._when(e['at'])}  {e['actor'] or '?'}  {e['kind']}{to}  {' '.join(e['text'].split())}  {e['url']}")
        return 0
    if args.cmd == "autosettle":
        from watcher import settle as autosettle
        return autosettle.main(args, cfg)
    if args.cmd == "settle":
        return settle(cfg)
    if args.cmd == "reviewed":
        return reviewed(args.url, args.event, cfg)
    if args.cmd == "notify-test":
        return notify_test(cfg, args.withdraw_after)
    if args.cmd == "shadow-report":
        from watcher import shadow
        out = shadow.write_report()
        print(out.read_text())
        print(f"(written to {out})")
        return 0
    if args.cmd == "alert-app":
        return alert_app(cfg)
    if args.cmd == "install":
        return install(cfg)
    if args.cmd == "post":
        rc = followup.post(args.job, args.expect)
        _refresh_menu(cfg)
        settle_soon()
        return rc
    if args.cmd == "dismiss":
        # One job id, or several joined by commas (a PR's row dismisses all its jobs).
        rc = max(followup.dismiss(jid) for jid in args.job.split(",") if jid)
        _refresh_menu(cfg)
        settle_soon()
        return rc
    if args.cmd == "approve":
        rc = followup.approve(args.pr, args.head, cfg, args.verb)
        _refresh_menu(cfg)
        settle_soon()
        return rc
    if args.cmd == "followup-run":
        rc = followup.run(args.job, cfg)
        _refresh_menu(cfg)
        return rc
    if args.cmd == "drafts":
        from review import auto_draft
        if not auto_draft.enabled(cfg):
            print("[review] auto_draft is off (or reviewer_agent is empty)", file=sys.stderr)
            return 2
        deliver = None
        if args.print_popups:
            deliver = lambda ns: auto_draft.notify_reviews(ns, cfg, dry_run=True)  # noqa: E731
        auto_draft.tick(cfg, args.dry_run, limit=args.limit, only=args.only, deliver=deliver)
        if not args.dry_run:
            _refresh_menu(cfg)
        return 0
    if args.cmd == "draft-run":
        from review import auto_draft
        rc = auto_draft.run_job(args.job, cfg)
        # Send the review's notification now rather than at the next tick, unless a
        # tick holds the lock (it sends it then), so the row and the popup arrive together.
        job = auto_draft.load_job(args.job)
        if job and state.lock() is not None:
            drafts_pass(cfg, only=job["pr"]["url"])
        _refresh_menu(cfg)
        return rc
    if args.cmd == "reapprove":
        rc = followup.post_reapproval(args.job, args.expect, cfg)
        _refresh_menu(cfg)
        settle_soon()
        return rc
    if args.cmd == "rollup-run":
        from review import story_rollup
        rc = story_rollup.run(args.key, cfg)
        _refresh_menu(cfg)
        return rc
    if args.cmd == "autofix-run":
        rc = autofix.run_command(args.job, cfg, args.dry_run)
        if not args.dry_run:
            _refresh_menu(cfg)
        return rc
    return 2


if __name__ == "__main__":
    sys.exit(main())
