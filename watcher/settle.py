"""Which responses to your review comments could settle without you: a read-only dry run.

    bin/watcher autosettle --dry-run [--only <PR url>] [--out <file.md>] [--no-claude]

Nothing here posts, resolves, pushes or commits. It reads every open PR the watcher
tracks and sorts it into these groups:

  Would auto-approve   someone else's PR you approved on an older commit, where every
                       ask of yours is done exactly as asked (a nit may be left undone or
                       done another way, `ask_clear`), nothing else changed in the
                       author's commits since your approval, and the re-approval rails
                       (followup.reapproval_blockers) all hold.
  Would auto-implement a comment waiting on you on your own PR that the auto-fix
                       assessment (watcher/autofix.py ASSESS_PROMPT, `decide`) would fix:
                       Claude agrees, the change is mechanical, and its effort is at
                       most `[autofix] max_effort`.
  Would clear          a reviewer's acknowledgement-only reply on your own PR ("thanks",
                       "sounds good"): nothing to answer.
  Would stay quiet     someone else's PR whose author answered your top-level comments
                       (pushed or replied) with no re-approval in play (`response_base`),
                       where the settle check finds nothing that needs you: the watcher
                       gives it no row and no popup.
  Needs you            everything else, each with why.

On others' PRs an ask is any unresolved review thread with a comment of yours, a thread
from the reviewed commit that someone else resolved, and any top-level comment or review body of yours; Claude says which ones ask for something.
One headless Claude run per PR (`APPROVE_PROMPT`) classifies each ask's response as
done / agreed_pending / deferred / pushback / question / partial / different / ack /
none, and lists every change in the author's commits since your approval that isn't one
of your asks or a direct test or doc for one. Commits from the base branch are left out
of that diff (`author_commits`), so a main merge alone never holds a PR.

An ask someone mentions a follow-up for counts as handled only when a reply links the
ticket and the ask isn't blocking, or this PR makes the change (watcher/standing.py). A PR whose branch was rebased since your approval is held: the new commits can't be
told apart from the old ones.

On your own PRs the assessment runs in a throwaway worktree at the PR's head under
state/settle-worktrees/, removed afterwards. An auto-fix job that already assessed the
same comment (watcher/autofix.py `assessment`) is reused instead of a new run.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import claude_run  # noqa: E402
import gitfetch  # noqa: E402
import settings  # noqa: E402
from watcher import followup, standing  # noqa: E402

RESPONSES = followup.RESPONSES
DIFF_LIMIT = 80_000
DESCRIPTION_LIMIT = 8_000
WORKERS = 3
WORKTREES = settings.STATE_DIR / "settle-worktrees"
def is_ack(body: str) -> bool:
    """A reply that only thanks or agrees, asking nothing (triage/priority.py is_ack)."""
    from triage import priority
    return priority.is_ack(body)


# --- others' PRs: your asks and whether they settled ---------------------------------


def my_decision(snap: dict, me: str) -> dict | None:
    """Your latest APPROVED / CHANGES_REQUESTED / DISMISSED review, or None."""
    decisions = [r for r in snap["reviews"] if r["author"] == me
                 and r["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")]
    return decisions[-1] if decisions else None


def approval_candidate(snap: dict, me: str, last_push_required: bool = False) -> dict | None:
    """Your approval when the PR is someone else's, open, your latest decision is an
    approval given on an older commit, and a re-approval would mean something: your
    review was requested again since, or the repo only counts an approval of the latest
    push (`last_push_required`, triage/mine.py). Otherwise your approval still stands and
    re-approving would only be noise. None when it isn't a candidate."""
    from watcher import events
    if snap.get("kind") == "mine" or snap.get("author") == me or snap.get("state") != "OPEN":
        return None
    d = my_decision(snap, me)
    if not d or d["state"] != "APPROVED" or not d.get("commit") or d["commit"] == snap["head"]:
        return None
    return d if events.pending_rerequest(snap, me) or last_push_required else None


def response_base(snap: dict, me: str) -> str | None:
    """The commit your latest review saw, when the watcher would start a settle check on
    the PR for the author's response to your top-level comments (watcher/events.py
    `_diff_asks`): someone else's open PR, no change request of yours standing, at least
    one top-level comment or review body of yours, and since your latest touch the author
    pushed or answered at the top level. None otherwise, and for an approval candidate,
    which `approval_candidate` covers. Unlike the watcher it doesn't check that a push
    holds real work, so a main merge alone still counts here."""
    from watcher import events
    if snap.get("kind") == "mine" or snap.get("author") == me or snap.get("state") != "OPEN":
        return None
    if events.standing_change_request(snap, me) or not events.top_level_asks(snap, me):
        return None
    mine = [r for r in snap["reviews"] if r["author"] == me and r["state"] != "PENDING"]
    latest = max(mine, key=lambda r: r.get("submitted_at") or "", default=None)
    base = (latest or {}).get("commit") or ""
    if not base:
        return None
    since = events.my_last_touch(snap, me)
    if base == snap["head"] and not events._ask_responses(snap, me, since):
        return None
    return base


def top_level_asks(snap: dict, me: str) -> list[dict]:
    """Your top-level PR comments and review bodies (watcher/events.py top_level_asks)."""
    from watcher import events
    return events.top_level_asks(snap, me)


def thread_kind(thread: dict, me: str) -> str:
    """The kind (triage/comment_kind.py) of your comment that opened your side of a
    thread, or "blocking" when any of your comments in it blocks."""
    from triage import comment_kind
    from watcher import events
    if events.thread_blocking(thread, me):
        return "blocking"
    return comment_kind.kind(next(c["body"] for c in thread["comments"] if c["author"] == me))


def my_asks(snap: dict, me: str, base: str = "") -> list[dict]:
    """Every ask of yours on the PR, each with an id the prompt and the result share:
    I<n> for a thread with your comment, T<n> for a top-level comment or review body.
    A resolved thread counts only when someone else resolved it and you opened it on
    `base` (the commit your review saw): resolving it yourself means you're satisfied."""
    asks = []
    for t in snap["threads"]:
        mine = [c for c in t["comments"] if c["author"] == me]
        if not mine:
            continue
        if t["resolved"] and (not base or t.get("resolved_by") in (None, "", me)
                              or mine[0].get("original_commit") != base):
            continue
        last = mine[-1]
        later = t["comments"][t["comments"].index(last) + 1:]
        asks.append({"id": f"I{len(asks) + 1}", "where": "inline", "thread_id": t["id"],
                     "arm_id": last["id"], "path": t.get("path") or "",
                     "line": t.get("line") or t.get("original_line"), "url": last.get("url") or "",
                     "at": last.get("created_at") or "", "body": last["body"],
                     "resolved": bool(t["resolved"]), "kind": thread_kind(t, me),
                     "later": [{"author": c["author"], "body": c["body"]} for c in later
                               if not c["is_bot"]]})
    n = 0
    for a in top_level_asks(snap, me):
        n += 1
        asks.append({"id": f"T{n}", "where": "top-level", **a, "later": []})
    return asks


def replies_to(ask: dict, snap: dict) -> list[str]:
    """What people wrote in answer to an ask: its thread after the opening comment, or
    for a top-level ask, everything written on the PR after it."""
    if ask["where"] == "inline":
        thread = next((t for t in snap["threads"] if t["id"] == ask["thread_id"]), None)
        return [c["body"] for c in (thread or {"comments": []})["comments"][1:]
                if not c["is_bot"]]
    later = [(c.get("created_at") or "", c) for c in snap["issue_comments"]]
    later += [(r.get("submitted_at") or "", r) for r in snap["reviews"]]
    later += [(c.get("created_at") or "", c) for t in snap["threads"] for c in t["comments"][1:]]
    return [c.get("body") or "" for at, c in later if at > ask["at"] and not c["is_bot"]]


def verify_followups(asks: list[dict], result: dict, snap: dict) -> None:
    """Settle each verdict's `followup` against the replies themselves, in place."""
    for a in asks:
        v = result["asks"].get(a["id"])
        if v:
            v["followup"] = standing.verify(v, replies_to(a, snap), snap.get("title") or "")


def credit_changes(result: dict, snap: dict, me: str) -> None:
    """Set `by` on each change (watcher/standing.py askers) from the author's replies in
    other people's threads, in place. Bots don't count as reviewers."""
    replies = [{"to": t["comments"][0]["author"], "text": c["body"], "url": t["comments"][0].get("url") or ""}
               for t in snap["threads"] if t["comments"] and not t["comments"][0]["is_bot"]
               and t["comments"][0]["author"] not in (me, snap["author"])
               for c in t["comments"][1:] if c["author"] == snap["author"]]
    for b in result["beyond"]:
        b["by"] = standing.askers(b, replies)


def others_since(snap: dict, me: str, since: str) -> list[dict]:
    """Top-level comments and review bodies by others (not bots) since `since`."""
    items = [{"author": c["author"], "at": c.get("created_at") or "", "url": c.get("url") or "",
              "body": c["body"]} for c in snap["issue_comments"]
             if c["author"] != me and not c["is_bot"] and (c.get("created_at") or "") > since]
    items += [{"author": r["author"], "at": r.get("submitted_at") or "", "url": r.get("url") or "",
               "body": r.get("body") or ""} for r in snap["reviews"]
              if r["author"] != me and not r["is_bot"] and (r.get("body") or "").strip()
              and (r.get("submitted_at") or "") > since]
    return sorted(items, key=lambda i: i["at"])


APPROVE_PROMPT = """@{me} {reviewed} a coworker's pull request at commit {approved_short}. The
author has responded since. Decide, for each of @{me}'s comments below, whether it asks for
something and how the author responded, then check whether the author's new commits
change anything @{me} didn't ask for. Change nothing yourself.

PR: avetta/{repo}#{number} — {title}
PR author: @{author}

The PR description as it reads now (may be cut off):
---
{description}
---

@{me}'s comments:
{asks}

Top-level comments and review bodies from others since then, in order:
{others}

The author's commits since then ({approved_short}..{head_short}), with merges and the
base branch's own commits left out:
{commits}

Their diff (may be cut off):
```diff
{diff}
```

The clone is at {clone}. You may read more with `git -C {clone} show|log|diff`.

For each comment, by its id:
- "asks": true when it asks the author to change or answer something; false for an FYI,
  praise, or a note that only accompanies an approval.
- "response": one of "done" (the commits do it, replied to or not), "agreed_pending" (the
  author agreed, but no commit does it yet), "deferred" (moved to a follow-up; put the
  ticket key in "note"), "pushback" (declined or argued), "question" (the author asked
  something back), "partial" (part of it is done), "different" (the code change itself
  differs from what was asked), "ack" (only thanks or agreement, with nothing asked still
  open), "none" (no response yet). For a comment that asks for nothing, use "none".
  Judge the code change, not the timing: a change @{me} said could wait for a follow-up,
  made in this PR as described, is "done". A request to edit the PR description is judged
  against the description above, not the commits: "done" when it now says what was asked.
  A comment that names an outcome it would accept ("if product is fine with X, the code
  can stay as it is") is "done", with "exactly" true, when the author reports that
  outcome, even if a change the comment also suggested wasn't made.
- "exactly": true only when "response" is "done" and the commits do exactly what was
  asked, as it was asked.
- "broken": true only when a change the author made for this comment is wrong: it
  introduces a bug, breaks behavior it shouldn't touch, or doesn't do what the change
  itself sets out to do. Not making the change, making part of it, or making it a
  different way that works is not broken. Say what is wrong in "note".
- "optional": true when everything the comment asks for is {nit}. false when any part
  of it is more than that, whatever label the comment carries.
- {followup_rule} A comment with a follow-up mentioned has "asks" true.
- "title": what the comment is about, in at most 6 plain words.
- "evidence": the fixing commit's short sha and file:line, or "".
- "note": one plain line for @{me}. For a pushback or a question, what the author said.
- "analysis": your own judgment of the author's answer, for a comment that isn't "optional"
  and whose response is "partial", "different" or "pushback", or "done" but not "exactly",
  or whose change is "broken". @{me} decides from it whether to approve. In 2 to 5 plain
  sentences: whether the problem the comment raised is really solved, what the author's
  way does differently and what that costs, and any case it misses. Read the changed code
  and what calls it in the clone first; don't take the author's word for it, and say what
  you couldn't check. For any other comment, "".
- "recommend": with an analysis, "accept" when the answer is good enough to approve as it
  is, or "ask" when @{me} should ask for something more (the analysis then ends by saying
  exactly what). Without one, "".

A review body that only introduces or counts @{me}'s inline comments, without asking for
anything they don't, has "asks" false: the inline comments are judged on their own.

Then "beyond": every change in the author's commits above that is neither one of
@{me}'s asks nor a test or doc written directly for one. Include changes made for another
reviewer's comment, naming that reviewer in "why". Leave out formatting that comes with
an ask's own edit. An empty list means the commits only do what @{me} asked. When you
list a change that does serve one of @{me}'s asks after all, put that ask's id in "for";
otherwise "for" is "". "commits" lists the short sha of every commit that makes the change.

Output ONLY a JSON object, no prose, no code fences:
{{"asks": [{{"id": "I1", "asks": true, "response": "done", "exactly": true,
            "broken": false, "optional": false, "followup": "none", "ticket": "",
            "title": "...", "evidence": "abc1234 Foo.scala:12", "note": "...",
            "analysis": "", "recommend": ""}}],
  "beyond": [{{"files": ["..."], "what": "...", "why": "...", "for": "", "commits": ["abc1234"]}}],
  "summary": "<one line: where this PR stands for @{me}>"}}
"""


def _ask_text(a: dict) -> str:
    where = (f"inline on {a['path']}" + (f":{a['line']}" if a.get("line") else "")
             if a["where"] == "inline" else "a top-level comment or review body")
    later = "".join(f"\n  later in the thread, @{c['author']}: {c['body'][:1500]}"
                    for c in a.get("later") or [])
    where += ", in a thread since resolved" if a.get("resolved") else ""
    return f"[{a['id']}] {where} ({a['url']}), {a['at']}:\n---\n{a['body'][:3000]}\n---{later}"


def author_commits(clone: Path, number: int, base_ref: str, arm: str, head: str) -> dict:
    """The author's own commits between your approved commit and the head, without
    merges or the base branch's commits: {"rebased", "commits", "diff"}. Raises
    RuntimeError when the commits can't be read or the base branch can't be fetched."""
    gitfetch.fetch(clone, f"pull/{number}/head")
    gitfetch.fetch_branch(clone, base_ref)
    for sha in (arm, head):
        if not followup._has_commit(clone, sha):
            gitfetch.fetch(clone, sha)
        if not followup._has_commit(clone, sha):
            raise RuntimeError(f"couldn't fetch {sha[:8]} into {clone}")
    rebased = followup._git(clone, "merge-base", "--is-ancestor", arm, head).returncode == 1
    if rebased:
        return {"rebased": True, "commits": "", "diff": ""}
    rng = [f"{arm}..{head}", "--no-merges", "--not", f"origin/{base_ref}"]
    commits = followup._git_out(clone, "log", "--format=%h %an: %s", "--stat=120", *rng).strip()
    diff = followup._git_out(clone, "log", "-p", "--format=commit %h %an: %s", *rng)
    shas = followup._git_out(clone, "log", "--format=%H", *rng).split()
    base_merges = len(followup._git_out(clone, "log", "--merges", "--format=%H",
                                        f"{arm}..{head}").split())
    return {"rebased": False, "commits": commits, "diff": diff, "shas": shas,
            "base_merges": base_merges}


_MERGED_PR = re.compile(r"^[0-9a-f]{7,40} [^:\n]*: .*\(#(\d+)\)\s*$", re.M)


def merged_prs(commits: str) -> list[int]:
    """PR numbers that `author_commits`' log names as merged into the branch: a commit
    headline ending "(#<n>)", the way GitHub titles a squash merge. In order, once each."""
    return list(dict.fromkeys(int(n) for n in _MERGED_PR.findall(commits or "")))


def own_commits(shas: list[str], merged: list[dict]) -> list[str]:
    """The commits in `shas` (author_commits' non-merge commits since your approval)
    that the author wrote: every one that isn't GitHub's own squash or merge commit of
    a merged PR that its reviewers approved (`merged`, followup.merged_pr_info). A
    commit with the same title but another sha was squashed or edited by hand, so it
    counts as the author's. Pure."""
    reviewed = {m["merge_commit"] for m in merged if m.get("approved") and m.get("merge_commit")}
    return [s for s in shas if s not in reviewed]


def parse_approve_result(text: str, ids: list[str]) -> dict:
    data = claude_run.json_object(text)
    asks = {}
    for a in data.get("asks") or []:
        if isinstance(a, dict) and a.get("id") in ids:
            response = a.get("response") if a.get("response") in RESPONSES else "none"
            broken = a.get("broken") is True
            asks[a["id"]] = {"asks": a.get("asks") is not False, "response": response,
                             "exactly": a.get("exactly") is True and response == "done"
                             and not broken, "broken": broken,
                             "optional": (a["optional"] if isinstance(a.get("optional"), bool)
                                          else None),
                             "followup": a.get("followup"),
                             "ticket": str(a.get("ticket") or "").strip(),
                             "title": str(a.get("title") or "").strip()[:60],
                             "evidence": str(a.get("evidence") or ""),
                             "note": str(a.get("note") or "").strip(),
                             "analysis": str(a.get("analysis") or "").strip(),
                             "recommend": (a["recommend"] if a.get("recommend") in
                                           ("accept", "ask") else "")}
    missing = [i for i in ids if i not in asks]
    if missing:
        raise ValueError(f"no verdict for {', '.join(missing)}")
    beyond = [b for b in data.get("beyond") or [] if isinstance(b, dict)]
    return {"asks": asks, "beyond": beyond, "summary": str(data.get("summary") or "").strip()}


def ask_settled(ask: dict, verdict: dict) -> bool:
    """Whether an ask needs nothing more from you: it asked for nothing, was done
    exactly as asked, or (when not blocking) was deferred to a ticket a reply links. A
    change made for it that is wrong (`broken`) never settles it, and neither does a
    follow-up with no linked ticket or one the author says isn't needed."""
    from triage import comment_kind, priority
    if verdict.get("broken"):
        return False
    left = standing.followup_of(verdict)
    if left in ("open", "not_needed"):
        return False
    if not verdict["asks"]:
        return True
    if verdict["response"] == "done" and verdict["exactly"]:
        return True
    if left == "linked" and verdict["response"] in ("deferred", "done", "agreed_pending", "ack"):
        return not priority.is_blocking(comment_kind.kind(ask["body"]), None)
    return False


def ask_clear(ask: dict, verdict: dict) -> bool:
    """Whether an ask stands in the way of nothing: it settled (`ask_settled`), or it is
    a nit (followup.is_optional) the author left undone or did another way, with no
    question to you and nothing wrong in what they changed. A nit can be ignored, so it
    never holds a re-approval or puts the PR in front of you, unless someone mentioned a
    follow-up for it that is still open or was declined."""
    if ask_settled(ask, verdict):
        return True
    if standing.followup_of(verdict) in ("open", "not_needed"):
        return False
    return (followup.is_optional(ask["body"], verdict.get("optional"))
            and not followup.ask_needs_you(verdict["response"], True,
                                           bool(verdict.get("broken"))))


def route_approval(snap: dict, me: str, asks: list[dict], result: dict | None,
                   rebased: bool, no_new_commits: bool,
                   merges_only: bool = False) -> tuple[str, list[str]]:
    """("approve" | "hold", reasons). Pure. `result` is parse_approve_result's, None
    when no Claude run was needed (no asks and no new commits of the author's).
    `merges_only`: you were re-requested and every commit since your approval is a merge
    (the base branch, or a PR its own reviewers approved), so with no ask of yours open
    there is nothing for you to judge, and the re-request is answered by re-approving."""
    if rebased:
        return "hold", ["the branch was rebased since your approval, so the new commits "
                        "can't be told apart"]
    why = []
    verdicts = (result or {}).get("asks") or {}
    settled_threads = []
    for a in asks:
        v = verdicts.get(a["id"])
        if v is None:
            why.append(f"{a['id']}: no verdict")
            continue
        if ask_clear(a, v):
            if a["where"] == "inline":
                settled_threads.append(a)
            continue
        why.append(f"{a['id']} ({a['where']}): {v['response'].replace('_', ' ')}"
                   + (f" ({v['note']})" if v["note"] else ""))
    ask_ids = {a["id"] for a in asks}
    for b in standing.other_changes(result, ask_ids):
        if b.get("by"):
            continue
        files = ", ".join(b.get("files") or []) or "?"
        why.append(f"new change you haven't seen: {b.get('what') or ''} [{files}]"
                   + (f" ({b['why']})" if b.get("why") else ""))
    synthetic = {"id": "settle", "head": snap["head"]}
    jobs = [{"id": f"settle-{a['id']}", "pr": {"id": snap["id"]}, "trigger": "moved",
             "thread_id": a["thread_id"], "arm_id": a["arm_id"], "status": "ready",
             "verdict": "addressed", "mechanical": True} for a in settled_threads]
    rails = followup.reapproval_blockers(snap, synthetic, jobs, me)
    why += [r for r in rails if not r.endswith("addressed yet")]
    if no_new_commits and not asks and not merges_only:
        why.append("no new commits of the author's since your approval")
    return ("hold", why) if why else ("approve", [])


def needs_you(asks: list[dict], result: dict | None, approving: bool,
              owed: bool = True) -> list[str]:
    """What in a check needs your judgment, as reasons; [] when nothing does. Pure.
    Each ask follows followup.ask_needs_you: a wrong change always needs you, a nit
    (followup.is_optional) only a question put to you, and any other ask the NEEDS_YOU
    answers. `approving` is whether a re-approval is in play (approval_candidate): then
    a change you haven't seen needs you too, unless another reviewer asked for it. `owed` is whether the PR still waits on an
    approval of yours: a follow-up that is unlinked or declined needs you only then,
    since it decides whether you can approve. A hold that only waits on someone else
    (another reviewer's change request, a required ask the author agreed to but hasn't
    done) doesn't."""
    out = []
    verdicts = (result or {}).get("asks") or {}
    for a in asks:
        v = verdicts.get(a["id"])
        if not v or ask_clear(a, v):
            continue
        optional = followup.is_optional(a["body"], v.get("optional"))
        left = standing.followup_of(v)
        what = ("the change made for it looks wrong" if v.get("broken")
                else "a follow-up is mentioned with no ticket linked" if left == "open"
                and (owed or v["response"] == "deferred")
                else "the author says no follow-up is needed" if left == "not_needed" and owed
                else v["response"].replace("_", " "))
        line = f"{a['id']} ({a['where']}): {what}" + (f" ({v['note']})" if v["note"] else "")
        if (owed and left in ("open", "not_needed")) or followup.ask_needs_you(
                v["response"], optional, bool(v.get("broken"))):
            out.append(line)
    if approving:
        ids = {a["id"] for a in asks}
        for b in standing.other_changes(result, ids):
            if not b.get("by"):
                out.append(f"new change you haven't seen: {b.get('what') or ''}")
    return out


_SHA = re.compile(r"\b[0-9a-f]{7,40}\b")


def evidence_shas(asks: list[dict], result: dict | None) -> list[str]:
    """The fixing commits the settled asks cite (short or full shas), in order."""
    out = []
    for a in asks:
        v = ((result or {}).get("asks") or {}).get(a["id"])
        if v and v["asks"] and v["response"] == "done":
            out += [m for m in _SHA.findall(v.get("evidence") or "") if m not in out]
    return out


# --- your own PRs ----------------------------------------------------------------------


def route_comment(ask: dict, assessment: dict | None, af: dict) -> tuple[str, str]:
    """("clear" | "autofix" | "josh", why) for one comment waiting on you. Pure. An
    acknowledgement clears; everything else follows auto-fix's own rules: whether it
    takes the comment at all (watcher/autofix.py `candidates`) and its verdict on the
    assessment (`decide`), with `af` the `[autofix]` settings."""
    from watcher import autofix
    if is_ack(ask["body"]):
        return "clear", "only an acknowledgement, nothing to answer"
    if ask["where"] != "inline":
        return "josh", "a top-level comment or change request: auto-fix only handles review threads"
    if not eligible(ask, af):
        return "josh", f"auto-fix doesn't take this {ask['kind']}"
    if assessment is None:
        return "josh", "not assessed"
    if assessment.get("error"):
        return "josh", f"couldn't assess: {assessment['error']}"
    stop = autofix.decide(assessment, int(af.get("max_effort", 1)))
    if stop:
        return "josh", stop
    return "autofix", assessment.get("plan") or ""


def eligible(ask: dict, af: dict) -> bool:
    """Whether auto-fix would pick the comment up (watcher/autofix.py `candidates`)."""
    from watcher import autofix
    return bool(autofix.candidates([{"body": ask["body"]}],
                                   af.get("categories") or ["nit", "suggestion"]))


# --- the run ---------------------------------------------------------------------------


def _claude(prompt: str, cfg: dict, cwd: Path, allowed: list[str], timeout: int,
            keys: tuple[str, ...]) -> str:
    """Claude's answer: its last message with a JSON object holding one of `keys`."""
    return claude_run.run(prompt, model=cfg["models"]["followup"], timeout=timeout, cwd=cwd,
                          allowed=allowed, denied=claude_run.DENY_WRITES,
                          usable=claude_run.has_keys(*keys))["result"]


def check(snap: dict, cfg: dict, base: str, approval: dict | None,
          use_claude: bool = True) -> dict:
    """One PR-level check: every ask of yours, how the author responded, and what else
    changed in their commits since `base` (your approved commit when `approval` is the
    approval_candidate, else the commit your latest touch saw). Returns {asks, result,
    rebased, decision ("approve" | "hold" | "none" when no re-approval is in play), why,
    needs}. Reads the local clone and runs Claude; writes nothing to GitHub."""
    me = cfg["me"]
    asks = my_asks(snap, me, base)
    out = {"asks": asks, "result": None, "rebased": False, "base": base}
    clone = settings.path_of(cfg["repos_root"]) / snap["repo"]
    try:
        if not (clone / ".git").exists():
            raise RuntimeError(f"no local clone at {clone}")
        rng = author_commits(clone, snap["number"], snap.get("base_ref") or "main", base,
                             snap["head"])
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        return {**out, "decision": "hold", "why": [f"couldn't read the commits: {exc}"],
                "needs": [], "error": str(exc)[:300]}
    out["rebased"] = rng["rebased"]
    out["merged"] = followup.merged_pr_info(snap, merged_prs(rng["commits"]), cfg)
    own = own_commits(rng.get("shas") or [], out["merged"])
    out["own_commits"] = own
    out["merges_only"] = not rng["rebased"] and not own
    out["base_merges"] = rng.get("base_merges") or 0
    # Only merges since your approval: nothing of the author's own to judge beyond your asks.
    no_new = not rng["rebased"] and (not rng["commits"] or out["merges_only"])
    if not rng["rebased"] and (asks or not no_new):
        if not use_claude:
            return {**out, "decision": "hold", "why": ["not judged (--no-claude)"], "needs": []}
        since = (approval or {}).get("submitted_at") or ""
        others = others_since(snap, me, since)
        prompt = APPROVE_PROMPT.format(
            me=me, reviewed="approved" if approval else "last reviewed",
            repo=snap["repo"], number=snap["number"], title=snap["title"],
            author=snap["author"], approved_short=base[:8], head_short=snap["head"][:8],
            nit=followup.NIT_DEFINITION, followup_rule=standing.FOLLOWUP_RULE,
            description=(snap.get("description") or "").strip()[:DESCRIPTION_LIMIT] or "(empty)",
            asks="\n\n".join(_ask_text(a) for a in asks) or "(none)",
            others="\n".join(f"- @{o['author']} ({o['url']}): {o['body'][:1500]}"
                             for o in others) or "(none)",
            commits=rng["commits"] or "(none)", diff=rng["diff"][:DIFF_LIMIT] or "(none)",
            clone=clone)
        try:
            text = _claude(prompt, cfg, settings.workspace(cfg),
                           ["Read", "Grep", "Glob", f"Bash(git -C {clone} show:*)",
                            f"Bash(git -C {clone} log:*)", f"Bash(git -C {clone} diff:*)"],
                           int(cfg["watcher"]["followup_timeout"]), ("asks", "beyond"))
            out["result"] = parse_approve_result(text, [a["id"] for a in asks])
            verify_followups(asks, out["result"], snap)
            credit_changes(out["result"], snap, me)
            if out["merges_only"]:
                # Merged code was reviewed where it was written; it isn't new to judge here.
                out["result"]["beyond"] = []
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            return {**out, "decision": "hold", "why": [f"couldn't judge it: {exc}"],
                    "needs": [], "error": str(exc)[:300]}
    if approval:
        from watcher import events
        rerequested = bool(events.pending_rerequest(snap, me))
        decision, why = route_approval(snap, me, asks, out["result"], rng["rebased"], no_new,
                                       merges_only=out["merges_only"] and rerequested)
    else:
        decision, why = "none", []
    return {**out, "decision": decision, "why": why,
            "needs": needs_you(asks, out["result"], bool(approval), owed=bool(approval) or (
                my_decision(snap, me) or {}).get("state") != "APPROVED")}


def evaluate_others(snap: dict, cfg: dict, use_claude: bool = True,
                    last_push_required: bool = False) -> dict:
    approval = approval_candidate(snap, cfg["me"], last_push_required)
    r = check(snap, cfg, approval["commit"], approval, use_claude)
    return {"pr": snap, "approved_at": approval["submitted_at"],
            "approved_commit": approval["commit"], **r}


def evaluate_response(snap: dict, base: str, cfg: dict, use_claude: bool = True) -> dict:
    """The settle check the watcher runs when the author answers your comments and no
    re-approval is in play: its `needs` decide whether the PR gets a row at all."""
    return {"pr": snap, **check(snap, cfg, base, None, use_claude)}


def _reuse_assessment(ask: dict) -> dict | None:
    from watcher import autofix
    for j in autofix.all_jobs():
        if j.get("thread_id") == ask.get("thread_id") and j.get("assessment") \
                and (j.get("body") or "").strip() == (ask.get("body") or "").strip():
            return j["assessment"]
    return None


def assess(row: dict, ask: dict, cfg: dict) -> dict:
    """The auto-fix assessment for one inline comment, in a throwaway worktree at the
    PR's head. Never edits; the worktree is removed afterwards."""
    from watcher import autofix
    reused = _reuse_assessment(ask)
    if reused:
        return {**reused, "reused": True}
    repo, number = row["url"].rstrip("/").split("/")[-3], int(row["url"].rstrip("/").split("/")[-1])
    clone = settings.path_of(cfg["repos_root"]) / repo
    if not (clone / ".git").exists():
        return {"error": f"no local clone at {clone}"}
    wt = WORKTREES / f"{repo}-{number}-{ask['thread_id'][-8:]}"
    try:
        with gitfetch.locked(clone):   # held until FETCH_HEAD is read: any fetch rewrites it
            got = followup._git(clone, "fetch", "-q", "origin", f"pull/{number}/head")
            if got.returncode != 0:
                raise RuntimeError(f"couldn't fetch PR {number} into {clone}: {got.stderr.strip()[:200]}")
            head = followup._git_out(clone, "rev-parse", "FETCH_HEAD").strip()
        WORKTREES.mkdir(parents=True, exist_ok=True)
        if wt.exists():
            followup._git(clone, "worktree", "remove", "--force", str(wt))
            shutil.rmtree(wt, ignore_errors=True)
        followup._git_out(clone, "worktree", "add", "-q", "--detach", str(wt), head)
        rest = ask.get("thread") or []
        thread = ("\nLater in the thread:\n" + "\n".join(
            f"- @{c.get('author')}: {(c.get('body') or '')[:1500]}" for c in rest[1:])
                  + "\n") if len(rest) > 1 else ""
        prompt = autofix.ASSESS_PROMPT.format(
            me=cfg["me"], org=cfg["org"], repo=repo, number=number, title=row.get("title") or "",
            pr_url=row["url"], reviewer=ask["actor"], kind=ask["kind"], path=ask["path"],
            line="see the comment", comment_url=ask["url"], comment=ask["body"], thread=thread)
        text = _claude(prompt, cfg, wt, ["Read", "Grep", "Glob"],
                       int(cfg["autofix"].get("assess_timeout") or 600), ("mechanical",))
        return autofix.parse_assessment(text)
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        return {"error": str(exc)[:200]}
    finally:
        followup._git(clone, "worktree", "remove", "--force", str(wt))
        shutil.rmtree(wt, ignore_errors=True)


def evaluate_mine(row: dict, cfg: dict, use_claude: bool = True) -> list[dict]:
    a_cfg = cfg["autofix"]
    out = []
    for ask in followup.answer_asks(row):
        assessment = None
        if ask["where"] == "inline" and not is_ack(ask["body"]) and eligible(ask, a_cfg):
            assessment = assess(row, ask, cfg) if use_claude else None
        bucket, why = route_comment(ask, assessment, a_cfg)
        out.append({"ask": ask, "bucket": bucket, "why": why, "assessment": assessment})
    return out


def run(cfg: dict, only: str = "", use_claude: bool = True) -> dict:
    """Every bucket's entries. Reads GitHub and runs Claude; writes nothing to GitHub."""
    from triage import mine
    from watcher import gh
    me, bots = cfg["me"], set(cfg["watcher"]["bots"])
    tok = gh.token()
    found, _ = gh.search(me, cfg["org"], tok)
    others = {pid: v["kind"] for pid, v in found["prs"].items() if v["kind"] != "mine"}
    snaps = gh.details(others, bots, tok) if others else {}
    rules: dict[tuple[str, str], bool] = {}

    def strict(s: dict) -> bool:
        key = (s["repo"], s.get("base_ref") or "main")
        if key not in rules:
            rules[key] = mine.last_push_required(cfg["org"], *key)
        return rules[key]

    wanted = [s for s in snaps.values() if not only or s["url"] == only]
    cands = [(s, strict(s)) for s in wanted if approval_candidate(s, me, strict(s))]
    picked = {s["id"] for s, _ in cands}
    answered = [(s, b) for s in wanted if s["id"] not in picked
                for b in [response_base(s, me)] if b]
    rows = [r for r in mine.mine_triage(me, bots) if not only or r["url"] == only]
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        approvals = list(pool.map(lambda sc: evaluate_others(sc[0], cfg, use_claude, sc[1]),
                                  cands))
        responses = list(pool.map(lambda sb: evaluate_response(sb[0], sb[1], cfg, use_claude),
                                  answered))
        mine_results = list(pool.map(lambda r: (r, evaluate_mine(r, cfg, use_claude)),
                                     [r for r in rows if followup.answer_asks(r)]))
    return {"approvals": approvals, "responses": responses, "mine": mine_results}


def _pr_head(pr_url: str, title: str) -> str:
    from triage import priority
    parts = pr_url.rstrip("/").split("/")
    key = priority.ticket(title, pr_url)
    rest = priority.title_without_keys(title)
    return f"**{parts[-3]}#{parts[-1]}** · {key} ({rest[:90]})\n🔗 {pr_url}"


def report(results: dict, generated: str) -> str:
    """The dry run as markdown, grouped by what would happen."""
    def checked(r: dict) -> str:
        pr = r["pr"]
        summary = ((r.get("result") or {}).get("summary") or "").strip()
        per_ask = []
        for a in r["asks"]:
            v = ((r.get("result") or {}).get("asks") or {}).get(a["id"])
            if v:
                what = "asks nothing" if not v["asks"] else v["response"].replace("_", " ")
                exact = " exactly as asked" if v["exactly"] else ""
                per_ask.append(f"  - {a['id']} ({a['where']}, {a['url']}): {what}{exact}"
                               + (f", {v['evidence']}" if v["evidence"] else "")
                               + (f": {v['note']}" if v["note"] else ""))
        return (_pr_head(pr["url"], pr["title"]) + (f"\n- {summary}" if summary else "")
                + ("\n" + "\n".join(per_ask) if per_ask else ""))

    approve, hold = [], []
    for r in results["approvals"]:
        block = checked(r)
        if r["decision"] == "approve":
            approve.append(block + "\n- Why: every ask settled, nothing else changed, rails hold.")
        else:
            hold.append(block + "\n- Held: " + "; ".join(r["why"]))
    quiet, answered = [], []
    for r in results.get("responses") or []:
        block = checked(r)
        if r["why"]:
            answered.append(block + "\n- Not judged: " + "; ".join(r["why"]))
        elif r["needs"]:
            answered.append(block + "\n- Needs you: " + "; ".join(r["needs"]))
        else:
            quiet.append(block + "\n- Why: nothing in it needs you, so it gets no row and "
                         "no popup.")
    implement, clear, josh = [], [], []
    for row, entries in results["mine"]:
        head = _pr_head(row["url"], row.get("title") or "")
        for e in entries:
            a = e["ask"]
            where = Path(a["path"]).name if a.get("path") else a["where"]
            line = f"- {a['kind']} · {a['actor']} · {where} ({a['url']}): {e['why']}"
            {"autofix": implement, "clear": clear, "josh": josh}[e["bucket"]].append((head, line))

    def group(items: list[tuple[str, str]]) -> list[str]:
        out, seen = [], {}
        for head, line in items:
            seen.setdefault(head, []).append(line)
        for head, lines in seen.items():
            out.append(head + "\n" + "\n".join(lines))
        return out

    parts = [f"# Auto-settle dry run, {generated}", "",
             "Read-only: nothing was posted, resolved, pushed or committed. Built by "
             "`bin/watcher autosettle --dry-run` (watcher/settle.py).", ""]
    for title, blocks in (("Would auto-approve (re-approve)", approve),
                          ("Would auto-implement (your PRs)", group(implement)),
                          ("Would clear (acknowledgement only)", group(clear)),
                          ("Would stay quiet: others' PRs that answered you", quiet),
                          ("Needs Josh: others' PRs you approved, held", hold),
                          ("Needs Josh: others' PRs that answered you", answered),
                          ("Needs Josh: comments on your PRs", group(josh))):
        parts += [f"## {title} ({len(blocks)})", ""]
        parts += [b + "\n" for b in blocks] or ["None.", ""]
    return "\n".join(parts)


def main(args, cfg: dict) -> int:
    if not args.dry_run:
        print("autosettle only runs as --dry-run: the live mode isn't built", file=sys.stderr)
        return 2
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo("America/Denver"))
    results = run(cfg, args.only or "", not args.no_claude)
    text = report(results, now.strftime("%b %-d %H:%M %Z"))
    if args.out:
        Path(args.out).expanduser().write_text(text)
        print(f"wrote {args.out}")
    else:
        print(text)
    return 0
