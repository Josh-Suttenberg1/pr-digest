"""Everything that happened on each PR, saved as it happens.

One append-only file per PR, state/watcher/history/<repo>#<n>.jsonl, one line per event:

  {id, at (ISO UTC), actor (login, "claude" for the tool, "" when unknown), kind, text, url}

Two sources, both read on every watcher tick:

  GitHub    `from_snapshot`: opened, commit, merge (a merge commit), approved,
            changes_requested, reviewed, comment, reply, requested, ready, draft,
            force_pushed, dismissed_review, resolved, merged, closed, reopened. It reads
            what GitHub holds, so an action counts wherever it was taken: the web page, a
            Claude session or pr-digest itself.
  the tool  `from_tool`: checked (a follow-up check finished), drafted (a review draft was
            written or updated), dismissed (you dismissed the PR's row). `note` adds
            notified (a popup was sent).

Events are keyed by id. Reading the same PR again adds nothing, except that a message whose
text differs from the saved one (edited on GitHub, or saved cut short) is written again, and
`load` keeps the last line per id. The first read of a PR backfills it (GitHub's last 100
reviews, comments and other events). GitHub gives no time for resolving a thread: it is
recorded when the watcher sees it, and threads already resolved at the first read are left
out.

`trail` folds the saved events into the few steps a person would tell it in, and
`trail_html` draws them on a follow-up page (review/view_draft.py). The tool's
own events are saved but not drawn.
"""

from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from triage import comment_kind
from watcher import state

DIR = state.WATCHER_DIR / "history"
TOOL = "claude"
SHOWN = 7            # steps drawn before the older ones fold away
ONE_LINE = 100       # a longer message, or one with line breaks, folds to its headline
JOIN_SECONDS = 600   # a review and the comments sent with it are one step
_SAYS = ("approved", "changes_requested", "reviewed", "comment", "reply")   # carry a message
# The footer with whatever wraps it: "*(Drafted with Claude 🤖)*".
_FOOTER = re.compile(r"(?:^|\n)(?:[^\w\n]|_)*(?:drafted|generated) with claude[^\n]*$", re.I)
_TOOL_KINDS = ("checked", "drafted", "dismissed", "notified")
_TIMELINE = {"ReadyForReviewEvent": ("ready", "marked it ready for review"),
             "ConvertToDraftEvent": ("draft", "moved it back to draft"),
             "HeadRefForcePushedEvent": ("force_pushed", "force-pushed"),
             "ReviewDismissedEvent": ("dismissed_review", "dismissed a review"),
             "MergedEvent": ("merged", "merged it"),
             "ClosedEvent": ("closed", "closed it"),
             "ReopenedEvent": ("reopened", "reopened it")}


def path_of(repo: str, number: int, folder: Path | None = None) -> Path:
    return (folder or DIR) / f"{repo}#{number}.jsonl"


def load(repo: str, number: int, folder: Path | None = None) -> list[dict]:
    """The PR's saved events, oldest first; the last line saved for an id is the one kept."""
    try:
        lines = path_of(repo, number, folder).read_text().splitlines()
    except OSError:
        return []
    out = {}
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:   # a line cut off by a crash
            continue
        out[e.get("id")] = e
    return sorted(out.values(), key=lambda e: _ts(e.get("at")))


def append(repo: str, number: int, events: list[dict], folder: Path | None = None) -> int:
    """Save the events not already there, and the messages and commits whose text
    changed; how many
    were saved."""
    def held(e: dict) -> tuple:
        return e.get("text"), e.get("thread")

    seen = {e.get("id"): held(e) for e in load(repo, number, folder)}
    new = []
    for e in events:
        if e["id"] not in seen or (e["kind"] in _SAYS + ("commit",) and held(e) != seen[e["id"]]):
            seen[e["id"]] = held(e)
            new.append(e)
    if new:
        path = path_of(repo, number, folder)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            f.write("".join(json.dumps(e) + "\n" for e in new))
    return len(new)


def _ts(iso: str | None) -> float:
    try:
        return datetime.fromisoformat((iso or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _event(id_: str, at, actor: str, kind: str, text: str = "", url: str = "", **more) -> dict:
    return {"id": id_, "at": at or "", "actor": actor or "", "kind": kind, "text": text,
            "url": url or "", **more}


def message(body: str) -> str:
    """A comment's whole text, as written, without the "Drafted with Claude" footer; ''
    when nothing else is in it."""
    text = _FOOTER.sub("", (body or "").strip()).strip()
    return text if re.search(r"[^\W_]", text) else ""


def headline(text: str) -> str:
    """A message's first line that says something, as plain text: past a "Decision:" line
    (the step already gives it) and a leading @mention."""
    lines = [ln for ln in text.splitlines()
             if ln.strip() and not re.match(r"[\s*_]*decision\b[\s*_]*:", ln, re.I)] or [text]
    lines[0] = re.sub(r"^\s*(?:@[\w-]+[\s,:]*)+", "", lines[0])
    line = comment_kind.summary("\n".join(lines), len(text) + 1) or " ".join(text.split())
    return re.sub(r"\[([^\]]+)\]\([^)\s]*\)", r"\1", line).replace("`", "")


def from_snapshot(pr: dict, first: bool, now: str) -> list[dict]:
    """A PR's events from its detail snapshot (watcher/gh.py normalize_pr). `first`: the
    PR has no saved history yet. Pure."""
    out = [_event("opened", pr.get("created_at"), pr["author"], "opened", "opened the PR", pr["url"])]
    for h in pr.get("history") or []:
        if h["type"] == "PullRequestCommit":
            out.append(_event(f"c:{h['id']}", h["at"], h["by"], "merge" if h["merge"] else "commit",
                              h["text"], f"{pr['url']}/commits/{h['id']}"))
        elif h["type"] in _TIMELINE:
            kind, text = _TIMELINE[h["type"]]
            out.append(_event(f"t:{h['id']}", h["at"], h["by"], kind, text, pr["url"]))
    kinds = {"APPROVED": "approved", "CHANGES_REQUESTED": "changes_requested"}
    for r in pr.get("reviews") or []:
        kind = kinds.get(r["state"], "reviewed")
        # An empty COMMENTED review only wraps inline comments, which are events themselves.
        if r["is_bot"] or r["state"] == "PENDING" or (kind == "reviewed" and not r["body"].strip()):
            continue
        out.append(_event(f"rv:{r['id']}", r["submitted_at"], r["author"], kind,
                          message(r["body"]), r["url"], head=r.get("commit") or ""))
    for c in pr.get("issue_comments") or []:
        if not c["is_bot"]:
            to = re.match(r"\W*@([\w-]+)", c["body"])
            out.append(_event(f"ic:{c['id']}", c["created_at"], c["author"], "comment",
                              message(c["body"]), c["url"], to=to.group(1) if to else ""))
    for t in pr.get("threads") or []:
        comments = [c for c in t["comments"] if c.get("review_state") != "PENDING"]
        for i, c in enumerate(comments):
            if c["is_bot"]:
                continue
            opener = comments[0]["author"]
            reply = i > 0 and opener != c["author"]
            out.append(_event(f"rc:{c['id']}", c["created_at"], c["author"],
                              "reply" if reply else "comment", message(c["body"]), c["url"],
                              to=opener if reply else "", inline=True, thread=comments[0]["url"]))
        if t["resolved"] and not first and comments:
            out.append(_event(f"rs:{t['id']}", now, t.get("resolved_by") or "", "resolved",
                              message(comments[0]["body"]), comments[0]["url"]))
    for r in pr.get("review_requests") or []:
        out.append(_event(f"rq:{r['id']}", r["at"], r["by"], "requested", "", pr["url"],
                          to=r["reviewer"]))
    return out


def from_tool(pr_url: str, jobs: list[dict], record: dict | None, dismissed: str) -> list[dict]:
    """What pr-digest did on a PR: finished follow-up checks (`jobs`: that PR's), review
    drafts (`record`: review/record.py) and your dismissal of its row. Pure."""
    out = []
    for j in jobs:
        if j.get("finished_at"):
            at = datetime.fromtimestamp(j["finished_at"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            said = (j.get("standing") or {}).get("line") or j.get("verdict") or ""
            out.append(_event(f"job:{j['id']}:{j['finished_at']}", at, TOOL, "checked", said,
                              j.get("url") or pr_url, report=j.get("report") or ""))
    for h in (record or {}).get("history") or []:
        out.append(_event(f"draft:{h.get('at')}", h.get("at"), TOOL, "drafted",
                          h.get("summary") or f"{h.get('kind')} review at {(h.get('to') or '')[:7]}",
                          pr_url, report=record.get("draft") or ""))
    if dismissed:
        out.append(_event(f"dismiss:{dismissed}", dismissed, TOOL, "dismissed", "you dismissed its row", pr_url))
    return out


def note(pr: dict, kind: str, text: str, folder: Path | None = None) -> None:
    """Record one thing the tool just did on a PR."""
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    append(pr["repo"], pr["number"], [_event(f"{kind}:{at}", at, TOOL, kind, text, pr.get("url"))], folder)


def record_tick(snapshots: list[dict], jobs: list[dict], cleared: dict[str, str], now: str,
                folder: Path | None = None, record=None) -> int:
    """Save what each fetched PR and the tool's records show; how many events were new."""
    if record is None:
        from review.record import load as record
    urls = {}
    new = 0
    for pr in snapshots:
        urls[(pr["repo"], pr["number"])] = pr["url"]
        first = not path_of(pr["repo"], pr["number"], folder).exists()
        new += append(pr["repo"], pr["number"], from_snapshot(pr, first, now), folder)
    by_pr: dict[tuple, list[dict]] = {}
    for j in jobs:
        p = j.get("pr") or {}
        by_pr.setdefault((p.get("repo"), p.get("number")), []).append(j)
    for key, js in by_pr.items():
        # Only PRs already followed, so old jobs don't create files with no GitHub events.
        if key[0] and path_of(*key, folder).exists():
            urls.setdefault(key, js[0]["pr"].get("url") or "")
    for key, url in urls.items():
        new += append(*key, from_tool(url, by_pr.get(key, []), record(*key),
                                      cleared.get(url) or ""), folder)
    return new


# --- the short version -----------------------------------------------------------------

_PLAIN = {k: t for k, t in _TIMELINE.values()}
_TONE = {"approved": "good", "merged": "good", "changes_requested": "bad", "closed": "bad"}


def trail(events: list[dict], me: str, author: str, names=None) -> list[dict]:
    """The PR's story in steps, oldest first: {at, who, what, messages, url, tone}. Pure.

    A run of commits by one person is one step. A review and the comments sent with it
    are one, as are replies sent together; `messages` holds all of them as
    {text, url, to}, the one that matters most to you first. A review request shows only when it asks you,
    and a base-branch merge or a resolved thread not at all."""
    names = names or {}

    def who(login: str) -> str:
        return "You" if login == me else names.get(login, login) if login else "Someone"

    groups: list[list[dict]] = []
    for e in sorted(events, key=lambda e: _ts(e["at"])):
        if e["kind"] in _TOOL_KINDS + ("merge", "resolved") or (
                e["kind"] == "requested" and e.get("to") != me):
            continue
        last = groups[-1] if groups else None
        same = last and last[-1]["actor"] == e["actor"]
        if same and e["kind"] == "commit" == last[-1]["kind"]:
            last.append(e)
        elif (same and e["kind"] in _SAYS and last[-1]["kind"] in _SAYS
              and _ts(e["at"]) - _ts(last[-1]["at"]) <= JOIN_SECONDS):
            last.append(e)
        else:
            groups.append([e])

    out = []
    for g in groups:
        kinds = [e["kind"] for e in g]
        lead = next((e for k in _SAYS[:3] for e in g if e["kind"] == k), g[-1])
        kind, said = lead["kind"], []
        if kind == "commit":
            what = f"pushed {len(g)} commits" if len(g) > 1 else "pushed a commit"
            said = [{"text": g[-1]["text"], "url": g[-1]["url"], "to": ""}] if len(g) == 1 else []
        elif kind == "requested":
            what = "asked for your review"
        elif kind in _SAYS:
            inline = [e for e in g if e.get("inline") and e["kind"] == "comment"]
            what = {"approved": "approved", "changes_requested": "requested changes",
                    "reviewed": "reviewed"}.get(kind, "")
            if what and inline:
                what += f", with {len(inline)} comment" + ("s" if len(inline) > 1 else "")
            if not what:
                to = list(dict.fromkeys(e.get("to") for e in g if e.get("to")))
                people = ["you" if t == me else names.get(t, t) for t in to]
                what = ("replied to " + " and ".join(people) if people
                        else "commented" if len(g) == 1 else f"left {len(g)} comments")
            # What was asked or answered: a reply to you first, then a comment, then the body.
            pick = (next((e for e in g if e.get("to") == me and e["text"]), None)
                    or (next((e for e in inline if e["text"]), None) if kind != "changes_requested" else None)
                    or (lead if lead["text"] else next((e for e in g if e["text"]), lead)))
            said = [{"text": e["text"], "url": e["url"], "to": who(e["to"]) if e.get("to") else ""}
                    for e in [pick] + [e for e in g if e is not pick] if e["text"]]
            lead = pick
        else:
            what = _PLAIN.get(kind) or g[-1]["text"]
        tone = _TONE.get(kind) or ("author" if g[-1]["actor"] == author else "plain")
        out.append({"at": g[-1]["at"], "who": who(g[-1]["actor"]), "what": what, "messages": said,
                    "url": lead["url"], "tone": tone, "kinds": kinds})
    return out


CSS = """
.trail { list-style:none; margin:0 0 28px; padding:0; }
.trail > li { position:relative; display:grid; grid-template-columns:9.5em minmax(0,1fr); gap:0 28px;
            padding:0 0 12px; }
.trail > li::before { content:""; position:absolute; left:calc(9.5em + 9px); top:.5em; width:10px;
                    height:10px; border-radius:50%; background:var(--dot, var(--muted)); }
.trail > li:not(:last-child)::after { content:""; position:absolute; left:calc(9.5em + 13px);
                    top:calc(.5em + 14px); bottom:-3px; width:2px; background:var(--border); }
.trail time { color:var(--muted); font-size:13px; line-height:1.85; text-align:right;
              font-variant-numeric:tabular-nums; }
.trail .said { color:var(--muted); font-size:14px; overflow-wrap:anywhere; }
.trail .msg { display:grid; grid-template-columns:1.4em minmax(0,1fr); font-size:14px; }
.trail .msg .open { color:var(--accent); line-height:2; } .trail .msg .to { color:var(--muted); font-size:12px; }
.trail .said > * { margin:.35em 0; } .trail .said a { text-decoration:underline; }
.trail .said pre { white-space:pre-wrap; }
.trail details.said { border:0; padding:0; margin:.35em 0; }
.trail details.said > summary { font-weight:400; margin:0; overflow:hidden; text-overflow:ellipsis;
                                white-space:nowrap; }
.trail details.said > summary:hover { color:var(--fg); }
.trail details.said[open] { padding-bottom:6px; }
.trail details.said[open] > summary > .short, .trail details.said:not([open]) > summary > .less { display:none; }
.trail .good { --dot:#1a7f37; } .trail .bad { --dot:#cf222e; } .trail .author { --dot:var(--accent); }
.trail a { color:inherit; text-decoration:none; } .trail a:hover, .trail a:focus { text-decoration:underline; }
@media (max-width:600px) { .trail > li { grid-template-columns:minmax(0,1fr); padding-left:22px; }
  .trail > li::before { left:0; } .trail > li:not(:last-child)::after { left:4px; }
  .trail time { text-align:left; } }
"""


def _when(iso: str) -> str:
    """'Dec 16, 12:04 MST', in this machine's time zone."""
    if not _ts(iso):
        return ""
    t = datetime.fromtimestamp(_ts(iso)).astimezone()
    return f"{t:%b} {t.day}, {t:%H:%M %Z}"


def _said_html(text: str) -> str:
    """One message: its headline, which opens to the whole text; or just the text when it
    is one short line."""
    from review.view_draft import message_html
    if "\n" not in text and len(text) <= ONE_LINE:
        return f'<div class="said">{message_html(text)}</div>'
    return (f'<details class="said"><summary><span class="short">{html.escape(headline(text))}</span>'
            f'<span class="less">Show less</span></summary>{message_html(text)}</details>')


def trail_html(steps: list[dict]) -> str:
    """The steps as a small vertical timeline, each message a line that opens to
    its whole text, the older steps folded; '' for none."""
    if not steps:
        return ""

    def message(m: dict) -> str:
        to = f'<span class="to">to {html.escape(m["to"] if m["to"] != "You" else "you")}</span>' if m["to"] else ""
        link = (f'<a class="open" href="{html.escape(m["url"])}" title="Open it on GitHub"'
                f' aria-label="Open it on GitHub">↗</a>' if m["url"].startswith("https://") else "<span></span>")
        return f'<div class="msg">{link}<div>{to}{_said_html(m["text"])}</div></div>'

    def item(s: dict) -> str:
        said = "".join(map(message, s["messages"]))
        text = f'<strong>{html.escape(s["who"])}</strong> {html.escape(s["what"])}'
        if s["url"].startswith("https://"):
            text = f'<a href="{html.escape(s["url"])}">{text}</a>'
        return f'<li class="{s["tone"]}"><time>{_when(s["at"])}</time><div>{text}{said}</div></li>'

    older, recent = steps[:-SHOWN], steps[-SHOWN:]
    fold = (f'<details><summary>{len(older)} earlier step{"s" if len(older) > 1 else ""}</summary>'
            f'<ol class="trail">{"".join(map(item, older))}</ol></details>' if older else "")
    return (f'<section aria-label="Everything that happened on this PR"><h2>What happened</h2>{fold}'
            f'<ol class="trail">{"".join(map(item, recent))}</ol></section>')


def page_html(pr_url: str, folder: Path | None = None) -> str:
    """The timeline for a PR's page; '' when nothing is saved for it."""
    import names
    import settings
    m = re.fullmatch(r"https://github\.com/[\w.-]+/([\w.-]+)/pull/(\d+)", pr_url)
    events = load(m[1], int(m[2]), folder) if m else []
    author = next((e["actor"] for e in events if e["kind"] == "opened"), "")
    return trail_html(trail(events, settings.load()["me"], author, names.book()))
